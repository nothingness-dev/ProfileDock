import ctypes
import os
import signal
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path
from subprocess import Popen
from typing import IO, Any

from .state import _MAX_ERROR_BYTES, _valid_process_create_time

if sys.platform == "win32":

    @lru_cache(maxsize=1)
    def _kernel32() -> tuple[Any, Any, Any]:
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [
                ("dwLowDateTime", wintypes.DWORD),
                ("dwHighDateTime", wintypes.DWORD),
            ]

        library = ctypes.WinDLL("kernel32", use_last_error=True)
        library.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        library.OpenProcess.restype = wintypes.HANDLE
        library.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
        ]
        library.GetProcessTimes.restype = wintypes.BOOL
        library.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        ]
        library.GetExitCodeProcess.restype = wintypes.BOOL
        library.CloseHandle.argtypes = [wintypes.HANDLE]
        library.CloseHandle.restype = wintypes.BOOL
        return library, FILETIME, wintypes

else:

    def _kernel32() -> tuple[Any, Any, Any]:
        raise NotImplementedError("kernel32 is only available on Windows")


def _get_process_create_time(pid: int) -> float | None:
    if pid < 1 or pid > 0xFFFFFFFF:
        return None
    if sys.platform == "win32":
        kernel32, filetime_type, _wintypes = _kernel32()

        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        creation_time = filetime_type()
        exit_time = filetime_type()
        kernel_time = filetime_type()
        user_time = filetime_type()
        try:
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation_time),
                ctypes.byref(exit_time),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            ):
                return None
            time_val = (creation_time.dwHighDateTime << 32) + creation_time.dwLowDateTime
            return float((time_val - 116444736000000000) / 10000000.0)
        finally:
            kernel32.CloseHandle(handle)

    if sys.platform == "darwin":
        return _macos_process_create_time(pid)

    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.exists():
        try:
            content = proc_stat.read_text(encoding="utf-8")
            parts = content.split(")")
            if len(parts) >= 2:
                fields = parts[-1].strip().split()
                if len(fields) >= 20:
                    starttime_ticks = float(fields[19])
                    clock_ticks = float(os.sysconf("SC_CLK_TCK"))
                    boot_epoch: float | None = None
                    stat_file = Path("/proc/stat")
                    if stat_file.exists():
                        for line in stat_file.read_text(encoding="ascii", errors="replace").splitlines():
                            if line.startswith("btime"):
                                boot_epoch = float(line.split()[1])
                                break
                    if boot_epoch is not None:
                        return boot_epoch + (starttime_ticks / clock_ticks)
                    return None
        except (OSError, ValueError, IndexError, AttributeError):
            pass
    return None


_MACOS_DATE_FORMAT = "%a %b %d %H:%M:%S %Y"


