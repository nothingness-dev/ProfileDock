from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from enum import Enum

from ..models import Profile
from ..validation import CHROMIUM_FLAGS as CHROMIUM_FLAGS
from ..validation import ENGINE_OPTIONS as ENGINE_OPTIONS
from .cookies import CookieScope

_TRUTHY = {"1", "true", "yes", "on"}


def icons_enabled() -> bool:
    return os.environ.get("PROFILEDOCK_ICONS", "").strip().lower() in _TRUTHY


class FieldKind(str, Enum):
    TEXT = "text"
    NUMBER = "number"
    PATH = "path"
    PROFILE = "profile"
    PROFILE_OR_ALL = "profile_or_all"
    TAB = "tab"
    TAG = "tag"
    ENGINE = "engine"
    BROWSER = "browser"
    FLAGS = "flags"
    TOGGLE = "toggle"


@dataclass(frozen=True)
class FieldSpec:
    name: str
    label: str
    kind: FieldKind
    required: bool = False
    placeholder: str = ""
    default: str = ""
    toggled: bool = False
    options: tuple[str, ...] = ()
    hint: str = ""
    advanced: bool = False
    argv: str = "auto"

    flag_name: str = ""


@dataclass(frozen=True)
class ActionSpec:
    id: str
    label: str
    description: str
    group: str
    glyph: str
    glyph_fallback: str
    hotkey: str
    fields: tuple[FieldSpec, ...] = field(default_factory=tuple)
    destructive: bool = False

    @property
    def instant(self) -> bool:
        return not self.fields

    @property
    def icon(self) -> str:
        if icons_enabled():
            return self.glyph
        return self.glyph_fallback


class Group(str, Enum):
    LIFECYCLE = "profile_lifecycle"
    CONFIG = "configuration"
    DATA = "backup_and_data"


GROUP_TITLES: dict[str, tuple[str, str, str]] = {
    Group.LIFECYCLE.value: ("󰈹", "#", "Profile Lifecycle"),
    Group.CONFIG.value: ("󰒓", "*", "Configuration"),
    Group.DATA.value: ("󰆓", "%", "Backup & Data"),
}


ENGINE_INHERIT = "(inherit)"


ALL_PROFILES = "__all__"
DEFAULT_LAUNCH_TABS = 1
DEFAULT_TAB = "default"
TAB_PICKER_ACTIONS = frozenset({"read", "shot", "close-tab"})
IDENTITY_FIELDS = ("proxy", "user_agent", "locale", "timezone")
OPERATION_PREVIEW_ACTIONS = frozenset({"launch", "backup", "delete", "restore", "launch-tag"})

PROFILE_FIELD = FieldSpec(
    name="profile",
    label="Profile",
    kind=FieldKind.PROFILE,
    required=True,
    placeholder="fuzzy-search profiles…",
    argv="positional",
)
TAB_FIELD = FieldSpec("tab", "Tab", FieldKind.TAB, required=True, argv="none")

