import json
from pathlib import Path
from typing import Any

from ..dialogs import validate_dialog_report
from ..frames import FRAME_COMMANDS
from ..interaction import InteractionError, validate_dialog_command
from ..models import Profile
from ..request_limits import MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, encode_request
from . import channel
from .errors import AccessRestricted, AutomationDisabled, BrowserLaunchError, ProfileRunningError
from .playwright import start_controller
from .state import (
    StateDict,
    _atomic_private_json,
    _read_state,
    _upgrade_legacy_state,
    _valid_direct_state,
    _valid_state,
    state_path,
)
from .tabs import (
    SELECTABLE_TABS,
    SELECTED_TAB_COMMANDS,
    TAB_ACTION_FAILED,
    TAB_COMMANDS,
    TAB_LIST_FAILED,
    TAB_RELAUNCH,
    TAB_SESSION_UNVERIFIED,
    StaleTabError,
    TabCommandError,
    playwright_tab_scope,
    selection_args,
    tab_scope,
    valid_tab_ref,
)

_MAX_COMMAND_BYTES = MAX_REQUEST_BYTES
_MAX_RESPONSE_BYTES = MAX_RESPONSE_BYTES
_IPC_COMMANDS = (
    FRAME_COMMANDS
    | TAB_COMMANDS
    | frozenset(
        {
            "probe",
            "close",
            "tabs",
            "open_tab",
            "close_tab",
            "read_page",
            "read_page_wait",
            "navigate",
            "eval",
            "cookies",
            "set_cookies",
            "delete_cookies",
            "snapshot",
            "interact",
            "interact_wait",
            "interact_dialog",
            "screenshot",
            "pdf",
        }
    )
)


def _encode_controller_command(cmd: str, args: dict[str, Any] | None, token: str = "0" * 32) -> bytes:
    if cmd not in _IPC_COMMANDS:
        raise ValueError(f"unsupported controller command: {cmd}")
    if args is not None and not isinstance(args, dict):
        raise ValueError("controller command arguments must be an object")
    validate_dialog_command(cmd, args or {})
    if cmd in SELECTED_TAB_COMMANDS:
        selection_args(args or {})
    return (
        encode_request({"cmd": cmd, "token": token, "args": args or {}}, max_bytes=_MAX_COMMAND_BYTES) + b"\n"
    )


def direct_scope(data_dir: str, path: Path, state: StateDict) -> str:
    return tab_scope(
        "direct",
        str(Path(data_dir).resolve()),
        str(path.resolve()),
        state["pid"],
        state["process_create_time"],
        state["started_at"],
        state["cdp_port"],
    )


def dialog_blocked(path: Path, scope: str) -> bool:
    marker = path.with_name("pending-dialog.json")
    if not marker.is_file():
        return marker.exists() or marker.is_symlink()
    saved = (_read_state(marker) or {}).get("scope")
    return not valid_tab_ref(saved) or saved == scope


def _controller_available(state: StateDict, *, until: float | None = None, path: Path | None = None) -> bool:
    try:
        port = int(state.get("port", 0))
        token = state.get("token", "")
        if port < 1 or not isinstance(token, str) or not token:
            return False
        deadline = channel.deadline_after(0.5)
        if until is not None:
            deadline = min(deadline, until)
        with channel.connect(state, deadline, path) as connection:
            connection.sendall(("probe:" + token + "\n").encode("utf-8"))
            return connection.recv(16) == b"ok\n"
    except (OSError, TypeError, ValueError):
        return False


def _checked_tab_reply(cmd: str, result: dict[str, Any]) -> dict[str, Any]:
    if result.get("status") == "ok":
        return result
    category, message = result.get("category"), result.get("message")
    if category == "ACCESS_RESTRICTED":
        raise AccessRestricted()
    unverified = category == "tab_session_unverified"
    if cmd in SELECTED_TAB_COMMANDS and (
        unverified or category == "stale_tab" or message == "unauthorized command token"
    ):
        raise StaleTabError
    if unverified:
        raise TabCommandError(TAB_SESSION_UNVERIFIED)
    if category == "tab_unsupported" or message == f"unknown command '{cmd}'":
        raise TabCommandError(TAB_RELAUNCH)
    raise TabCommandError(TAB_LIST_FAILED if cmd == SELECTABLE_TABS else TAB_ACTION_FAILED)


