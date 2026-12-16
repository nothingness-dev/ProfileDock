from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sysconfig
from pathlib import Path

import pytest
from typer.main import get_command

from profiledock.cli import app
from profiledock.cli_contract import EXIT_USER_ERROR
from profiledock.data_root import resolve_data_root
from profiledock.models import LaunchConfig, Profile
from profiledock.profile_manager import ProfileManager
from profiledock.tui.actions import (
    ACTIONS,
    ALL_PROFILES,
    ENGINE_INHERIT,
    ActionSpec,
    FieldKind,
    FieldSpec,
    build_argv,
)
from profiledock.tui.preview import command_preview


def _spec(action_id: str) -> ActionSpec:
    for action in ACTIONS:
        if action.id == action_id:
            return action
    raise AssertionError(f"unknown action: {action_id}")


def test_launch_argv_positions_and_flags():
    argv = build_argv(
        _spec("launch"),
        {
            "profile": "Work",
            "tabs": "3",
            "engine": ENGINE_INHERIT,
            "browser": "",
            "flags": [],
            "urls": "https://a.example,https://b.example",
        },
    )
    assert argv == [
        "launch",
        "Work",
        "--tabs",
        "3",
        "--url",
        "https://a.example",
        "--url",
        "https://b.example",
    ]


def test_launch_argv_engine_override_is_a_flag_not_a_positional():
    argv = build_argv(
        _spec("launch"),
        {"profile": "Work", "tabs": "1", "engine": "playwright", "flags": []},
    )
    assert argv == ["launch", "Work", "--tabs", "1", "--engine", "playwright"]

    assert "playwright" not in argv[: argv.index("--engine")]


def test_launch_argv_engine_inherit_is_omitted():
    argv = build_argv(
        _spec("launch"),
        {"profile": "Work", "tabs": "1", "engine": ENGINE_INHERIT, "flags": []},
    )
    assert "--engine" not in argv
    assert ENGINE_INHERIT not in argv


@pytest.mark.parametrize("browser", ["chromium", r"C:\Browser Setup\Browser's $test` build.exe"])
def test_launch_browser_matches_cli_parser(browser):
    argv = build_argv(
        _spec("launch"),
        {"profile": "Work", "tabs": "1", "engine": "playwright", "browser": browser},
    )
    assert argv == ["launch", "Work", "--tabs", "1", "--engine", "playwright", "--browser", browser]
    with get_command(app).commands["launch"].make_context("launch", argv[1:]) as context:
        assert context.params["profile_id"] == "Work"
        assert context.params["browser"] == browser


def test_set_engine_is_positional_in_cli():
    argv = build_argv(_spec("set-engine"), {"profile": "Work", "engine": "playwright"})
    assert argv == ["set-engine", "Work", "playwright"]
    with get_command(app).commands["set-engine"].make_context("set-engine", argv[1:]) as context:
        assert context.params == {"profile_id": "Work", "engine": "playwright"}


def test_dash_prefixed_profile_name_is_positional():
    argv = build_argv(_spec("create"), {"name": "-Work", "engine": "direct"})
    with get_command(app).commands["create"].make_context("create", argv[1:]) as context:
        assert context.params == {"name": "-Work", "engine": "direct"}


def test_launch_argv_excludes_raw_switches():
    argv = build_argv(
        _spec("launch"),
        {"profile": "W", "tabs": "1", "engine": ENGINE_INHERIT, "flags": ["--incognito", "--disable-gpu"]},
    )
    assert argv == ["launch", "W", "--tabs", "1"]


