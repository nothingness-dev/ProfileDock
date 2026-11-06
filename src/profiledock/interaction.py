from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlsplit

from .navigation import DEFAULT_WAIT_TIMEOUT_MS, validate_navigation_options
from .process.errors import BrowserLaunchError

INTERACTION_WAIT_OPTIONS = frozenset({"expected_url", "wait_for_selector", "timeout_ms"})


class InteractionError(BrowserLaunchError):
    def __init__(self, message: str, phase: str, action_attempted: bool | None) -> None:
        super().__init__(message)
        self.phase = phase
        self.action_attempted = action_attempted

    def to_result(self) -> dict[str, Any]:
        return {
            "status": "error",
            "message": str(self),
            "phase": self.phase,
            "action_attempted": self.action_attempted,
        }


def validate_interaction_options(args: dict[str, Any]) -> None:
    action, ref, value = args.get("action"), args.get("ref"), args.get("value")
    if not isinstance(action, str) or action not in {"click", "fill", "press", "select"}:
        raise ValueError("unsupported interaction action")
    if not isinstance(ref, str) or re.fullmatch(r"@e[1-9][0-9]*", ref) is None:
        raise ValueError("ref must be a snapshot @eN reference")
    if action in {"fill", "select"} and not isinstance(value, str):
        raise ValueError(f"{action} requires a string value")
    if action == "press" and value is not None and (not isinstance(value, str) or not value):
        raise ValueError("press requires a non-empty string value")
    validate_navigation_options(
        {key: args[key] for key in ("timeout_ms", "wait_for_selector") if key in args}
    )
    if "expected_url" in args:
        url = args["expected_url"]
        try:
            if not isinstance(url, str) or not url or url != url.strip():
                raise ValueError
            if len(url) > 8192 or any(ord(c) < 33 for c in url):
                raise ValueError
            parsed = urlsplit(url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError
            _ = parsed.port
        except (ValueError, TypeError):
            raise ValueError("expected_url must be an exact absolute HTTP(S) URL") from None


def interact_and_wait(page: Any, args: dict[str, Any]) -> dict[str, Any]:
    from .ax_snapshot import _REGISTRY

    try:
        validate_interaction_options(args)
    except ValueError:
        raise InteractionError(
            "Interaction rejected before action dispatch: invalid arguments.", "pre_action", False
        ) from None
    timeout: int = args.get("timeout_ms", DEFAULT_WAIT_TIMEOUT_MS)
    deadline = time.monotonic() + timeout / 1000
    phase = "pre_action"
    attempted = False
    handle = None

    def remaining() -> float:
        budget = (deadline - time.monotonic()) * 1000
        if budget <= 0:
            raise TimeoutError
        return budget

    try:
        selector = None
        if "wait_for_selector" in args:
            selector = page.locator(args["wait_for_selector"])
            if selector.count() > 1:
                raise ValueError("ambiguous selector")
        handle = page.wait_for_function(
            "([key, ref]) => { const registry = globalThis[Symbol.for(key)];"
            " const node = registry?.url === location.href ? registry.get(ref) : null;"
            " return node?.isConnected ? node : 'stale'; }",
            arg=[_REGISTRY, args["ref"]],
            polling=25,
            timeout=remaining(),
        )
        target = handle.as_element()
        if target is None:
            raise ValueError("unknown or stale snapshot ref; request a new snapshot")
        action, value = args["action"], args.get("value")
        budget = remaining()
        phase, attempted = "action", True
        if action == "click":
            target.click(timeout=budget, no_wait_after=True)
        elif action == "fill":
            target.fill(value, timeout=budget)
        elif action == "press":
            target.press("Enter" if value is None else value, timeout=budget, no_wait_after=True)
        else:
            target.select_option(value, timeout=budget)
        phase = "wait"
        if "expected_url" in args:
            page.wait_for_url(
                lambda url: url == args["expected_url"], wait_until="commit", timeout=remaining()
            )
        if selector is not None:
            selector.wait_for(state="visible", timeout=remaining())
        remaining()
        return {
            "status": "ok",
            "action": action,
            "ref": args["ref"],
            "phase": "completed",
            "action_attempted": True,
        }
    except Exception as exc:
        if phase == "pre_action":
            detail = "Interaction rejected before action dispatch."
            if isinstance(exc, ValueError) and "stale snapshot ref" in str(exc):
                detail += " Unknown or stale snapshot ref; request a new snapshot."
        elif phase == "action":
            detail = (
                "Interaction failed during action execution; it may already have taken effect. "
                "Do not automatically retry."
            )
        else:
            detail = (
                "Interaction outcome wait failed or timed out; the action was attempted "
                "and may already have taken effect. Do not automatically retry."
            )
        raise InteractionError(detail, phase, attempted) from None
    finally:
        if handle is not None:
            try:
                handle.dispose()
            except Exception:
                pass
