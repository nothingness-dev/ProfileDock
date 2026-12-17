from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path
from subprocess import list2cmdline

from ..launch_service import LaunchPlanError, resolve_launch_engine, resolve_launch_tabs
from ..models import Profile
from ..redaction import display_url, redact_sensitive_data
from .actions import (
    DEFAULT_LAUNCH_TABS,
    DEFAULT_TAB,
    ENGINE_INHERIT,
    TAB_PICKER_ACTIONS,
    ActionSpec,
    FieldKind,
    build_argv,
)
from .presets import PRESET_SAVE_NOTICE
from .tag_launch import TAG_LAUNCH_NOTICE
from .tags import TAG_SAVE_NOTICE

_POWERSHELL_BARE = re.compile(r"[a-zA-Z0-9_./:\\-]+")
_POWERSHELL_SINGLE_QUOTES = re.compile("['\u2018\u2019\u201a\u201b]")
_WINDOWS_ARGUMENT_EXPANSION = re.compile(r"^~|[$%*?\[]")


def _powershell_literal(value: str) -> str:
    return "'" + _POWERSHELL_SINGLE_QUOTES.sub(lambda match: match[0] * 2, value) + "'"


def _powershell_token(value: str) -> str:
    return value if _POWERSHELL_BARE.fullmatch(value) else _powershell_literal(value)


def format_powershell(argv: list[str]) -> str:
    executable, *args = argv
    if any(
        arg in ("", "--%") or '"' in arg or (arg.endswith("\\") and any(ch.isspace() for ch in arg))
        for arg in args
    ):
        # Give these values to the Windows argument parser without PowerShell's native argument binder.
        arguments = _powershell_literal(list2cmdline(args))
        return (
            "& { $start = [Diagnostics.ProcessStartInfo]::new("
            f"{_powershell_literal(executable)}, {arguments}); "
            "$start.UseShellExecute = $false; "
            "$start.WorkingDirectory = (Get-Location -PSProvider FileSystem).ProviderPath; "
            "$process = [Diagnostics.Process]::Start($start); $process.WaitForExit(); "
            "$global:LASTEXITCODE = $process.ExitCode; $process.Dispose() }"
        )
    program = _powershell_token(executable)
    if program.startswith("'"):
        program = "& " + program
    return " ".join([program, *map(_powershell_token, args)])


def _windows_data_root(root: str) -> str:
    # The CLI expands environment variables in data roots outside apostrophes.
    parts = root.split("'")
    for index in range(0, len(parts), 2):
        parts[index] = parts[index].replace("$", "$$").replace("%", "%%")
    return "'".join(parts)


def command_preview(
    action: ActionSpec,
    values: dict[str, object],
    data_root: Path | None,
    profile: Profile | None = None,
) -> str:
    if data_root is None:
        return "Data root unavailable."
    if action.id == "delete" and values.get("_selection"):
        return "TUI only. Delete checks the selected profile and requires its name."
    if action.id == "launch-preset":
        return PRESET_SAVE_NOTICE
    if action.id == "edit-tags":
        return TAG_SAVE_NOTICE
    if action.id == "launch-tag":
        return TAG_LAUNCH_NOTICE
    if action.id in TAB_PICKER_ACTIONS:
        tab = values.get("tab")
        if tab is None and (action.id == "close-tab" or "tab" in values):
            return "Choose a tab to continue."
        if action.id == "close-tab" or (tab is not None and tab != DEFAULT_TAB):
            return "TUI only. This action verifies the selected browser tab."
    if any(
        spec.required and spec.kind is not FieldKind.TAB and not values.get(spec.name)
        for spec in action.fields
    ):
        return "Fill in the required fields to preview the command."

    if action.id == "launch":
        if profile is None:
            return "Select a profile to preview the launch."
        if "@" in str(values.get("proxy") or ""):
            return "Command preview hidden for proxy credentials."
        engine = str(values.get("engine") or "")
        try:
            effective_engine = resolve_launch_engine(None if engine == ENGINE_INHERIT else engine, profile)
        except LaunchPlanError:
            return "Select a valid launch engine to preview the command."
        if values.get("flags") and effective_engine == "direct":
            return "TUI only. The Direct launch uses custom Chromium flags."
        if not values.get("tabs") and resolve_launch_tabs(profile, None) is None:
            values = {**values, "tabs": DEFAULT_LAUNCH_TABS}

    root = str(data_root)
    try:
        action_args = build_argv(action, values)
    except ValueError as exc:
        return redact_sensitive_data(str(exc))
    if any(
        redact_sensitive_data(arg) != arg or ("://" in arg and display_url(arg) != arg) for arg in action_args
    ):
        return "Command preview hidden for sensitive arguments."
    if os.name != "nt":
        return shlex.join(["profiledock", "--data-root", root, *action_args])

    args = ["--data-root", _windows_data_root(root), *action_args]
    program = ["profiledock"]
    if any(_WINDOWS_ARGUMENT_EXPANSION.search(arg) for arg in args):
        # Typer can expand variables, tilde paths, and globs after the shell has parsed them.
        program = [
            sys.executable,
            "-c",
            "from profiledock.cli import app; app(prog_name='profiledock', windows_expand_args=False)",
        ]
    return format_powershell([*program, *args])