ACTIONS: tuple[ActionSpec, ...] = (
    ActionSpec(
        id="list",
        label="list",
        description="List all profiles",
        group=Group.LIFECYCLE.value,
        glyph="󰃖",
        glyph_fallback="=",
        hotkey="l",
    ),
    ActionSpec(
        id="show",
        label="show",
        description="Show profile details",
        group=Group.LIFECYCLE.value,
        glyph="󰋗",
        glyph_fallback="i",
        hotkey="i",
        fields=(PROFILE_FIELD,),
    ),
    ActionSpec(
        id="launch",
        label="launch",
        description="Launch browser session",
        group=Group.LIFECYCLE.value,
        glyph="󰇄",
        glyph_fallback=">",
        hotkey="o",
        fields=(
            PROFILE_FIELD,
            FieldSpec(
                "tabs",
                "Tabs",
                FieldKind.NUMBER,
                placeholder="tabs to open (preset or 1)",
                hint="at least 1",
                argv="flag",
            ),
            FieldSpec(
                "engine",
                "Engine",
                FieldKind.ENGINE,
                options=(ENGINE_INHERIT, *ENGINE_OPTIONS),
                hint="inherit preset",
                advanced=True,
            ),
            FieldSpec(
                "browser", "Browser", FieldKind.BROWSER, placeholder="auto-detect", advanced=True, argv="flag"
            ),
            FieldSpec(
                "flags", "Chromium flags", FieldKind.FLAGS, hint="space to toggle", advanced=True, argv="none"
            ),
            FieldSpec(
                "urls",
                "Start URLs",
                FieldKind.TEXT,
                hint="one per line",
                advanced=True,
                argv="repeat",
                flag_name="url",
            ),
            FieldSpec(
                "proxy",
                "Proxy",
                FieldKind.TEXT,
                placeholder="http:// or socks5:// [user:pass@]host:port",
                hint="blank inherits · - clears once",
                advanced=True,
                argv="flag",
            ),
            FieldSpec(
                "user_agent",
                "User agent",
                FieldKind.TEXT,
                placeholder="Inherit or - to clear",
                advanced=True,
                argv="flag",
            ),
            FieldSpec("locale", "Locale", FieldKind.TEXT, placeholder="en-GB", advanced=True, argv="flag"),
            FieldSpec(
                "timezone",
                "Timezone",
                FieldKind.TEXT,
                placeholder="Europe/Berlin",
                advanced=True,
                argv="flag",
            ),
            FieldSpec("headless", "Headless (Playwright)", FieldKind.TOGGLE, advanced=True),
        ),
    ),
    ActionSpec(
        id="close",
        label="close",
        description="Close a running profile",
        group=Group.LIFECYCLE.value,
        glyph="󰈆",
        glyph_fallback="n",
        hotkey="w",
        fields=(PROFILE_FIELD,),
    ),
    ActionSpec(
        id="create",
        label="create",
        description="Create a new profile",
        group=Group.LIFECYCLE.value,
        glyph="󰐭",
        glyph_fallback="+",
        hotkey="c",
        fields=(
            FieldSpec("name", "Name", FieldKind.TEXT, required=True, placeholder="display name"),
            FieldSpec("engine", "Engine", FieldKind.ENGINE, options=ENGINE_OPTIONS),
        ),
    ),
    ActionSpec(
        id="rename",
        label="rename",
        description="Rename a profile",
        group=Group.LIFECYCLE.value,
        glyph="󰑕",
        glyph_fallback="r",
        hotkey="r",
        fields=(
            PROFILE_FIELD,
            FieldSpec("new_name", "New name", FieldKind.TEXT, required=True, placeholder="new display name"),
        ),
    ),
    ActionSpec(
        id="delete",
        label="delete",
        description="Delete profile permanently",
        group=Group.LIFECYCLE.value,
        glyph="󰆴",
        glyph_fallback="x",
        hotkey="x",
        destructive=True,
        fields=(PROFILE_FIELD,),
    ),
    ActionSpec(
        id="launch-tag",
        label="Launch by Tag",
        description="Review and launch a group of profiles",
        group=Group.LIFECYCLE.value,
        glyph="󰓹",
        glyph_fallback=">",
        hotkey="y",
        fields=(
            FieldSpec("tag", "Tag", FieldKind.TAG, required=True, argv="none"),
            FieldSpec("tabs", "Tabs", FieldKind.NUMBER, placeholder="Use saved tabs", argv="none"),
        ),
    ),
    ActionSpec(
        id="set-engine",
        label="set-engine",
        description="Switch launch engine",
        group=Group.CONFIG.value,
        glyph="󰚞",
        glyph_fallback="e",
        hotkey="e",
        fields=(
            PROFILE_FIELD,
            FieldSpec(
                "engine",
                "Engine",
                FieldKind.ENGINE,
                required=True,
                options=ENGINE_OPTIONS,
                hint="stored profile default",
                argv="positional",
            ),
        ),
    ),
    ActionSpec(
        id="launch-preset",
        label="presets",
        description="Edit a profile's saved launch defaults",
        group=Group.CONFIG.value,
        glyph="󰒓",
        glyph_fallback="*",
        hotkey="v",
        fields=(PROFILE_FIELD,),
    ),
    ActionSpec(
        id="edit-tags",
        label="Edit Tags",
        description="Edit tags on the selected profile",
        group=Group.CONFIG.value,
        glyph="󰓹",
        glyph_fallback="#",
        hotkey="h",
        fields=(PROFILE_FIELD,),
    ),
    ActionSpec(
        id="status",
        label="status",
        description="Show runtime status",
        group=Group.CONFIG.value,
        glyph="󰍹",
        glyph_fallback="o",
        hotkey="s",
    ),
    ActionSpec(
        id="doctor",
        label="doctor",
        description="Check installation health",
        group=Group.CONFIG.value,
        glyph="󰞺",
        glyph_fallback="!",
        hotkey="d",
    ),
    ActionSpec(
        id="logs",
        label="logs",
        description="Read recent logs",
        group=Group.CONFIG.value,
        glyph="󰌚",
        glyph_fallback="~",
        hotkey="g",
        fields=(
            FieldSpec(
                "profile",
                "Profile",
                FieldKind.PROFILE_OR_ALL,
                required=True,
                placeholder="all profiles",
                argv="positional",
            ),
            FieldSpec(
                "last", "Last N", FieldKind.NUMBER, default="25", hint="recent log entries", argv="flag"
            ),
        ),
    ),
    ActionSpec(
        id="tabs",
        label="tabs",
        description="List active Playwright tabs",
        group=Group.CONFIG.value,
        glyph="󰃖",
        glyph_fallback="t",
        hotkey="a",
        fields=(PROFILE_FIELD,),
    ),
    ActionSpec(
        id="open-tab",
        label="open-tab",
        description="Open URL in active Playwright session",
        group=Group.CONFIG.value,
        glyph="󰇄",
        glyph_fallback="o",
        hotkey="p",
        fields=(
            PROFILE_FIELD,
            FieldSpec(
                "url",
                "URL",
                FieldKind.TEXT,
                required=True,
                placeholder="https://example.com",
                argv="positional",
            ),
        ),
    ),
    ActionSpec(
        id="close-tab",
        label="close-tab",
        description="Close a tab in the selected browser session",
        group=Group.CONFIG.value,
        glyph="󰅙",
        glyph_fallback="x",
        hotkey="z",
        fields=(PROFILE_FIELD, TAB_FIELD),
        destructive=True,
    ),
    ActionSpec(
        id="read",
        label="read",
        description="Read page as Terminal Markdown",
        group=Group.CONFIG.value,
        glyph="󰋗",
        glyph_fallback="m",
        hotkey="m",
        fields=(
            PROFILE_FIELD,
            TAB_FIELD,
            FieldSpec(
                "url",
                "URL",
                FieldKind.TEXT,
                placeholder="optional URL (or active page)",
                argv="positional",
            ),
        ),
    ),
    ActionSpec(
        id="shot",
        label="shot",
        description="Capture page screenshot",
        group=Group.CONFIG.value,
        glyph="󰹑",
        glyph_fallback="S",
        hotkey="K",
        fields=(
            PROFILE_FIELD,
            TAB_FIELD,
            FieldSpec(
                "url",
                "URL",
                FieldKind.TEXT,
                placeholder="optional URL (or active page)",
                argv="positional",
            ),
            FieldSpec(
                "output",
                "Output PNG",
                FieldKind.PATH,
                placeholder="auto: <profile>-<timestamp>.png",
                argv="flag",
            ),
            FieldSpec("full_page", "Full page", FieldKind.TOGGLE, hint="whole page", argv="boolean"),
        ),
    ),
    ActionSpec(
        id="cookies",
        label="cookies",
        description="List, export, import or delete cookies. Deletion requires confirmation.",
        group=Group.DATA.value,
        glyph="󰆓",
        glyph_fallback="k",
        hotkey="f",
        fields=(
            PROFILE_FIELD,
            FieldSpec(
                "output",
                "Output JSON",
                FieldKind.PATH,
                placeholder="cookies.json (stdout if empty)",
                argv="flag",
            ),
            FieldSpec(
                "domain", "Domain filter", FieldKind.TEXT, placeholder="one.test, two.test", argv="repeat"
            ),
            FieldSpec(
                "session_only",
                "Session only",
                FieldKind.TOGGLE,
                hint="exclude persistent cookies",
                argv="boolean",
            ),
            FieldSpec(
                "load",
                "Import file",
                FieldKind.PATH,
                placeholder="cookies.json or cookies.txt (import)",
                argv="flag",
                hint="import instead of exporting",
            ),
            FieldSpec(
                "clear",
                "Delete matches",
                FieldKind.TOGGLE,
                hint="requires domains",
                argv="none",
            ),
            FieldSpec(
                "clear_all",
                "Delete all",
                FieldKind.TOGGLE,
                hint="all cookies for this profile",
                argv="none",
            ),
            FieldSpec(
                "redact_values",
                "Redact values",
                FieldKind.TOGGLE,
                hint="metadata-only preview",
                argv="boolean",
            ),
            FieldSpec(
                "format",
                "Format",
                FieldKind.TEXT,
                placeholder="json",
                default="json",
                argv="flag",
                hint="json or netscape",
            ),
        ),
    ),
    ActionSpec(
        id="backup",
        label="backup",
        description="Back up profiles",
        group=Group.DATA.value,
        glyph="󰆓",
        glyph_fallback="b",
        hotkey="b",
        fields=(
            FieldSpec(
                "target",
                "Target",
                FieldKind.PROFILE_OR_ALL,
                required=True,
                placeholder="all profiles",
                argv="positional",
            ),
            FieldSpec(
                "output",
                "Output archive",
                FieldKind.PATH,
                required=True,
                default="profiledock-backup.tar.gz",
                argv="flag",
            ),
            FieldSpec("exclude_cache", "Exclude cache", FieldKind.TOGGLE, toggled=True),
            FieldSpec("force", "Overwrite output", FieldKind.TOGGLE),
        ),
    ),
    ActionSpec(
        id="restore",
        label="restore",
        description="Restore from archive",
        group=Group.DATA.value,
        glyph="󰋘",
        glyph_fallback="u",
        hotkey="u",
        destructive=True,
        fields=(
            FieldSpec(
                "archive",
                "Archive",
                FieldKind.PATH,
                required=True,
                placeholder="path/to/backup.tar.gz",
                argv="positional",
            ),
            FieldSpec("force", "Replace conflicts", FieldKind.TOGGLE),
        ),
    ),
)

