import ctypes
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from profiledock.data_root import resolve_data_root
from profiledock.doctor import check_stale_running_state, repair_environment
from profiledock.process.state import _valid_direct_state
from profiledock.process_manager import (
    BrowserLaunchError,
    ProfileRunningError,
    _is_matching_process,
    close_controller,
    error_path,
    get_status,
    is_active_for_mutation,
    is_running,
    send_controller_command,
    start_direct_chrome,
    state_path,
)

INVALID_TIMES = [None, True, False, 0, -1, float("nan"), float("inf"), 10**400, "100"]


def direct_state(profile_id, **overrides):
    state = {
        "protocol_version": 2,
        "profile_id": profile_id,
        "engine": "direct",
        "pid": 4242,
        "launcher_pid": os.getpid(),
        "process_create_time": 100.0,
        "tabs": 1,
        "channel": "chrome",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "status": "running",
        "cdp_port": 9225,
    }
    state.update(overrides)
    return state


def write_state(data_dir, state):
    path = state_path(str(data_dir))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


@pytest.mark.parametrize("error, expected", [(5, True), (87, False)])
def test_windows_liveness_distinguishes_denied_access_from_missing_pid(error, expected):
    from profiledock.process.identity import _alive

    kernel = MagicMock()
    kernel.OpenProcess.return_value = None
    with (
        patch("profiledock.process.identity.sys.platform", "win32"),
        patch("profiledock.process.identity._kernel32", return_value=(kernel, None, None)),
        patch("profiledock.process.identity.ctypes.get_last_error", return_value=error, create=True),
    ):
        assert _alive(4242) is expected
    kernel.GetExitCodeProcess.assert_not_called()


@pytest.mark.parametrize("open_succeeds", [False, True])
def test_windows_unavailable_liveness_query_keeps_direct_runtime_guard(tmp_path, open_succeeds):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    path = write_state(data_dir, direct_state("p1"))
    original = path.read_bytes()
    kernel = MagicMock()
    kernel.OpenProcess.return_value = 1 if open_succeeds else None
    kernel.GetExitCodeProcess.return_value = False
    with (
        patch("profiledock.process.identity.sys.platform", "win32"),
        patch(
            "profiledock.process.identity._kernel32",
            return_value=(kernel, None, SimpleNamespace(DWORD=ctypes.c_uint32)),
        ),
        patch("profiledock.process.identity.ctypes.get_last_error", return_value=5, create=True),
        patch("profiledock.process_manager._get_process_create_time", return_value=None),
        patch("profiledock.process_manager.subprocess.run") as signal,
    ):
        assert get_status(str(data_dir)) == "error"
        assert is_active_for_mutation(str(data_dir))
        with pytest.raises(ProfileRunningError, match="could not be verified"):
            close_controller(str(data_dir))
    signal.assert_not_called()
    assert path.read_bytes() == original
    if open_succeeds:
        kernel.CloseHandle.assert_called()


@pytest.mark.parametrize("recorded", INVALID_TIMES)
def test_strict_matching_refuses_invalid_recorded_identity(recorded):
    with (
        patch("profiledock.process_manager._alive", return_value=True),
        patch("profiledock.process_manager._get_process_create_time", return_value=100.0) as read_time,
    ):
        assert not _is_matching_process(4242, recorded, require_verification=True)
    read_time.assert_not_called()


@pytest.mark.parametrize("actual", INVALID_TIMES)
def test_strict_matching_refuses_invalid_live_identity_but_keeps_liveness_guard(actual):
    with (
        patch("profiledock.process_manager._alive", return_value=True),
        patch("profiledock.process_manager._get_process_create_time", return_value=actual),
    ):
        assert not _is_matching_process(4242, 100.0, require_verification=True)
        assert _is_matching_process(4242, 100.0, require_verification=False)


@pytest.mark.parametrize("recorded", INVALID_TIMES)
def test_direct_state_requires_a_valid_recorded_identity(recorded):
    assert not _valid_direct_state(direct_state("p1", process_create_time=recorded), "p1")


