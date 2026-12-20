from __future__ import annotations

import json
import os
from collections.abc import Callable
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

from ..frames import FRAME_COMMANDS, run_frame_command
from ..interaction import InteractionError, interact_and_wait, validate_dialog_command
from ..navigation import checked_goto, navigate_and_wait, validate_navigation_options
from ..page_reader import extract_page_markdown
from ..request_limits import MAX_RESPONSE_BYTES
from ..validation import validate_cookie_url_filter, validate_url
from .errors import AccessRestricted, BrowserLaunchError
from .tabs import (
    SELECTABLE_TABS,
    SELECTED_TAB_COMMANDS,
    TAB_COMMANDS,
    TAB_LIST_FAILED,
    TAB_RELAUNCH,
    StaleTabError,
    TabCommandError,
    cdp_target_info,
    selection_args,
    tab_ref,
    tab_scope,
)


def _connect(
    cdp_port: int, *, existing_tab: bool = False, create_page: bool = True, guarded: bool = False
) -> tuple[Any, Any, Any, Any]:
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    try:
        endpoint = f"http://127.0.0.1:{cdp_port}"
        browser = (
            playwright.chromium.connect_over_cdp(endpoint, no_defaults=True)
            if guarded
            else playwright.chromium.connect_over_cdp(endpoint)
        )
        if existing_tab and not browser.contexts:
            raise BrowserLaunchError("profile has no open tabs; open one with 'profiledock open-tab'")
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.pages[0] if context.pages else None
        if page is None and not existing_tab and create_page:
            page = context.new_page()
        return playwright, browser, context, page
    except Exception as exc:
        playwright.stop()
        if guarded:
            raise StaleTabError from None
        raise BrowserLaunchError(f"failed to connect to the direct browser: {exc}") from exc


def _with_connection(
    cdp_port: int,
    handler: Callable[[Any, Any], dict[str, Any]],
    *,
    existing_tab: bool = False,
    create_page: bool = True,
    guarded: bool = False,
) -> dict[str, Any]:
    if guarded:
        connection = _connect(cdp_port, existing_tab=True, guarded=True)
    elif not create_page:
        connection = _connect(cdp_port, existing_tab=existing_tab, create_page=False)
    else:
        connection = _connect(cdp_port, existing_tab=True) if existing_tab else _connect(cdp_port)
    playwright, _, context, page = connection
    try:
        return handler(context, page)
    except BrowserLaunchError:
        raise
    except Exception as exc:
        raise BrowserLaunchError(str(exc)) from exc
    finally:
        try:
            playwright.stop()
        except Exception:
            pass


def _page_for_index(context: Any, index: Any) -> Any:
    if not context.pages:
        raise BrowserLaunchError("profile has no open tabs; open one with 'profiledock open-tab'")
    if type(index) is not int or not 0 <= index < len(context.pages):
        raise BrowserLaunchError(f"tab index out of range: {index}")
    return context.pages[index]


def _page_title(page: Any) -> str:
    try:
        return str(page.title())
    except Exception:
        return ""


def _capture_output_guard(output_path: str, data_dir: str) -> None:
    try:
        Path(output_path).resolve().relative_to(Path(data_dir).resolve())
    except (OSError, ValueError):
        return
    raise BrowserLaunchError(f"output path is inside the profile data directory: {output_path}")


def _capture_size(path: str) -> int:
    try:
        return int(os.path.getsize(path))
    except OSError:
        return 0


def _navigate(page: Any, url: Any, timeout: int) -> None:
    if url is None:
        return
    if not isinstance(url, str):
        raise BrowserLaunchError("URL must be a string or null")
    if not url:
        return
    validate_url(url)
    checked_goto(page, url, wait_until="domcontentloaded", timeout=timeout)


def _direct_targets(port: int, timeout: float) -> list[dict[str, Any]]:
    # Attaching Playwright can dismiss browser dialogs. Discovery only reads the target list.
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request("GET", "/json/list")
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError("Browser target list unavailable.")
            payload = response.read(MAX_RESPONSE_BYTES + 1)
        if len(payload) > MAX_RESPONSE_BYTES:
            raise ValueError("Browser target list too large.")
        targets = json.loads(payload)
        if not isinstance(targets, list) or not all(isinstance(item, dict) for item in targets):
            raise ValueError("Invalid browser target list.")
        return [item for item in targets if item.get("type") == "page"]
    except Exception:
        raise TabCommandError(TAB_LIST_FAILED) from None
    finally:
        connection.close()


def _direct_selection(port: int, timeout: float, scope: str, index: int, ref: str) -> str:
    try:
        targets = _direct_targets(port, timeout)
        if index < len(targets):
            target_id = targets[index].get("id")
            if isinstance(target_id, str) and tab_ref(scope, target_id) == ref:
                return target_id
    except (TabCommandError, ValueError):
        pass
    raise StaleTabError


def _direct_generation(context: Any) -> int:
    # Direct has no persistent controller. Bind the revision to ordered target IDs.
    pages = list(context.pages)
    try:
        targets = [(cdp_target_info(context, page) or {}).get("targetId") for page in pages]
        if pages == context.pages and all(isinstance(item, str) and item for item in targets):
            return int(tab_scope(*(str(target) for target in targets))[:13], 16)
    except Exception:
        pass
    return 0


