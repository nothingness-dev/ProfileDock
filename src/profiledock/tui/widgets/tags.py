from __future__ import annotations

from collections.abc import Callable
from typing import Any

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Button, Input, Label, Static, TextArea

from ...data_root import DataPaths
from .. import tags
from ..actions import ACTIONS_BY_ID
from ..backend import ProfileRow
from ..workers import BackgroundJobs
from .forms import ProfilePicker
from .overlays import ConfirmModal


class TagEditor(Vertical):
    DEFAULT_CSS = """
    TagEditor { height: 1fr; }
    #tag-form { height: 1fr; padding: 0 1; }
    #tag-profile OptionList { height: 3; }
    #tag-values { height: 4; border: solid $pd-border; }
    #tag-values:focus { border: solid $primary; }
    #tag-status { height: auto; padding: 0 1; color: $accent; }
    #tag-status.error { color: $error; }
    #tag-notice { height: auto; color: $text-muted; }
    #tag-actions { height: auto; }
    #tag-actions Button { width: 1fr; min-width: 0; padding: 0; }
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
        self._baseline: tags.TagSnapshot | None = None
        self._request = 0
        self._jobs = BackgroundJobs(self)
        self._loading = False
        self._saving = False
        self._needs_reload = False
        self._confirming = False

    def compose(self) -> ComposeResult:
        yield Static("", id="tag-status", markup=False)
        with VerticalScroll(id="tag-form"):
            yield Label("Profile")
            yield ProfilePicker([], allow_all=False, id="tag-profile")
            yield Label("Tags (one per line)")
            yield TextArea(id="tag-values", disabled=True)
            yield Static(tags.TAG_SAVE_NOTICE, id="tag-notice", markup=False)
        with Horizontal(id="tag-actions"):
            yield Button("Save", id="tag-save", variant="primary", disabled=True)
            yield Button("Reload", id="tag-reload")
            yield Button("Cancel", id="tag-cancel")

    @property
    def _picker(self) -> ProfilePicker:
        return self.query_one("#tag-profile", ProfilePicker)

    @property
    def _values(self) -> TextArea:
        return self.query_one("#tag-values", TextArea)

    def open(self, paths: DataPaths | None, rows: list[ProfileRow], profile_id: str) -> None:
        self._paths = paths
        self._statuses = {row.profile_id: (row.status, row.pid) for row in rows}
        self._picker.set_selection(profile_id, rows=rows)
        self._picker.query_one(Input).focus()
        self._load(profile_id)

    def _status(self, message: str, *, error: bool = False) -> None:
        status = self.query_one("#tag-status", Static)
        status.update(message)
        status.set_class(error, "error")
        status.display = bool(message)

    def _update_controls(self) -> None:
        self._picker.disabled = self._saving
        unavailable = self._baseline is None or self._loading or self._saving
        self._values.disabled = unavailable
        self.query_one("#tag-save", Button).disabled = unavailable or self._needs_reload
        self.query_one("#tag-reload", Button).disabled = self._saving or self._paths is None
        self.query_one("#tag-cancel", Button).disabled = self._saving

    def _run_request(
        self,
        request: int,
        operation: Callable[[], tags.TagResult],
        deliver: Callable[[tags.TagResult], None],
    ) -> None:
        paths = self._paths
        app = self.app

        def run() -> tags.TagResult | None:
            if request != self._request or paths is not getattr(app, "_paths", None):
                return None
            return operation()

        def finish(result: tags.TagResult | None) -> None:
            if request != self._request:
                return
            if paths is not getattr(app, "_paths", None):
                self._loading = self._saving = False
                self._needs_reload = True
                self._status("Data root changed. Reopen the editor.", error=True)
                self._update_controls()
                return
            if result is None:
                result = tags.TagResult(
                    message="Could not verify the operation. Reload to check the saved values.",
                    category="storage_error",
                )
            deliver(result)

        self._jobs.submit("profile-tags", run, finish)

    def _load(self, profile_id: str) -> None:
        paths = self._paths
        if paths is None or paths != getattr(self.app, "_paths", None):
            self._status("Data root unavailable. Reopen the editor.", error=True)
            self._update_controls()
            return
        self._profile_id = profile_id
        self._request += 1
        self._loading = True
        self._status("Loading tags…")
        self._picker.set_selection(profile_id)
        self._update_controls()
        self._run_request(self._request, lambda: tags.load_tags(paths, profile_id), self._loaded)

    def _loaded(self, result: tags.TagResult) -> None:
        self._loading = False
        self._needs_reload = result.snapshot is None
        if result.snapshot is not None:
            self._show_tags(result.snapshot)
        if self._baseline is not None:
            self._profile_id = self._baseline.profile_id
        rows = None
        if result.profiles is not None:
            rows = [
                ProfileRow(profile, *self._statuses.get(profile.id, ("unknown", None)))
                for profile in result.profiles
            ]
        self._picker.set_selection(self._profile_id, rows=rows)
        self._status(result.message, error=bool(result.category))
        self._update_controls()

    def _show_tags(self, snapshot: tags.TagSnapshot) -> None:
        self._baseline = snapshot
        self._values.load_text("\n".join(snapshot.tags))

    def _confirm(self, modal: ConfirmModal, proceed: Callable[[], None]) -> None:
        self._confirming = True
        request = self._request

        def confirmed(accepted: bool | None) -> None:
            self._confirming = False
            if accepted and request == self._request:
                proceed()

        self.app.push_screen(modal, confirmed)

    def _request_load(self, profile_id: str, prompt: str) -> None:
        if self._saving or self._confirming:
            return
        baseline = self._baseline
        if baseline is None or "\n".join(baseline.tags) == self._values.text:
            self._load(profile_id)
            return
        self._confirm(
            ConfirmModal(ACTIONS_BY_ID["edit-tags"], "", prompt=prompt), lambda: self._load(profile_id)
        )

    def _save(self) -> None:
        baseline, paths = self._baseline, self._paths
        if paths != getattr(self.app, "_paths", None):
            self._status("Data root changed. Reopen the editor.", error=True)
            return
        if (
            baseline is None
            or paths is None
            or self._loading
            or self._saving
            or self._confirming
            or self._needs_reload
            or self._picker.visible_value != baseline.profile_id
        ):
            return
        draft = self._values.text

        def submit() -> None:
            if (
                paths != getattr(self.app, "_paths", None)
                or self._picker.visible_value != baseline.profile_id
                or self._values.text != draft
            ):
                return
            self._request += 1
            self._saving = True
            self._status("Saving tags…")
            self._update_controls()
            self._run_request(self._request, lambda: tags.save_tags(paths, baseline, draft), self._saved)

        if baseline.tags and not draft.strip():
            self._confirm(
                ConfirmModal(
                    ACTIONS_BY_ID["edit-tags"],
                    "",
                    prompt=f"Remove every tag from profile {baseline.profile_id}?",
                    prompt_title="Clear all tags?",
                    prompt_action="Clear",
                ),
                submit,
            )
        else:
            submit()

    def _saved(self, result: tags.TagResult) -> None:
        self._saving = False
        if result.snapshot is not None:
            self._show_tags(result.snapshot)
            self.post_message(self.Saved())
        self._needs_reload = result.category in ("conflict", "not_found")
        self._status(result.message, error=bool(result.category))
        self._update_controls()

    def cancel(self) -> None:
        if self._saving or self._confirming:
            return
        self._request += 1
        self._jobs.discard("profile-tags")
        self._paths = None
        self._baseline = None
        self._profile_id = ""
        self._loading = False
        self._needs_reload = False
        self._picker.query_one(Input).value = ""
        self._picker.set_selection("", rows=[])
        self._values.load_text("")
        self.post_message(self.Cancelled())

    def on_profile_picker_changed(self, event: ProfilePicker.Changed) -> None:
        event.stop()
        if event.picker.value == event.value and event.value != self._profile_id:
            event.picker.set_selection(self._profile_id)
            self._request_load(event.value, "Switch profiles and discard the draft?")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if event.button.id == "tag-save":
            self._save()
        elif event.button.id == "tag-reload":
            self._request_load(self._profile_id, "Reload the saved tags and discard the draft?")
        elif event.button.id == "tag-cancel":
            self.cancel()