@pytest.mark.parametrize("identity", [*INVALID_TIMES, PermissionError("identity unavailable")])
def test_failed_identity_capture_stops_owned_child_before_cdp_wait(executable_stub, tmp_path, identity):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    executable = tmp_path / "chrome.exe"
    executable_stub(executable)
    process = MagicMock(pid=4242, poll=lambda: None)
    read_time_options = (
        {"side_effect": identity} if isinstance(identity, Exception) else {"return_value": identity}
    )
    with (
        patch("profiledock.process.direct.subprocess.Popen", return_value=process),
        patch("profiledock.process_manager._get_process_create_time", **read_time_options),
        patch("profiledock.process_manager._stop_process") as stop,
        patch("profiledock.process.direct._cdp_port_from_active_port_file") as read_port,
        patch("profiledock.process_manager._atomic_private_json") as write_running,
    ):
        with pytest.raises(BrowserLaunchError):
            start_direct_chrome(str(data_dir), 1, executable_path=executable)
    stop.assert_called_once_with(process)
    read_port.assert_not_called()
    write_running.assert_not_called()
    assert not state_path(str(data_dir)).exists()
    error = json.loads(error_path(str(data_dir)).read_text(encoding="utf-8"))
    assert error["error_type"] == "process_identity_unavailable"


def test_launch_records_identity_before_waiting_for_devtools(executable_stub, tmp_path):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    executable = tmp_path / "chrome.exe"
    executable_stub(executable)
    order = []

    def read_time(pid):
        order.append("identity")
        return 100.0

    def read_port(path):
        order.append("port")
        return 9225

    with (
        patch(
            "profiledock.process.direct.subprocess.Popen", return_value=MagicMock(pid=4242, poll=lambda: None)
        ),
        patch("profiledock.process_manager._get_process_create_time", side_effect=read_time),
        patch("profiledock.process.direct._cdp_port_from_active_port_file", side_effect=read_port),
    ):
        state = start_direct_chrome(str(data_dir), 1, executable_path=executable)
    assert order == ["identity", "port"]
    assert _valid_direct_state(state, "p1")
    assert json.loads(state_path(str(data_dir)).read_text(encoding="utf-8")) == state


def test_launch_rejects_child_that_exits_during_startup(executable_stub, tmp_path):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    executable = tmp_path / "chrome.exe"
    executable_stub(executable)
    process = MagicMock(pid=4242, poll=lambda: 1)
    with (
        patch("profiledock.process.direct.subprocess.Popen", return_value=process),
        patch("profiledock.process_manager._get_process_create_time", return_value=100.0),
        patch("profiledock.process_manager._stop_process") as stop,
    ):
        with pytest.raises(BrowserLaunchError, match="exited before launch completed"):
            start_direct_chrome(str(data_dir), 1, executable_path=executable)
    stop.assert_called_once_with(process)
    assert not state_path(str(data_dir)).exists()


@pytest.mark.parametrize("failure", ["identity", "state_write"])
def test_failed_launch_cleanup_retains_guard_when_child_cannot_be_stopped(executable_stub, tmp_path, failure):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    executable = tmp_path / "chrome.exe"
    executable_stub(executable)
    with (
        patch(
            "profiledock.process.direct.subprocess.Popen", return_value=MagicMock(pid=4242, poll=lambda: None)
        ),
        patch(
            "profiledock.process_manager._get_process_create_time",
            return_value=None if failure == "identity" else 100.0,
        ),
        patch("profiledock.process_manager._atomic_private_json", side_effect=OSError("state unavailable")),
        patch(
            "profiledock.process_manager._stop_process", side_effect=subprocess.TimeoutExpired("browser", 1)
        ),
        patch("profiledock.process.direct._CDP_PORT_WAIT_SECONDS", 0),
    ):
        with pytest.raises(BrowserLaunchError, match="Runtime state was retained"):
            start_direct_chrome(str(data_dir), 1, executable_path=executable)
    path = state_path(str(data_dir))
    assert path.exists()
    with patch("profiledock.process_manager._alive", return_value=False):
        assert get_status(str(data_dir)) == "error"
        assert is_active_for_mutation(str(data_dir))
        with pytest.raises(ProfileRunningError, match="identity is not recorded"):
            close_controller(str(data_dir))
    assert path.exists()


