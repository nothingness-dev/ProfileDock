from __future__ import annotations

from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import Button, OptionList, Static
from textual.widgets.option_list import Option

from ..actions import DEFAULT_TAB
from ..backend import TabChoice, TabListing
from .deck import VimOptionList


class TabPicker(Vertical):
    DEFAULT_CSS = """
    TabPicker {
        height: auto;
        margin-bottom: 1;
    }
    TabPicker Static {
        height: auto;
        color: $text-muted;
    }
    TabPicker OptionList {
        height: auto;
        max-height: 7;
        border: none;
        padding: 0;
        background: $panel;
        overflow-x: hidden;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    TabPicker OptionList:focus {
        border: none;
    }
    TabPicker OptionList > .option-list--option-highlighted {
        background: $pd-selection;
    }
    TabPicker Button {
        height: 3;
    }
    """

    class Changed(Message):
        pass

    def __init__(self, allow_default: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.allow_default = allow_default
        self.profile_id = ""
        self.value: TabChoice | str | None = None
        self._options: tuple[TabChoice | str, ...] = ()
        self._stale = False

    def compose(self) -> ComposeResult:
        yield Static("Select a profile to list its tabs.", id="tabs-status", markup=False)
        yield VimOptionList(id="tab-options")
        yield Button("Refresh Tabs", id="refresh-tabs")

    def begin_refresh(self, profile_id: str, *, stale: bool = False) -> None:
        self.profile_id = profile_id
        self.value = None
        self._stale = stale
        self.query_one("#refresh-tabs", Button).disabled = not profile_id
        self.show_listing(
            TabListing(message="Loading tabs…" if profile_id else "Select a profile to list its tabs.")
        )
        if stale:
            self.query_one("#refresh-tabs", Button).focus()
        self.post_message(self.Changed())

    def show_listing(self, listing: TabListing) -> None:
        defaults = (DEFAULT_TAB,) if self.allow_default and self.profile_id else ()
        self._options = (*defaults, *listing.choices)
        status = listing.message
        if self._stale:
            status = f"Tab changed or closed. Choose again.\n{status}"
        self.query_one("#tabs-status", Static).update(Text(status))
        self._paint_options()

    def _paint_options(self) -> None:
        listing = self.query_one("#tab-options", VimOptionList)
        options = []
        for choice in self._options:
            marker = "(*) " if choice == self.value else "( ) "
            label = "Default tab (0)"
            if isinstance(choice, TabChoice):
                label = f"{choice.index}  {choice.title or '(untitled)'}\n    {choice.url or '(no URL)'}"
            options.append(Option(Text(marker + label, style="bold" if choice == self.value else "")))
        listing.set_options(options)
        listing.display = bool(options)
        if self.value in self._options:
            listing.highlighted = self._options.index(self.value)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        index = event.option_index
        listing = event.option_list
        if not 0 <= index < len(self._options) or listing.get_option_at_index(index) is not event.option:
            return
        self.value = self._options[index]
        self._paint_options()
        self.post_message(self.Changed())