@pytest.mark.parametrize(
    ("stored_engine", "override", "tui_only"),
    [
        ("direct", ENGINE_INHERIT, True),
        ("playwright", ENGINE_INHERIT, False),
        ("direct", "playwright", False),
        ("playwright", "direct", True),
    ],
)
def test_launch_preview_uses_effective_engine_for_raw_switches(
    tmp_path: Path, stored_engine: str, override: str, tui_only: bool
) -> None:
    profile = Profile("work", "Work", "", str(tmp_path), launch_config=LaunchConfig(engine=stored_engine))
    preview = command_preview(
        _spec("launch"),
        {"profile": profile.id, "engine": override, "flags": ["--incognito"]},
        tmp_path,
        profile,
    )
    if tui_only:
        assert preview == "TUI only. The Direct launch uses custom Chromium flags."
    else:
        assert preview.startswith("profiledock --data-root ")
        assert "--incognito" not in preview
        assert ("--engine" in preview) is (override != ENGINE_INHERIT)


@pytest.mark.parametrize("default_tabs", [None, 3])
def test_launch_preview_uses_same_tab_default(tmp_path: Path, default_tabs: int | None) -> None:
    profile = Profile(
        "work",
        "Work",
        "",
        str(tmp_path),
        engine="direct",
        launch_config=LaunchConfig(default_tabs=default_tabs),
    )
    preview = command_preview(_spec("launch"), {"profile": profile.id}, tmp_path, profile)
    assert ("--tabs 1" in preview) is (default_tabs is None)
    assert "--engine" not in preview


def test_launch_preview_hides_proxy_credentials(tmp_path: Path) -> None:
    profile = Profile("work", "Work", "", str(tmp_path), engine="playwright")
    preview = command_preview(
        _spec("launch"),
        {"profile": profile.id, "proxy": "https://sample:synthetic-value@proxy.invalid:8080"},
        tmp_path,
        profile,
    )
    assert preview == "Command preview hidden for proxy credentials."


@pytest.mark.skipif(os.name != "nt", reason="tests native argument passing on Windows")
@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh.exe"])
def test_powershell_preview_round_trips_through_real_cli(tmp_path: Path, shell: str) -> None:
    executable = shutil.which(shell)
    scripts = sysconfig.get_path("scripts")
    if not executable or not shutil.which("profiledock.exe", path=scripts):
        pytest.skip(f"{shell} and the installed ProfileDock launcher are required")

    selected = resolve_data_root(tmp_path / "Data Root's & review")
    manager = ProfileManager(selected)
    ordinary = manager.create("Work")
    literal_root = resolve_data_root(tmp_path / "Literal $$TUI_PREVIEW_SENTINEL %%TUI_PREVIEW_SENTINEL%% []")
    literal_manager = ProfileManager(literal_root)
    quoted = literal_manager.create("Personal")
    other = resolve_data_root(tmp_path / "other root")
    other_manager = ProfileManager(other)
    other_profile = other_manager.create("Work")
    name = "O'Brien\u2019s \x60value; & (QA) #"
    quoted_name = 'Report "verbatim" %TUI_PREVIEW_SENTINEL% $TUI_PREVIEW_SENTINEL path\\'
    commands = []
    for record, new_name, root in ((ordinary, name, selected.root), (quoted, quoted_name, literal_root.root)):
        commands.append(command_preview(_spec("rename"), {"profile": record.id, "new_name": new_name}, root))
        commands.append("if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }")
    commands.append(
        command_preview(
            _spec("rename"), {"profile": "missing-profile", "new_name": quoted_name}, literal_root.root
        )
    )
    commands.append("exit $LASTEXITCODE")
    encoded = base64.b64encode("\n".join(commands).encode("utf-16le")).decode("ascii")
    result = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        env={
            **os.environ,
            "PATH": scripts + os.pathsep + os.environ.get("PATH", ""),
            "PROFILEDOCK_DATA_ROOT": str(other.root),
            "PROFILEDOCK_NON_INTERACTIVE": "1",
            "TUI_PREVIEW_SENTINEL": "expanded",
        },
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        check=False,
    )
    assert result.returncode == EXIT_USER_ERROR, result.stderr
    assert manager.resolve(ordinary.id).name == name
    assert literal_manager.resolve(quoted.id).name == quoted_name
    assert other_manager.resolve(other_profile.id).name == "Work"