@pytest.mark.parametrize("recorded", INVALID_TIMES)
def test_invalid_direct_identity_preserves_runtime_and_refuses_commands(tmp_path, recorded):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    path = write_state(data_dir, direct_state("p1", process_create_time=recorded))
    original = path.read_bytes()
    with (
        patch("profiledock.process_manager._alive", return_value=True),
        patch("profiledock.process_manager.subprocess.run") as signal,
        patch("profiledock.process.direct._signal_posix_process_group") as signal_group,
        patch("profiledock.process.direct_bridge.run_direct_cdp_command") as bridge,
    ):
        for clean_stale in (False, True):
            assert get_status(str(data_dir), clean_stale=clean_stale) == "error"
        assert is_running(str(data_dir))
        assert is_active_for_mutation(str(data_dir))
        with pytest.raises(ProfileRunningError, match="unverified process"):
            close_controller(str(data_dir))
        for command in ("probe", "tabs", "close"):
            with pytest.raises(ProfileRunningError, match="invalid direct runtime"):
                send_controller_command(str(data_dir), command)
    signal.assert_not_called()
    signal_group.assert_not_called()
    bridge.assert_not_called()
    assert path.read_bytes() == original


@pytest.mark.parametrize("actual", [*INVALID_TIMES, 100.001, 101.9, PermissionError("identity unavailable")])
def test_unavailable_live_identity_is_error_and_close_does_not_change_state(tmp_path, actual):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    path = write_state(data_dir, direct_state("p1"))
    original = path.read_bytes()
    read_time_options = {"side_effect": actual} if isinstance(actual, Exception) else {"return_value": actual}
    with (
        patch("profiledock.process_manager._alive", return_value=True),
        patch("profiledock.process_manager._get_process_create_time", **read_time_options),
        patch("profiledock.process_manager.subprocess.run") as signal,
        patch("profiledock.process.direct._signal_posix_process_group") as signal_group,
        patch("profiledock.process.direct_bridge.run_direct_cdp_command") as bridge,
    ):
        assert get_status(str(data_dir), clean_stale=True) == "error"
        assert is_active_for_mutation(str(data_dir))
        with pytest.raises(ProfileRunningError, match="could not be verified"):
            close_controller(str(data_dir))
        for command in ("probe", "tabs", "close"):
            with pytest.raises(ProfileRunningError):
                send_controller_command(str(data_dir), command)
    signal.assert_not_called()
    signal_group.assert_not_called()
    bridge.assert_not_called()
    assert path.read_bytes() == original


@pytest.mark.parametrize("closing", [False, True])
@pytest.mark.parametrize("recorded, actual", [(None, 100.0), (100.0, None), (100.0, 100.001)])
def test_close_preserves_unverified_playwright_orphan_state(tmp_path, closing, recorded, actual):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    state = {
        "protocol_version": 2,
        "engine": "playwright",
        "profile_id": "p1",
        "controller_pid": 4343,
        "controller_started_at": datetime.now(timezone.utc).isoformat(),
        "port": 12345,
        "token": "x" * 32,
        "tabs": 1,
        "status": "closing" if closing else "running",
        "closing": closing,
        "browser_pid": 4242,
        "browser_create_time": recorded,
    }
    path = write_state(data_dir, state)
    original = path.read_bytes()
    with (
        patch("profiledock.process_manager._alive", side_effect=lambda pid: pid == 4242),
        patch("profiledock.process_manager._get_process_create_time", return_value=actual),
        patch("profiledock.process_manager.subprocess.run") as signal,
        patch("profiledock.process.identity._signal_posix_process_group") as signal_group,
        patch("profiledock.process.playwright.transport.connect", side_effect=ConnectionRefusedError),
    ):
        assert get_status(str(data_dir), clean_stale=True) == "error"
        with pytest.raises(BrowserLaunchError, match="runtime state was retained"):
            close_controller(str(data_dir), timeout=0.1)
        assert is_active_for_mutation(str(data_dir))
    signal.assert_not_called()
    signal_group.assert_not_called()
    assert path.read_bytes() == original


