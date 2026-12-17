from __future__ import annotations

from typing import Any, ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, Static

from ..actions import ActionSpec


class ConfirmModal(ModalScreen[bool]):
    DEFAULT_CSS = """
    ConfirmModal {
        align: center middle;
        background: $background 60%;
    }
    #confirm-box {
        width: 64;
        max-width: 90%;
        height: auto;
        max-height: 80%;
        border: solid $error;
        background: $surface;
        padding: 1 2;
    }
    #confirm-box.tab-confirm {
        padding: 0 1;
    }
    #confirm-box.cookie-confirm {
        max-height: 100%;
    }
    #cookie-scope {
        height: auto;
        max-height: 4;
    }
    #cookie-scope #confirm-message {
        margin-bottom: 0;
    }
    #confirm-title {
        color: $error;
        text-style: bold;
        margin-bottom: 1;
    }
    #confirm-message {
        color: $text;
        margin-bottom: 1;
    }
    #confirm-input {
        border: none;
        background: $panel;
        height: 3;
        padding: 0 1;
    }
    #confirm-input:focus {
        border: none;
        background: $panel;
        padding: 0 1;
    }
    #confirm-hint {
        color: $text-muted;
    }
    #confirm-countdown {
        color: $accent;
        text-style: bold;
    }
    #confirm-buttons {
        height: auto;
        margin-top: 1;
        align-horizontal: center;
    }
    #confirm-buttons Button {
        margin: 0 1;
        min-width: 12;
    }
    """

    BINDINGS: ClassVar[list[Any]] = [
        ("escape", "cancel", "Cancel"),
        ("n", "cancel", "No"),
        ("y", "confirm", "Yes"),
        ("enter", "confirm", "Confirm"),
    ]

    def __init__(
        self,
        spec: ActionSpec,
        target: str,
        typed: bool = False,
        countdown: int = 10,
        *,
        prompt: str = "",
        prompt_title: str = "Discard unsaved changes?",
        prompt_action: str = "Discard",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._spec = spec
        self._target = target
        self._typed = typed
        self._remaining = countdown
        self._answered = False
        self._prompt = prompt
        self._prompt_title = prompt_title
        self._prompt_action = prompt_action

    def compose(self) -> ComposeResult:
        is_tab = self._spec.id == "close-tab"
        classes = "tab-confirm" if is_tab or self._prompt else ""
        if self._spec.id == "cookies":
            classes += " cookie-confirm"
        with Vertical(id="confirm-box", classes=classes):
            title = (
                self._prompt_title
                if self._prompt
                else "Close Tab?"
                if is_tab
                else f"Warning: profiledock {self._spec.label}"
            )
            yield Label(title, id="confirm-title")
            message: str | Text
            if is_tab:
                message = Text()
                for index, line in enumerate(self._target.splitlines()):
                    if index:
                        message.append("\n")
                    limited = Text(line)
                    limited.truncate(55, overflow="ellipsis")
                    message.append(limited)
            elif self._prompt:
                message = self._prompt
            elif self._typed:
                message = (
                    f"Delete profile '{self._target}' and all of its browser data permanently?\n"
                    f"This cannot be undone. Type the profile name to confirm:"
                )
            else:
                message = f"Run 'profiledock {self._spec.label}' on '{self._target}'?"
            content = Static(Text(message) if isinstance(message, str) else message, id="confirm-message")
            if self._spec.id == "cookies":
                yield VerticalScroll(content, id="cookie-scope")
            else:
                yield content
            if self._typed:
                yield Input(placeholder=self._target, id="confirm-input")
                yield Label("[Enter] confirm  ·  [Esc] cancel", id="confirm-hint")
            else:
                yield Label("", id="confirm-countdown")
                yield Label("[Y] confirm  ·  [N/Esc] cancel", id="confirm-hint")
            with Horizontal(id="confirm-buttons"):
                yield Button("Cancel", variant="default", id="confirm-cancel")
                yield Button(
                    self._prompt_action if self._prompt else "Confirm", variant="error", id="confirm-ok"
                )

    def on_mount(self) -> None:
        if self._typed:
            self.query_one("#confirm-input", Input).focus()
        else:
            self._update_countdown()
            self.set_interval(1, self._tick)

    def _update_countdown(self) -> None:
        self.query_one("#confirm-countdown", Label).update(
            Text(f"auto-cancel in {self._remaining}s", style="bold")
        )

    def _tick(self) -> None:
        self._remaining -= 1
        if self._remaining <= 0:
            self.action_cancel()
            return
        self._update_countdown()

    def action_cancel(self) -> None:
        if not self._answered:
            self._answered = True
            self.dismiss(False)

    def action_confirm(self) -> None:
        if self._answered:
            return
        if self._typed:
            typed_value = self.query_one("#confirm-input", Input).value.strip()
            if typed_value != self._target:
                mismatch = f"'{typed_value or '(empty)'}' does not match '{self._target}' — type it exactly"
                if self._spec.id == "cookies":
                    mismatch = "Type DELETE ALL exactly to confirm."
                self.query_one("#confirm-hint", Label).update(Text(mismatch, style="bold red"))
                return
        self._answered = True
        self.dismiss(True)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.action_confirm()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "confirm-ok":
            self.action_confirm()
        elif event.button.id == "confirm-cancel":
            self.action_cancel()

    @property
    def target(self) -> str:
        return self._target

    @property
    def requires_typed_confirmation(self) -> bool:
        return self._typed

    @property
    def remaining_seconds(self) -> int | None:
        return None if self._typed else self._remaining
