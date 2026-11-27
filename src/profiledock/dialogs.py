from __future__ import annotations

from collections.abc import Callable
from typing import Any

DIALOG_OPTIONS = frozenset({"dialog_action", "dialog_prompt_text", "dialog_max_count"})
MAX_DIALOG_COUNT = 10
DIALOG_ERRORS = frozenset(
    {
        "limit_exceeded",
        "unsupported_type",
        "handling_failed",
        "deadline_exceeded",
        "cleanup_failed",
    }
)


def validate_dialog_options(args: dict[str, Any]) -> None:
    if not DIALOG_OPTIONS.intersection(args):
        return
    if args.get("dialog_action") not in ("accept", "dismiss"):
        raise ValueError("dialog_action must be accept or dismiss when dialog options are supplied")
    if "dialog_prompt_text" in args:
        text = args["dialog_prompt_text"]
        if args["dialog_action"] != "accept" or not isinstance(text, str) or len(text) > 4096:
            raise ValueError(
                "dialog_prompt_text requires accept and must be a string of at most 4096 characters"
            )
    count = args.get("dialog_max_count", 3)
    if type(count) is not int or not 1 <= count <= MAX_DIALOG_COUNT:
        raise ValueError(f"dialog_max_count must be an integer between 1 and {MAX_DIALOG_COUNT}")


def validate_dialog_report(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {"handled", "error", "pending", "page_closed"}:
        raise ValueError("invalid dialog report")
    entries, error = value["handled"], value["error"]
    if (
        not isinstance(entries, list)
        or len(entries) > MAX_DIALOG_COUNT
        or type(value["pending"]) is not bool
        or type(value["page_closed"]) is not bool
    ):
        raise ValueError("invalid dialog report")
    if error is not None and (not isinstance(error, str) or error not in DIALOG_ERRORS):
        raise ValueError("invalid dialog report")
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"type", "action", "status"}
            or entry["type"] not in ("alert", "confirm", "prompt", "beforeunload", "unknown")
            or entry["action"] not in ("accept", "dismiss")
            or entry["status"] not in ("handled", "failed")
        ):
            raise ValueError("invalid dialog report")
    return value


class DialogPolicy:
    def __init__(self, page: Any, args: dict[str, Any], remaining: Callable[[], float]) -> None:
        self.page = page
        self.args = args
        self.remaining = remaining
        self.entries: list[dict[str, str]] = []
        self.error: str | None = None
        self.pending = False
        self.page_closed = False
        self.active = True
        self._saw_beforeunload = False
        self.listener = self.handle

    def install(self) -> None:
        self.page.on("dialog", self.listener)

    def report(self) -> dict[str, Any]:
        return {
            "handled": [dict(entry) for entry in self.entries],
            "error": self.error,
            "pending": self.pending,
            "page_closed": self.page_closed,
        }

    def check(self) -> None:
        if self.error:
            raise ValueError("dialog policy failed")

    def _within_deadline(self) -> bool:
        try:
            self.remaining()
        except Exception:
            self.error = self.error or "deadline_exceeded"
            return False
        return True

    def dismiss(self, dialog: Any) -> bool:
        try:
            dialog.dismiss()
            return True
        except Exception:
            self.error = self.error or "handling_failed"
            self.pending = True
            return False

    def handle(self, dialog: Any) -> None:
        kind = dialog.type
        first_beforeunload = kind == "beforeunload" and not self._saw_beforeunload
        if kind == "beforeunload":
            self._saw_beforeunload = True
        if self.pending:
            return
        if not self.active:
            self.dismiss(dialog)
            return
        expired = not self._within_deadline()
        supported = kind in ("alert", "confirm", "prompt")
        if not supported:
            self.error = self.error or "unsupported_type"
        over_limit = len(self.entries) >= self.args.get("dialog_max_count", 3)
        if over_limit:
            self.error = self.error or "limit_exceeded"
        if self.error:
            entry = None
            if not over_limit:
                entry = {
                    "type": kind if supported or kind == "beforeunload" else "unknown",
                    "action": "dismiss",
                    "status": "failed",
                }
                self.entries.append(entry)
            if (
                expired
                or (over_limit and not first_beforeunload)
                or (kind == "beforeunload" and not first_beforeunload)
            ):
                self.pending = True
                return
            dismissed = self.dismiss(dialog)
            if entry is not None and dismissed:
                entry["status"] = "handled"
            return
        entry = {"type": kind, "action": self.args["dialog_action"], "status": "failed"}
        self.entries.append(entry)
        try:
            if entry["action"] == "accept":
                if kind == "prompt":
                    text = self.args.get("dialog_prompt_text")
                    if text is None:
                        text = dialog.default_value
                    dialog.accept(prompt_text=text)
                else:
                    dialog.accept()
            else:
                dialog.dismiss()
        except Exception:
            self.error = self.error or "handling_failed"
            if entry["action"] == "accept" and self._within_deadline():
                self.dismiss(dialog)
            else:
                self.pending = True
        else:
            entry["status"] = "handled"
            self._within_deadline()

    def close(self) -> None:
        self.active = False
        cleanup_failed = False
        try:
            self.page.remove_listener("dialog", self.listener)
        except Exception:
            cleanup_failed = True
            self.error = self.error or "cleanup_failed"

        if not self.pending and not cleanup_failed:
            return
        try:
            self.page_closed = self.page.is_closed()
            if not self.page_closed:
                # Forcing an iframe modal closed can crash Chromium and terminate unrelated tabs.
                unsafe_close = self._saw_beforeunload or (
                    self.pending
                    and any(
                        frame != self.page.main_frame and not frame.is_detached()
                        for frame in self.page.frames
                    )
                )
                if not unsafe_close:
                    self.page.close(run_before_unload=False)
                    self.page_closed = self.page.is_closed()
        except Exception:
            pass
        if self.page_closed:
            self.pending = False
        elif cleanup_failed:
            self.error = "cleanup_failed"