@pytest.mark.parametrize("identity_available", [False, True])
def test_owned_process_is_stopped_after_launch_failure_or_verified_close(
    executable_stub, tmp_path, identity_available, patch_spawn
):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    executable = tmp_path / "chrome.exe"
    executable_stub(executable)
    real_popen = subprocess.Popen
    children = []

    def spawn(args, **kwargs):
        if Path(args[0]).name.lower() in {"taskkill", "taskkill.exe"}:
            return real_popen(args, **kwargs)
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        child = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
        children.append(child)
        return child

    try:
        with (
            patch_spawn("direct", side_effect=spawn),
            patch("profiledock.process.direct._CDP_PORT_WAIT_SECONDS", 0),
        ):
            if identity_available:
                state = start_direct_chrome(str(data_dir), 1, executable_path=executable)
            else:
                with patch("profiledock.process_manager._get_process_create_time", return_value=None):
                    with pytest.raises(BrowserLaunchError, match="identity could not be recorded"):
                        start_direct_chrome(str(data_dir), 1, executable_path=executable)
        if identity_available:
            assert state["pid"] == children[0].pid
            assert get_status(str(data_dir)) == "running"
            close_controller(str(data_dir), timeout=0.1)
        assert children[0].wait(timeout=3) is not None
        assert not state_path(str(data_dir)).exists()
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)


@pytest.mark.parametrize("actual", [100.001, 100.5, 101.9])
def test_strict_matching_rejects_close_but_different_creation_times(actual):
    with (
        patch("profiledock.process_manager._alive", return_value=True),
        patch("profiledock.process_manager._get_process_create_time", return_value=actual),
    ):
        assert not _is_matching_process(4242, 100.0, require_verification=True)
        assert _is_matching_process(4242, 100.0, require_verification=False)


def test_pending_direct_launch_cannot_be_closed_without_browser_identity(tmp_path):
    data_dir = tmp_path / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    state = direct_state("p1", pid=0, status="starting")
    state.pop("process_create_time")
    path = write_state(data_dir, state)
    original = path.read_bytes()
    with (
        patch("profiledock.process_manager._alive", return_value=True),
        patch("profiledock.process_manager.subprocess.run") as signal,
        patch("profiledock.process.direct._signal_posix_process_group") as signal_group,
    ):
        assert get_status(str(data_dir)) == "starting"
        assert is_active_for_mutation(str(data_dir))
        with pytest.raises(ProfileRunningError, match="identity is not recorded"):
            close_controller(str(data_dir))
    signal.assert_not_called()
    signal_group.assert_not_called()
    assert path.read_bytes() == original


@pytest.mark.parametrize("boot_time", [None, 1000])
def test_linux_process_identity_requires_boot_epoch(boot_time):
    from profiledock.process.identity import _get_process_create_time

    fields = ["S", "1", *(["0"] * 17), "1200"]
    proc_stat = Path("/proc/4242/stat")

    def read_text(path, **kwargs):
        if path == proc_stat:
            return "4242 (chrome) " + " ".join(fields)
        assert path == Path("/proc/stat")
        return "cpu 0 0\n" + (f"btime {boot_time}\n" if boot_time is not None else "")

    with (
        patch("profiledock.process.identity.sys.platform", "linux"),
        patch.object(Path, "exists", return_value=True),
        patch.object(Path, "read_text", read_text),
        patch("profiledock.process.identity.os.sysconf", return_value=100, create=True),
    ):
        actual = _get_process_create_time(4242)
    assert actual == (None if boot_time is None else 1012.0)