ACTIONS_BY_ID: dict[str, ActionSpec] = {action.id: action for action in ACTIONS}


def grouped_actions() -> list[tuple[str, list[ActionSpec]]]:

    ordered_groups = [Group.LIFECYCLE.value, Group.CONFIG.value, Group.DATA.value]
    return [
        (group_id, [action for action in ACTIONS if action.group == group_id]) for group_id in ordered_groups
    ]


def fuzzy_score(query: str, text: str) -> int | None:

    if not query:
        return 0
    q = query.lower()
    t = text.lower()
    score = 0
    cursor = 0
    streak = 0
    for index, char in enumerate(q):
        found = t.find(char, cursor)
        if found < 0:
            return None
        if found == 0:
            score += 8
        if found == cursor and index > 0:
            streak += 1
            score += 4 + streak
        else:
            streak = 0
        if found == 0 and index == 0:
            score += 12
        cursor = found + 1
    return score


def profile_matches(profile: Profile, query: str) -> bool:
    return fuzzy_score(query, f"{profile.name} {profile.id}") is not None or any(
        fuzzy_score(query, tag) is not None for tag in profile.tags
    )


def _argv_mode(spec: FieldSpec) -> str:

    if spec.argv != "auto":
        return spec.argv
    if spec.kind in (FieldKind.TOGGLE,):
        return "boolean"
    if spec.kind in (FieldKind.NUMBER, FieldKind.ENGINE):
        return "flag"
    if spec.name in ("output", "archive"):
        return "flag"
    return "positional"


