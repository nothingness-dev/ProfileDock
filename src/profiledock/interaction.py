from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from .dialogs import DIALOG_OPTIONS, DialogPolicy, validate_dialog_options
from .frames import validate_frame_id
from .navigation import DEFAULT_WAIT_TIMEOUT_MS, validate_navigation_options
from .process.errors import BrowserLaunchError

INTERACTION_WAIT_OPTIONS = frozenset({"expected_url", "wait_for_selector", "timeout_ms"})
INTERACTION_OPTIONS = INTERACTION_WAIT_OPTIONS | DIALOG_OPTIONS


class InteractionError(BrowserLaunchError):
    def __init__(
        self,
        message: str,
        phase: str,
        action_attempted: bool | None,
        dialog_report: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.phase = phase
        self.action_attempted = action_attempted
        self.dialog_report = dialog_report

    def to_result(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "status": "error",
            "message": str(self),
            "phase": self.phase,
            "action_attempted": self.action_attempted,
        }
        if self.dialog_report is not None:
            result["dialog_report"] = self.dialog_report
        return result


def validate_dialog_command(command: str, args: dict[str, Any]) -> None:
    try:
        if command == "interact_dialog":
            if "dialog_action" not in args:
                raise ValueError("dialog_action is required")
            validate_dialog_options(args)
        elif command == "frame_interact":
            validate_dialog_options(args)
        elif command in {"interact", "interact_wait"} and DIALOG_OPTIONS.intersection(args):
            raise ValueError("dialog options require the dialog command")
    except ValueError:
        raise InteractionError(
            "Interaction rejected before action dispatch: invalid dialog command or options.",
            "pre_action",
            False,
        ) from None


def validate_interaction_options(args: dict[str, Any]) -> None:
    validate_dialog_options(args)
    action, ref, value = args.get("action"), args.get("ref"), args.get("value")
    if not isinstance(action, str) or action not in {"click", "fill", "press", "select"}:
        raise ValueError("unsupported interaction action")
    if "frame_id" in args:
        validate_frame_id(args["frame_id"])
    pattern = r"@f[0-9a-f]{32}e[1-9][0-9]{0,2}" if "frame_id" in args else r"@e[1-9][0-9]*"
    if not isinstance(ref, str) or re.fullmatch(pattern, ref) is None:
        if "frame_id" in args:
            raise ValueError("ref must be a scoped reference from the selected frame's snapshot")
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


def interact_and_wait(
    page: Any,
    args: dict[str, Any],
    *,
    deadline: float | None = None,
    owner_page: Any = None,
    check_target: Callable[[], None] | None = None,
) -> dict[str, Any]:
    from .ax_snapshot import _REGISTRY

    try:
        validate_interaction_options(args)
    except ValueError:
        raise InteractionError(
            "Interaction rejected before action dispatch: invalid arguments.", "pre_action", False
        ) from None
    timeout: int = args.get("timeout_ms", DEFAULT_WAIT_TIMEOUT_MS)
    deadline = time.monotonic() + timeout / 1000 if deadline is None else deadline
    phase = "pre_action"
    attempted = False
    handle = None
    policy = None
    failure = None
    result = {}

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
            "([key, ref, frameId]) => { const registry = globalThis[Symbol.for(key)];"
            " const matches = !frameId || (registry?.frame_id === frameId &&"
            " registry.root === document.documentElement);"
            " const node = matches && registry?.url === location.href ? registry.get(ref) : null;"
            " return node?.isConnected && (!frameId || (node.nodeType === 1 &&"
            " node.ownerDocument === document)) ? node : 'stale'; }",
            arg=[_REGISTRY, args["ref"], args.get("frame_id")],
            polling=25,
            timeout=remaining(),
        )
        target = handle.as_element()
        if target is None:
            raise ValueError("unknown or stale snapshot ref; request a new snapshot")
        if check_target is not None:
            check_target()
        action, value = args["action"], args.get("value")
        if "dialog_action" in args:
            policy = DialogPolicy(owner_page if owner_page is not None else page, args, remaining)
            policy.install()
            policy.check()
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
        if policy is not None:
            policy.check()
        phase = "wait"
        if "expected_url" in args:
            page.wait_for_url(
                lambda url: url == args["expected_url"], wait_until="commit", timeout=remaining()
            )
        if selector is not None:
            selector.wait_for(state="visible", timeout=remaining())
        remaining()
        if policy is not None:
            policy.check()
        result = {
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
        failure = InteractionError(detail, phase, attempted)
    finally:
        if policy is not None:
            policy.close()
        if handle is not None:
            try:
                handle.dispose()
            except Exception:
                pass

    if policy is not None:
        report = policy.report()
        if report["error"] is not None:
            detail = (
                "Dialog policy failed; the action may already have taken effect. Do not automatically retry."
                if attempted
                else "Dialog policy failed before action dispatch."
            )
            if report["page_closed"]:
                detail += " The affected tab is closed."
            if report["pending"]:
                detail += " A dialog may remain open; dismiss it manually."
            if report["error"] == "cleanup_failed" and not report["page_closed"]:
                detail += " Listener cleanup could not be confirmed; close and relaunch the profile."
            failure = InteractionError(detail, phase, attempted, report)
        elif failure is not None:
            failure.dialog_report = report
        else:
            result["dialog_report"] = report
    if failure is not None:
        raise failure from None
    return result
