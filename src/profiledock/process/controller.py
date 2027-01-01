import argparse
import hmac
import json
import os
import queue
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import WeakSet

from ..frames import FRAME_COMMANDS, FrameError, run_frame_command
from ..interaction import InteractionError, interact_and_wait, validate_dialog_command
from ..navigation import checked_goto, navigate_and_wait, validate_navigation_options
from ..request_limits import REQUEST_TOO_LARGE, request_line_body
from . import channel as transport
from .errors import AccessRestricted
from .identity import _find_browser_pid
from .ipc import _IPC_COMMANDS
from .state import (
    RUNNING_STATE_PROTOCOL_VERSION,
    _read_state,
    _unlink_quietly,
    _utc_now,
    _write_error,
)
from .tabs import (
    SELECTABLE_TABS,
    SELECTED_TAB_COMMANDS,
    TAB_ACTION_FAILED,
    TAB_COMMANDS,
    TAB_RELAUNCH,
    TAB_SESSION_UNVERIFIED,
    TabCommandError,
    cdp_target_info,
    playwright_tab_scope,
    selectable_tabs,
    verify_selected_tab,
)

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page, Playwright

_restricted_pages: WeakSet["Page"] = WeakSet()
_tabs_generation = 0
_blocked_contexts: WeakSet["BrowserContext"] = WeakSet()

_NO_OPEN_TABS_MESSAGE = "profile has no open tabs; open one with 'profiledock open-tab'"


def _bump_tabs_generation() -> int:
    global _tabs_generation
    _tabs_generation += 1
    return _tabs_generation


def _generation_stale(args: dict[str, Any]) -> str | None:
    generation = args.get("generation")
    if generation is None:
        return None
    if type(generation) is not int:
        return "generation must be an integer"
    if generation != _tabs_generation:
        return (
            f"stale tab list (command generation {generation}, "
            f"current {_tabs_generation}); re-run the tabs command"
        )
    return None


def _context_alive(context: "BrowserContext") -> bool:
    try:
        return bool(context.pages)
    except Exception:
        return False


def _page_title(context: "BrowserContext", page: "Page") -> str:
    try:
        info = cdp_target_info(context, page)
        if info is not None:
            return str(info.get("title", "") or "")
    except Exception:
        pass
    try:
        return page.title()
    except Exception:
        return ""


def _tabs_snapshot(context: "BrowserContext") -> list[dict[str, Any]]:
    pages_info: list[dict[str, Any]] = []
    for idx, page in enumerate(context.pages):
        pages_info.append(
            {
                "index": idx,
                "url": page.url,
                "title": _page_title(context, page),
            }
        )
    return pages_info


def _delete_cookies_live(context: "BrowserContext", entries: list[dict[str, Any]], urls: list[str]) -> int:
    for entry in entries:
        if not isinstance(entry.get("name"), str) or not entry["name"]:
            raise ValueError("cookie name must be a non-empty string")
        for key in ("domain", "url", "path"):
            if key in entry and (not isinstance(entry[key], str) or not entry[key]):
                raise ValueError(f"cookie {key} must be a non-empty string")
        if entry.get("url"):
            from ..validation import validate_cookie_url_filter

            validate_cookie_url_filter(entry["url"])
    live = context.cookies(urls) if urls else context.cookies()
    doomed = {}
    for entry in entries:
        candidates = context.cookies([entry["url"]]) if entry.get("url") else live
        for cookie in candidates:
            if entry.get("domain") is not None and cookie.get("domain") != entry["domain"]:
                continue
            if entry.get("path") is not None and cookie.get("path") != entry["path"]:
                continue
            if cookie.get("name") != entry.get("name"):
                continue
            if urls and cookie not in live:
                continue
            doomed[(cookie.get("name"), cookie.get("domain"), cookie.get("path"))] = cookie
    if urls and not entries:
        doomed = {(c.get("name"), c.get("domain"), c.get("path")): c for c in live}
    if any(cookie.get("partitionKey") for cookie in doomed.values()):
        raise ValueError("partitioned cookie deletion is not supported; no cookies were deleted")
    if not doomed:
        return 0
    if not context.pages:
        raise ValueError("profile has no open tabs; open one with 'profiledock open-tab'")
    session = context.new_cdp_session(context.pages[0])
    try:
        for name, domain, path in doomed:
            session.send("Network.deleteCookies", {"name": name, "domain": domain, "path": path})
    finally:
        session.detach()
    return len(doomed)


def _capture_output_guard(output_path: str, data_dir: str | None) -> str | None:
    if not data_dir:
        return None
    try:
        resolved = Path(output_path).resolve()
        resolved.relative_to(Path(data_dir).resolve())
    except (OSError, ValueError):
        return None
    return f"output path is inside the profile data directory: {output_path}"


