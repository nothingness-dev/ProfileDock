import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NoReturn

from ..browser_detection import executable_candidate
from ..browser_detection import system_browser_executable as _system_browser_impl
from .errors import BrowserLaunchError, ProfileRunningError
from .identity import _signal_posix_process_group
from .launch import prepare_runtime_dir, validate_launch_request
from .state import (
    RUNNING_STATE_PROTOCOL_VERSION,
    StateDict,
    _unlink_quietly,
    _utc_now,
    _valid_process_create_time,
    _write_error,
    current,
    error_path,
    require_current,
    state_file_is_unreadable,
    state_path,
)


def _system_browser_executable(preferred: str | None = None) -> Path | None:

    return _system_browser_impl(preferred)


_CDP_PORT_WAIT_SECONDS = 2.0


def _cdp_port_from_active_port_file(data_dir: str | Path) -> int | None:
    candidate = Path(data_dir) / "DevToolsActivePort"
    try:
        if not candidate.is_file() or candidate.is_symlink():
            return None
        with candidate.open("rb") as stream:
            first_line = stream.readline(16).decode("ascii").strip()
    except (OSError, UnicodeError):
        return None
    if not first_line.isascii() or not first_line.isdigit() or len(first_line) > 5:
        return None
    port = int(first_line)
    if not 1 <= port <= 65535:
        return None
    return port


def _discard_startup(path: Path, err: Path, initial: StateDict, error_type: str, message: str) -> None:
    if current(path, initial):
        _write_error(err, error_type, message)
        if current(path, initial):
            _unlink_quietly(path)


def _fail_direct_launch(
    process: subprocess.Popen[bytes], path: Path, err: Path, initial: StateDict, error_type: str, message: str
) -> NoReturn:
    from profiledock.process_manager import _stop_process as _stop_process_impl

    try:
        _stop_process_impl(process)
    except (OSError, subprocess.SubprocessError) as exc:
        message = f"{message}; browser cleanup failed: {exc}. Runtime state was retained for manual review."
        if current(path, initial):
            _write_error(err, error_type, message)
        raise BrowserLaunchError(message, error_type) from exc
    _discard_startup(path, err, initial, error_type, message)
    raise BrowserLaunchError(message, error_type)