def _cli_flag(spec: FieldSpec) -> str:
    name = spec.flag_name or spec.name
    return f"--{name.replace('_', '-')}"


def launch_urls(value: object) -> list[str] | None:
    """The editor supplies a list. Legacy string callers used commas between URLs."""
    if value is None:
        return None
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    if not isinstance(value, str):
        raise ValueError("Expected one startup URL per line.")
    parts = value.replace("\r\n", "\n").split("\n")
    if len(parts) == 1:
        # Legacy strings can separate bare origins. Never split inside a path, query or fragment.
        first, comma, rest = value.partition(",")
        parts = []
        while (
            comma
            and re.fullmatch(r"about:blank|https?://[^/?#,]+", first.strip(), re.IGNORECASE)
            and rest.lstrip().lower().startswith(("http://", "https://", "about:"))
        ):
            parts.append(first)
            value = rest
            first, comma, rest = value.partition(",")
        parts.append(value)
    return [part for part in parts if part.strip()] or None


def build_argv(action: ActionSpec, values: dict[str, object]) -> list[str]:
    if action.id == "cookies":
        scope = CookieScope.parse(values)
        if scope.clear:
            raise ValueError("TUI only. Cookie deletion requires confirmation for the selected profile.")
        values = {**values, "domain": list(scope.domains)}
    argv: list[str] = [action.id]
    tail: list[str] = []
    for spec in action.fields:
        mode = _argv_mode(spec)
        value = values.get(spec.name)
        if action.id == "launch" and spec.name == "urls":
            urls = launch_urls(value)
            if urls == []:
                raise ValueError("TUI only. An empty override suppresses saved URLs.")
            for url in urls or []:
                tail.extend([_cli_flag(spec), url.strip()])
            continue
        if mode == "boolean":
            if value:
                tail.append(_cli_flag(spec))
            continue
        if mode == "none":
            continue
        text = str(value or "").strip()
        if action.id == "launch" and spec.name in IDENTITY_FIELDS and text == "-":
            tail.extend([_cli_flag(spec), ""])
            continue
        if not text:
            continue
        if spec.kind in (FieldKind.PROFILE, FieldKind.PROFILE_OR_ALL) and text == ALL_PROFILES:
            text = ""

        if spec.kind is FieldKind.ENGINE and text == ENGINE_INHERIT:
            text = ""
        if not text:
            continue
        if mode == "repeat":
            items = value if isinstance(value, list) else [part for part in text.split(",")]
            for item in items:
                cleaned = str(item or "").strip()
                if cleaned:
                    tail.extend([_cli_flag(spec), cleaned])
        elif mode == "flag":
            tail.extend([_cli_flag(spec), text])
        else:
            argv.append(text)
    if action.id == "backup" and str(values.get("target") or "").strip() == ALL_PROFILES:
        tail.append("--all")
    if any(token.startswith("-") for token in argv[1:]):
        return [action.id, *tail, "--", *argv[1:]]
    return [*argv, *tail]