class CookieSession:
    """Bind the two calls of a filtered clear to one authenticated runtime."""

    def __init__(self, initial: str | None = None, *, check_initial: bool = False) -> None:
        self.initial = initial
        self.check_initial = check_initial
        self._scope: str | None = None

    @staticmethod
    def identity(state: dict[str, Any] | None) -> str | None:
        if state is None:
            return None
        return tab_scope("cookies", json.dumps(state, sort_keys=True))

    def check(self, cmd: str, scope: str) -> None:
        if cmd == "cookies" and self._scope is None:
            self._scope = scope
        elif cmd != "delete_cookies" or self._scope != scope:
            raise ProfileRunningError("Browser session changed. Review cookie deletion again.")
        else:
            self._scope = None


def send_controller_command(
    data_dir: str,
    cmd: str,
    args: dict[str, Any] | None = None,
    runtime_dir: Path | None = None,
    timeout: float = 30.0,
    auto_start_headless: bool = True,
    proxy: str | None = None,
    user_agent: str | None = None,
    locale: str | None = None,
    timezone: str | None = None,
    launch_profile: Profile | None = None,
    cookie_session: CookieSession | None = None,
) -> dict[str, Any]:
    """Send a command to a Playwright controller, auto-starting headlessly if stopped.

    Identity presets (proxy/user_agent/locale/timezone) apply to the
    auto-started session exactly as a manual launch would; a profile
    configured with a proxy must never egress via the real IP because an
    automation command happened to arrive while it was stopped.
    """

    from profiledock.process_manager import _MAX_RESPONSE_BYTES as _max_response_bytes
    from profiledock.process_manager import _controller_available as _controller_available_impl
    from profiledock.process_manager import _is_matching_process as _is_matching_process_impl

    deadline = channel.operation_end(timeout)
    _encode_controller_command(cmd, args)
    if cookie_session is not None and cmd == "delete_cookies":
        auto_start_headless = False
    guarded = cmd in TAB_COMMANDS
    if guarded or cmd in FRAME_COMMANDS or cmd == "interact_dialog":
        auto_start_headless = False
    path = state_path(data_dir, runtime_dir)
    state = _read_state(path)
    if cookie_session is not None:
        if (
            cmd == "cookies"
            and cookie_session.check_initial
            and cookie_session.identity(state) != cookie_session.initial
        ):
            raise ProfileRunningError("Browser session changed. Review cookie deletion again.")
        if (state is None and path.exists()) or (
            state and (state.get("closing") or state.get("status") == "closing")
        ):
            raise ProfileRunningError("Browser session is unavailable or closing.")
        if state is not None:
            auto_start_headless = False
    profile_id = Path(data_dir).parent.name

    if state and state.get("engine") in ("direct", "manual"):
        if not _valid_direct_state(state, profile_id):
            if cmd in SELECTED_TAB_COMMANDS:
                raise StaleTabError
            raise ProfileRunningError(f"invalid direct runtime state for '{profile_id}'")
        if cmd == "probe":
            if _is_matching_process_impl(
                int(state["pid"]), state.get("process_create_time"), require_verification=True
            ):
                return {"status": "ok"}
            raise ProfileRunningError(f"profile '{profile_id}' is not running")
        if cmd == "close":
            from .direct import _close_direct

            _close_direct(path, state, timeout)
            return {"status": "ok"}
        if state["engine"] == "manual":
            raise AutomationDisabled()
        cdp_port = state.get("cdp_port")
        if type(cdp_port) is not int or not 1 <= cdp_port <= 65535:
            if cmd in SELECTED_TAB_COMMANDS:
                raise StaleTabError
            if guarded:
                raise TabCommandError(TAB_RELAUNCH)
            raise ProfileRunningError(
                f"profile '{profile_id}' runs on the direct engine without a DevTools endpoint; "
                "relaunch it to enable automation"
            )
        from ..storage import MetadataLockedError, metadata_lock
        from .direct import _cdp_port_from_active_port_file
        from .direct_bridge import _direct_targets, run_direct_cdp_command

        try:
            # Competing CDP connections can dismiss dialogs in any tab of the browser.
            with metadata_lock(path.with_name("direct-cdp.json"), timeout=timeout):
                if (
                    state.get("closing")
                    or _read_state(path) != state
                    or not _is_matching_process_impl(
                        int(state["pid"]), state.get("process_create_time"), require_verification=True
                    )
                ):
                    if cmd in SELECTED_TAB_COMMANDS:
                        raise StaleTabError
                    if cmd == SELECTABLE_TABS:
                        raise ProfileRunningError("Browser session is stopped or closing.", stopped=True)
                    raise ProfileRunningError(f"profile '{profile_id}' is not running in the same session")
                scope = direct_scope(data_dir, path, state)
                if cookie_session is not None:
                    cookie_session.check(cmd, scope)
                marker = path.with_name("pending-dialog.json")
                blocked = dialog_blocked(path, scope)
                if (guarded or blocked) and _cdp_port_from_active_port_file(data_dir) != cdp_port:
                    if cmd in SELECTED_TAB_COMMANDS:
                        raise StaleTabError
                    raise TabCommandError(TAB_SESSION_UNVERIFIED)
                if blocked:
                    # Re-attaching can hang or dismiss a pending iframe dialog.
                    if cmd == "tabs":
                        tabs = [
                            {"index": i, "url": str(t.get("url") or ""), "title": str(t.get("title") or "")}
                            for i, t in enumerate(_direct_targets(cdp_port, timeout))
                        ]
                        return {"status": "ok", "tabs": tabs, "tabs_generation": 0}
                    raise InteractionError(
                        "Unresolved dialog. Close and reopen the session.", "pre_action", False
                    )
                options: dict[str, Any] = {"session_scope": scope} if guarded else {}
                try:
                    result = run_direct_cdp_command(
                        data_dir, cmd, args, timeout=timeout, cdp_port=cdp_port, **options
                    )
                except InteractionError as exc:
                    if exc.dialog_report and exc.dialog_report.get("pending"):
                        _atomic_private_json(marker, {"scope": scope})
                    raise
        except MetadataLockedError:
            message = "Could not acquire the Direct browser command lock."
            if cmd in {"interact_wait", "interact_dialog", "frame_interact"}:
                raise InteractionError(message + " No action was dispatched.", "pre_action", False) from None
            if guarded:
                raise TabCommandError(message + " Wait for the browser to finish and try again.") from None
            raise BrowserLaunchError(message) from None
        except (TabCommandError, AccessRestricted):
            raise
        except ImportError:
            if guarded:
                message = "Install the Playwright extra to control Direct browser tabs."
                raise TabCommandError(message) from None
            raise
        except (OSError, ValueError, BrowserLaunchError):
            if guarded:
                message = TAB_LIST_FAILED if cmd == SELECTABLE_TABS else TAB_ACTION_FAILED
                raise TabCommandError(message) from None
            raise
        if guarded:
            return _checked_tab_reply(cmd, result)
        if result.get("status") == "error":
            raise BrowserLaunchError(str(result.get("message", "unknown direct browser error")))
        return result

    if (
        state
        and state.get("controller_cert")
        and state.get("controller_data") != channel.location(Path(data_dir))
    ):
        if cmd in SELECTED_TAB_COMMANDS:
            raise StaleTabError
        if cmd == SELECTABLE_TABS:
            raise TabCommandError(TAB_SESSION_UNVERIFIED)
        raise BrowserLaunchError("Controller data directory mismatch.")
    if state:
        if guarded:
            state = _upgrade_legacy_state(path, state, profile_id, persist=False)
        else:
            state = _upgrade_legacy_state(path, state, profile_id)

    if (
        not state
        or not _valid_state(state, profile_id)
        or (guarded and (state.get("closing") or state.get("status") == "closing"))
        or not state.get("port")
        or not _controller_available_impl(state, until=deadline, path=path)
    ):
        if not auto_start_headless or (
            state
            and state.get("port")
            and state.get("controller_pid")
            and _is_matching_process_impl(state["controller_pid"], None)
        ):
            if cmd in SELECTED_TAB_COMMANDS:
                raise StaleTabError
            if cmd == SELECTABLE_TABS:
                raise ProfileRunningError("Browser session is stopped or unavailable.", stopped=True)
            if state and state.get("port"):
                raise ProfileRunningError(
                    "Playwright controller unavailable or unverified. Close and relaunch the profile."
                )
            raise ProfileRunningError(f"profile '{profile_id}' is not running with Playwright controller")
        try:
            channel.check_cancelled()
            budget = channel.remaining(deadline)
        except OSError:
            raise BrowserLaunchError("Controller request expired or withdrawn before startup.") from None
        with channel.operation(budget):
            if launch_profile is not None:
                from ..launch_service import build_launch_plan, execute_launch, preview_tabs
                from .direct import start_direct_chrome

                if launch_profile.data_dir != data_dir:
                    raise BrowserLaunchError("Profile data directory mismatch")
                plan = build_launch_plan(launch_profile, tabs=preview_tabs(launch_profile))
                state = execute_launch(
                    launch_profile,
                    plan,
                    path.parent,
                    start_direct=start_direct_chrome,
                    start_playwright=start_controller,
                    headless=True,
                )
            else:
                state = start_controller(
                    data_dir,
                    tabs=1,
                    headless=True,
                    runtime_dir=runtime_dir,
                    proxy=proxy,
                    user_agent=user_agent,
                    locale=locale,
                    timezone=timezone,
                )

    token = str(state.get("token", ""))
    if cookie_session is not None:
        cookie_session.check(cmd, playwright_tab_scope(data_dir, token))
    if guarded:
        args = {**(args or {}), "session_scope": playwright_tab_scope(data_dir, token)}
    encoded_payload = _encode_controller_command(cmd, args, token)

    sent = False
    try:
        with channel.connect(state, deadline, path) as connection:
            channel.check_cancelled()
            connection.settimeout(channel.remaining(deadline))
            sent = True
            connection.sendall(encoded_payload)
            response_raw = bytearray()
            while True:
                chunk = channel.receive(connection, deadline)
                if not chunk:
                    break
                response_raw.extend(chunk)
                if len(response_raw) > _max_response_bytes:
                    raise BrowserLaunchError("profile controller response exceeds the maximum size")
                if b"\n" in chunk:
                    break
            if not response_raw or not response_raw.endswith(b"\n"):
                raise BrowserLaunchError(
                    "empty response from profile controller; outcome unknown, inspect before retrying"
                )
            response_line = response_raw.split(b"\n", 1)[0]
            if response_line == b"error":
                if guarded:
                    raise TabCommandError(TAB_RELAUNCH)
                raise BrowserLaunchError(
                    "controller rejected the request; close and relaunch the profile "
                    "to refresh controller limits"
                )
            decoded = json.loads(response_line.decode("utf-8"))
            if state.get("controller_cert") and path.exists() and not channel.current(path, state):
                raise OSError("Session changed during operation")
            if not isinstance(decoded, dict) or decoded.get("status") not in ("ok", "error"):
                raise BrowserLaunchError("invalid response from profile controller")
            res_obj: dict[str, Any] = decoded
            if guarded:
                return _checked_tab_reply(cmd, res_obj)
            if cmd in {"interact_wait", "interact_dialog", "frame_interact"} and res_obj.get(
                "status"
            ) not in ("ok", "error"):
                raise BrowserLaunchError("unclassified interaction response")
            if res_obj.get("status") == "error":
                if res_obj.get("category") == "ACCESS_RESTRICTED":
                    raise AccessRestricted()
                message = res_obj.get("message", "unknown controller error")
                if (
                    cmd in FRAME_COMMANDS
                    and message == f"unknown command '{cmd}'"
                    and cmd != "frame_interact"
                ):
                    raise BrowserLaunchError(
                        "Controller does not support frames; close and relaunch the profile."
                    )
                if cmd in {"interact_wait", "interact_dialog", "frame_interact"}:
                    if message == f"unknown command '{cmd}'":
                        raise InteractionError(
                            "Controller does not support the requested interaction options; "
                            "close and relaunch the profile. "
                            "No action was dispatched.",
                            "pre_action",
                            False,
                        )
                    phase = res_obj.get("phase")
                    attempted = res_obj.get("action_attempted")
                    if (
                        isinstance(phase, str)
                        and type(attempted) is bool
                        and (phase, attempted) in {("pre_action", False), ("action", True), ("wait", True)}
                    ):
                        report = None
                        if cmd in {"interact_dialog", "frame_interact"} and "dialog_report" in res_obj:
                            report = validate_dialog_report(res_obj["dialog_report"])
                        raise InteractionError(str(message), phase, attempted, report)
                    raise InteractionError(
                        "Controller returned an unclassified interaction failure; "
                        "do not automatically retry.",
                        "transport",
                        None,
                    )
                if cmd in {"navigate", "read_page_wait"} and message == f"unknown command '{cmd}'":
                    message = "controller does not support navigation waits; close and relaunch the profile"
                raise BrowserLaunchError(message)
            if cmd == "interact_dialog" or (cmd == "frame_interact" and "dialog_action" in (args or {})):
                validate_dialog_report(res_obj.get("dialog_report"))
            return res_obj
    except (InteractionError, TabCommandError):
        raise
    except (OSError, ValueError, RecursionError, BrowserLaunchError) as exc:
        if guarded:
            if cmd in SELECTED_TAB_COMMANDS and not sent:
                raise StaleTabError from None
            raise TabCommandError(TAB_LIST_FAILED if cmd == SELECTABLE_TABS else TAB_ACTION_FAILED) from None
        if cmd in {"interact_wait", "interact_dialog", "frame_interact"}:
            raise InteractionError(
                "Interaction communication failed; whether the action took effect is unknown. "
                "Do not automatically retry."
                if sent
                else "Interaction could not be dispatched: connection failed.",
                "transport" if sent else "pre_action",
                None if sent else False,
            ) from None
        if isinstance(exc, BrowserLaunchError):
            raise
        raise BrowserLaunchError(
            "Controller response lost; outcome unknown. Inspect before retrying."
            if sent
            else "Cannot verify controller. Quit the browser and relaunch the profile."
        ) from None
