from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from rich.console import RenderableType
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widgets import Button, Input, Label

from ..data_root import DataPaths
from ..models import ProfileIdentity
from ..operation_plans import OperationPlan
from . import backend, tag_launch, theme
from .actions import (
    ACTIONS,
    ACTIONS_BY_ID,
    GROUP_TITLES,
    OPERATION_PREVIEW_ACTIONS,
    ActionSpec,
    profile_matches,
)
from .cookies import CookieDeletion, CookieScope
from .preview import command_preview
from .runtime import CONTROL_ACTIONS, control_blocker, session_report
from .widgets import (
    CommandDeck,
    CommandPreview,
    ConfirmModal,
    FooterBar,
    FormPanel,
    HeaderBar,
    OutputPane,
    ProfileRail,
    TelemetryCards,
    breadcrumb,
)
from .widgets.forms import TagPicker
from .widgets.presets import LaunchPresetEditor
from .widgets.tags import TagEditor
from .workers import ActionRequest, BackgroundJobs

MIN_WIDTH = 70
MIN_HEIGHT = 18

BROWSE_CHIPS = [
    ("↑↓", "Move"),
    ("Enter", "Run"),
    ("Tab", "Pane"),
    ("F3", "Profiles"),
    ("/", "Commands"),
    ("T", "Theme"),
    ("Q", "Quit"),
]
FORM_CHIPS = [("Tab", "Next Field"), ("Enter", "Submit"), ("Esc", "Back")]
OUTPUT_CHIPS = [("↑↓", "Scroll"), ("Esc", "Back"), ("Q", "Quit")]


class Mode:
    BROWSE = "browse"
    FORM = "form"
    PREVIEW = "preview"
    PRESET = "preset"
    TAGS = "tags"
    OUTPUT = "output"


@dataclass
class OperationReview:
    spec: ActionSpec
    values: dict[str, object] = field(repr=False)
    result: backend.ActionPreview | None = None