def start_direct_chrome(
    data_dir: str,
    tabs: int,
    runtime_dir: Path | None = None,
    executable_path: Path | None = None,
    browser: str | None = None,
    start_urls: list[str] | None = None,
    window_width: int | None = None,
    window_height: int | None = None,
    extra_args: list[str] | None = None,
    proxy_server: str | None = None,
    *,
    manual: bool = False,
) -> StateDict:

    from profiledock.process_manager import (
        _atomic_private_json as _atomic_private_json_impl,
    )
    from profiledock.process_manager import (
        _get_process_create_time as _get_process_create_time_impl,
    )
    from profiledock.process_manager import (
        _system_browser_executable as _system_browser_executable_impl,
    )
    from profiledock.process_manager import is_running as _is_running_impl

    engine = "manual" if manual else "direct"
    if manual and (extra_args or proxy_server):
        raise ValueError("Manual mode does not accept browser flags or proxy overrides")
    validate_launch_request(data_dir, tabs, window_width, window_height, start_urls, executable_path, browser)

    browser_bin = executable_path if executable_path is not None else _system_browser_executable_impl(browser)
    if browser_bin is None or executable_candidate(Path(browser_bin)) is False:
        raise BrowserLaunchError(
            "Google Chrome or Chromium executable not found on system",
            "browser_not_found",
        )

    path = state_path(data_dir, runtime_dir)
    prepare_runtime_dir(data_dir, runtime_dir)
    err = error_path(data_dir, runtime_dir)
    urls = list(start_urls or [])

    if state_file_is_unreadable(path):
        raise ProfileRunningError(
            "Unreadable runtime state. Run 'profiledock doctor --repair' for diagnostics. "
            "Verify browser ownership manually before removing any files."
        )
    if _is_running_impl(data_dir, runtime_dir=runtime_dir):
        raise ProfileRunningError("profile is already running")

    started_at = _utc_now()
    initial = {
        "protocol_version": RUNNING_STATE_PROTOCOL_VERSION,
        "profile_id": Path(data_dir).parent.name,
        "pid": 0,
        "launcher_pid": os.getpid(),
        "engine": engine,
        "tabs": tabs,
        "channel": Path(browser_bin).stem,
        "started_at": started_at,
        "status": "starting",
    }
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(str(path), flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(initial, handle)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise ProfileRunningError("profile is already running") from exc

    if len(urls) < tabs:
        urls.extend(["about:blank" for _ in range(tabs - len(urls))])

    args = [
        str(browser_bin),
        f"--user-data-dir={data_dir}",
    ]
    if not manual:
        args.extend(
            [
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-mode",
                "--new-window",
                "--remote-debugging-address=127.0.0.1",
                "--remote-debugging-port=0",
            ]
        )
    if window_width is not None and window_height is not None:
        args.append(f"--window-size={window_width},{window_height}")
    if proxy_server:
        args.append(f"--proxy-server={proxy_server}")
    args.extend(extra_args or [])
    args.extend(urls)

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        # CREATE_NO_WINDOW (not DETACHED_PROCESS): console descendants (e.g. a
        # venv launcher re-spawn) inherit the hidden console instead of
        # allocating a visible one.
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        if not manual:
            (Path(data_dir) / "DevToolsActivePort").unlink(missing_ok=True)
    except OSError as exc:
        _discard_startup(path, err, initial, "browser_launch_failed", str(exc))
        raise BrowserLaunchError(str(exc), "browser_launch_failed") from exc

    try:
        process = subprocess.Popen(args, **popen_kwargs)
    except OSError as exc:
        _discard_startup(path, err, initial, "browser_launch_failed", str(exc))
        raise BrowserLaunchError(str(exc), "browser_launch_failed") from exc

    try:
        proc_create_time = _get_process_create_time_impl(process.pid)
    except OSError as exc:
        _fail_direct_launch(process, path, err, initial, "process_identity_unavailable", str(exc))
    if not _valid_process_create_time(proc_create_time):
        _fail_direct_launch(
            process,
            path,
            err,
            initial,
            "process_identity_unavailable",
            "browser process identity could not be recorded; refusing an unverified launch",
        )

    cdp_port: int | None = None
    cdp_deadline = time.monotonic() + _CDP_PORT_WAIT_SECONDS
    cdp_poll = 0.05
    process_poll = getattr(process, "poll", None)
    if manual and callable(process_poll):
        # Catch immediate launcher exits without opening any control channel.
        for _ in range(5):
            if process_poll() is not None:
                break
            time.sleep(0.05)
    while not manual and time.monotonic() < cdp_deadline:
        if callable(process_poll) and process_poll() is not None:
            break
        cdp_port = _cdp_port_from_active_port_file(data_dir)
        if cdp_port is not None:
            break
        time.sleep(cdp_poll)
        cdp_poll = min(cdp_poll * 1.5, 0.2)

    if callable(process_poll) and process_poll() is not None:
        _fail_direct_launch(
            process,
            path,
            err,
            initial,
            "browser_launch_failed",
            "browser process exited before launch completed",
        )
    state = {
        "protocol_version": RUNNING_STATE_PROTOCOL_VERSION,
        "profile_id": initial["profile_id"],
        "pid": process.pid,
        "launcher_pid": initial["launcher_pid"],
        "process_create_time": proc_create_time,
        "engine": engine,
        "tabs": tabs,
        "channel": initial["channel"],
        "started_at": started_at,
        "status": "running",
    }
    if not manual:
        state["cdp_port"] = cdp_port

    try:
        _atomic_private_json_impl(path, state, expected=initial)
    except (OSError, ProfileRunningError) as exc:
        _fail_direct_launch(process, path, err, initial, "state_write_failed", str(exc))
    return state


def _close_direct(path: Path, state: StateDict, timeout: float) -> None:

    from profiledock.process_manager import _alive as _alive_impl
    from profiledock.process_manager import (
        _atomic_private_json as _atomic_private_json_impl,
    )
    from profiledock.process_manager import (
        _is_matching_process as _is_matching_process_impl,
    )

    pid = int(state.get("pid", -1))
    if pid < 1:
        raise ProfileRunningError(
            "browser process identity is not recorded; wait for startup or review runtime state"
        )
    expected_create_time = state.get("process_create_time")
    if pid > 0 and _alive_impl(pid):
        if not _is_matching_process_impl(pid, expected_create_time, require_verification=True):
            raise ProfileRunningError("profile process identity could not be verified; refusing to signal it")
        closing = dict(state, closing=True, status="closing")
        try:
            _atomic_private_json_impl(path, closing, expected=state)
        except OSError as exc:
            raise BrowserLaunchError("Could not record shutdown. Browser was not signalled.") from exc
        state = closing
        require_current(path, state)
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            )
        else:
            # Let the browser coordinate shutdown of its network and storage services.
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except OSError as exc:
                raise BrowserLaunchError("Could not request browser shutdown.") from exc
        deadline = time.monotonic() + timeout
        poll_interval = 0.02
        while time.monotonic() < deadline:
            if not _alive_impl(pid):
                break
            time.sleep(poll_interval)
            poll_interval = min(poll_interval * 1.5, 0.1)
        if _alive_impl(pid):
            if not _is_matching_process_impl(pid, expected_create_time, require_verification=True):
                raise ProfileRunningError(
                    "profile process identity could not be verified; refusing to signal it"
                )
            require_current(path, state)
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
        if _alive_impl(pid):
            raise BrowserLaunchError("browser process did not close within the timeout")
    require_current(path, state)
    if state.get("engine") == "direct":
        _unlink_quietly(path.with_name("pending-dialog.json"))
        require_current(path, state)
    _unlink_quietly(path)
