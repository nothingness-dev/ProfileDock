from __future__ import annotations

from pathlib import Path
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.css.query import NoMatches
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, Checkbox, Input, Label, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from ..actions import (
    ALL_PROFILES,
    CHROMIUM_FLAGS,
    ENGINE_INHERIT,
    ENGINE_OPTIONS,
    IDENTITY_FIELDS,
    OPERATION_PREVIEW_ACTIONS,
    TAB_PICKER_ACTIONS,
    ActionSpec,
    FieldKind,
    FieldSpec,
    fuzzy_score,
    profile_matches,
)
from ..backend import BrowserInfo, ProfileRow, ProfileSelection
from ..cookies import CookieScope
from ..presets import preset_revision
from ..preview import command_preview
from .deck import VimOptionList
from .tabs import TabPicker

CURSOR_GLYPH = ">"
CUSTOM_BROWSER = "__custom__"
INHERIT_BROWSER = "__inherit__"

_STATUS_COLORS = {
    "running": "$success",
    "starting": "$accent",
    "closing": "$accent",
    "stale": "$error",
    "error": "$error",
}


def _radio_prompt(label: str, selected: bool) -> str:
    marker = "[$accent](•)[/]" if selected else "[$text-muted]( )[/]"
    body = f"[$text]{label}[/]"
    return f"{marker} {body}"


def _flag_prompt(label: str, checked: bool) -> str:
    box = "[$success]\\[x][/]" if checked else "[$text-muted]\\[ ][/]"
    body = f"[$text]{label}[/]"
    return f"{box} {body}"


def _profile_prompt(row: ProfileRow, width: int, selected: bool) -> Content:
    status = row.status.upper()
    if status == "STOPPED":
        status = "IDLE"
    pid = f" PID {row.pid}" if row.status == "running" and row.pid else ""
    color = _STATUS_COLORS.get(row.status, "$text-muted")
    name = " ".join(row.name.splitlines()).ljust(width)
    return Content.assemble(
        ("> " if selected else "  ", "$accent"),
        (name, "$text"),
        (f"  [{status}{pid}]", f"bold {color}"),
    )


class FormInput(Input):
    def scroll_visible(self, *args: Any, **kwargs: Any) -> None:
        return


