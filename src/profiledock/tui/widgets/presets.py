from __future__ import annotations

from collections.abc import Callable
from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Input, Label, Static, TextArea

from ...data_root import DataPaths
from .. import presets
from ..actions import ACTIONS_BY_ID
from ..backend import ProfileRow
from ..workers import BackgroundJobs
from .forms import ProfilePicker
from .overlays import ConfirmModal

_FIELDS = (
    ("tabs", "Default tabs"),
    ("browser", "Browser"),
    ("width", "Window width"),
    ("height", "Window height"),
    ("urls", "Startup URLs"),
    ("engine", "Preset engine · direct / manual / playwright"),
    ("proxy", "Proxy"),
    ("user_agent", "User-Agent"),
    ("locale", "Locale"),
    ("timezone", "Timezone"),
)


class LaunchPresetEditor(Vertical):
    DEFAULT_CSS = """
    LaunchPresetEditor {
        height: 1fr;
    }
    #preset-form {
        height: 1fr;
        padding: 0 2;
    }
    #preset-status {
        height: auto;
        padding: 0 2;
        color: $accent;
    }
    #preset-status.error {
        color: $error;
    }
    #preset-fields {
        height: auto;
    }
    #preset-fields Label {
        height: auto;
        margin-top: 1;
    }
    #preset-fields Input {
        height: 3;
        border: solid $pd-border;
        background: $panel;
        padding: 0 1;
    }
    #preset-fields Input:focus, #preset-urls:focus {
        border: solid $primary;
    }
    #preset-urls {
        height: 5;
        border: solid $pd-border;
    }
    #preset-actions {
        height: auto;
        margin-top: 1;
    }
    #preset-actions Button {
        width: 1fr;
        min-width: 0;
        padding: 0;
    }
    .preset-hint {
        color: $text-muted;
        height: auto;
    }
    """

    class Cancelled(Message):
        pass

    class Saved(Message):
        pass

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._paths: DataPaths | None = None
        self._profile_id = ""
        self._statuses: dict[str, tuple[str, int | None]] = {}
        self._baseline: presets.LaunchPreset | None = None
        self._request = 0
        self._jobs = BackgroundJobs(self)
        self._loading = False
        self._saving = False
        self._needs_reload = False
        self._confirming = False
        self._editor_cancelled = True

    def compose(self) -> ComposeResult:
        yield Static("", id="preset-status", markup=False)
        with VerticalScroll(id="preset-form"):
            yield Label("Profile")
            yield ProfilePicker([], allow_all=False, id="preset-profile")
            yield Static("Saved settings apply to future launches.", classes="preset-hint")
            yield Static("", id="preset-engine", classes="preset-hint", markup=False)
            with Vertical(id="preset-fields", disabled=True):
                for name, label in _FIELDS:
                    if name == "engine":
                        yield Static(
                            "Below: blank keeps saved values. Enter - to clear one.", classes="preset-hint"
                        )
                    yield Label(label, id=f"preset-label-{name}", markup=False)
                    if name == "urls":
                        yield Static("One URL per line.", classes="preset-hint")
                        yield TextArea(id="preset-urls")
                    else:
                        placeholder = "Alias or executable path" if name == "browser" else "Inherit"
                        if name in {"engine", "proxy", "user_agent", "locale", "timezone"}:
                            placeholder = "Keep saved · - clears"
                        yield Input(
                            placeholder=placeholder,
                            password=name == "proxy",
                            id="preset-engine-input" if name == "engine" else f"preset-{name}",
                        )
            yield Static("", id="preset-launch-note", markup=False)
            yield Static(presets.PRESET_SAVE_NOTICE, classes="preset-hint")
            with Horizontal(id="preset-actions"):
                yield Button("Save", id="preset-save", variant="primary", disabled=True)
                yield Button("Reload", id="preset-reload")
                yield Button("Cancel", id="preset-cancel")

    def open(self, paths: DataPaths | None, rows: list[ProfileRow], profile_id: str) -> None:
        self._paths = paths
        self._statuses = {row.profile_id: (row.status, row.pid) for row in rows}
        self._editor_cancelled = False
        self.query_one("#preset-profile Input", Input).focus()
        self._load(profile_id)

    def _input(self, name: str) -> Input:
        return self.query_one("#preset-engine-input" if name == "engine" else f"#preset-{name}", Input)

    def _values(self) -> presets.PresetDraft:
        fields = {name: self._input(name).value.strip() for name, _ in _FIELDS if name != "urls"}
        return presets.PresetDraft(**fields, urls=self.query_one("#preset-urls", TextArea).text)

    def _show_values(self, preset: presets.LaunchPreset) -> None:
        self._baseline = preset
        for name, _ in _FIELDS:
            if name != "urls":
                self._input(name).value = getattr(preset.draft, name)
        self.query_one("#preset-urls", TextArea).load_text(preset.draft.urls)
        self.query_one("#preset-engine", Static).update(f"Launch engine {preset.engine or 'unresolved'}")
        notice = self.query_one("#preset-launch-note", Static)
        notice.update(preset.launch_note)
        notice.display = bool(preset.launch_note)
        self._label_values()

    def _label_values(self) -> None:
        if self._baseline is None:
            return
        draft = self._values()
        baseline = self._baseline
        effective = baseline.inherited_engine if draft.engine == "-" else draft.engine or baseline.engine
        self.query_one("#preset-engine", Static).update(
            f"Saved engine {baseline.preset_engine or 'inherit'} · Launch engine {effective or 'unresolved'}"
        )
        for name, label in _FIELDS:
            value = getattr(draft, name)
            state = "saved" if value or name in baseline.saved else "inherited"
            if name == "urls" and baseline.hidden_urls:
                state = "saved, hidden"
            if value != getattr(self._baseline.draft, name):
                state = "clear" if value == "-" and name in baseline.saved else "unsaved"
            self.query_one(f"#preset-label-{name}", Label).update(f"{label} ({state})")

    def _status(self, message: str, *, error: bool = False) -> None:
        status = self.query_one("#preset-status", Static)
        status.update(message)
        status.set_class(error, "error")
        status.display = bool(message)

    def _update_controls(self) -> None:
        self.query_one("#preset-profile", ProfilePicker).disabled = self._saving
        unavailable = self._baseline is None or self._loading or self._saving
        self.query_one("#preset-fields", Vertical).disabled = unavailable
        self.query_one("#preset-save", Button).disabled = unavailable or self._needs_reload
        self.query_one("#preset-reload", Button).disabled = self._saving or self._paths is None
        self.query_one("#preset-cancel", Button).disabled = self._saving

    def _run_request(
        self,
        request: int,
        operation: Callable[[], presets.PresetResult],
        deliver: Callable[[presets.PresetResult], None],
    ) -> None:
        paths = self._paths
        app = self.app

        def run() -> presets.PresetResult | None:
            if request != self._request or paths is not getattr(app, "_paths", None):
                return None
            return operation()

        def finish(result: presets.PresetResult | None) -> None:
            if request != self._request:
                return
            if paths is not getattr(app, "_paths", None):
                self._loading = self._saving = False
                self._needs_reload = True
                self._status("Data root changed. Reopen the editor.", error=True)
                self._update_controls()
                return
            if result is None:
                result = presets.PresetResult(
                    message="Could not verify the operation. Reload to check the saved values.",
                    category="storage_error",
                )
            deliver(result)

        self._jobs.submit("launch-preset", run, finish)

    def _load(self, profile_id: str) -> None:
        paths = self._paths
        if paths is None or paths != getattr(self.app, "_paths", None):
            self._status("Data root unavailable. Reopen the editor.", error=True)
            self._update_controls()
            return
        self._profile_id = profile_id
        self._request += 1
        self._loading = True
        self._status("Loading launch preset…")
        self.query_one("#preset-profile", ProfilePicker).set_selection(profile_id)
        self._update_controls()
        self._run_request(self._request, lambda: presets.load_preset(paths, profile_id), self._loaded)

    def _loaded(self, result: presets.PresetResult) -> None:
        self._loading = False
        self._needs_reload = result.preset is None
        if result.preset is not None:
            self._show_values(result.preset)
        if self._baseline is not None:
            self._profile_id = self._baseline.profile_id
        rows = None
        if result.profiles is not None:
            rows = [
                ProfileRow(profile, *self._statuses.get(profile.id, ("unknown", None)))
                for profile in result.profiles
            ]
        self.query_one("#preset-profile", ProfilePicker).set_selection(self._profile_id, rows=rows)
        self._status(result.message, error=bool(result.category))
        self._update_controls()

    def _confirm_load(self, profile_id: str, prompt: str) -> None:
        if self._editor_cancelled or self._saving or self._confirming:
            return
        if self._baseline is None or self._baseline.draft == self._values():
            self._load(profile_id)
            return
        self._confirming = True

        def confirmed(discard: bool | None) -> None:
            self._confirming = False
            if discard and not self._editor_cancelled:
                self._load(profile_id)

        self.app.push_screen(ConfirmModal(ACTIONS_BY_ID["launch-preset"], "", prompt=prompt), confirmed)

    def _save(self) -> None:
        baseline, paths = self._baseline, self._paths
        if paths != getattr(self.app, "_paths", None):
            self._status("Data root changed. Reopen the editor.", error=True)
            return
        if (
            self._editor_cancelled
            or self._loading
            or self._saving
            or self._confirming
            or self._needs_reload
            or baseline is None
            or paths is None
            or self.query_one("#preset-profile", ProfilePicker).visible_value != baseline.profile_id
        ):
            return
        draft = self._values()
        self._request += 1
        self._saving = True
        self._status("Saving launch preset…")
        self._update_controls()
        self._run_request(self._request, lambda: presets.save_preset(paths, baseline, draft), self._saved)

    def _saved(self, result: presets.PresetResult) -> None:
        self._saving = False
        if result.preset is not None:
            changed = self._baseline is not None and result.preset.revision != self._baseline.revision
            self._show_values(result.preset)
            if changed:
                self.post_message(self.Saved())
        self._needs_reload = result.category in ("conflict", "not_found")
        self._status(result.message, error=bool(result.category))
        self._update_controls()

    def cancel(self) -> None:
        if not self._saving and not self._confirming and not self._editor_cancelled:
            self._editor_cancelled = True
            self._jobs.discard("launch-preset")
            self._request += 1
            self._baseline = None
            self._loading = False
            self._needs_reload = False
            self.query_one("#preset-profile Input", Input).value = ""
            self.query_one("#preset-profile", ProfilePicker).set_selection("", rows=[])
            for name, label in _FIELDS:
                self.query_one(f"#preset-label-{name}", Label).update(label)
                if name != "urls":
                    self._input(name).value = ""
            self.query_one("#preset-urls", TextArea).load_text("")
            self.query_one("#preset-engine", Static).update("")
            self.query_one("#preset-launch-note", Static).display = False
            self.post_message(self.Cancelled())

    def on_profile_picker_changed(self, event: ProfilePicker.Changed) -> None:
        event.stop()
        if event.picker.value == event.value and event.value != self._profile_id:
            event.picker.set_selection(self._profile_id)
            self._confirm_load(event.value, "Switch profiles and discard the draft?")

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._label_values()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        event.stop()
        self._label_values()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.screen.focus_next()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "preset-save":
            self._save()
        elif event.button.id == "preset-reload":
            self._confirm_load(self._profile_id, "Reload the saved preset and discard the draft?")
        elif event.button.id == "preset-cancel":
            self.cancel()
