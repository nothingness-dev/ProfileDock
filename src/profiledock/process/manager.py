import math
import os
from pathlib import Path

from ..data_root import _is_link
from . import channel
from .direct import _close_direct
from .errors import BrowserLaunchError, ProfileRunningError
from .identity import _terminate_matching_process
from .playwright import _close_playwright
from .state import (
    RUNNING_STATE_PROTOCOL_VERSION,
    StateDict,
    _read_error,
    _read_state,
    _unlink_quietly,
    _upgrade_legacy_state,
    _valid_direct_state,
    _valid_process_create_time,
    _valid_state,
    error_path,
    require_current,
    state_path,
)


def _reap_recorded_browser(state: StateDict, timeout: float) -> bool:

    raw_browser_pid = state.get("browser_pid")
    if type(raw_browser_pid) is not int or raw_browser_pid <= 0:
        return True
    return _terminate_matching_process(
        raw_browser_pid,
        state.get("browser_create_time"),
        min(max(timeout, 0.1), 5),
    )


def _launcher_starting(state: StateDict) -> bool:

    from profiledock.process_manager import _alive as alive_impl
    from profiledock.process_manager import (
        _get_process_create_time as create_time_impl,
    )

    launcher_pid = int(state.get("launcher_pid", -1))
    if launcher_pid <= 0:
        return False
    if not alive_impl(launcher_pid):
        return False
    recorded = state.get("launcher_create_time")
    if recorded is None:
        return True
    actual = create_time_impl(launcher_pid)
    if actual is None:
        return True
    return abs(actual - float(recorded)) < 2.0


def _confirmed_exit(data_dir: str, path: Path, state: StateDict, error: Path) -> bool:
    """Only classify an intact, completed session whose recorded processes are gone."""
    from profiledock.process_manager import _alive

    if path != state_path(data_dir) or state["status"] not in ("running", "closing") or error.exists():
        return False
    pids: tuple[int, ...]
    if state["engine"] == "playwright":
        browser = state.get("browser_pid")
        controller = state["controller_pid"]
        if not browser or not controller or browser == controller:
            return False
        if not _valid_process_create_time(state.get("browser_create_time")):
            return False
        pids = (controller, browser)
    else:
        if state["pid"] == state["launcher_pid"]:
            return False
        pids = (state["pid"],)
    # A nonmatching creation time can mean PID reuse, not an absent PID.
    return (
        not any(_alive(pid) for pid in pids)
        and not _is_link(path)
        and not _is_link(path.parent)
        and _read_state(path) == state
    )