def _execute_ipc_command(
    cmd_obj: dict[str, Any],
    context: "BrowserContext",
    token: str,
    data_dir: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Execute a parsed JSON-RPC command against active browser context.

    Returns (response_dict, should_exit_loop).
    """
    req_token = cmd_obj.get("token", "")
    if not isinstance(req_token, str) or not hmac.compare_digest(req_token, token):
        return ({"status": "error", "message": "unauthorized command token"}, False)

    cmd = cmd_obj.get("cmd", "")
    args = cmd_obj.get("args", {})
    if not isinstance(cmd, str) or cmd not in _IPC_COMMANDS:
        return ({"status": "error", "message": f"unknown command '{cmd}'"}, False)
    if not isinstance(args, dict):
        return ({"status": "error", "message": "command arguments must be an object"}, False)

    # A modal in a child frame can stall even a title lookup. Keep lifecycle
    # management available without sending renderer commands to the blocked page.
    if _blocked_contexts and context in _blocked_contexts and cmd not in {"probe", "close"}:
        if cmd == "tabs":
            tabs = [{"index": i, "url": p.url, "title": ""} for i, p in enumerate(context.pages)]
            return ({"status": "ok", "tabs": tabs, "tabs_generation": _tabs_generation}, False)
        error = InteractionError("Unresolved dialog. Close and reopen the session.", "pre_action", False)
        return (error.to_result(), False)
    selected_page = None
    guarded = cmd in TAB_COMMANDS
    if guarded:
        if data_dir is None:
            return ({"status": "error", "message": TAB_RELAUNCH, "category": "tab_unsupported"}, False)
        try:
            scope = playwright_tab_scope(data_dir, token)
            if args.get("session_scope") != scope:
                return (
                    {
                        "status": "error",
                        "message": TAB_SESSION_UNVERIFIED,
                        "category": "tab_session_unverified",
                    },
                    False,
                )
            if cmd == SELECTABLE_TABS:
                return ({"status": "ok", "tabs": selectable_tabs(context, scope)}, False)
            selected_page = verify_selected_tab(context, scope, args)
        except TabCommandError as exc:
            return ({"status": "error", "message": str(exc), "category": exc.category}, False)
        except ValueError:
            return ({"status": "error", "message": "A valid tab selection is required."}, False)
        cmd = SELECTED_TAB_COMMANDS[cmd]

    if cmd == "probe":
        return ({"status": "ok"}, False)

    if cmd == "close":
        return ({"status": "ok"}, True)

    if cmd == "tabs":
        return (
            {"status": "ok", "tabs": _tabs_snapshot(context), "tabs_generation": _tabs_generation},
            False,
        )

    if _restricted_pages and cmd not in {"open_tab", "close_tab", "cookies", "set_cookies", "delete_cookies"}:
        index = args.get("tab", 0)
        target = selected_page
        if target is None and type(index) is int and 0 <= index < len(context.pages):
            target = context.pages[index]
        if target is not None and target in _restricted_pages:
            restriction = AccessRestricted()
            return ({"status": "error", "message": str(restriction), "category": restriction.category}, False)

    if cmd == "open_tab":
        url = args.get("url", "about:blank")
        if not isinstance(url, str):
            return ({"status": "error", "message": "URL must be a string"}, False)
        page = None
        try:
            from ..validation import validate_url

            validate_url(url)
            page = context.new_page()
            _bump_tabs_generation()
            if url and url != "about:blank":
                checked_goto(page, url, wait_until="domcontentloaded", timeout=15000)
            try:
                title = _page_title(context, page)
            except Exception:
                title = ""
            return (
                {
                    "status": "ok",
                    "tab": {
                        "index": len(context.pages) - 1,
                        "url": page.url,
                        "title": title,
                    },
                },
                False,
            )
        except AccessRestricted as exc:
            return ({"status": "error", "message": str(exc), "category": exc.category}, False)
        except Exception as exc:
            if page is not None:
                try:
                    page.close()
                    _bump_tabs_generation()
                except Exception:
                    pass
            return ({"status": "error", "message": str(exc)}, False)

    if cmd == "close_tab":
        stale = _generation_stale(args)
        if stale:
            return ({"status": "error", "message": stale}, False)
        index = args.get("index")
        if selected_page is None:
            if type(index) is not int or not (0 <= index < len(context.pages)):
                return ({"status": "error", "message": f"tab index out of range: {index}"}, False)
            selected_page = context.pages[index]
        try:
            selected_page.close()
            _bump_tabs_generation()
            return ({"status": "ok", "remaining_tabs": len(context.pages)}, False)
        except AccessRestricted as exc:
            return ({"status": "error", "message": str(exc), "category": exc.category}, False)
        except Exception as exc:
            message = TAB_ACTION_FAILED if guarded else str(exc)
            return ({"status": "error", "message": message}, False)

    if cmd in {"read_page", "read_page_wait", "navigate"}:
        stale = _generation_stale(args)
        if stale:
            return ({"status": "error", "message": stale}, False)
        tab_index = args.get("tab", 0)
        try:
            validate_navigation_options(args, require_url=cmd == "navigate")
        except Exception as exc:
            return ({"status": "error", "message": str(exc)}, False)
        if selected_page is None:
            if not context.pages:
                return ({"status": "error", "message": _NO_OPEN_TABS_MESSAGE}, False)
            if type(tab_index) is not int or not (0 <= tab_index < len(context.pages)):
                return ({"status": "error", "message": f"tab index out of range: {tab_index}"}, False)
        page = selected_page if selected_page is not None else context.pages[tab_index]
        try:
            navigate_and_wait(page, args, require_url=cmd == "navigate")
            if cmd == "navigate":
                return ({"status": "ok", "url": page.url, "title": _page_title(context, page)}, False)
            html = page.content()
            from ..page_reader import extract_page_markdown

            extracted = extract_page_markdown(html, base_url=page.url)
            return (
                {
                    "status": "ok",
                    "url": page.url,
                    "title": extracted["title"] or _page_title(context, page),
                    "content": extracted["content"],
                    "links": extracted["links"],
                },
                False,
            )
        except AccessRestricted as exc:
            return ({"status": "error", "message": str(exc), "category": exc.category}, False)
        except Exception as exc:
            message = TAB_ACTION_FAILED if selected_page is not None else str(exc)
            return ({"status": "error", "message": message}, False)

    if cmd == "eval":
        stale = _generation_stale(args)
        if stale:
            return ({"status": "error", "message": stale}, False)
        script = args.get("script", "")
        tab_index = args.get("tab", 0)
        if not isinstance(script, str) or not script:
            return ({"status": "error", "message": "script expression must not be empty"}, False)
        if not context.pages:
            return (
                {"status": "error", "message": _NO_OPEN_TABS_MESSAGE},
                False,
            )
        if type(tab_index) is not int or not (0 <= tab_index < len(context.pages)):
            return ({"status": "error", "message": f"tab index out of range: {tab_index}"}, False)
        page = context.pages[tab_index]
        session = None
        try:
            session = context.new_cdp_session(page)
            deadline = (
                "(async () => {"
                "const timer = new Promise((_, reject) => {"
                "setTimeout(() => reject(new Error('JavaScript evaluation timed out')), 10000);"
                "});"
                "return await Promise.race([Promise.resolve((0, eval)(" + json.dumps(script) + ")), timer]);"
                "})()"
            )
            evaluation = session.send(
                "Runtime.evaluate",
                {
                    "expression": deadline,
                    "awaitPromise": True,
                    "returnByValue": True,
                    "timeout": 10000,
                },
            )
            exception = evaluation.get("exceptionDetails")
            if isinstance(exception, dict):
                detail = exception.get("text") or "JavaScript evaluation failed"
                thrown = exception.get("exception")
                if isinstance(thrown, dict):
                    description = thrown.get("description") or thrown.get("value")
                    if description:
                        detail = f"{detail}: {description}"
                return ({"status": "error", "message": str(detail)}, False)
            remote = evaluation.get("result", {})
            if not isinstance(remote, dict):
                return ({"status": "error", "message": "invalid JavaScript result"}, False)
            result = remote.get("value")
            if "unserializableValue" in remote:
                result = {"value": remote["unserializableValue"], "unserializable": True}
            return ({"status": "ok", "result": result}, False)
        except Exception as exc:
            return ({"status": "error", "message": str(exc)}, False)
        finally:
            if session is not None:
                try:
                    session.detach()
                except Exception:
                    pass

    if cmd == "cookies":
        urls = args.get("urls")
        try:
            if urls is not None:
                if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
                    return ({"status": "error", "message": "cookie URLs must be a list of strings"}, False)
                from ..validation import validate_cookie_url_filter

                for url in urls:
                    validate_cookie_url_filter(url)

            if urls is not None and not urls:
                cookie_list: list[Any] = []
            elif urls:
                cookie_list = context.cookies(urls)
            else:
                cookie_list = context.cookies()
            return ({"status": "ok", "cookies": cookie_list}, False)
        except Exception as exc:
            return ({"status": "error", "message": str(exc)}, False)

    if cmd == "set_cookies":
        set_cookies = args.get("set_cookies")
        if not isinstance(set_cookies, list) or not all(isinstance(c, dict) for c in set_cookies):
            return ({"status": "error", "message": "set_cookies must be a list of cookie objects"}, False)
        for cookie in set_cookies:
            if not str(cookie.get("name", "")).strip() or not isinstance(cookie.get("value"), str):
                return (
                    {"status": "error", "message": "each cookie needs a non-empty name and a string value"},
                    False,
                )
            if not cookie.get("domain") and not cookie.get("url"):
                return (
                    {
                        "status": "error",
                        "message": f"cookie '{cookie.get('name')}' needs a 'domain' or 'url'",
                    },
                    False,
                )
        try:
            context.add_cookies(set_cookies)
            total = len(context.cookies())
            return ({"status": "ok", "added": len(set_cookies), "total_cookies": total}, False)
        except Exception as exc:
            return ({"status": "error", "message": str(exc)}, False)

    if cmd == "delete_cookies":
        delete_cookies = args.get("delete_cookies")
        urls = args.get("urls")
        if delete_cookies is None and urls is None:
            return (
                {"status": "error", "message": "delete_cookies needs entries or urls to delete"},
                False,
            )
        entries: list[dict[str, Any]] = []
        if delete_cookies is not None:
            if not isinstance(delete_cookies, list) or not all(isinstance(c, dict) for c in delete_cookies):
                return (
                    {"status": "error", "message": "delete_cookies must be a list of cookie objects"},
                    False,
                )
            for cookie in delete_cookies:
                if not str(cookie.get("name", "")).strip():
                    return (
                        {"status": "error", "message": "each cookie needs a non-empty name to delete"},
                        False,
                    )
                if not cookie.get("domain") and not cookie.get("url"):
                    return (
                        {
                            "status": "error",
                            "message": f"cookie '{cookie.get('name')}' needs a 'domain' or 'url'",
                        },
                        False,
                    )
                entries.append(cookie)
        url_list: list[str] = []
        if urls is not None:
            if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
                return (
                    {"status": "error", "message": "cookie URLs must be a list of strings"},
                    False,
                )
            try:
                from ..validation import validate_cookie_url_filter

                for url in urls:
                    validate_cookie_url_filter(url)
            except Exception as exc:
                return ({"status": "error", "message": str(exc)}, False)
            url_list = list(urls)
        try:
            deleted = _delete_cookies_live(context, entries, url_list)
            return ({"status": "ok", "deleted": deleted, "total_cookies": len(context.cookies())}, False)
        except Exception as exc:
            return ({"status": "error", "message": str(exc)}, False)

    if cmd in FRAME_COMMANDS:
        try:
            validate_dialog_command(cmd, args)
            index = args.get("tab", 0)
            if type(index) is not int or not 0 <= index < len(context.pages):
                if cmd == "frame_interact":
                    raise InteractionError(
                        "Frame interaction rejected: tab unavailable.", "pre_action", False
                    )
                return ({"status": "error", "message": "Frame tab unavailable."}, False)
            return (run_frame_command(context.pages[index], cmd, args), False)
        except InteractionError as exc:
            if exc.dialog_report and exc.dialog_report.get("pending"):
                _blocked_contexts.add(context)
            return (exc.to_result(), False)
        except AccessRestricted as exc:
            return ({"status": "error", "message": str(exc), "category": exc.category}, False)
        except FrameError as exc:
            return ({"status": "error", "message": str(exc)}, False)
        except Exception:
            return (
                {"status": "error", "message": "Frame operation failed; check the target and timeout."},
                False,
            )

    if cmd in {"snapshot", "interact", "interact_wait", "interact_dialog"}:
        tab_index = args.get("tab", 0)
        if type(tab_index) is not int or not (0 <= tab_index < len(context.pages)):
            error = InteractionError(
                "Interaction rejected before action dispatch: tab index out of range.", "pre_action", False
            )
            return (
                error.to_result()
                if cmd in {"interact_wait", "interact_dialog"}
                else {"status": "error", "message": f"tab index out of range: {tab_index}"},
                False,
            )
        try:
            from ..ax_snapshot import execute_snapshot_command

            validate_dialog_command(cmd, args)
            if cmd in {"interact_wait", "interact_dialog"}:
                return (interact_and_wait(context.pages[tab_index], args), False)
            return (execute_snapshot_command(context.pages[tab_index], cmd, args), False)
        except InteractionError as exc:
            if exc.dialog_report and exc.dialog_report.get("pending"):
                _blocked_contexts.add(context)
            return (exc.to_result(), False)
        except Exception as exc:
            return ({"status": "error", "message": str(exc)}, False)

    if cmd == "screenshot":
        stale = _generation_stale(args)
        if stale:
            return ({"status": "error", "message": stale}, False)
        tab_index = args.get("tab", 0)
        url = args.get("url")
        output_path = args.get("output", "")
        full_page = bool(args.get("full_page", False))
        if not isinstance(output_path, str) or not output_path.strip():
            return ({"status": "error", "message": "output path must be a non-empty string"}, False)
        guard_error = _capture_output_guard(output_path.strip(), data_dir)
        if guard_error:
            return ({"status": "error", "message": guard_error}, False)
        if url is not None and not isinstance(url, str):
            return ({"status": "error", "message": "URL must be a string or null"}, False)
        if url:
            try:
                from ..validation import validate_url

                validate_url(url)
            except Exception as exc:
                return ({"status": "error", "message": str(exc)}, False)
        if selected_page is None:
            if not context.pages:
                return ({"status": "error", "message": _NO_OPEN_TABS_MESSAGE}, False)
            if type(tab_index) is not int or not (0 <= tab_index < len(context.pages)):
                return ({"status": "error", "message": f"tab index out of range: {tab_index}"}, False)
        page = selected_page if selected_page is not None else context.pages[tab_index]
        try:
            if url:
                checked_goto(page, url, wait_until="domcontentloaded", timeout=20000)
            if not full_page:
                page.bring_to_front()
            path = output_path.strip()
            page.screenshot(path=path, full_page=full_page)
            size = 0
            try:
                size = int(os.path.getsize(path))
            except OSError:
                pass
            return (
                {
                    "status": "ok",
                    "output": path,
                    "url": page.url,
                    "title": _page_title(context, page),
                    "bytes": size,
                },
                False,
            )
        except AccessRestricted as exc:
            return ({"status": "error", "message": str(exc), "category": exc.category}, False)
        except Exception as exc:
            message = TAB_ACTION_FAILED if selected_page is not None else str(exc)
            return ({"status": "error", "message": message}, False)

    if cmd == "pdf":
        stale = _generation_stale(args)
        if stale:
            return ({"status": "error", "message": stale}, False)
        tab_index = args.get("tab", 0)
        url = args.get("url")
        output_path = args.get("output", "")
        if not isinstance(output_path, str) or not output_path.strip():
            return ({"status": "error", "message": "output path must be a non-empty string"}, False)
        guard_error = _capture_output_guard(output_path.strip(), data_dir)
        if guard_error:
            return ({"status": "error", "message": guard_error}, False)
        if url is not None and not isinstance(url, str):
            return ({"status": "error", "message": "URL must be a string or null"}, False)
        if url:
            try:
                from ..validation import validate_url

                validate_url(url)
            except Exception as exc:
                return ({"status": "error", "message": str(exc)}, False)
        if not context.pages:
            return (
                {"status": "error", "message": _NO_OPEN_TABS_MESSAGE},
                False,
            )
        if type(tab_index) is not int or not (0 <= tab_index < len(context.pages)):
            return ({"status": "error", "message": f"tab index out of range: {tab_index}"}, False)
        page = context.pages[tab_index]
        try:
            if url:
                checked_goto(page, url, wait_until="domcontentloaded", timeout=20000)
            path = output_path.strip()
            page.pdf(path=path)
            size = 0
            try:
                size = int(os.path.getsize(path))
            except OSError:
                pass
            return (
                {
                    "status": "ok",
                    "output": path,
                    "url": page.url,
                    "title": _page_title(context, page),
                    "bytes": size,
                },
                False,
            )
        except AccessRestricted as exc:
            return ({"status": "error", "message": str(exc), "category": exc.category}, False)
        except Exception as exc:
            message = str(exc)
            if "only supported for Headless" in message or "PDF generation" in message:
                message = "PDF export requires a headless Chromium session; close the profile and retry"
            return ({"status": "error", "message": message}, False)

    return ({"status": "error", "message": f"unknown command '{cmd}'"}, False)


def _encode_ipc_response(response: dict[str, Any]) -> bytes:

    from profiledock.process_manager import _MAX_RESPONSE_BYTES as _max_response_bytes

    encoded = (json.dumps(response, separators=(",", ":")) + "\n").encode("utf-8")
    if len(encoded) <= _max_response_bytes:
        return encoded
    return b'{"status":"error","message":"controller response exceeds the maximum size"}\n'


def _navigate_start_urls(
    pages: list["Page"], urls: list[str], shutdown: threading.Event
) -> list[dict[str, Any]]:
    failures = []
    for index, url in enumerate(urls):
        if shutdown.is_set():
            break
        try:
            page = pages[index]
            if page.url not in ("", "about:blank"):
                failures.append({"index": index, "category": "occupied"})
                continue
            checked_goto(page, url, wait_until="domcontentloaded", timeout=15000)
        except AccessRestricted:
            _restricted_pages.add(page)
            failures.append({"index": index, "category": "ACCESS_RESTRICTED"})
        except Exception as exc:
            # Browser exceptions can contain the entire URL including credentials.
            category = "timeout" if type(exc).__name__ == "TimeoutError" else "navigation_failed"
            failures.append({"index": index, "category": category})
    return failures


def _wait_for_close(
    server: socket.socket,
    context: "BrowserContext",
    token: str,
    startup: Callable[[threading.Event], list[dict[str, Any]]] | None = None,
    data_dir: str | None = None,
    *,
    tls: ssl.SSLContext | None = None,
    active: Callable[[], bool] = lambda: True,
) -> None:

    from profiledock.process_manager import _MAX_COMMAND_BYTES as max_command_bytes

    if tls is None:
        tls, _ = transport.server_context()
    command_queue: queue.Queue[tuple[socket.socket, str, float] | None] = queue.Queue()
    admission = threading.Lock()
    shutdown = threading.Event()
    started = threading.Event()
    failures: list[dict[str, Any]] = []
    workers: list[threading.Thread] = []

    def acknowledge_close(connection: socket.socket, response: bytes) -> None:
        # Stop admitting work before the caller can observe a successful close.
        with admission:
            shutdown.set()
            command_queue.put(None)
        _send_line(connection, response)

    def serve(connection: socket.socket) -> None:
        try:
            connection, deadline = transport.accept(connection, tls)
            read_limit = min(deadline, transport.deadline_after(30))
            command_raw = bytearray()
            while len(command_raw) < max_command_bytes + 3:
                connection.settimeout(transport.remaining(read_limit))
                chunk = connection.recv(min(65536, max_command_bytes + 3 - len(command_raw)))
                if not chunk:
                    break
                command_raw.extend(chunk)
                if b"\n" in chunk:
                    break
        except (TimeoutError, OSError):
            _close_quietly(connection)
            return
        line, delimiter, _ = bytes(command_raw).partition(b"\n")
        if not delimiter or not active() or shutdown.is_set() or time.monotonic() >= deadline:
            _close_quietly(connection)
            return
        body = request_line_body(line + delimiter)
        if len(body) > max_command_bytes:
            _send_line(connection, _encode_ipc_response({"status": "error", "message": REQUEST_TOO_LARGE}))
            return
        if not body:
            _send_line(connection, b"error\n")
            return
        try:
            supplied = body.decode("utf-8").strip()
        except UnicodeDecodeError:
            _send_line(connection, b"error\n")
            return

        if supplied.startswith("{") and supplied.endswith("}"):
            try:
                cmd_obj = json.loads(supplied)
            except (ValueError, RecursionError):
                _send_line(
                    connection,
                    _encode_ipc_response(
                        {"status": "error", "message": "Controller command failed; outcome unknown."}
                    ),
                )
                return
            cmd = cmd_obj.get("cmd")
            req_token = cmd_obj.get("token")
            if (
                not isinstance(req_token, str)
                or not req_token.isascii()
                or not hmac.compare_digest(req_token, token)
            ):
                _send_line(connection, b'{"status":"error","message":"unauthorized command token"}\n')
                return
            if not isinstance(cmd, str) or not isinstance(cmd_obj.get("args", {}), dict):
                _send_line(connection, b'{"status":"error","message":"Invalid controller request"}\n')
                return
            if cmd == "probe":
                if cmd_obj.get("args") == {"health": True}:
                    health = "ready" if started.is_set() else "starting"
                    if shutdown.is_set():
                        health = "closing"
                    elif _blocked_contexts and context in _blocked_contexts:
                        health = "blocked"
                    _send_line(
                        connection,
                        _encode_ipc_response(
                            {
                                "status": "ok",
                                "health": health,
                                "startup_failures": failures if started.is_set() else [],
                            }
                        ),
                    )
                    return
                _send_line(connection, b'{"status":"ok"}\n')
                return
            if cmd == "close":
                if time.monotonic() >= deadline or not active():
                    _close_quietly(connection)
                    return
                acknowledge_close(connection, b'{"status":"ok"}\n')
                return

            with admission:
                if shutdown.is_set() or command_queue.qsize() >= 32:
                    _close_quietly(connection)
                else:
                    command_queue.put((connection, supplied, deadline))
            return

        matched = None
        for candidate in ("probe:" + token, "close:" + token):
            try:
                if hmac.compare_digest(supplied, candidate):
                    matched = candidate
                    break
            except TypeError:
                continue
        if matched is None:
            _send_line(connection, b"error\n")
        elif not active() or time.monotonic() >= deadline:
            _close_quietly(connection)
        elif matched.startswith("probe:"):
            _send_line(connection, b"ok\n")
        else:
            acknowledge_close(connection, b"ok\n")

    def listener() -> None:
        while not shutdown.is_set():
            try:
                connection, _ = server.accept()
            except TimeoutError:
                continue
            except OSError:
                shutdown.set()
                command_queue.put(None)
                return
            workers[:] = [worker for worker in workers if worker.is_alive()]
            if len(workers) >= 32 or command_queue.qsize() >= 32:
                _close_quietly(connection)
                continue
            worker = threading.Thread(target=serve, args=(connection,), daemon=True)
            workers.append(worker)
            worker.start()

    def listener_guarded() -> None:
        try:
            listener()
        except BaseException:
            if not shutdown.is_set():
                shutdown.set()
                command_queue.put(None)

    listener_thread = threading.Thread(target=listener_guarded, daemon=True)
    listener_thread.start()
    try:
        if startup is not None:
            failures = startup(shutdown)
        started.set()
        while not shutdown.is_set() and _context_alive(context):
            try:
                item = command_queue.get(timeout=0.5)
            except queue.Empty:
                pages = context.pages
                if not pages:
                    return
                page = pages[0]
                pump = getattr(page, "wait_for_timeout", None)
                if pump is not None:
                    try:
                        pump(50)
                    except Exception:
                        pass
                continue
            if item is None:
                return
            connection, supplied, deadline = item
            try:
                cmd_obj = json.loads(supplied)
                if (
                    shutdown.is_set()
                    or not active()
                    or (isinstance(connection, socket.socket) and transport.withdrawn(connection))
                ):
                    _close_quietly(connection)
                    continue
                try:
                    connection.settimeout(transport.remaining(deadline))
                except OSError:
                    _close_quietly(connection)
                    continue
                resp, should_exit = _execute_ipc_command(cmd_obj, context, token, data_dir=data_dir)
                if time.monotonic() >= deadline:
                    _close_quietly(connection)
                    continue
                payload = _encode_ipc_response(resp)
                connection.settimeout(min(5, transport.remaining(deadline)))
                _send_line(connection, payload)
                if should_exit:
                    return
            except Exception:
                _send_line(
                    connection,
                    _encode_ipc_response(
                        {"status": "error", "message": "Controller command failed; outcome unknown."}
                    ),
                )
    finally:
        with admission:
            shutdown.set()
        try:
            server.close()
        except (OSError, AttributeError):
            pass
        listener_thread.join(timeout=0.6)
        for worker in workers:
            worker.join(timeout=0.05)
        while True:
            try:
                pending = command_queue.get_nowait()
            except queue.Empty:
                break
            if pending is not None:
                _close_quietly(pending[0])


def _close_quietly(connection: socket.socket) -> None:
    try:
        connection.close()
    except (OSError, AttributeError):
        pass


def _send_line(connection: socket.socket, payload: bytes) -> None:
    try:
        connection.sendall(payload)
    except OSError:
        pass
    _close_quietly(connection)


def _playwright_proxy_options(proxy_url: str | None) -> dict[str, Any]:

    if not proxy_url:
        return {}
    from urllib.parse import unquote, urlparse

    parsed = urlparse(proxy_url)
    options: dict[str, Any] = {"server": f"{parsed.scheme}://{parsed.hostname}"}
    if parsed.port:
        options["server"] = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
    if parsed.username:
        options["username"] = unquote(parsed.username)
    if parsed.password:
        options["password"] = unquote(parsed.password)
    return options


def _launch_context(
    playwright: "Playwright",
    data_dir: str,
    headless: bool,
    channel_override: str | None = None,
    window_width: int | None = None,
    window_height: int | None = None,
    proxy: str | None = None,
    user_agent: str | None = None,
    locale: str | None = None,
    timezone: str | None = None,
) -> tuple["BrowserContext", str]:
    from playwright.sync_api import Error as PlaywrightError

    kwargs: dict[str, Any] = {"headless": headless}
    launch_args: list[str] = []
    if window_width is not None and window_height is not None:
        kwargs["viewport"] = {"width": window_width, "height": window_height}
        launch_args.append(f"--window-size={window_width},{window_height}")
    if proxy:
        launch_args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    kwargs["args"] = launch_args
    proxy_options = _playwright_proxy_options(proxy)
    if proxy_options:
        kwargs["proxy"] = proxy_options
    if user_agent:
        kwargs["user_agent"] = user_agent
    if locale:
        kwargs["locale"] = locale
    if timezone:
        kwargs["timezone_id"] = timezone

    if channel_override:
        if Path(channel_override).is_absolute():
            return playwright.chromium.launch_persistent_context(
                data_dir, executable_path=channel_override, **kwargs
            ), channel_override
        return playwright.chromium.launch_persistent_context(
            data_dir, channel=channel_override, **kwargs
        ), channel_override

    try:
        return playwright.chromium.launch_persistent_context(data_dir, **kwargs), "chromium"
    except PlaywrightError as error:
        raise PlaywrightError(
            f"Playwright Chromium is not available ({error}). "
            "Run 'playwright install chromium', or switch this profile to the "
            "direct engine to use an installed Google Chrome or Chromium."
        ) from error


def _controller(
    path: Path,
    data_dir: str,
    tabs: int,
    token: str,
    headless: bool,
    browser_channel: str | None = None,
    window_width: int | None = None,
    window_height: int | None = None,
    start_urls: list[str] | None = None,
    proxy: str | None = None,
    user_agent: str | None = None,
    locale: str | None = None,
    timezone: str | None = None,
    _install_signal_handlers: bool = True,
) -> int:

    from profiledock.process_manager import (
        _atomic_private_json as _atomic_private_json_impl,
    )
    from profiledock.process_manager import (
        _get_process_create_time as _get_process_create_time_impl,
    )

    err = path.parent / "controller.error"

    if _install_signal_handlers:
        import signal as signal_module

        def _terminate(_signum: int, _frame: Any) -> None:
            raise SystemExit(f"controller terminated by signal {_signum}")

        for _sig_name in ("SIGTERM", "SIGINT"):
            _sig = getattr(signal_module, _sig_name, None)
            if _sig is not None:
                try:
                    signal_module.signal(_sig, _terminate)
                except (OSError, ValueError):
                    pass

    initial_state = _read_state(path) or {}
    if browser_channel is None and isinstance(initial_state.get("browser_channel"), str):
        browser_channel = initial_state["browser_channel"]
    if window_width is None and type(initial_state.get("window_width")) is int:
        window_width = initial_state["window_width"]
    if window_height is None and type(initial_state.get("window_height")) is int:
        window_height = initial_state["window_height"]
    from ..validation import ValidationError, validate_start_urls

    if start_urls is None:
        start_urls = initial_state.get("start_urls")
    if start_urls is not None:
        try:
            validate_start_urls(start_urls, tabs)
        except ValidationError:
            _write_error(err, "invalid_input", "Invalid startup URLs.", redactions=(token,))
            return 2
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        _write_error(err, "playwright_unavailable", str(exc), redactions=(token,))
        return 2

    context = None
    channel = browser_channel or "chromium"
    server = None
    try:
        tls, pin = transport.server_context()
        stamp = _get_process_create_time_impl(os.getpid())
        if not stamp:
            raise OSError("Cannot verify controller creation time")
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if sys.platform == "win32":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(128)
        server.settimeout(0.5)
        port = server.getsockname()[1]
        with sync_playwright() as playwright:
            context, channel = _launch_context(
                playwright,
                data_dir,
                headless,
                channel_override=browser_channel,
                window_width=window_width,
                window_height=window_height,
                proxy=proxy,
                user_agent=user_agent,
                locale=locale,
                timezone=timezone,
            )
            try:
                urls = list(start_urls or [])
                target_pages = tabs

                while len(context.pages) < target_pages:
                    context.new_page()

                browser_pid = _find_browser_pid(os.getpid())
                published = {
                    "protocol_version": RUNNING_STATE_PROTOCOL_VERSION,
                    "engine": "playwright",
                    "profile_id": Path(data_dir).parent.name,
                    "controller_pid": os.getpid(),
                    "controller_create_time": stamp,
                    "controller_cert": pin,
                    "controller_location": transport.location(path),
                    "controller_data": transport.location(Path(data_dir)),
                    "pid": os.getpid(),
                    "controller_started_at": _utc_now(),
                    "port": port,
                    "token": token,
                    "tabs": len(context.pages),
                    "page_count": len(context.pages),
                    "channel": channel,
                    "status": "running",
                    "browser_pid": browser_pid,
                    "browser_create_time": _get_process_create_time_impl(browser_pid)
                    if browser_pid > 0
                    else None,
                    "headless": bool(headless),
                }
                if initial_state.get("token") != token or not transport.current(path, initial_state):
                    raise OSError("Startup session replaced")
                _atomic_private_json_impl(path, published)

                pages = list(context.pages)

                def page_closed(_page: "Page") -> None:
                    _bump_tabs_generation()

                def track_page(page: "Page") -> None:
                    _bump_tabs_generation()
                    page.on("close", page_closed)

                for existing in pages:
                    existing.on("close", page_closed)
                context.on("page", track_page)

                def startup(shutdown: threading.Event) -> list[dict[str, Any]]:
                    return _navigate_start_urls(pages, urls, shutdown)

                def active() -> bool:
                    return transport.current(path, published)

                _wait_for_close(
                    server, context, token, startup=startup, data_dir=data_dir, tls=tls, active=active
                )
            finally:
                try:
                    context.close()
                except PlaywrightError:
                    pass
        _unlink_quietly(err)
        return 0
    except PlaywrightError as exc:
        _write_error(
            err,
            "browser_unavailable",
            str(exc),
            channel=channel,
            redactions=(token,),
        )
        return 2
    except Exception as exc:
        _write_error(
            err,
            "controller_error",
            str(exc),
            channel=channel,
            redactions=(token,),
        )
        return 2
    finally:
        if server is not None:
            server.close()
        if (_read_state(path) or {}).get("token") == token:
            _unlink_quietly(path)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--controller", type=Path, required=True)
    parser.add_argument("data_dir")
    parser.add_argument("tabs", type=int)
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--proxy", type=str, default=None)
    parser.add_argument("--user-agent", type=str, default=None)
    parser.add_argument("--locale", type=str, default=None)
    parser.add_argument("--timezone", type=str, default=None)
    args = parser.parse_args()

    token = os.environ.pop("PROFILEDOCK_CONTROLLER_TOKEN", "")
    if not token:
        parser.error("PROFILEDOCK_CONTROLLER_TOKEN environment variable is required")
    proxy = os.environ.get("PROFILEDOCK_CONTROLLER_PROXY") or args.proxy
    user_agent = os.environ.get("PROFILEDOCK_CONTROLLER_USER_AGENT") or args.user_agent
    locale = os.environ.get("PROFILEDOCK_CONTROLLER_LOCALE") or args.locale
    timezone = os.environ.get("PROFILEDOCK_CONTROLLER_TIMEZONE") or args.timezone

    raise SystemExit(
        _controller(
            args.controller,
            args.data_dir,
            args.tabs,
            token,
            args.headless,
            browser_channel=None,
            window_width=None,
            window_height=None,
            start_urls=None,
            proxy=proxy,
            user_agent=user_agent,
            locale=locale,
            timezone=timezone,
        )
    )