class ProfileDockApp(App[None]):
    TITLE = "ProfileDock"
    SUB_TITLE = "isolated persistent Chromium profiles"

    CSS = """
    Screen { background: $background; }

    #main { height: 1fr; margin: 0 1; }

    .panel {
        border: solid $pd-border;
        background: $surface;
    }
    .panel:focus-within {
        border: solid $primary;
    }

    #deck-panel {
        width: 35%;
        min-width: 30;
    }
    #deck-filter {
        display: none;
        height: 3;
        border: none;
        background: $panel;
        padding: 0 1;
        margin: 0 1 0 1;
    }
    #deck-filter:focus {
        border: none;
        background: $panel;
        padding: 0 1;
    }
    #deck { height: 1fr; }

    #inspector-panel {
        width: 1fr;
        margin-left: 1;
    }
    #inspect-pane { height: 1fr; }
    #profile-filter {
        display: none;
        height: 1;
        border: none;
        background: $panel;
        padding: 0 1;
    }
    #profile-filter:focus { border: none; background: $panel; }
    #rail {
        height: 45%;
        border-bottom: solid $pd-border;
    }
    #cards { height: 1fr; overflow-y: auto; }
    #preview {
        height: auto;
        border-top: solid $pd-border;
    }

    #form-pane, #preset-view, #tag-view, #output-view { display: none; height: 1fr; }
    #output-pane { height: 1fr; }
    #operation-preview-buttons {
        display: none;
        height: auto;
        padding: 0 1;
    }
    #operation-preview-buttons Button {
        width: 1fr;
        min-width: 0;
    }

    #too-small {
        display: none;
        width: 1fr;
        height: 1fr;
        content-align: center middle;
        color: $error;
        text-style: bold;
    }
    """

    BINDINGS: ClassVar[list[Any]] = [
        Binding("q", "quit_app", "Quit"),
        Binding("ctrl+c", "force_quit", "Quit", show=False, priority=True),
        Binding("escape", "step_back", "Back", show=False),
        Binding("t", "cycle_theme", "Theme", show=False),
        Binding("tab", "switch_pane", "Switch Pane", show=False),
        Binding("shift+tab", "switch_pane_back", "Switch Pane", show=False),
        Binding("/", "filter", "Filter", show=False),
        Binding("f3", "filter_profiles", "Filter Profiles", show=False),
        Binding("ctrl+o", "toggle_advanced", "Advanced", show=False),
        *[Binding(spec.hotkey, f"exec('{spec.id}')", spec.label, show=False) for spec in ACTIONS],
    ]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        theme.register_profiledock_themes(self)
        self.theme = theme.configured_theme()
        self._paths: DataPaths | None = None
        self._rows: list[backend.ProfileRow] = []
        self._browsers: list[backend.BrowserInfo] = []
        self._mode: str = Mode.BROWSE
        self._busy = False
        self._card_identity: ProfileIdentity | None = None
        self._pending: tuple[ActionSpec, dict[str, object], backend.ActionPreview | None] | None = None
        self._operation_review: OperationReview | None = None
        self._archive_check: FormPanel.Submitted | None = None
        self._last_spec: ActionSpec | None = None

        self._profiles_generation = 0
        self._jobs = BackgroundJobs(self)
        self._request: ActionRequest | None = None
        self._stopping = False
        self._refresh_failed = False
        self._loading_card: backend.ProfileRow | None = None
        self._card_paths: DataPaths | None = None
        self._cards_generation = 0
        self._tabs_generation = 0
        self._control_generation = 0

    def compose(self) -> ComposeResult:
        yield HeaderBar(id="app-header")
        with Horizontal(id="main"):
            with Vertical(id="deck-panel", classes="panel"):
                yield Input(placeholder="/ filter commands…", id="deck-filter")
                yield CommandDeck(id="deck")
            with Vertical(id="inspector-panel", classes="panel"):
                with Vertical(id="inspect-pane"):
                    yield Input(placeholder="Name, ID, or tag", id="profile-filter")
                    yield ProfileRail(id="rail")
                    yield TelemetryCards(id="cards")
                    yield CommandPreview(id="preview")
                yield FormPanel(id="form-pane")
                yield LaunchPresetEditor(id="preset-view")
                yield TagEditor(id="tag-view")
                with Vertical(id="output-view"):
                    yield OutputPane(id="output-pane")
                    with Horizontal(id="operation-preview-buttons"):
                        yield Button("Back", id="operation-preview-back")
                        yield Button("Continue", variant="primary", id="operation-preview-continue")
        yield FooterBar(id="app-footer")
        yield Label(
            f"Terminal too small for ProfileDock — resize to at least {MIN_WIDTH}x{MIN_HEIGHT}.",
            id="too-small",
        )

    def on_mount(self) -> None:
        self.query_one("#app-footer", FooterBar).set_theme_label(str(self.theme))
        self.query_one("#deck-panel", Vertical).border_title = "Command Deck"
        self.query_one("#inspector-panel", Vertical).border_title = "Inspector"
        self.query_one("#rail", ProfileRail).border_title = "Profiles"
        self._paths = self._resolve_paths()
        self.query_one("#deck", CommandDeck).focus()
        self._update_footer()
        self._check_size()
        self.refresh_profiles(with_sizes=True)
        self._prefetch_browsers()

        self._fast_poll = False
        self._poll_handle = self.set_interval(5.0, self._periodic_refresh)

    @staticmethod
    def _resolve_paths() -> DataPaths | None:
        try:
            from ..cli import selected_paths

            return selected_paths()
        except Exception:
            pass
        try:
            from ..data_root import resolve_data_root

            return resolve_data_root(prepare=True)
        except Exception:
            return None

    def _launch_worker(
        self,
        fn: Callable[[], Any],
        on_done: Callable[[Any], None],
        group: str,
    ) -> None:
        self._jobs.submit(group, fn, on_done)

    def refresh_profiles(self, with_sizes: bool = False) -> None:
        if self._paths is None or self._stopping:
            return
        paths = self._paths
        self._profiles_generation += 1
        generation = self._profiles_generation

        def deliver(rows: list[backend.ProfileRow] | None) -> None:
            if (
                generation != self._profiles_generation
                or paths is not self._paths
                or self._pending is not None
            ):
                return
            if rows is None:
                if not self._refresh_failed:
                    self.notify(
                        "Could not refresh profiles. Check the data root. Will retry.", severity="warning"
                    )
                self._refresh_failed = True
                return
            self._refresh_failed = False
            self._apply_rows(rows)

        self._launch_worker(
            lambda: backend.list_profile_rows(paths, with_sizes=with_sizes), deliver, group="profiles"
        )

    def _prefetch_browsers(self) -> None:
        paths = self._paths

        def deliver(browsers: list[backend.BrowserInfo] | None) -> None:
            if paths is self._paths and browsers is not None:
                self._apply_browsers(browsers)

        self._launch_worker(backend.detect_browsers, deliver, group="browsers")

    def _apply_browsers(self, browsers: list[backend.BrowserInfo]) -> None:
        self._browsers = browsers

    def _apply_rows(self, rows: list[backend.ProfileRow]) -> None:
        self._rows = rows
        if self._mode == Mode.FORM:
            self.query_one("#form-pane", FormPanel).check_profiles(rows)
            self._refresh_control()
        self._update_header()
        self._refresh_rail(refresh_cards=True)

    def _refresh_rail(self, *, refresh_cards: bool = False) -> None:
        rail = self.query_one("#rail", ProfileRail)
        current = rail.current_row
        query = self.query_one("#profile-filter", Input).value.strip()
        rail.set_rows(
            [row for row in self._rows if profile_matches(row.profile, query)],
            keep_id=current.profile_id if current is not None else None,
            filtering=bool(query),
        )
        if refresh_cards or current is None or rail.current_row != current:
            self._show_cards()

    def _periodic_refresh(self) -> None:
        if (
            self._stopping
            or self._busy
            or self._pending is not None
            or self._mode in (Mode.PREVIEW, Mode.PRESET, Mode.TAGS)
        ):
            return
        any_running = any(row.status in ("running", "starting", "closing") for row in self._rows)
        if any_running != self._fast_poll:
            self._fast_poll = any_running
            interval = 1.0 if any_running else 5.0
            self._poll_handle.stop()
            self._poll_handle = self.set_interval(interval, self._periodic_refresh)
        if not self._jobs.active("profiles"):
            self.refresh_profiles(with_sizes=False)

    def _update_header(self) -> None:
        header = self.query_one("#app-header", HeaderBar)
        running, storage = backend.storage_summary(self._rows)
        engines = [row.session_engine or backend.effective_engine(row.profile) for row in self._rows]
        engine = max(set(engines), key=engines.count) if engines else "auto"
        header.set_metrics(running, len(self._rows), storage, engine)

    def _show_cards(self) -> None:
        rail = self.query_one("#rail", ProfileRail)
        cards = self.query_one("#cards", TelemetryCards)
        row = rail.current_row
        if self._mode != Mode.BROWSE:
            return
        if row is None:
            self._loading_card = None
            self._jobs.discard("cards")
            self._card_identity = None
            self._cards_generation += 1
            if self.query_one("#profile-filter", Input).value.strip():
                cards.update("")
            else:
                cards.show_message("no profiles yet — press C to create one")
            return
        if self._loading_card == row and self._card_paths is self._paths:
            return
        if self._card_identity != row.profile.identity or self._card_paths is not self._paths:
            cards.show_message("Loading profile...")
        self._card_identity = row.profile.identity
        self._loading_card = row
        self._card_paths = self._paths
        self._render_cards(row)

    def _render_cards(self, row: backend.ProfileRow) -> None:
        if self._paths is None:
            return
        cards = self.query_one("#cards", TelemetryCards)
        paths = self._paths
        self._cards_generation += 1
        generation = self._cards_generation
        title = f"Profile: {row.name}"

        def deliver(entries: list[tuple[str, Text]] | None) -> None:
            if generation != self._cards_generation:
                return
            self._loading_card = None
            if paths is not self._paths or not cards.is_attached or self._mode != Mode.BROWSE:
                return
            current = self.query_one("#rail", ProfileRail).current_row
            if current is None or current != row:
                return
            if entries is None:
                cards.show_message("Could not read profile details. Refresh to try again.")
            else:
                cards.show_entries(title, row.profile.tags, entries)

        self._launch_worker(
            lambda: backend.profile_card(paths, row),
            deliver,
            group="cards",
        )

    def _set_mode(self, mode: str) -> None:
        if mode != Mode.BROWSE:
            self._cards_generation += 1
            self._loading_card = None
            self._jobs.discard("cards")
        if mode != Mode.FORM:
            self._tabs_generation += 1
            self._jobs.discard("tabs")
            self._control_generation += 1
            self._jobs.discard("control")
            self._jobs.discard("launch-tags")
        self._archive_check = None
        self._jobs.discard("archive-check")
        self._mode = mode
        inspect_pane = self.query_one("#inspect-pane", Vertical)
        form_pane = self.query_one("#form-pane", FormPanel)
        output_pane = self.query_one("#output-pane", OutputPane)
        inspect_pane.styles.display = "block" if mode == Mode.BROWSE else "none"
        form_pane.styles.display = "block" if mode == Mode.FORM else "none"
        self.query_one("#preset-view", Vertical).display = mode == Mode.PRESET
        self.query_one("#tag-view", TagEditor).display = mode == Mode.TAGS
        self.query_one("#output-view", Vertical).display = mode in (Mode.OUTPUT, Mode.PREVIEW)
        self.query_one("#operation-preview-buttons", Horizontal).display = mode == Mode.PREVIEW

        interactive = mode == Mode.BROWSE
        deck = self.query_one("#deck", CommandDeck)
        rail = self.query_one("#rail", ProfileRail)
        filt = self.query_one("#deck-filter", Input)
        if not interactive and filt.display:
            filt.value = ""
            filt.display = False
            deck.set_filter("")
        deck.disabled = not interactive
        rail.disabled = not interactive
        deck.reset_armed()
        rail.reset_armed()

        if mode == Mode.BROWSE:
            deck.focus()
            self._show_cards()
        elif mode == Mode.FORM:
            form_pane.focus_first()
        elif mode not in (Mode.PRESET, Mode.TAGS):
            output_pane.focus()
        self._update_footer()

    def _footer_args(self) -> tuple[list[str], list[tuple[str, str]]]:
        if self._mode == Mode.PRESET:
            return breadcrumb("Configuration", "Launch presets"), [("Tab", "Next Field"), ("Esc", "Cancel")]
        if self._mode == Mode.TAGS:
            return breadcrumb("Configuration", "Edit Tags"), [("Tab", "Next Field"), ("Esc", "Cancel")]
        if self._mode == Mode.FORM:
            form = self.query_one("#form-pane", FormPanel)
            spec = form.spec
            group_title = GROUP_TITLES[spec.group][2] if spec else ""
            chips = list(FORM_CHIPS)
            if form.has_advanced:
                label = "Hide Advanced" if form.advanced_visible else "Advanced"
                chips.append(("Ctrl+O", label))
            return breadcrumb(group_title, spec.label if spec else "form"), chips
        if self._mode == Mode.PREVIEW:
            label = self._last_spec.label if self._last_spec else ""
            return breadcrumb(label, "Dry run"), [("↑↓", "Scroll"), ("Tab", "Choose"), ("Esc", "Back")]
        if self._mode == Mode.OUTPUT:
            label = self._last_spec.label if self._last_spec else ""
            return breadcrumb(label, "Result"), OUTPUT_CHIPS
        spec = self.query_one("#deck", CommandDeck).current_spec
        group_title = GROUP_TITLES[spec.group][2] if spec else ""
        return breadcrumb(group_title, spec.label if spec else ""), BROWSE_CHIPS

    def _update_footer(self) -> None:
        crumbs, chips = self._footer_args()
        self.query_one("#app-footer", FooterBar).set_context(crumbs, chips)

    async def begin_action(self, spec: ActionSpec, preselect: str | None = None) -> None:
        if (
            self._stopping
            or self._busy
            or self._pending is not None
            or self._mode in (Mode.PREVIEW, Mode.PRESET, Mode.TAGS)
        ):
            return
        self._last_spec = spec
        if spec.instant:
            self._execute(spec, {})
            return
        selected = self.query_one("#rail", ProfileRail).current_row
        preselect_id = preselect or (selected.profile_id if selected is not None else "")
        if spec.id == "edit-tags":
            self._set_mode(Mode.TAGS)
            self.query_one("#tag-view", TagEditor).open(self._paths, self._rows, preselect_id)
            return
        if spec.id == "launch-preset":
            self._set_mode(Mode.PRESET)
            self.query_one("#preset-view", LaunchPresetEditor).open(self._paths, self._rows, preselect_id)
            return
        form = self.query_one("#form-pane", FormPanel)
        await form.set_context(
            spec,
            self._rows,
            self._browsers,
            preselect_profile=preselect_id,
            data_root=self._paths.root if self._paths is not None else None,
        )
        self._set_mode(Mode.FORM)
        self._refresh_control()
        self._request_tab_choices(form)
        if spec.id == "launch-tag":
            self._request_tag_choices(form)

    def on_form_panel_control_changed(self, event: FormPanel.ControlChanged) -> None:
        self._refresh_control()

    def _refresh_control(self) -> None:
        if self._mode != Mode.FORM or self._paths is None:
            return
        form = self.query_one("#form-pane", FormPanel)
        spec, context, paths = form.spec, form.context, self._paths
        if spec is None or spec.id not in CONTROL_ACTIONS:
            return
        self._control_generation += 1
        generation = self._control_generation
        selection = form.values().get("_selection")
        if not isinstance(selection, backend.ProfileSelection) or selection.root != paths.root:
            form.set_control_error("")
            return
        row = next((r for r in self._rows if r.profile.identity == selection.identity), None)
        if row is None:
            form.set_control_error("Profile changed. Reopen this form.")
            return

        def deliver(message: str | None) -> None:
            if (
                generation == self._control_generation
                and paths is self._paths
                and self._mode == Mode.FORM
                and form.is_attached
                and context is form.context
                and form.values().get("_selection") == selection
            ):
                form.set_control_error(
                    message if message is not None else "Cannot verify session. Check Doctor."
                )

        self._launch_worker(
            lambda: control_blocker(session_report(paths, row.profile), spec.id), deliver, group="control"
        )

    def _request_tag_choices(self, form: FormPanel) -> None:
        picker = form.query_one(TagPicker)
        paths = self._paths
        if paths is None:
            picker.show_tags((), "Data root unavailable.")
            return

        def deliver(listing: tuple[tuple[str, ...], str]) -> None:
            if self._mode == Mode.FORM and picker.is_attached and self._paths is paths:
                picker.show_tags(*(listing or ((), "Could not load tags. Reopen this form.")))

        self._launch_worker(lambda: tag_launch.list_tags(paths), deliver, group="launch-tags")

    def _request_tab_choices(self, form: FormPanel, *, stale: bool = False) -> None:
        picker = form.tab_picker
        if picker is None or self._mode != Mode.FORM or self._pending is not None:
            return
        profile_id = form.tab_profile_id
        self._tabs_generation += 1
        generation = self._tabs_generation
        picker.begin_refresh(profile_id, stale=stale)
        paths = self._paths
        selected = form.values().get("_selection")
        if (
            not profile_id
            or paths is None
            or form.data_root != paths.root
            or not isinstance(selected, backend.ProfileSelection)
        ):
            if profile_id or paths is None:
                picker.show_listing(backend.TabListing(message="Profile unavailable. Reopen this form."))
            return

        def deliver(listing: backend.TabListing) -> None:
            if (
                generation == self._tabs_generation
                and self._paths is paths
                and self._mode == Mode.FORM
                and picker.is_attached
                and form.tab_picker is picker
                and form.tab_profile_id == profile_id
                and self._pending is None
            ):
                picker.show_listing(
                    listing or backend.TabListing(message="Could not load tabs. Refresh to try again.")
                )

        self._launch_worker(
            lambda: backend.list_tab_choices(paths, profile_id, selected.identity),
            deliver,
            group="tabs",
        )

    def _execute(
        self, spec: ActionSpec, values: dict[str, object], batch: tag_launch.TagLaunchPlan | None = None
    ) -> None:
        if self._busy or self._stopping:
            return
        values = dict(values)
        self._last_spec = spec
        self._set_mode(Mode.OUTPUT)
        output = self.query_one("#output-pane", OutputPane)
        paths = self._paths
        if paths is None:
            output.set_result("", 1, Text("data root unavailable", style="bold red"), "storage_error")
            return
        output.set_busy(f"running profiledock {spec.label} …")
        preview = (
            command_preview(spec, values, paths.root)
            if spec.instant
            else self.query_one("#form-pane", FormPanel).preview_command(values)
        )

        request = ActionRequest(spec.id, values)
        self._request = request
        self._busy = True
        self._profiles_generation += 1
        self._jobs.discard("profiles")

        def progress(index: int, total: int) -> None:

            def update() -> None:
                if (
                    self._request is request
                    and self._paths is paths
                    and output.is_attached
                    and not self._stopping
                ):
                    output.set_busy(f"Checking launch {index} of {total}")

            self.call_later(update)

        def run() -> backend.ActionResult | None:
            if not request.start() or self._paths is not paths:
                return None
            if batch is not None:
                guard = tag_launch.BatchProgress(
                    progress, lambda: request.cancel_remaining or self._paths is not paths or self._stopping
                )
                return backend.run_tag_launch(paths, batch, guard)
            from ..process.channel import cancellation

            with cancellation(request.withdrawn):
                return backend.run_action(paths, spec.id, values)

        def deliver(result: backend.ActionResult | None) -> None:
            if self._request is not request:
                return
            self._request = None
            self._busy = False
            if not output.is_attached:
                return
            if self._mode != Mode.OUTPUT or self._paths is not paths:
                output.show_body(Text())
                self.notify(
                    "Context changed. Check the original profile before retrying.", severity="warning"
                )
                return
            if result is None:
                result = backend.ActionResult(
                    1,
                    Text("Outcome could not be verified. Check the profile before retrying."),
                    "internal_error",
                )
            hide = spec.id == "delete" or result.category in ("not_found", "conflict", "internal_error")
            try:
                self._apply_result(result, "" if hide else preview)
            except Exception as exc:
                self.log.error("Action result delivery failed", type(exc).__name__)
                output.show_body(Text("Could not display the result. Check the profile before retrying."))
                self.refresh_profiles()

        self._launch_worker(run, deliver, group="action")

    def _dismiss_action(self) -> bool:
        if self._request is None:
            return True
        if not self._request.dismiss():
            if self._request.cancel_remaining:
                self.notify("Stopping after the current launch. Waiting for results.", severity="warning")
            else:
                self.notify("Operation in progress. Wait for the result before leaving.", severity="warning")
            return False
        self._request = None
        self._busy = False
        self._jobs.discard("action")
        self.query_one("#output-pane", OutputPane).show_body(Text())
        return True

    def _apply_result(self, result: backend.ActionResult, preview: str) -> None:
        if result.category == "stale_tab" and self._mode == Mode.OUTPUT:
            form = self.query_one("#form-pane", FormPanel)
            if form.tab_picker is not None:
                self.query_one("#output-pane", OutputPane).show_body(Text())
                self._set_mode(Mode.FORM)
                self._request_tab_choices(form, stale=True)
                self.refresh_profiles()
                return
        output = self.query_one("#output-pane", OutputPane)
        output.set_result(preview, result.exit_code, result.body, result.category, result.hint)
        self.refresh_profiles(with_sizes=result.ok)
        crumbs, chips = self._footer_args()
        status = "ok" if result.ok else f"error: {result.category or 'failed'}"
        self.query_one("#app-footer", FooterBar).set_context(crumbs, chips, status=status)

    def _cancel_form(self) -> None:
        self._pending = None
        self.query_one("#form-pane", FormPanel).clear()
        self._set_mode(Mode.BROWSE)

    def _preview_operation(
        self,
        spec: ActionSpec,
        values: dict[str, object],
        approved: backend.ActionPreview | None = None,
    ) -> None:
        self._profiles_generation += 1
        self._jobs.discard("profiles")
        review = OperationReview(spec, dict(values))
        self._operation_review = review
        self._set_mode(Mode.PREVIEW)
        proceed = self.query_one("#operation-preview-continue", Button)
        proceed.label = {"backup": "Run Backup", "launch-tag": "Launch Batch"}.get(spec.id, "Continue")
        proceed.disabled = True
        output = self.query_one("#output-pane", OutputPane)
        output.set_busy("Checking before execution" if approved is not None else "Preparing preview")
        paths = self._paths

        def prepare() -> backend.ActionPreview:
            if paths is None:
                return backend.ActionPreview(OperationPlan(spec.id, blockers=["Data root unavailable."]))
            return backend.preview_action(paths, spec.id, review.values)

        self._launch_worker(
            prepare,
            lambda result: self._show_operation_preview(
                review,
                result
                or backend.ActionPreview(
                    OperationPlan(spec.id, blockers=["Preview failed. Go back and try again."])
                ),
                approved,
            ),
            group="operation-preview",
        )

    def _show_operation_preview(
        self, review: OperationReview, result: backend.ActionPreview, approved: backend.ActionPreview | None
    ) -> None:
        if self._operation_review is not review or self._mode != Mode.PREVIEW:
            return
        form = self.query_one("#form-pane", FormPanel)
        if self._paths is None or self._paths.root != form.data_root:
            self._back_from_preview()
            self.notify("Data root changed. Reopen the form.", severity="error")
            return
        if form.spec is not review.spec or form.values() != review.values:
            self._back_from_preview()
            return
        if approved is not None and result == approved and not result.plan.blockers:
            self._operation_review = None
            self._execute(review.spec, {**review.values, "_plan": result.plan}, batch=result.tag_batch)
            return
        try:
            body = backend.render_action_preview(result, revised=approved is not None)
        except Exception as exc:
            self.log.error("Preview rendering failed", type(exc).__name__)
            self._back_from_preview()
            self.notify("Could not display preview. Review the inputs and try again.", severity="error")
            return
        review.result = result
        self.query_one("#output-pane", OutputPane).show_body(body)
        self.query_one("#operation-preview-continue", Button).disabled = bool(result.plan.blockers)

    def _back_from_preview(self) -> None:
        self._jobs.discard("operation-preview")
        self._operation_review = None
        self.query_one("#output-pane", OutputPane).show_body(Text())
        self._set_mode(Mode.FORM)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self._mode != Mode.PREVIEW or self._pending is not None:
            return
        if event.button.id == "operation-preview-back":
            self._back_from_preview()
        elif event.button.id == "operation-preview-continue":
            review = self._operation_review
            if review is not None and review.result is not None and not review.result.plan.blockers:
                self._confirm_action(review.spec, review.values, review.result)

    def on_command_deck_highlighted(self, event: CommandDeck.Highlighted) -> None:
        try:
            preview = self.query_one("#preview", CommandPreview)
        except NoMatches:
            return
        if event.spec is not None:
            preview.show_action(event.spec)
        else:
            preview.show_placeholder()
        self._update_footer()

    async def on_command_deck_selected(self, event: CommandDeck.Selected) -> None:
        if self._mode == Mode.BROWSE and event.spec is not None:
            await self.begin_action(event.spec)

    def on_profile_rail_highlighted(self, event: ProfileRail.Highlighted) -> None:
        if self._mode != Mode.BROWSE:
            return
        row = event.rail.current_row
        if (row.profile.identity if row is not None else None) != self._card_identity:
            self._show_cards()

    async def on_profile_rail_selected(self, event: ProfileRail.Selected) -> None:
        current = event.rail.current_row
        if (
            self._mode == Mode.BROWSE
            and event.row is not None
            and current is not None
            and current.profile.identity == event.row.profile.identity
        ):
            await self.begin_action(ACTIONS_BY_ID["launch"], preselect=event.row.profile_id)

    def on_form_panel_submitted(self, event: FormPanel.Submitted) -> None:
        spec = event.form.spec
        if (
            spec is None
            or event.context is not event.form.context
            or event.spec is not spec
            or self._mode != Mode.FORM
            or self._pending is not None
        ):
            return
        if event.form.values() != event.values or self._busy:
            return
        if self._paths is None or event.form.data_root != self._paths.root:
            self.notify("Data root changed. Reopen the form.", severity="error")
            return
        if spec.id == "cookies":
            scope = CookieScope.parse(event.values)
            if scope.clear:
                selected_row = next(
                    (row for row in self._rows if row.profile_id == event.values["profile"]), None
                )
                if selected_row is None:
                    self.notify("Profile unavailable. Reopen Cookies.", severity="error")
                    return
                deletion = CookieDeletion.for_profile(
                    self._paths.root, selected_row.profile, scope, selected_row.cookie_runtime
                )
                self._confirm_cookies(spec, event.values, deletion)
                return
        if event.preview or spec.id == "launch-tag":
            if spec.id in OPERATION_PREVIEW_ACTIONS:
                self._preview_operation(spec, event.values)
            return
        if spec.id == "restore":
            self._check_archive(event, spec)
            return
        self._confirm_action(spec, event.values)

    def _check_archive(self, event: FormPanel.Submitted, spec: ActionSpec) -> None:
        if self._archive_check is not None and self._archive_check.values == event.values:
            return
        self._archive_check = event
        paths = self._paths
        archive = str(event.values["archive"]).strip()
        form = event.form

        def deliver(found: bool | None) -> None:
            if self._archive_check is not event:
                return
            self._archive_check = None
            if (
                not form.is_attached
                or form.context is not event.context
                or paths is not self._paths
                or form.values() != event.values
            ):
                return
            if not found:
                form.show_errors(["Archive unavailable. Check the path and permissions."])
                return
            self._confirm_action(spec, event.values)

        self._launch_worker(lambda: Path(archive).expanduser().is_file(), deliver, group="archive-check")

    def on_form_panel_tabs_requested(self, event: FormPanel.TabsRequested) -> None:
        if event.context is event.form.context:
            self._request_tab_choices(event.form)

    def _confirm_cookies(self, spec: ActionSpec, values: dict[str, object], deletion: CookieDeletion) -> None:
        all_cookies = deletion.scope.clear_all
        prompt = f"Profile: {deletion.name} ({deletion.profile_id})\n"
        prompt += (
            "All cookies will be removed. Type DELETE ALL to confirm."
            if all_cookies
            else "Domains and subdomains: " + ", ".join(deletion.scope.domains)
        )
        modal = ConfirmModal(
            spec,
            "DELETE ALL",
            typed=all_cookies,
            prompt=prompt,
            prompt_title="Delete ALL cookies?" if all_cookies else "Delete matching cookies?",
            prompt_action="Delete",
        )
        self._pending = (spec, {**values, "_approval": deletion}, None)
        self._push_confirmation(modal)

    def _confirm_action(
        self, spec: ActionSpec, values: dict[str, object], approved: backend.ActionPreview | None = None
    ) -> None:
        if spec.destructive:
            raw_target = str(
                values.get("profile") or values.get("archive") or values.get("target") or ""
            ).strip()
            selection = values.get("_selection")
            target = selection.name if isinstance(selection, backend.ProfileSelection) else raw_target
            if approved is not None and spec.id == "delete":
                target = str(approved.plan.actions[0]["name"])
            if spec.id == "close-tab":
                choice = values.get("tab")
                if not isinstance(choice, backend.TabChoice):
                    return
                title = choice.title or "(untitled)"
                target = f"Profile: {raw_target} ({target})\nTab {choice.index}: {title}\n{choice.url}"
            if spec.id == "delete":
                modal = ConfirmModal(
                    spec,
                    target,
                    typed=True,
                    prompt_title=f"Delete profile {raw_target}?",
                    prompt=(
                        f"Delete '{target}' and all browser data permanently?\n"
                        "Type the profile name to confirm."
                    ),
                    prompt_action="Delete",
                )
            else:
                modal = ConfirmModal(spec, target or "all profiles")
            self._pending = (spec, values, approved)
            self._push_confirmation(modal)
            return
        self._run_confirmed_action(spec, values, approved)

    def _push_confirmation(self, modal: ConfirmModal) -> None:
        pending = self._pending

        def confirmed(accepted: bool | None) -> None:
            if self._pending is pending and not self._stopping:
                self._on_confirmed(accepted)

        self.push_screen(modal, confirmed)

    def _on_confirmed(self, confirmed: bool | None) -> None:
        if self._pending is None:
            return
        spec, values, approved = self._pending
        self._pending = None
        if not confirmed:
            return
        form = self.query_one("#form-pane", FormPanel)
        expected = {key: value for key, value in values.items() if key != "_approval"}
        if (
            self._mode != (Mode.PREVIEW if approved is not None else Mode.FORM)
            or form.spec is not spec
            or self._paths is None
            or self._paths.root != form.data_root
            or form.values() != expected
        ):
            if spec.id == "close-tab":
                self._request_tab_choices(form, stale=True)
            self.notify("Request changed. Review and submit again.", severity="warning")
            return
        self._run_confirmed_action(spec, values, approved)

    def _run_confirmed_action(
        self, spec: ActionSpec, values: dict[str, object], approved: backend.ActionPreview | None
    ) -> None:
        if approved is None:
            self._execute(spec, values)
        else:
            self._preview_operation(spec, values, approved)

    def on_form_panel_cancelled(self, event: FormPanel.Cancelled) -> None:
        if event.context is event.form.context and self._mode == Mode.FORM and self._pending is None:
            self._cancel_form()

    def on_launch_preset_editor_cancelled(self, event: LaunchPresetEditor.Cancelled) -> None:
        if self._mode == Mode.PRESET:
            self._set_mode(Mode.BROWSE)

    def on_launch_preset_editor_saved(self, event: LaunchPresetEditor.Saved) -> None:
        if self._mode == Mode.PRESET:
            self.refresh_profiles()

    def on_tag_editor_cancelled(self, event: TagEditor.Cancelled) -> None:
        if self._mode == Mode.TAGS:
            self._set_mode(Mode.BROWSE)
            self.refresh_profiles()

    def on_tag_editor_saved(self, event: TagEditor.Saved) -> None:
        if self._mode == Mode.TAGS:
            self.refresh_profiles()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "profile-filter":
            self._refresh_rail()
            return
        if event.input.id == "deck-filter":
            deck = self.query_one("#deck", CommandDeck)
            deck.set_filter(event.value)
            query = event.value.strip()
            status = f"{deck.match_count} match(es) for {query!r}" if query else None
            crumbs, chips = self._footer_args()
            self.query_one("#app-footer", FooterBar).set_context(crumbs, chips, status=status)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "profile-filter":
            self.query_one("#rail", ProfileRail).focus()
            return
        if event.input.id == "deck-filter":
            deck = self.query_one("#deck", CommandDeck)
            spec = deck.current_spec
            self._close_filter()
            if spec is not None:
                await self.begin_action(spec)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in ("exec", "filter", "filter_profiles"):
            return self._mode == Mode.BROWSE and not self._busy
        if action in ("switch_pane", "switch_pane_back"):
            return self._mode == Mode.BROWSE
        if action == "toggle_advanced":
            form = self.query_one("#form-pane", FormPanel)
            return self._mode == Mode.FORM and form.has_advanced
        if action == "quit_app":
            return not isinstance(self.screen, ConfirmModal) and self._mode in (
                Mode.BROWSE,
                Mode.OUTPUT,
            )
        return action != "force_quit" or self._mode not in (Mode.PRESET, Mode.TAGS)

    def _stop_jobs(self) -> None:
        self._stopping = True
        if self._request is not None:
            self._request.dismiss()
        self._jobs.close()
        if hasattr(self, "_poll_handle"):
            self._poll_handle.stop()

    def on_unmount(self) -> None:
        self._stop_jobs()

    def exit(self, result: None = None, return_code: int = 0, message: RenderableType | None = None) -> None:
        if self._mode in (Mode.PRESET, Mode.TAGS):
            self.notify("Finish the save or leave the editor before quitting.")
            return
        if self._dismiss_action():
            self._stop_jobs()
            super().exit(result, return_code, message)

    def action_quit_app(self) -> None:
        self.exit()

    def action_force_quit(self) -> None:
        self.exit()

    async def action_exec(self, action_id: str) -> None:
        spec = ACTIONS_BY_ID.get(action_id)
        if spec is not None:
            await self.begin_action(spec)

    def action_cycle_theme(self) -> None:
        new_theme = theme.next_theme(str(self.theme))
        self.theme = new_theme
        footer = self.query_one("#app-footer", FooterBar)
        footer.set_theme_label(new_theme)
        crumbs, chips = self._footer_args()
        footer.set_context(crumbs, chips, status=f"theme: {new_theme}")

    async def action_toggle_advanced(self) -> None:
        form = self.query_one("#form-pane", FormPanel)
        form.toggle_advanced()
        self._update_footer()

    def action_switch_pane(self) -> None:
        focused = self.focused
        rail = self.query_one("#rail", ProfileRail)
        deck = self.query_one("#deck", CommandDeck)
        (rail if focused is deck else deck).focus()

    def action_switch_pane_back(self) -> None:
        self.action_switch_pane()

    def action_filter(self) -> None:
        if self._mode != Mode.BROWSE:
            return
        filt = self.query_one("#deck-filter", Input)
        filt.display = True
        filt.focus()

    def action_filter_profiles(self) -> None:
        filt = self.query_one("#profile-filter", Input)
        filt.display = True
        filt.focus()

    def _close_filter(self) -> None:
        filt = self.query_one("#deck-filter", Input)
        filt.value = ""
        filt.display = False
        deck = self.query_one("#deck", CommandDeck)
        deck.set_filter("")
        deck.focus()
        self._update_footer()

    def action_step_back(self) -> None:
        filt = self.query_one("#deck-filter", Input)
        profile_filter = self.query_one("#profile-filter", Input)
        if filt.display and (filt.has_focus or (filt.value and not profile_filter.has_focus)):
            self._close_filter()
            return
        if self._mode == Mode.BROWSE and profile_filter.display:
            profile_filter.value = ""
            profile_filter.display = False
            self.query_one("#rail", ProfileRail).focus()
        elif self._mode == Mode.FORM:
            self._cancel_form()
        elif self._mode == Mode.PRESET:
            editor = self.query_one("#preset-view", LaunchPresetEditor)
            editor.cancel()
        elif self._mode == Mode.TAGS:
            self.query_one("#tag-view", TagEditor).cancel()
        elif self._mode == Mode.PREVIEW and self._pending is None:
            self._back_from_preview()
        elif self._mode == Mode.OUTPUT and self._dismiss_action():
            self._set_mode(Mode.BROWSE)
            if not self._jobs.active("profiles"):
                self.refresh_profiles()

    def on_resize(self) -> None:
        self._check_size()

    def _check_size(self) -> None:
        size = self.size
        too_small = size.width < MIN_WIDTH or size.height < MIN_HEIGHT
        self.query_one("#too-small", Label).styles.display = "block" if too_small else "none"
        main = self.query_one("#main", Horizontal)
        main.styles.display = "none" if too_small else "block"