class ChoiceList(VimOptionList):
    DEFAULT_CSS = """
    ChoiceList {
        height: auto;
        max-height: 8;
        background: transparent;
        border: none;
        padding: 0 1;
        scrollbar-size: 0 0;
        overflow-x: hidden;
        text-wrap: nowrap;
        text-overflow: clip;
    }
    ChoiceList:focus {
        border: none;
    }
    ChoiceList > .option-list--option-highlighted {
        background: $pd-selection;
    }
    """

    class Changed(Message):
        def __init__(self, choice: ChoiceList, value: str) -> None:
            self.choice = choice
            self.value = value
            super().__init__()

        @property
        def control(self) -> ChoiceList:
            return self.choice

    def __init__(
        self,
        entries: list[tuple[str, str]],
        selected: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._entries = entries
        self._values = [value for _label, value in entries]
        self._selected = selected if selected in self._values else (self._values[0] if self._values else "")

    @property
    def value(self) -> str:
        return self._selected

    def set_value(self, value: str) -> None:
        if value in self._values:
            self._selected = value
            self._repaint()
            self.post_message(self.Changed(self, value))

    def on_mount(self) -> None:
        self._repaint()

    def _repaint(self) -> None:
        self.set_options(
            Option(_radio_prompt(label, value == self._selected), id=value) for label, value in self._entries
        )
        if self._selected in self._values:
            self.highlighted = self._values.index(self._selected)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        value = str(event.option.id or "")
        if value:
            self._selected = value
            self._repaint()
            self.post_message(self.Changed(self, value))


class FlagsList(VimOptionList):
    DEFAULT_CSS = """
    FlagsList {
        height: auto;
        max-height: 8;
        background: transparent;
        border: none;
        padding: 0 1;
        scrollbar-size: 0 0;
        overflow-x: hidden;
    }
    FlagsList:focus {
        border: none;
    }
    FlagsList > .option-list--option-highlighted {
        background: $pd-selection;
    }
    """

    class Changed(Message):
        def __init__(self, flags: FlagsList, values: list[str]) -> None:
            self.flags = flags
            self.values = values
            super().__init__()

        @property
        def control(self) -> FlagsList:
            return self.flags

    def __init__(self, options: list[str], checked: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._flags = options
        self._checked: set[str] = set(checked or [])

    @property
    def value(self) -> list[str]:
        return [flag for flag in self._flags if flag in self._checked]

    def reset_flags(self) -> None:
        self._checked.clear()
        self._repaint()

    def on_mount(self) -> None:
        self._repaint()

    def _repaint(self) -> None:
        self.set_options(Option(_flag_prompt(flag, flag in self._checked), id=flag) for flag in self._flags)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        flag = str(event.option.id or "")
        if flag:
            if flag in self._checked:
                self._checked.discard(flag)
            else:
                self._checked.add(flag)
            self._repaint()
            self.post_message(self.Changed(self, self.value))


class ProfilePicker(Vertical):
    DEFAULT_CSS = """
    ProfilePicker {
        height: auto;
        width: 1fr;
    }
    ProfilePicker Input {
        border: none;
        height: 3;
        background: $panel;
        padding: 0 1;
    }
    ProfilePicker Input:focus {
        border: none;
        background: $panel;
        padding: 0 1;
    }
    ProfilePicker OptionList {
        height: 8;
        background: transparent;
        border: none;
        padding: 0 1;
        overflow-x: hidden;
    }
    ProfilePicker OptionList:focus {
        border: none;
    }
    ProfilePicker OptionList > .option-list--option-highlighted {
        background: $pd-selection;
    }
    """

    class Changed(Message):
        def __init__(self, picker: ProfilePicker, value: str) -> None:
            self.picker = picker
            self.value = value
            super().__init__()

        @property
        def control(self) -> ProfilePicker:
            return self.picker

    def __init__(
        self,
        rows: list[ProfileRow],
        allow_all: bool,
        preselect: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._rows = rows
        self._allow_all = allow_all
        self._value = preselect
        self._query = ""

    @property
    def value(self) -> str:
        return self._value

    @property
    def visible_value(self) -> str:
        if (
            self._value != ALL_PROFILES
            and self._query
            and not any(row.profile_id == self._value for row in self._visible_rows())
        ):
            return ""
        return self._value

    def set_selection(self, value: str, *, rows: list[ProfileRow] | None = None) -> None:
        if rows is not None:
            self._rows = rows
        self._value = value
        self._repaint()

    def compose(self) -> ComposeResult:
        yield Input(placeholder="Name, ID, or tag")
        yield VimOptionList()

    def on_mount(self) -> None:
        self._repaint()

    def _visible_rows(self) -> list[ProfileRow]:
        return [row for row in self._rows if profile_matches(row.profile, self._query)]

    def _repaint(self) -> None:
        listing = self.query_one("ProfilePicker VimOptionList", VimOptionList)
        options: list[Option] = []
        width = max((len(row.name) for row in self._rows), default=8)
        if self._allow_all:
            options.append(
                Option(_radio_prompt("All profiles", self._value == ALL_PROFILES), id=ALL_PROFILES)
            )
        visible = self._visible_rows()
        for row in visible:
            selected = row.profile_id == self._value
            options.append(Option(_profile_prompt(row, width, selected), id=row.profile_id))
        if not visible and self._query:
            options.append(Option("[$text-muted]No profiles match.[/]", disabled=True))
        listing.set_options(options)

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        previous = self.visible_value
        self._query = event.input.value.strip()
        self._repaint()
        if previous != self.visible_value:
            self.post_message(self.Changed(self, self.visible_value))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:

        event.stop()
        value = str(event.option.id or "")
        if (self._allow_all and value == ALL_PROFILES) or any(
            row.profile_id == value for row in self._visible_rows()
        ):
            self._value = value
            self._query = ""
            self.query_one("ProfilePicker Input", Input).value = ""
            self._repaint()
            self.post_message(self.Changed(self, value))

    def on_input_submitted(self, event: Input.Submitted) -> None:

        event.stop()
        rows = self._visible_rows()
        if not rows and self._query:
            return
        if any(row.profile_id == self._query for row in rows):
            target = self._query
        elif len(rows) == 1 and self._query:
            target = rows[0].profile_id
        else:
            self.query_one(VimOptionList).focus()
            return
        self._value = target
        self._repaint()
        self.post_message(self.Changed(self, target))


class TagPicker(Vertical):
    DEFAULT_CSS = """
    TagPicker { height: auto; }
    TagPicker Input { height: 1; border: none; background: $panel; padding: 0 1; }
    TagPicker Input:focus { border: none; }
    TagPicker OptionList {
        height: auto;
        max-height: 5;
        border: none;
        background: transparent;
        overflow-x: hidden;
    }
    TagPicker OptionList > .option-list--option-highlighted { background: $pd-selection; }
    """

    class Changed(Message):
        pass

    def __init__(self) -> None:
        super().__init__(id="picker-tag")
        self._tags: tuple[str, ...] = ()
        self._value = ""
        self._message = "Loading saved tags…"

    @property
    def value(self) -> str:
        return self._value

    def compose(self) -> ComposeResult:
        yield Label("Tag")
        yield Input(placeholder="Search saved tags", id="tag-search")
        yield VimOptionList(id="tag-options")

    def on_mount(self) -> None:
        self._repaint()

    def show_tags(self, tags: tuple[str, ...], message: str) -> None:
        self._tags = tags
        self._message = message or "No saved tags. Add tags with Edit Tags."
        self._repaint()

    def _visible_tags(self) -> list[str]:
        query = self.query_one("#tag-search", Input).value.strip()
        return [tag for tag in self._tags if fuzzy_score(query, tag) is not None]

    def _repaint(self) -> None:
        listing = self.query_one("#tag-options", VimOptionList)
        visible = self._visible_tags()
        options = [
            Option(Content.assemble(("(•) " if tag == self._value else "( ) ", "$accent"), tag), id=tag)
            for tag in visible
        ]
        if not options:
            options.append(Option(Text("No tags match." if self._tags else self._message), disabled=True))
        listing.set_options(options)
        if visible:
            listing.highlighted = visible.index(self._value) if self._value in visible else 0

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._repaint()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.query_one("#tag-options", VimOptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        tag = str(event.option.id or "")
        if tag in self._visible_tags():
            self._value = tag
            self.query_one("#tag-search", Input).value = ""
            self._repaint()
            self.post_message(self.Changed())


class FieldRow(Horizontal):
    DEFAULT_CSS = """
    FieldRow {
        height: auto;
        margin: 0 0 1 0;
    }
    FieldRow .field-label {
        width: 16;
        min-width: 16;
        color: $text;
        padding-top: 1;
        margin-right: 1;
    }
    FieldRow .field-stack {
        height: auto;
        width: 1fr;
    }
    FieldRow .field-hint {
        max-height: 1;
        overflow: hidden;
        text-wrap: nowrap;
        text-overflow: clip;
    }
    """

    def __init__(self, spec: FieldSpec, *children: Widget, **kwargs: Any) -> None:
        super().__init__(*children, **kwargs)
        self.spec = spec


class FormPanel(VerticalScroll):
    DEFAULT_CSS = """
    FormPanel {
        background: transparent;
        padding: 1 2;
    }
    #form-title {
        color: $text;
        text-style: bold;
        margin-bottom: 0;
    }
    #form-subtitle {
        color: $text-muted;
        margin-bottom: 1;
    }
    #form-destructive {
        color: $error;
        margin-bottom: 1;
    }
    FormPanel #field-urls {
        height: 5;
        width: 1fr;
    }
    FormPanel Input {
        border: none;
        background: $panel;
        height: 3;
        padding: 0 1;
    }
    FormPanel Input:focus {
        border: none;
        background: $panel;
        padding: 0 1;
    }
    FormPanel Checkbox {
        border: none;
        background: transparent;
        padding: 0;
        width: auto;
    }
    FormPanel Checkbox:focus {
        border: none;
        background: transparent;
        padding: 0;
    }
    #form-validation {
        height: auto;
        color: $error;
        margin-top: 1;
    }
    #form-validation.compact {
        max-height: 3;
        overflow: hidden;
        text-wrap: nowrap;
        text-overflow: clip;
    }
    #form-preview {
        height: auto;
        color: $text-muted;
        margin-top: 1;
    }
    #form-preview.compact {
        max-height: 1;
        overflow: hidden;
        text-wrap: nowrap;
        text-overflow: clip;
    }
    FormPanel .form-buttons {
        dock: bottom;
        background: $surface;
        height: auto;
        margin-top: 1;
    }
    FormPanel .form-buttons Button {
        margin-right: 1;
        min-width: 12;
    }
    FormPanel .form-buttons.with-preview Button {
        width: 1fr;
        min-width: 0;
        margin-right: 0;
        padding: 0 1;
    }
    FormPanel.-tab-form FieldRow {
        layout: vertical;
    }
    FormPanel.-tab-form FieldRow .field-label {
        width: 1fr;
        padding: 0;
    }
    FormPanel.-tab-form .form-buttons {
        dock: none;
    }
    FormPanel.-tab-form .form-buttons Button {
        width: 1fr;
        min-width: 0;
        margin-right: 0;
        padding: 0 1;
    }
    FormPanel FieldRow.advanced {
        display: none;
    }
    FormPanel FieldRow.advanced.-visible {
        display: block;
    }
    FormPanel Label.adv-header {
        display: none;
        color: $text-muted;
        margin-top: 1;
    }
    FormPanel Label.adv-header.-visible {
        display: block;
    }
    """

    class Submitted(Message):
        def __init__(self, form: FormPanel, values: dict[str, object], *, preview: bool = False) -> None:
            self.form = form
            self.values = values
            self.spec = form.spec
            self.context = form.context
            self.preview = preview
            super().__init__()

        @property
        def control(self) -> FormPanel:
            return self.form

    class Cancelled(Message):
        def __init__(self, form: FormPanel) -> None:
            self.form = form
            self.context = form.context
            super().__init__()

        @property
        def control(self) -> FormPanel:
            return self.form

    class ControlChanged(Message):
        pass

    class TabsRequested(Message):
        def __init__(self, form: FormPanel) -> None:
            self.form = form
            self.context = form.context
            super().__init__()

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._spec: ActionSpec | None = None
        self._control_error = ""
        self.context = object()
        self._data_root: Path | None = None
        self._rows: list[ProfileRow] = []
        self._unavailable: set[str] = set()
        self._browsers: list[BrowserInfo] = []
        self._order: list[Widget] = []
        self._submitted_once = False
        self._advanced = False

    @property
    def spec(self) -> ActionSpec | None:
        return self._spec

    @property
    def has_advanced(self) -> bool:
        return self._spec is not None and any(field_spec.advanced for field_spec in self._spec.fields)

    @property
    def advanced_visible(self) -> bool:
        return self._advanced

    @property
    def tab_picker(self) -> TabPicker | None:
        try:
            return self.query_one(TabPicker)
        except NoMatches:
            return None

    @property
    def tab_profile_id(self) -> str:
        return self.query_one("#picker-profile", ProfilePicker).visible_value

    def toggle_advanced(self) -> bool:
        self._advanced = not self._advanced
        for widget in self.query(".advanced"):
            widget.set_class(self._advanced, "-visible")
        return self._advanced

    def clear(self) -> None:
        self._spec = None
        self._order = []
        self._advanced = False
        self.remove_children()

    @property
    def field_order(self) -> list[Widget]:
        return list(self._order)

    async def set_context(
        self,
        spec: ActionSpec,
        rows: list[ProfileRow],
        browsers: list[BrowserInfo],
        preselect_profile: str = "",
        *,
        data_root: Path | None = None,
    ) -> None:
        self._control_error = ""
        self._last_profile = preselect_profile
        self._spec = spec
        self.context = object()
        self._data_root = data_root
        self._unavailable.clear()
        self._rows = rows
        self._browsers = browsers
        self._submitted_once = False
        self._advanced = False
        self._order = []
        self.set_class(spec.id in TAB_PICKER_ACTIONS, "-tab-form")
        await self.remove_children()
        await self.mount_all(self._build_fields(spec, preselect_profile))
        self.call_after_refresh(self._refresh_preview)

    @staticmethod
    def _focus_target(widget: Widget) -> Widget | None:

        if widget.focusable:
            return widget
        for descendant in widget.walk_children():
            if isinstance(descendant, Widget) and getattr(descendant, "focusable", False):
                return descendant
        return None

    def focus_first(self) -> None:

        if not self._order:
            return

        first = self._order[0]

        def try_focus(attempt: int) -> None:
            if not self._order or self._order[0] is not first or self.styles.display != "block":
                return
            if attempt and self.has_focus_within:
                return
            target = self._focus_target(first)
            if target is not None:
                target.focus()
            if self.app.focused is target:
                return
            if attempt < 8:
                self.set_timer(0.05, lambda: try_focus(attempt + 1))

        try_focus(0)

    def _focused_field_index(self) -> int | None:

        focused = self.app.focused
        if focused is None:
            return None
        for index, widget in enumerate(self._order):
            if widget is focused or focused in widget.walk_children():
                return index
        return None

    def advance(self) -> None:
        index = self._focused_field_index()
        if index is None:
            self.focus_first()
            return
        if index + 1 < len(self._order):
            target = self._focus_target(self._order[index + 1])
            if target is not None:
                target.focus()
            else:
                self._order[index + 1].focus()
        else:
            self.submit()

    def submit(self, *, preview: bool = False) -> None:
        self._submitted_once = True
        errors = self.validate()
        if errors:
            self.show_errors(errors)
            if self._spec and self._spec.id == "cookies":
                self.query_one("#form-validation").scroll_visible()
            return
        self._clear_errors()
        if self._spec is not None:
            self.post_message(self.Submitted(self, self.values(), preview=preview))

    def show_errors(self, errors: list[str]) -> None:
        try:
            validation = self.query_one("#form-validation", Label)
        except NoMatches:
            return
        validation.update(Text("\n".join(f"✗ {error}" for error in errors), style="bold red"))

    def _clear_errors(self) -> None:
        try:
            validation = self.query_one("#form-validation", Label)
        except NoMatches:
            return
        validation.update("")

    def set_control_error(self, message: str) -> None:
        if self._control_error == message:
            return
        self._control_error = message
        self.query_one("#form-submit", Button).disabled = bool(message)
        self._refresh_preview()
        if message:
            self.show_errors([message])
        else:
            self._clear_errors()

    def validate(self) -> list[str]:
        spec = self._spec
        if spec is None:
            return []
        errors: list[str] = [self._control_error] if self._control_error else []
        for field_spec in spec.fields:
            value = self._field_value(field_spec)
            if field_spec.kind in (FieldKind.TEXT, FieldKind.NUMBER, FieldKind.PATH):
                text = str(value or "").strip()
                if field_spec.required and not text:
                    errors.append(f"{field_spec.label} is required")
                    continue
                if (
                    text
                    and field_spec.kind is FieldKind.NUMBER
                    and (not text.isdecimal() or not text.strip("0"))
                ):
                    errors.append(f"{field_spec.label} must be a positive integer")
            elif field_spec.kind in (FieldKind.PROFILE, FieldKind.PROFILE_OR_ALL, FieldKind.TAG):
                if not str(value or "").strip():
                    errors.append(f"{field_spec.label} is required")
            elif field_spec.kind is FieldKind.TAB:
                if value is None:
                    errors.append("Choose a browser tab")
        values = self.values()
        target = values.get("profile") or values.get("target")
        if target and target != ALL_PROFILES and (target in self._unavailable or "_selection" not in values):
            errors.append("Profile unavailable. Reopen this form.")
        if spec.id == "launch":
            for key in IDENTITY_FIELDS:
                field = self.query_one(f"#field-{key}", Input)
                if field.restrict == "-" and values.get(key) != "-":
                    errors.append("Manual: enter - for each saved override, or edit the preset.")
                    break
        if spec.id == "cookies":
            try:
                CookieScope.parse(values)
            except ValueError as exc:
                errors.append(str(exc))
        return errors

    @property
    def data_root(self) -> Path | None:
        return self._data_root

    def values(self) -> dict[str, object]:
        spec = self._spec
        if spec is None:
            return {}
        values = {field_spec.name: self._field_value(field_spec) for field_spec in spec.fields}
        target = values.get("profile") or values.get("target")
        if target and target != ALL_PROFILES and self._data_root is not None:
            row = next((r for r in self._rows if r.profile_id == target), None)
            if row:
                profile = row.profile
                values["_selection"] = ProfileSelection(
                    self._data_root,
                    profile.identity,
                    profile.name,
                    preset_revision(profile) if spec.id == "launch" else None,
                )
        return values

    def check_profiles(self, rows: list[ProfileRow]) -> None:
        current = {row.profile_id: row.profile.identity for row in rows}
        unavailable = {r.profile_id for r in self._rows if current.get(r.profile_id) != r.profile.identity}
        if unavailable != self._unavailable:
            self._unavailable = unavailable
            self._refresh_preview()

    def _custom_text(self, suffix: str) -> str:
        try:
            custom = self.query_one(f"#field-{suffix}", Input)
        except NoMatches:
            return ""
        return custom.value.strip()

    def _field_value(self, spec: FieldSpec) -> object:
        try:
            if spec.name == "urls":
                text = self.query_one("#field-urls", TextArea).text
                return [line for line in text.replace("\r\n", "\n").split("\n") if line.strip()] or None
            if spec.kind in (FieldKind.TEXT, FieldKind.NUMBER, FieldKind.PATH):
                field = self.query_one(f"#field-{spec.name}", Input)
                if field.disabled and spec.name in {"proxy", "user_agent", "locale", "timezone"}:
                    return ""
                raw = field.value
                return raw if spec.name == "domain" else raw.strip()
            if spec.kind is FieldKind.ENGINE:
                return self.query_one(f"#choice-{spec.name}", ChoiceList).value
            if spec.kind is FieldKind.BROWSER:
                choice = self.query_one(f"#choice-{spec.name}", ChoiceList).value
                if choice == CUSTOM_BROWSER:
                    return self._custom_text(f"{spec.name}-custom")
                if choice == INHERIT_BROWSER:
                    return ""
                return choice
            if spec.kind in (FieldKind.PROFILE, FieldKind.PROFILE_OR_ALL):
                return self.query_one(f"#picker-{spec.name}", ProfilePicker).visible_value
            if spec.kind is FieldKind.TAG:
                return self.query_one(TagPicker).value
            if spec.kind is FieldKind.TAB:
                picker = self.query_one(TabPicker)
                return picker.value if picker.profile_id == self.tab_profile_id else None
            if spec.kind is FieldKind.FLAGS:
                control = self.query_one(f"#flags-{spec.name}", FlagsList)
                if control.disabled:
                    return []
                flags = control.value
                extra = self._custom_text(f"{spec.name}-custom")
                if extra:
                    flags = flags + extra.split()
                return flags
            if spec.kind is FieldKind.TOGGLE:
                toggle = self.query_one(f"#toggle-{spec.name}", Checkbox)
                return not toggle.disabled and toggle.value
        except NoMatches:
            if spec.kind is FieldKind.TAB:
                return None
            return "" if spec.kind is not FieldKind.FLAGS else []
        return ""

    def preview_command(self, values: dict[str, object]) -> str:
        spec = self._spec
        if spec is None:
            return ""
        target = values.get("profile") or values.get("target")
        if self._control_error:
            return self._control_error
        if target in self._unavailable:
            return "Profile unavailable. Reopen this form."
        profile = next((row.profile for row in self._rows if row.profile_id == target), None)
        return command_preview(spec, values, self._data_root, profile)

    def _refresh_preview(self) -> None:
        if self._spec is None:
            return
        try:
            preview = self.query_one("#form-preview", Static)
        except NoMatches:
            return
        values = self.values()
        if self._spec.id == "launch":
            from ...engine import resolve_engine_strict
            from ..actions import DEFAULT_LAUNCH_TABS

            profile = next((r.profile for r in self._rows if r.profile_id == values.get("profile")), None)
            choice = str(values.get("engine") or ENGINE_INHERIT)
            engine = choice
            if profile:
                try:
                    engine = resolve_engine_strict(None if choice == ENGINE_INHERIT else choice, profile)
                except ValueError:
                    engine = "invalid"
            for widget in self.query("#flags-flags, #field-flags-custom"):
                widget.disabled = engine != "direct"
            headless = self.query_one("#toggle-headless", Checkbox)
            headless.disabled = engine != "playwright"
            if headless.disabled:
                headless.value = False
            for key in IDENTITY_FIELDS:
                field = self.query_one(f"#field-{key}", Input)
                saved = getattr(profile.launch_config, key, None) if profile else None
                field.disabled = engine == "manual" and not saved
                field.restrict = "-" if engine == "manual" and saved else None
                if field.disabled or (engine == "manual" and field.value != "-"):
                    field.value = ""
                field.placeholder = (
                    ("Enter - to clear once" if engine == "manual" else "Saved · - clears once")
                    if saved
                    else "Default"
                )
            hint = {
                "manual": "Manual · Native settings · Page control disabled",
                "direct": "Direct · Local browser control · System timezone",
                "playwright": "Playwright · Controlled session",
            }.get(engine, "Select a valid engine")
            if profile:
                preset = profile.launch_config
                browser = values.get("browser") or (preset.browser if preset else None)
                match = next((b for b in self._browsers if b.path == browser), None)
                if not browser and engine != "playwright":
                    match = next((b for b in self._browsers if b.is_default), None)
                summary = match.label() if match else str(browser or "Automatic")
                tabs = values.get("tabs") or (preset.default_tabs if preset else None) or DEFAULT_LAUNCH_TABS
                hint += f" · {profile.name} · {summary} · {tabs} tab(s)"
                if (
                    engine == "manual"
                    and preset
                    and any((preset.proxy, preset.locale, preset.timezone, preset.user_agent))
                ):
                    if any(getattr(preset, k) and values.get(k) != "-" for k in IDENTITY_FIELDS):
                        hint += " · Advanced: enter - to clear saved overrides once"
                    else:
                        hint += " · Saved overrides cleared once"
            self.query_one("#form-subtitle", Label).update(Text(hint))
            values = self.values()
        preview.update(Text(self.preview_command(values), style="dim"))
        if self._submitted_once:
            errors = self.validate()
            if errors:
                self.show_errors(errors)
            else:
                self._clear_errors()

    def _build_fields(self, spec: ActionSpec, preselect_profile: str) -> list[Widget]:
        title = spec.label if spec.id == "launch-tag" else f"profiledock {spec.label}"
        widgets: list[Widget] = [Label(title, id="form-title")]
        widgets.append(Label(spec.description, id="form-subtitle"))
        if spec.destructive:
            widgets.append(Label("destructive action - confirmation required", id="form-destructive"))
        advanced_header_done = False
        for field_spec in spec.fields:
            if field_spec.advanced and not advanced_header_done:
                widgets.append(Label("- advanced options -", classes="adv-header advanced"))
                advanced_header_done = True
            widgets.append(self._build_field(field_spec, preselect_profile))
        layout = "" if spec.id == "cookies" else "compact"
        widgets.append(Label("", id="form-validation", classes=layout))
        widgets.append(Static("", id="form-preview", markup=False, classes=layout))
        preview_available = spec.id in OPERATION_PREVIEW_ACTIONS
        submit_label = "Confirm" if spec.destructive else "Run"
        if spec.id == "close-tab":
            submit_label = "Close Tab"
        elif not preview_available:
            submit_label += f" {spec.label}"
        buttons: list[Button] = []
        if spec.id != "launch-tag":
            buttons.append(
                Button(submit_label, variant="error" if spec.destructive else "primary", id="form-submit")
            )
        if preview_available:
            buttons.append(
                Button(
                    "Preview", id="form-dry-run", variant="primary" if spec.id == "launch-tag" else "default"
                )
            )
        widgets.append(
            Horizontal(
                *buttons,
                Button("Cancel", variant="default", id="form-cancel"),
                classes="form-buttons with-preview" if preview_available else "form-buttons",
            )
        )
        return widgets

    def _field_label(self, spec: FieldSpec) -> Label:
        markup = f"{spec.label}"
        if spec.required:
            markup += " [$error]*[/]"
        return Label(markup, classes="field-label")

    @staticmethod
    def _hint_label(spec: FieldSpec) -> Label | None:
        return Label(spec.hint, classes="field-hint") if spec.hint else None

    def _build_field(self, spec: FieldSpec, preselect_profile: str) -> Widget:
        if spec.name == "urls":
            return self._simple_row(spec, TextArea(id="field-urls", tab_behavior="focus"))
        if spec.kind in (FieldKind.TEXT, FieldKind.NUMBER, FieldKind.PATH):
            restrict = "[0-9]" if spec.kind is FieldKind.NUMBER else None
            control: Widget = FormInput(
                value=spec.default,
                placeholder=spec.placeholder or spec.label.lower(),
                id=f"field-{spec.name}",
                restrict=restrict,
                password=spec.name == "proxy",
            )
            return self._simple_row(spec, control)
        if spec.kind is FieldKind.ENGINE:
            entries = [(option, option) for option in (spec.options or ENGINE_OPTIONS)]

            control = ChoiceList(entries, selected=spec.default or entries[0][0], id=f"choice-{spec.name}")
            return self._simple_row(spec, control)
        if spec.kind is FieldKind.BROWSER:
            entries = [("Inherit saved browser", INHERIT_BROWSER)]
            entries.extend((browser.label(), browser.path) for browser in self._browsers)
            entries.append(("Custom Binary Path…", CUSTOM_BROWSER))
            choice = ChoiceList(entries, selected=INHERIT_BROWSER, id=f"choice-{spec.name}")
            custom = FormInput(placeholder="Browser alias or executable path", id=f"field-{spec.name}-custom")
            custom.display = False
            return self._stacked_row(spec, choice, custom, focus_custom_on=True)
        if spec.kind in (FieldKind.PROFILE, FieldKind.PROFILE_OR_ALL):
            preselect = preselect_profile if self._rows else ""
            control = ProfilePicker(
                self._rows,
                allow_all=spec.kind is FieldKind.PROFILE_OR_ALL,
                preselect=preselect,
                id=f"picker-{spec.name}",
            )
            return self._simple_row(spec, control)
        if spec.kind is FieldKind.FLAGS:
            control = FlagsList(list(CHROMIUM_FLAGS), id=f"flags-{spec.name}")
            custom = FormInput(
                placeholder="supported flags only, separated by spaces", id=f"field-{spec.name}-custom"
            )
            return self._stacked_row(spec, control, custom)
        if spec.kind is FieldKind.TAB:
            control = TabPicker(allow_default=self._spec is not None and self._spec.id != "close-tab")
            self._order.append(control)
            return control
        if spec.kind is FieldKind.TAG:
            control = TagPicker()
            self._order.append(control)
            return control
        if spec.kind is FieldKind.TOGGLE:
            control = Checkbox(spec.label, value=spec.toggled, id=f"toggle-{spec.name}")
            return self._simple_row(spec, control, labeled=False)
        return Label(f"unsupported field: {spec.name}")

    def _simple_row(self, spec: FieldSpec, *controls: Widget, labeled: bool = True) -> Widget:

        widgets: list[Widget] = [self._field_label(spec)] if labeled else []
        widgets.extend(controls)
        self._order.extend(controls)
        hint = self._hint_label(spec)
        if hint is not None:
            widgets.append(hint)
        return FieldRow(spec, *widgets, id=f"row-{spec.name}", classes="advanced" if spec.advanced else None)

    def _stacked_row(
        self,
        spec: FieldSpec,
        primary: Widget,
        secondary: Widget,
        focus_custom_on: bool = False,
    ) -> Widget:

        self._order.append(primary)
        if not focus_custom_on:
            self._order.append(secondary)
        stack_children: list[Widget] = [primary, secondary]
        hint = self._hint_label(spec)
        if hint is not None:
            stack_children.append(hint)
        inner = Vertical(*stack_children, classes="field-stack")
        return FieldRow(
            spec,
            self._field_label(spec),
            inner,
            id=f"row-{spec.name}",
            classes="advanced" if spec.advanced else None,
        )

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        event.stop()
        self._refresh_preview()

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._refresh_preview()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.advance()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        if not event.button.is_attached:
            return
        if event.button.id == "form-submit":
            self.submit()
        elif event.button.id == "form-dry-run":
            self.submit(preview=True)
        elif event.button.id == "form-cancel":
            self.post_message(self.Cancelled(self))
        elif event.button.id == "refresh-tabs":
            self.post_message(self.TabsRequested(self))

    def on_choice_list_changed(self, event: ChoiceList.Changed) -> None:
        event.stop()
        choice_id = str(event.choice.id or "")
        name = choice_id.removeprefix("choice-")
        if name:
            try:
                custom = self.query_one(f"#field-{name}-custom", Input)
                custom.display = event.value == CUSTOM_BROWSER
                if event.value == CUSTOM_BROWSER:
                    custom.focus()
            except NoMatches:
                pass

        self._refresh_preview()

    def on_profile_picker_changed(self, event: ProfilePicker.Changed) -> None:
        event.stop()
        self.post_message(self.ControlChanged())
        if self._spec and self._spec.id == "launch" and event.value != self._last_profile:
            self._last_profile = event.value
            self.query_one("#field-urls", TextArea).load_text("")
            for field in self.query(FormInput):
                if field.id and field.id.startswith("field-"):
                    field.value = ""
            self.query_one("#choice-engine", ChoiceList).set_value(ENGINE_INHERIT)
            self.query_one("#choice-browser", ChoiceList).set_value(INHERIT_BROWSER)
            self.query_one(FlagsList).reset_flags()
            self.query_one("#toggle-headless", Checkbox).value = False
        picker = self.tab_picker
        if picker is not None and picker.profile_id != self.tab_profile_id:
            self.post_message(self.TabsRequested(self))
        self._refresh_preview()

    def on_tab_picker_changed(self, event: TabPicker.Changed) -> None:
        event.stop()
        self._refresh_preview()

    def on_tag_picker_changed(self, event: TagPicker.Changed) -> None:
        event.stop()
        self._refresh_preview()

    def on_flags_list_changed(self, event: FlagsList.Changed) -> None:
        event.stop()
        self._refresh_preview()

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        event.stop()
        self._refresh_preview()
