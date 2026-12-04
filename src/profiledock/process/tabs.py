from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard

from .errors import BrowserLaunchError

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page

SELECTABLE_TABS = "selectable_tabs"
READ_SELECTED_TAB = "read_selected_tab"
SCREENSHOT_SELECTED_TAB = "screenshot_selected_tab"
CLOSE_SELECTED_TAB = "close_selected_tab"
SELECTED_TAB_COMMANDS = {
    READ_SELECTED_TAB: "read_page",
    SCREENSHOT_SELECTED_TAB: "screenshot",
    CLOSE_SELECTED_TAB: "close_tab",
}
TAB_COMMANDS = frozenset({SELECTABLE_TABS, *SELECTED_TAB_COMMANDS})

TAB_LIST_FAILED = "Could not read the open tabs. Check the browser and refresh."
TAB_ACTION_FAILED = "Could not complete the tab action. Check the browser and any output before retrying."
TAB_RELAUNCH = "This browser session does not support tab selection. Close and relaunch the profile."
TAB_SESSION_UNVERIFIED = "Could not verify this profile's browser session. Check the active data root."
_TAB_REF = re.compile(r"[0-9a-f]{64}")


class TabCommandError(BrowserLaunchError):
    pass


class StaleTabError(TabCommandError):
    def __init__(self) -> None:
        super().__init__("The selected tab changed or closed. Choose a tab again.", "stale_tab")


def valid_tab_ref(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _TAB_REF.fullmatch(value) is not None


def selection_args(args: dict[str, Any]) -> tuple[int, str]:
    index, ref = args.get("tab"), args.get("tab_ref")
    if type(index) is not int or index < 0 or not valid_tab_ref(ref):
        raise ValueError("A valid tab selection is required.")
    return index, ref


def tab_scope(*identity: str | int | float) -> str:
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def playwright_tab_scope(data_dir: str, token: str) -> str:
    return tab_scope("playwright", str(Path(data_dir).resolve()), token)


def cdp_target_info(context: BrowserContext, page: Page) -> dict[str, Any] | None:
    session = context.new_cdp_session(page)
    try:
        info = session.send("Target.getTargetInfo").get("targetInfo")
        return info if isinstance(info, dict) else None
    finally:
        try:
            session.detach()
        except Exception:
            pass


def tab_ref(scope: str, target_id: object) -> str:
    if not isinstance(target_id, str) or not target_id:
        raise ValueError("Browser target unavailable.")
    return tab_scope(scope, target_id)


def selectable_tabs(context: BrowserContext, scope: str) -> list[dict[str, Any]]:
    pages = list(context.pages)
    tabs = []
    try:
        for index, page in enumerate(pages):
            info = cdp_target_info(context, page) or {}
            tabs.append(
                {
                    "index": index,
                    "url": page.url,
                    "title": str(info.get("title") or ""),
                    "tab_ref": tab_ref(scope, info.get("targetId")),
                }
            )
        if context.pages == pages:
            return tabs
    except Exception:
        pass
    raise TabCommandError(TAB_LIST_FAILED)


def verify_selected_tab(context: BrowserContext, scope: str, args: dict[str, Any]) -> Page:
    index, ref = selection_args(args)
    try:
        pages = context.pages
        if index < len(pages):
            page = pages[index]
            info = cdp_target_info(context, page) or {}
            actual = tab_ref(scope, info.get("targetId"))
            pages = context.pages
            if actual == ref and index < len(pages) and pages[index] is page and not page.is_closed():
                return page
    except Exception:
        pass
    raise StaleTabError
