from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from .process.errors import AccessRestricted
from .validation import validate_url

DEFAULT_WAIT_TIMEOUT_MS = 20_000
MAX_WAIT_TIMEOUT_MS = 25_000
WAIT_UNTIL = ("domcontentloaded", "load")


def validate_navigation_options(args: dict[str, Any], *, require_url: bool = False) -> None:
    url = args.get("url")
    if require_url and (not isinstance(url, str) or not url):
        raise ValueError("URL must be a non-empty string")
    if url is not None and not isinstance(url, str):
        raise ValueError("URL must be a string or null")
    if url:
        validate_url(url)
    if "wait_until" in args and args["wait_until"] not in WAIT_UNTIL:
        raise ValueError("wait_until must be domcontentloaded or load")
    timeout: int = args.get("timeout_ms", DEFAULT_WAIT_TIMEOUT_MS)
    if type(timeout) is not int or not 1 <= timeout <= MAX_WAIT_TIMEOUT_MS:
        raise ValueError(f"timeout_ms must be an integer between 1 and {MAX_WAIT_TIMEOUT_MS}")
    if "wait_for_selector" in args:
        selector = args["wait_for_selector"]
        if not isinstance(selector, str) or not selector.strip() or len(selector) > 8192 or "\0" in selector:
            raise ValueError("wait_for_selector must be a non-empty selector of at most 8192 characters")


def checked_goto(target: Any, url: str, *, wait_until: str, timeout: float) -> None:
    """Stop on explicit denial before waiting, extracting content or saving a capture."""
    response = target.goto(url, wait_until=wait_until, timeout=timeout)
    if response is None:
        return
    headers = getattr(response, "headers", {})
    if getattr(response, "status", None) in (403, 429, 451) or (
        isinstance(headers, dict) and headers.get("cf-mitigated") == "challenge"
    ):
        raise AccessRestricted()


def navigate_and_wait(
    page: Any,
    args: dict[str, Any],
    *,
    require_url: bool = False,
    deadline: float | None = None,
    invalidate_refs: Callable[[float], None] | None = None,
    navigate: Callable[[str, str], None] | None = None,
) -> None:
    validate_navigation_options(args, require_url=require_url)
    timeout: int = args.get("timeout_ms", DEFAULT_WAIT_TIMEOUT_MS)
    deadline = time.monotonic() + timeout / 1000 if deadline is None else deadline

    def remaining() -> float:
        milliseconds = (deadline - time.monotonic()) * 1000
        if milliseconds <= 0:
            raise ValueError(f"navigation/wait timed out after {timeout} ms")
        return milliseconds

    url = args.get("url")
    if url:
        from .ax_snapshot import invalidate_snapshot_refs

        if invalidate_refs is None:
            invalidate_snapshot_refs(page, remaining())
        else:
            invalidate_refs(remaining())
        wait_until = args.get("wait_until", "domcontentloaded")
        if navigate is None:
            checked_goto(page, url, wait_until=wait_until, timeout=remaining())
        else:
            navigate(url, wait_until)
    elif "wait_until" in args:
        page.wait_for_load_state(args["wait_until"], timeout=remaining())
    if "wait_for_selector" in args:
        page.locator(args["wait_for_selector"]).wait_for(state="visible", timeout=remaining())