def _direct_page(context: Any, target_id: str) -> Any:
    for page in context.pages:
        try:
            if (cdp_target_info(context, page) or {}).get("targetId") == target_id and not page.is_closed():
                return page
        except Exception:
            continue
    raise StaleTabError


def run_direct_cdp_command(
    data_dir: str,
    cmd: str,
    args: dict[str, Any] | None = None,
    timeout: float = 30.0,
    cdp_port: int | None = None,
    runtime_dir: Path | None = None,
    *,
    session_scope: str | None = None,
) -> dict[str, Any]:
    del runtime_dir
    if type(cdp_port) is not int or not 1 <= cdp_port <= 65535:
        raise BrowserLaunchError("direct engine session has no valid DevTools endpoint; relaunch the profile")
    command_args = args or {}
    validate_dialog_command(cmd, command_args)
    target_id = None
    index = 0
    ref = ""
    guarded = cmd in TAB_COMMANDS
    if guarded:
        if session_scope is None:
            raise TabCommandError(TAB_RELAUNCH)
        if cmd == SELECTABLE_TABS:
            return {
                "status": "ok",
                "tabs": [
                    {
                        "index": idx,
                        "url": str(target.get("url") or ""),
                        "title": str(target.get("title") or ""),
                        "tab_ref": tab_ref(session_scope, target.get("id")),
                    }
                    for idx, target in enumerate(_direct_targets(cdp_port, timeout))
                ],
            }
        index, ref = selection_args(command_args)
        target_id = _direct_selection(cdp_port, timeout, session_scope, index, ref)
        cmd = SELECTED_TAB_COMMANDS[cmd]

    def handler(context: Any, _: Any) -> dict[str, Any]:
        selected_page = None
        if target_id is not None:
            assert cdp_port is not None and session_scope is not None
            selected_page = _direct_page(context, target_id)
            _direct_selection(cdp_port, timeout, session_scope, index, ref)
            if selected_page.is_closed():
                raise StaleTabError

        generation = command_args.get("generation")
        if generation is not None and (
            type(generation) is not int or not generation or generation != _direct_generation(context)
        ):
            raise StaleTabError
        if cmd in FRAME_COMMANDS:
            page = _page_for_index(context, command_args.get("tab", 0))
            return run_frame_command(page, cmd, command_args)
        if cmd == "tabs":
            pages = list(context.pages)
            rows = [
                {"index": index, "url": page.url, "title": _page_title(page)}
                for index, page in enumerate(pages)
            ]
            revision = _direct_generation(context)
            if pages != context.pages:
                raise StaleTabError
            return {
                "status": "ok",
                "tabs": rows,
                "tabs_generation": revision,
            }

        if cmd == "open_tab":
            url = command_args.get("url", "about:blank")
            if not isinstance(url, str):
                raise BrowserLaunchError("URL must be a string")
            validate_url(url)
            page = context.new_page()
            try:
                if url != "about:blank":
                    checked_goto(page, url, wait_until="domcontentloaded", timeout=15000)
                return {
                    "status": "ok",
                    "tab": {"index": len(context.pages) - 1, "url": page.url, "title": _page_title(page)},
                }
            except AccessRestricted:
                raise
            except Exception:
                page.close()
                raise

        if cmd == "close_tab":
            page = (
                selected_page
                if selected_page is not None
                else _page_for_index(context, command_args.get("index"))
            )
            page.close()
            return {"status": "ok", "remaining_tabs": len(context.pages)}

        if cmd in {"read_page", "read_page_wait", "navigate"}:
            validate_navigation_options(command_args, require_url=cmd == "navigate")
            page = (
                selected_page
                if selected_page is not None
                else _page_for_index(context, command_args.get("tab", 0))
            )
            navigate_and_wait(page, command_args, require_url=cmd == "navigate")
            if cmd == "navigate":
                return {"status": "ok", "url": page.url, "title": _page_title(page)}
            extracted = extract_page_markdown(page.content(), base_url=page.url)
            return {
                "status": "ok",
                "url": page.url,
                "title": extracted["title"] or _page_title(page),
                "content": extracted["content"],
                "links": extracted["links"],
            }

        if cmd == "eval":
            page = _page_for_index(context, command_args.get("tab", 0))
            script = command_args.get("script", "")
            if not isinstance(script, str) or not script:
                raise BrowserLaunchError("script expression must not be empty")
            session = context.new_cdp_session(page)
            try:
                evaluation = session.send(
                    "Runtime.evaluate",
                    {
                        "expression": (
                            "(async () => {"
                            "const timer = new Promise((_, reject) => {"
                            "setTimeout(() => reject(new Error('JavaScript evaluation timed out')), 10000);"
                            "});"
                            "return await Promise.race([Promise.resolve((0, eval)("
                            + json.dumps(script)
                            + ")), timer]);"
                            "})()"
                        ),
                        "awaitPromise": True,
                        "returnByValue": True,
                        "timeout": 10000,
                    },
                )
            finally:
                try:
                    session.detach()
                except Exception:
                    pass
            exception = evaluation.get("exceptionDetails")
            if isinstance(exception, dict):
                detail = exception.get("text") or "JavaScript evaluation failed"
                raise BrowserLaunchError(str(detail))
            remote = evaluation.get("result", {})
            if not isinstance(remote, dict):
                raise BrowserLaunchError("invalid JavaScript result")
            result = remote.get("value")
            if "unserializableValue" in remote:
                result = {"value": remote["unserializableValue"], "unserializable": True}
            return {"status": "ok", "result": result}

        if cmd == "cookies":
            urls = command_args.get("urls")
            if urls is not None:
                if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
                    raise BrowserLaunchError("cookie URLs must be a list of strings")
                for url in urls:
                    validate_cookie_url_filter(url)
            cookies = [] if urls == [] else context.cookies(urls) if urls else context.cookies()
            return {"status": "ok", "cookies": cookies}

        if cmd == "set_cookies":
            cookies = command_args.get("set_cookies")
            if not isinstance(cookies, list) or not all(isinstance(cookie, dict) for cookie in cookies):
                raise BrowserLaunchError("set_cookies must be a list of cookie objects")
            for cookie in cookies:
                if not str(cookie.get("name", "")).strip() or not isinstance(cookie.get("value"), str):
                    raise BrowserLaunchError("each cookie needs a non-empty name and a string value")
                if not cookie.get("domain") and not cookie.get("url"):
                    raise BrowserLaunchError(f"cookie '{cookie.get('name')}' needs a 'domain' or 'url'")
            context.add_cookies(cookies)
            return {"status": "ok", "added": len(cookies), "total_cookies": len(context.cookies())}

        if cmd == "delete_cookies":
            from .controller import _delete_cookies_live

            entries = command_args.get("delete_cookies")
            urls = command_args.get("urls")
            if entries is None and urls is None:
                raise BrowserLaunchError("delete_cookies needs entries or urls to delete")
            checked_entries: list[dict[str, Any]] = []
            if entries is not None:
                if not isinstance(entries, list) or not all(isinstance(c, dict) for c in entries):
                    raise BrowserLaunchError("delete_cookies must be a list of cookie objects")
                for cookie in entries:
                    if not str(cookie.get("name", "")).strip():
                        raise BrowserLaunchError("each cookie needs a non-empty name to delete")
                    if not cookie.get("domain") and not cookie.get("url"):
                        raise BrowserLaunchError(f"cookie '{cookie.get('name')}' needs a 'domain' or 'url'")
                    checked_entries.append(cookie)
            checked_urls: list[str] = []
            if urls is not None:
                if not isinstance(urls, list) or not all(isinstance(url, str) for url in urls):
                    raise BrowserLaunchError("cookie URLs must be a list of strings")
                for url in urls:
                    validate_cookie_url_filter(url)
                checked_urls = list(urls)
            deleted = _delete_cookies_live(context, checked_entries, checked_urls)
            return {
                "status": "ok",
                "deleted": deleted,
                "total_cookies": len(context.cookies()),
            }

        if cmd in {"snapshot", "interact", "interact_wait", "interact_dialog"}:
            from ..ax_snapshot import execute_snapshot_command

            page = _page_for_index(context, command_args.get("tab", 0))
            if cmd in {"interact_wait", "interact_dialog"}:
                return interact_and_wait(page, command_args)
            return execute_snapshot_command(page, cmd, command_args)

        if cmd in {"screenshot", "pdf"}:
            page = (
                selected_page
                if selected_page is not None
                else _page_for_index(context, command_args.get("tab", 0))
            )
            output = command_args.get("output", "")
            if not isinstance(output, str) or not output.strip():
                raise BrowserLaunchError("output path must be a non-empty string")
            output = output.strip()
            _capture_output_guard(output, data_dir)
            _navigate(page, command_args.get("url"), 20000)
            if cmd == "screenshot":
                page.screenshot(path=output, full_page=bool(command_args.get("full_page", False)))
            else:
                page.pdf(path=output)
            return {
                "status": "ok",
                "output": output,
                "url": page.url,
                "title": _page_title(page),
                "bytes": _capture_size(output),
            }

        raise BrowserLaunchError(f"unsupported direct-bridge command: {cmd}")

    if guarded:
        return _with_connection(cdp_port, handler, guarded=True)
    if cmd == "open_tab":
        return _with_connection(cdp_port, handler, create_page=False)
    if cmd in FRAME_COMMANDS | {"tabs", "navigate", "read_page_wait", "interact_wait", "interact_dialog"}:
        try:
            return _with_connection(cdp_port, handler, existing_tab=True)
        except InteractionError:
            raise
        except Exception:
            if cmd in {"interact_wait", "interact_dialog", "frame_interact"}:
                raise InteractionError(
                    "Interaction rejected before action dispatch; check the tab and browser connection.",
                    "pre_action",
                    False,
                ) from None
            raise
    return _with_connection(cdp_port, handler)