def test_backup_argv_all_maps_to_flag():
    argv = build_argv(
        _spec("backup"),
        {
            "target": ALL_PROFILES,
            "output": "out.tar.gz",
            "exclude_cache": True,
            "force": False,
        },
    )
    assert argv == ["backup", "--output", "out.tar.gz", "--exclude-cache", "--all"]


def test_backup_argv_single_profile_is_positional():
    argv = build_argv(
        _spec("backup"),
        {"target": "Work", "output": "out.tar.gz", "exclude_cache": False, "force": True},
    )
    assert argv == ["backup", "Work", "--output", "out.tar.gz", "--force"]


def test_restore_argv_archive_is_positional():
    argv = build_argv(
        _spec("restore"),
        {"archive": "work.tar.gz", "force": True},
    )
    assert argv == ["restore", "work.tar.gz", "--force"]
    assert "--archive" not in argv


def test_logs_argv_omits_all_sentinel():
    argv = build_argv(
        _spec("logs"),
        {"profile": ALL_PROFILES, "last": "25"},
    )
    assert argv == ["logs", "--last", "25"]


def test_logs_argv_single_profile_positional():
    argv = build_argv(_spec("logs"), {"profile": "Work", "last": "5"})
    assert argv == ["logs", "Work", "--last", "5"]


def test_open_tab_and_read_urls_are_positional():
    assert build_argv(_spec("open-tab"), {"profile": "W", "url": "https://x"}) == [
        "open-tab",
        "W",
        "https://x",
    ]
    assert build_argv(_spec("read"), {"profile": "W", "url": ""}) == ["read", "W"]


def test_cookies_output_is_flag():
    argv = build_argv(_spec("cookies"), {"profile": "W", "output": "cookies.json"})
    assert argv == ["cookies", "W", "--output", "cookies.json"]


def test_instant_actions_render_only_the_command():
    assert build_argv(_spec("list"), {}) == ["list"]
    assert build_argv(_spec("doctor"), {}) == ["doctor"]


def test_argv_never_contains_sentinels():
    for action in ACTIONS:
        values: dict[str, object] = {}
        for field_spec in action.fields:
            if field_spec.kind is FieldKind.TOGGLE:
                values[field_spec.name] = field_spec.toggled
            elif field_spec.kind is FieldKind.PROFILE_OR_ALL:
                values[field_spec.name] = ALL_PROFILES
            elif field_spec.kind is FieldKind.ENGINE:
                values[field_spec.name] = field_spec.options[0] if field_spec.options else ""
            elif field_spec.kind is FieldKind.FLAGS:
                values[field_spec.name] = []
            else:
                values[field_spec.name] = field_spec.default or "x"
        if action.id == "cookies":
            values["load"] = ""
        argv = build_argv(action, values)
        assert ALL_PROFILES not in argv, f"{action.id}: sentinel leaked into argv"
        assert "__" not in " ".join(t for t in argv if t.startswith("-")), f"{action.id}: sentinel in flags"


def test_instant_actions_and_hotkeys_stay_unique():
    ids = [action.id for action in ACTIONS]
    assert len(ids) == len(set(ids))
    hotkeys = [action.hotkey for action in ACTIONS]
    assert len(hotkeys) == len(set(hotkeys))


def test_field_spec_argv_mode_defaults():

    toggle = FieldSpec("verbose_out", "Verbose", FieldKind.TOGGLE)
    number = FieldSpec("count", "Count", FieldKind.NUMBER)
    assert build_argv(
        ActionSpec(
            id="probe",
            label="probe",
            description="",
            group="g",
            glyph="x",
            glyph_fallback="x",
            hotkey="z",
            fields=(toggle, number),
        ),
        {"verbose_out": True, "count": "2"},
    ) == ["probe", "--verbose-out", "--count", "2"]