@pytest.mark.parametrize("identity_case", ["missing", "unavailable", "abandoned_start"])
def test_unverified_state_blocks_destructive_profile_operations_and_doctor_cleanup(tmp_path, identity_case):
    from profiledock.backup import ProfileNotStoppedError, create_backup_archive
    from profiledock.migration import SourceRunningError, migrate_project
    from profiledock.profile_manager import ProfileManager
    from profiledock.restore import RestoreConflictError, restore_backup_archive

    paths = resolve_data_root(tmp_path / "source")
    manager = ProfileManager(paths)
    profile = manager.create("Protected", engine="direct")
    session = Path(profile.data_dir) / "session.bin"
    session.write_bytes(b"protected session")
    archive = tmp_path / "backup.tar.gz"
    create_backup_archive([profile], paths, archive)
    state = direct_state(profile.id)
    if identity_case == "missing":
        state.pop("process_create_time")
    elif identity_case == "abandoned_start":
        state.update(pid=0, status="starting")
        state.pop("process_create_time")
    path = write_state(profile.data_dir, state)
    original = path.read_bytes()
    metadata = paths.profiles_file.read_bytes()
    destination = resolve_data_root(tmp_path / "destination")
    with (
        patch("profiledock.process_manager._alive", return_value=identity_case != "abandoned_start"),
        patch("profiledock.process_manager._get_process_create_time", return_value=None),
    ):
        with pytest.raises(ProfileRunningError):
            manager.delete(profile.id)
        with pytest.raises(ProfileNotStoppedError):
            create_backup_archive([profile], paths, tmp_path / "blocked.tar.gz")
        with pytest.raises(RestoreConflictError):
            restore_backup_archive(archive, paths, overwrite=True)
        with pytest.raises(SourceRunningError):
            migrate_project(paths.root, destination, remove_source=True)
        check, stale = check_stale_running_state(paths.root)
        assert check.status == "warning"
        assert not stale
        repair_environment(paths.root)
    assert session.read_bytes() == b"protected session"
    assert path.read_bytes() == original
    assert paths.profiles_file.read_bytes() == metadata
    assert not destination.profiles_file.exists()


@pytest.mark.parametrize("operation", ["close", "terminate"])
def test_identity_loss_before_force_kill_prevents_second_signal(tmp_path, operation):
    from profiledock.process.direct import _close_direct
    from profiledock.process.identity import _terminate_matching_process

    state = direct_state("p1")
    path = tmp_path / "running.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    with (
        patch("profiledock.process_manager._alive", return_value=True),
        patch("profiledock.process_manager._is_matching_process", side_effect=[True, False]) as matching,
        patch("profiledock.process.identity.time.monotonic", side_effect=range(10)),
        patch("profiledock.process_manager.subprocess.run") as signal,
        patch("profiledock.process.direct.os.kill") as single_signal,
        patch("profiledock.process.direct._signal_posix_process_group") as direct_signal,
        patch("profiledock.process.identity._signal_posix_process_group") as identity_signal,
    ):
        if operation == "close":
            with pytest.raises(ProfileRunningError, match="could not be verified"):
                _close_direct(path, state, timeout=0)
        else:
            assert not _terminate_matching_process(4242, 100.0, timeout=0.1)
    assert len(matching.call_args_list) == 2
    assert all(call.kwargs["require_verification"] for call in matching.call_args_list)
    if operation == "close" and sys.platform != "win32":
        from signal import SIGTERM

        single_signal.assert_called_once_with(state["pid"], SIGTERM)
    assert sum(mock.call_count for mock in (single_signal, signal, direct_signal, identity_signal)) == 1
    assert path.exists()