def _macos_process_create_time(pid: int) -> float | None:

    try:
        output = subprocess.run(
            ["/bin/ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if not output:
        return None
    try:
        import calendar
        from datetime import datetime

        local_time = datetime.strptime(output, _MACOS_DATE_FORMAT)
        return float(calendar.timegm(local_time.timetuple()))
    except (ValueError, OverflowError):
        return None


def _is_matching_process(
    pid: int,
    expected_start_time: float | None,
    require_verification: bool = False,
) -> bool:

    from profiledock.process_manager import _alive as _alive_impl
    from profiledock.process_manager import _get_process_create_time as _get_process_create_time_impl

    if type(pid) is not int or pid < 1 or not _alive_impl(pid):
        return False
    if expected_start_time is None:
        return not require_verification
    if not _valid_process_create_time(expected_start_time):
        return False
    try:
        actual_start_time = _get_process_create_time_impl(pid)
    except OSError:
        return not require_verification
    if not _valid_process_create_time(actual_start_time):
        return not require_verification
    if require_verification:
        return actual_start_time == expected_start_time
    return abs(actual_start_time - expected_start_time) < 2.0


def _alive(pid: int) -> bool:
    if pid < 1:
        return False
    if pid > 0xFFFFFFFF:
        return True  # Never truncate an untrusted PID to a different process.
    if sys.platform == "win32":
        kernel32, _, wintypes = _kernel32()

        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            # Only ERROR_INVALID_PARAMETER establishes that the PID does not exist.
            return ctypes.get_last_error() != 87
        exit_code = wintypes.DWORD()
        try:
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return exit_code.value == 259  # type: ignore[no-any-return]  # DWORD.value is int
        finally:
            kernel32.CloseHandle(handle)
    if os.name != "nt":
        try:
            wpid, _ = os.waitpid(pid, os.WNOHANG)
            if wpid == pid:
                return False
        except OverflowError:
            return True
        except (ChildProcessError, OSError):
            pass
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except (OSError, OverflowError):
        return True


_CHROMIUM_PROCESS_NAMES = ("chrome", "chromium", "headless_shell", "msedge")


def _is_chromium_process_name(name: str) -> bool:
    lowered = name.lower()
    return any(marker in lowered for marker in _CHROMIUM_PROCESS_NAMES)


def _parse_linux_process_stat(value: str) -> tuple[int, str]:
    name_start = value.find("(")
    name_end = value.rfind(")")
    if name_start < 0 or name_end <= name_start:
        raise ValueError("invalid process stat")
    stat_fields = value[name_end + 1 :].split()
    if len(stat_fields) < 2:
        raise ValueError("invalid process stat")
    return int(stat_fields[1]), value[name_start + 1 : name_end]


def _list_processes() -> list[tuple[int, int, str]]:

    if sys.platform == "win32":
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        TH32CS_SNAPPROCESS = 0x2
        kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snapshot == wintypes.HANDLE(-1).value:
            return []
        entries: list[tuple[int, int, str]] = []
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        try:
            if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                while True:
                    entries.append(
                        (int(entry.th32ProcessID), int(entry.th32ParentProcessID), str(entry.szExeFile))
                    )
                    if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                        break
        finally:
            kernel32.CloseHandle(snapshot)
        return entries

    if sys.platform == "darwin":
        try:
            output = subprocess.run(
                ["/bin/ps", "-axo", "pid=,ppid=,comm="],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout
            entries: list[tuple[int, int, str]] = []
            for line in output.splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) >= 3 and parts[0].isdigit() and parts[1].isdigit():
                    entries.append((int(parts[0]), int(parts[1]), os.path.basename(parts[2])))
            return entries
        except Exception:
            return []

    if not Path("/proc").is_dir():
        return []
    entries = []
    for pid_dir in Path("/proc").iterdir():
        if not pid_dir.name.isdigit():
            continue
        try:
            process_stat = (pid_dir / "stat").read_text(encoding="utf-8")
            ppid, comm = _parse_linux_process_stat(process_stat)
            entries.append((int(pid_dir.name), ppid, comm))
        except (OSError, ValueError, IndexError):
            continue
    return entries


def _find_browser_pid(controller_pid: int) -> int:

    if controller_pid < 1:
        return 0

    from profiledock.process_manager import _list_processes as _list_processes_impl

    try:
        entries = _list_processes_impl()
    except Exception:
        return 0
    by_pid = {pid: (ppid, name) for pid, ppid, name in entries}
    best_pid = 0
    for pid, (_ppid, name) in by_pid.items():
        if not _is_chromium_process_name(name):
            continue
        topmost_chromium = pid
        current = pid
        reached_controller = False
        for _ in range(64):
            entry = by_pid.get(current)
            if entry is None:
                break
            parent_pid, _parent_name = entry
            if parent_pid == controller_pid:
                reached_controller = True
                break
            if parent_pid not in by_pid:
                break
            if _is_chromium_process_name(by_pid[parent_pid][1]):
                topmost_chromium = parent_pid
            current = parent_pid
        if reached_controller and topmost_chromium:
            best_pid = topmost_chromium
            break
    return best_pid


def _terminate_matching_process(pid: int, expected_create_time: float | None, timeout: float) -> bool:

    from profiledock.process_manager import _alive as _alive_impl
    from profiledock.process_manager import _is_matching_process as _is_matching_process_impl

    if pid < 1 or not _alive_impl(pid):
        return True
    if expected_create_time is None:
        return False
    if not _is_matching_process_impl(pid, expected_create_time, require_verification=True):
        return False
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
    else:
        _signal_posix_process_group(pid, signal.SIGTERM)
    deadline = time.monotonic() + max(timeout, 0.1)
    poll_interval = 0.02
    while time.monotonic() < deadline and _alive_impl(pid):
        time.sleep(poll_interval)
        poll_interval = min(poll_interval * 1.5, 0.1)
    if _alive_impl(pid):
        if not _is_matching_process_impl(pid, expected_create_time, require_verification=True):
            return False
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
        else:
            _signal_posix_process_group(pid, signal.SIGKILL)
        force_deadline = time.monotonic() + min(max(timeout, 0.1), 2)
        force_interval = 0.01
        while time.monotonic() < force_deadline and _alive_impl(pid):
            time.sleep(force_interval)
            force_interval = min(force_interval * 1.5, 0.05)
    return not _alive_impl(pid)


def _signal_posix_process_group(pid: int, sig: signal.Signals) -> None:
    if sys.platform == "win32":
        return
    try:
        pgid = os.getpgid(pid)
        if pgid == pid:
            os.killpg(pgid, sig)
            return
    except (OSError, ProcessLookupError):
        pass
    try:
        os.kill(pid, sig)
    except (OSError, ProcessLookupError):
        pass


def _stop_process(process: Popen[bytes], timeout: float = 5) -> None:
    if process.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
    else:
        _signal_posix_process_group(process.pid, signal.SIGTERM)

    try:
        process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if sys.platform != "win32":
            _signal_posix_process_group(process.pid, signal.SIGKILL)
        else:
            process.kill()
        process.communicate(timeout=timeout)


def _stderr_message(process: Popen[bytes], token: str) -> str:
    stderr: IO[bytes] | None = process.stderr
    if stderr is None or stderr.closed:
        return ""
    try:
        output = stderr.read(_MAX_ERROR_BYTES)
    except (OSError, ValueError):
        return ""
    return output.decode("utf-8", errors="replace").replace(token, "[redacted]").strip()


def _close_stderr(process: Popen[bytes]) -> None:
    stderr = process.stderr
    if stderr is not None and not stderr.closed:
        stderr.close()