def get_status(
    data_dir: str, clean_stale: bool = True, runtime_dir: Path | None = None, *, effective: bool = False
) -> str:
    """Keep raw stale evidence for Doctor. Effective status distinguishes confirmed exits."""

    from profiledock.process_manager import _alive as _alive_impl
    from profiledock.process_manager import (
        _is_matching_process as _is_matching_process_impl,
    )

    path = state_path(data_dir, runtime_dir)
    err = error_path(data_dir, runtime_dir)
    if os.path.lexists(path):
        if effective and (_is_link(path) or _is_link(path.parent)):
            return "error"
        state = _read_state(path)
        if not state or not isinstance(state, dict):
            return "error"
        state_version = state.get("protocol_version", 0)
        if type(state_version) is int and state_version > RUNNING_STATE_PROTOCOL_VERSION:
            return "error"
        state = _upgrade_legacy_state(
            path, state, Path(data_dir).parent.name, persist=clean_stale and not effective
        )
        if state.get("engine") in ("direct", "manual"):
            if not _valid_direct_state(state, Path(data_dir).parent.name):
                return "error"
            pid = state["pid"]
            if pid > 0:
                if _is_matching_process_impl(
                    pid, state.get("process_create_time"), require_verification=True
                ):
                    if state.get("closing"):
                        return "closing"
                    return "running"
                if _is_matching_process_impl(pid, state.get("process_create_time")):
                    return "error"
            launcher_pid = state["launcher_pid"]
            if pid == 0 and launcher_pid > 0 and _launcher_starting(state):
                return "starting"
            if pid == 0:
                return "error"
            if effective:
                if state_version == RUNNING_STATE_PROTOCOL_VERSION and _confirmed_exit(
                    data_dir, path, state, err
                ):
                    return "stopped"
                return "stale"
            if clean_stale and not channel.current(path, state):
                return "error"
            if state.get("closing"):
                if clean_stale:
                    _unlink_quietly(path)
                    return "stopped"
                return "stale"
            if clean_stale:
                _unlink_quietly(path)
                return "crashed"
            return "stale"
        if not state or not _valid_state(state, Path(data_dir).parent.name):
            return "error"
        if state.get("controller_cert") and (
            state["controller_location"] != channel.location(path)
            or state["controller_data"] != channel.location(Path(data_dir))
        ):
            return "error"
        pid = state["controller_pid"]
        if pid <= 0 and not state.get("closing"):
            if _launcher_starting(state):
                return "starting"
            if clean_stale and not effective:
                if not channel.current(path, state):
                    return "error"
                _unlink_quietly(path)
                return "stopped"
            return "stale"
        if pid <= 0 or not _alive_impl(pid):
            if (
                effective
                and state_version == RUNNING_STATE_PROTOCOL_VERSION
                and _confirmed_exit(data_dir, path, state, err)
            ):
                return "stopped"
            # Explicit MCP listing retains its documented orphan recovery only.
            # Never fall through to general cleanup on ambiguous exit evidence.
            if effective and clean_stale:
                browser_pid = state.get("browser_pid")
                if (
                    state_version != RUNNING_STATE_PROTOCOL_VERSION
                    or path != state_path(data_dir)
                    or not browser_pid
                    or not _alive_impl(browser_pid)
                    or _read_state(path) != state
                ):
                    return "stale"
            if clean_stale:
                if not channel.current(path, state):
                    return "stale" if effective else "error"
                if not _reap_recorded_browser(state, timeout=1.0):
                    return "error"
                if not channel.current(path, state):
                    return "stale" if effective else "error"
                _unlink_quietly(path)
                return "stopped" if state.get("closing") else "crashed"
            return "stale"
        if state.get("controller_cert") and not _is_matching_process_impl(
            pid, state["controller_create_time"], require_verification=True
        ):
            return "error"
        if state.get("closing"):
            return "closing"
        port = int(state.get("port", 0))
        if not port:
            return "starting"

        browser_pid = int(state.get("browser_pid", 0) or 0)
        if browser_pid > 0 and not _is_matching_process_impl(browser_pid, state.get("browser_create_time")):
            if clean_stale and not effective:
                if not channel.current(path, state):
                    return "error"
                _unlink_quietly(path)
                return "crashed"
            return "stale"
        return "running"
    if effective and path.is_symlink():
        return "error"
    if err.exists():
        err_data = _read_error(err)
        if err_data:
            return "error"
    return "stopped"


def is_running(data_dir: str, runtime_dir: Path | None = None) -> bool:
    return get_status(data_dir, clean_stale=True, runtime_dir=runtime_dir) in (
        "starting",
        "running",
        "closing",
        "error",
    )


def is_active_for_mutation(
    data_dir: str, runtime_dir: Path | None = None, *, read_only: bool = False
) -> bool:

    from profiledock.process_manager import _alive as _alive_impl
    from profiledock.process_manager import (
        _controller_available as _controller_available_impl,
    )
    from profiledock.process_manager import (
        _is_matching_process as _is_matching_process_impl,
    )

    path = state_path(data_dir, runtime_dir)
    state = _read_state(path)
    if not state:
        return os.path.lexists(path)
    profile_id = Path(data_dir).parent.name
    original = state
    state = (
        _upgrade_legacy_state(path, state, profile_id, persist=False)
        if read_only
        else _upgrade_legacy_state(path, state, profile_id)
    )

    def changed() -> bool:
        return not channel.current(path, original if read_only else state)

    if state.get("engine") in ("direct", "manual"):
        if not _valid_direct_state(state, profile_id):
            return True
        pid = int(state.get("pid", -1))
        return pid == 0 or _is_matching_process_impl(pid, state.get("process_create_time")) or changed()
    upgraded = dict(state)
    if not _valid_state(upgraded, profile_id):
        return True
    controller_pid = int(upgraded.get("controller_pid", -1))

    from profiledock.process_manager import _is_matching_process as _matching_impl

    browser_pid = int(upgraded.get("browser_pid", 0) or 0)
    if (
        controller_pid > 0
        and _alive_impl(controller_pid)
        and browser_pid > 0
        and not _matching_impl(browser_pid, upgraded.get("browser_create_time"))
    ):
        return changed()

    if browser_pid > 0 and _matching_impl(browser_pid, upgraded.get("browser_create_time")):
        return True
    return (
        _alive_impl(controller_pid)
        or _controller_available_impl(upgraded)
        or (controller_pid <= 0 and _launcher_starting(upgraded))
        or changed()
    )