@pytest.mark.parametrize("pgid", [1234, 5678, None])
def test_posix_group_signal_only_targets_a_group_leader(pgid):
    import signal

    from profiledock.process.identity import _signal_posix_process_group

    with (
        patch("profiledock.process.identity.sys", platform="linux"),
        patch("profiledock.process.identity.os") as process_os,
    ):
        if pgid is None:
            process_os.getpgid.side_effect = ProcessLookupError
        else:
            process_os.getpgid.return_value = pgid
        _signal_posix_process_group(1234, signal.SIGTERM)
        if pgid == 1234:
            process_os.killpg.assert_called_once_with(1234, signal.SIGTERM)
            process_os.kill.assert_not_called()
        else:
            process_os.killpg.assert_not_called()
            process_os.kill.assert_called_once_with(1234, signal.SIGTERM)


@pytest.mark.parametrize("engine", ["manual", "direct"])
def test_close_rejects_session_replaced_during_status(tmp_path, engine):
    data = tmp_path / "p1" / "browser-data"
    path = write_state(data, direct_state("p1"))
    replacement = direct_state("p1", pid=5252, engine=engine)

    def replace(*args):
        path.write_text(json.dumps(replacement))
        return True

    with (
        patch("profiledock.process_manager._alive", return_value=False),
        patch("profiledock.process_manager.is_running", side_effect=replace),
        patch("profiledock.process.manager._close_direct") as close,
        pytest.raises(ProfileRunningError, match="session changed"),
    ):
        close_controller(str(data))
    close.assert_not_called()
    assert json.loads(path.read_text()) == replacement


def test_status_retains_session_replaced_during_probe(tmp_path):
    data = tmp_path / "p1" / "browser-data"
    path = write_state(data, direct_state("p1"))
    replacement = direct_state("p1", pid=5252)

    def replace(*args, **kwargs):
        path.write_text(json.dumps(replacement))
        return False

    with patch("profiledock.process_manager._is_matching_process", side_effect=replace):
        assert get_status(str(data)) == "error"
    assert json.loads(path.read_text()) == replacement


@pytest.mark.parametrize("stage", ["verify", "wait", "force"])
def test_direct_close_retains_replacement_and_dialog(tmp_path, stage):
    from profiledock.process.direct import _close_direct

    state = direct_state("p1")
    path = write_state(tmp_path / "p1" / "browser-data", state)
    marker = path.with_name("pending-dialog.json")
    replacement = direct_state("p1", pid=5252)

    def replace():
        path.write_text(json.dumps(replacement))
        marker.write_text("replacement")
        return True

    with (
        patch("profiledock.process_manager._alive", side_effect=[True, stage == "force", False, False]),
        patch(
            "profiledock.process_manager._is_matching_process",
            side_effect=lambda *a, **kw: replace() if stage == "verify" else True,
        ),
        patch("profiledock.process.direct.os.kill", side_effect=lambda *a: replace()) as term,
        patch(
            "profiledock.process.direct.subprocess.run", side_effect=lambda *a, **kw: replace()
        ) as taskkill,
        patch("profiledock.process.direct._signal_posix_process_group") as force,
        pytest.raises(ProfileRunningError, match="session changed"),
    ):
        _close_direct(path, state, timeout=0)
    assert term.call_count + taskkill.call_count == int(stage != "verify")
    force.assert_not_called()
    assert json.loads(path.read_text()) == replacement
    assert marker.read_text() == "replacement"


def test_unrepresentable_launcher_time_is_invalid(tmp_path):
    data = tmp_path / "p1" / "browser-data"
    state = dict(
        protocol_version=2,
        engine="playwright",
        profile_id="p1",
        controller_pid=0,
        controller_started_at=datetime.now(timezone.utc).isoformat(),
        port=0,
        token="x" * 32,
        tabs=1,
        status="starting",
        launcher_pid=4242,
        launcher_create_time=10**400,
    )
    path = write_state(data, state)
    assert get_status(str(data)) == "error"
    assert json.loads(path.read_text()) == state


@pytest.mark.parametrize("failed", [False, True])
def test_manual_launch_preserves_replaced_starting_record(executable_stub, tmp_path, failed):
    data = tmp_path / "p1" / "browser-data"
    data.mkdir(parents=True)
    executable = tmp_path / "chrome.exe"
    executable_stub(executable)
    replacement = direct_state("p1", pid=5252)
    path = state_path(str(data))
    process = SimpleNamespace(pid=4242)

    def spawn(*args, **kwargs):
        path.write_text(json.dumps(replacement))
        if failed:
            raise OSError("startup failed")
        return process

    with (
        patch("profiledock.process_manager.subprocess.Popen", side_effect=spawn),
        patch("profiledock.process_manager._get_process_create_time", return_value=100.0),
        patch("profiledock.process_manager._stop_process") as stop,
        pytest.raises(BrowserLaunchError),
    ):
        start_direct_chrome(str(data), 1, executable_path=executable, manual=True)
    assert json.loads(path.read_text()) == replacement
    assert not error_path(str(data)).exists()
    if failed:
        stop.assert_not_called()
    else:
        stop.assert_called_once_with(process)


@pytest.mark.parametrize("read_only", [False, True])
def test_session_replaced_during_mutation_check_blocks_changes(tmp_path, read_only):
    data = tmp_path / "p1" / "browser-data"
    path = write_state(data, direct_state("p1"))
    replacement = direct_state("p1", pid=5252)

    def replace(*args, **kwargs):
        path.write_text(json.dumps(replacement))
        return False

    with patch("profiledock.process_manager._is_matching_process", side_effect=replace):
        assert is_active_for_mutation(str(data), read_only=read_only)
    assert json.loads(path.read_text()) == replacement


@pytest.mark.parametrize("replaced", [False, True])
def test_shutdown_publication_failure_never_signals(tmp_path, replaced):
    from profiledock.process.direct import _close_direct

    state = direct_state("p1")
    path = write_state(tmp_path / "p1" / "browser-data", state)
    replacement = direct_state("p1", pid=5252)

    def fail_publish(source, target):
        if replaced:
            path.write_text(json.dumps(replacement))
            raise PermissionError("locked")
        raise OSError("read only")

    with (
        patch("profiledock.process_manager._alive", side_effect=[True, False, False]),
        patch("profiledock.process_manager._is_matching_process", return_value=True),
        patch.object(Path, "replace", fail_publish),
        patch("profiledock.process.direct.os.kill") as term,
        patch("profiledock.process.direct.subprocess.run") as taskkill,
        pytest.raises(ProfileRunningError if replaced else BrowserLaunchError),
    ):
        _close_direct(path, state, timeout=0)
    term.assert_not_called()
    taskkill.assert_not_called()
    assert json.loads(path.read_text()) == (replacement if replaced else state)
    assert not list(path.parent.glob(".*.tmp"))


def test_legacy_upgrade_respects_runtime_replacement(tmp_path):
    from profiledock.process import state

    legacy = direct_state("p1", protocol_version=1)
    path = write_state(tmp_path / "p1" / "browser-data", legacy)
    replacement = direct_state("p1", pid=5252)
    publish = state._atomic_private_json

    def replace(*args, **kwargs):
        path.write_text(json.dumps(replacement))
        publish(*args, **kwargs)

    with patch("profiledock.process_manager._atomic_private_json", side_effect=replace):
        assert get_status(str(tmp_path / "p1" / "browser-data")) == "error"
    assert json.loads(path.read_text()) == replacement


@pytest.mark.parametrize("timeout", [float("nan"), float("inf")])
def test_nonfinite_close_timeout_rejected_before_lookup(tmp_path, timeout):
    with patch("profiledock.process.manager._read_state") as read, pytest.raises(ValueError, match="finite"):
        close_controller(str(tmp_path / "p1" / "browser-data"), timeout=timeout)
    read.assert_not_called()