def close_controller(data_dir: str, timeout: float = 15, runtime_dir: Path | None = None) -> None:

    from profiledock.process_manager import _alive as _alive_impl
    from profiledock.process_manager import (
        _get_process_create_time as _get_process_create_time_impl,
    )
    from profiledock.process_manager import _is_matching_process as _is_matching_process_impl
    from profiledock.process_manager import is_running as _is_running_impl

    path = state_path(data_dir, runtime_dir)
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and nonnegative")
    initial_state = _read_state(path)
    if path.exists() and not initial_state:
        raise ProfileRunningError(
            "profile running state is invalid; refusing to remove ambiguous state. "
            "Run 'profiledock doctor --repair' for diagnostics and verify session ownership."
        )
    if not initial_state:
        raise ProfileRunningError("profile is not running", stopped=True)
    initial_state = _upgrade_legacy_state(path, initial_state, Path(data_dir).parent.name)
    require_current(path, initial_state)
    if initial_state.get("engine") in ("direct", "manual"):
        if not _valid_direct_state(initial_state, Path(data_dir).parent.name):
            raise ProfileRunningError(
                "profile running state is invalid; refusing to signal an unverified process"
            )
        initial_pid = int(initial_state.get("pid", -1))
        expected_create_time = initial_state.get("process_create_time")
        if initial_pid > 0 and _alive_impl(initial_pid):
            try:
                actual_create_time = _get_process_create_time_impl(initial_pid)
            except OSError:
                actual_create_time = None

            if (
                _valid_process_create_time(expected_create_time)
                and _valid_process_create_time(actual_create_time)
                and abs(actual_create_time - expected_create_time) >= 2.0
            ):
                require_current(path, initial_state)
                _unlink_quietly(path)
                raise ProfileRunningError(
                    "profile process is not running (PID was reused by another process)", stopped=True
                )
    if initial_state.get("engine") not in ("direct", "manual"):
        if not _valid_state(initial_state, Path(data_dir).parent.name):
            raise ProfileRunningError(
                "profile running state is invalid; refusing unauthenticated controller access"
            )
        if initial_state.get("controller_cert") and (
            initial_state["controller_location"] != channel.location(path)
            or initial_state["controller_data"] != channel.location(Path(data_dir))
        ):
            raise ProfileRunningError("Controller location mismatch; runtime state was retained")
        raw_controller_pid = initial_state.get("controller_pid")
        raw_browser_pid = initial_state.get("browser_pid")
        controller_pid = raw_controller_pid if type(raw_controller_pid) is int else 0
        if controller_pid > 0 and not _alive_impl(controller_pid) and not initial_state.get("closing"):
            require_current(path, initial_state)
            if type(raw_browser_pid) is int and raw_browser_pid > 0:
                stopped = _terminate_matching_process(
                    raw_browser_pid,
                    initial_state.get("browser_create_time"),
                    min(max(timeout, 0.1), 5),
                )
                if not stopped and (
                    not _valid_process_create_time(initial_state.get("browser_create_time"))
                    or _is_matching_process_impl(raw_browser_pid, initial_state.get("browser_create_time"))
                ):
                    raise BrowserLaunchError(
                        "browser process could not be stopped or verified; runtime state was retained"
                    )
            require_current(path, initial_state)
            _unlink_quietly(path)
            raise ProfileRunningError("profile is not running", stopped=True)
    if not _is_running_impl(data_dir, runtime_dir):
        raise ProfileRunningError("profile is not running", stopped=True)
    require_current(path, initial_state)
    if initial_state.get("engine") in ("direct", "manual"):
        _close_direct(path, initial_state, timeout)
    else:
        _close_playwright(path, initial_state, timeout)
