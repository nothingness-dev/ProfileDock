from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from profiledock import storage
from profiledock.backup import create_backup_archive
from profiledock.cli import app
from profiledock.data_root import resolve_data_root
from profiledock.models import Profile
from profiledock.operation_plans import plan_delete
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend, presets, tags
from profiledock.tui.actions import ACTIONS_BY_ID, ALL_PROFILES


def make_profile(paths, pid="abc12345", name="Work's [green]"):
    data = paths.profiles_dir / pid / "browser-data"
    data.mkdir(parents=True)
    (data / "marker").write_bytes(b"untouched")
    profile = Profile(pid, name, "2026-01-01T00:00:00+00:00", str(data), engine="direct")
    storage.add_profile_atomic(profile, paths.profiles_file, paths.profiles_dir, paths.backup_file)
    return profile


@pytest.fixture
def env(tmp_path):
    paths = resolve_data_root(tmp_path / "Active root")
    profile = make_profile(paths)
    other = make_profile(paths, "other123", profile.id)
    return paths, ProfileManager(paths), profile, other


def selection(paths, profile):
    return backend.ProfileSelection(paths.root, profile.identity, profile.name)


def replace_identity(paths, profile):
    def update(doc):
        doc.profiles = [
            replace(p, created_at="2026-02-01T00:00:00+00:00") if p.id == profile.id else p
            for p in doc.profiles
        ]
        return doc

    storage.atomic_update_metadata(paths.profiles_file, paths.profiles_dir, update, paths.backup_file)


@pytest.mark.parametrize("collision", ["name", "prefix"])
@pytest.mark.parametrize(
    "action",
    [
        "show",
        "logs",
        "rename",
        "set-engine",
        "delete",
        "backup",
        "launch",
        "close",
        "tabs",
        "open-tab",
        "read",
        "shot",
        "close-tab",
        "cookies",
    ],
)
def test_stale_selection_never_dispatches_to_a_fallback(env, tmp_path, monkeypatch, action, collision):
    paths, manager, profile, other = env
    manager.delete(profile.id)
    if collision == "prefix":
        other = make_profile(paths, profile.id + "long", "Duplicate")
    assert manager.resolve(profile.id).id == other.id
    before = paths.profiles_file.read_bytes()
    output = tmp_path / "archive.tar.gz"
    values = {
        "profile": profile.id,
        "target": profile.id,
        "new_name": "Oops",
        "engine": "playwright",
        "tabs": "1",
        "url": "about:blank",
        "output": str(output),
    }
    dispatch = Mock()
    for name in (
        "send_controller_command",
        "start_controller",
        "start_direct_chrome",
        "close_controller",
        "recent_logs",
        "create_backup_archive",
    ):
        monkeypatch.setattr(backend, name, dispatch)
    result = backend.run_action(paths, action, values)
    assert result.category == "not_found"
    assert not output.exists()
    dispatch.assert_not_called()
    assert paths.profiles_file.read_bytes() == before
    assert (Path(other.data_dir) / "marker").read_bytes() == b"untouched"


def test_read_only_plans_and_tab_picker_refuse_name_fallback(env, tmp_path, monkeypatch):
    paths, manager, profile, other = env
    manager.delete(profile.id)
    assert plan_delete(paths, profile.id).actions[0]["profile_id"] == other.id
    monkeypatch.setattr(backend, "send_controller_command", Mock())
    before = {p: p.read_bytes() for p in paths.root.rglob("*") if p.is_file()}
    values = {"profile": profile.id, "target": profile.id, "output": str(tmp_path / "snapshot.tar.gz")}
    for action in ("delete", "backup"):
        plan = backend.preview_action(paths, action, values).plan
        assert plan.blockers and not plan.actions
    assert not backend.list_tab_choices(paths, profile.id).choices
    backend.send_controller_command.assert_not_called()
    assert {p: p.read_bytes() for p in paths.root.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("op", ["delete", "rename", "engine", "preset", "tags", "timestamp", "config"])
def test_identity_checked_inside_transaction(env, monkeypatch, op):
    paths, manager, profile, other = env
    saved_tags = tags.load_tags(paths, profile.id).snapshot
    saved_preset = presets.load_preset(paths, profile.id).preset
    acquire = storage.metadata_lock
    replacement = None

    @contextmanager
    def race(path, *args, **kwargs):
        nonlocal replacement
        if replacement is None:
            replacement = b""
            replace_identity(paths, profile)
            replacement = paths.profiles_file.read_bytes()
        with acquire(path, *args, **kwargs):
            yield

    monkeypatch.setattr(storage, "metadata_lock", race)
    if op == "tags":
        assert tags.save_tags(paths, saved_tags, "new").category in {"not_found", "conflict"}
    elif op == "preset":
        assert presets.save_preset(paths, saved_preset, presets.PresetDraft(tabs="5")).category == "conflict"
    else:
        operations = {
            "delete": lambda: manager.delete(profile),
            "rename": lambda: manager.rename(profile, "Wrong"),
            "engine": lambda: manager.set_engine(profile, "playwright"),
            "timestamp": lambda: manager.mark_launched(profile.id, exact=True, expected=profile.identity),
            "config": lambda: manager.update_launch_config(profile, default_tabs=5),
        }
        with pytest.raises(storage.ProfileChangedError):
            operations[op]()
    assert replacement and paths.profiles_file.read_bytes() == replacement
    assert manager.get(other.id) == other
    assert (Path(profile.data_dir) / "marker").read_bytes() == b"untouched"
    assert not list(paths.profiles_dir.glob(".deleting-*"))


def test_replacement_and_root_switch_refused_but_unrelated_changes_preserved(env, tmp_path):
    paths, manager, profile, _ = env
    values = {"profile": profile.id, "_selection": selection(paths, profile), "new_name": "Renamed"}
    other = resolve_data_root(tmp_path / "Other root")
    make_profile(other)
    assert backend.run_action(other, "rename", values).category == "conflict"
    manager.set_tags(profile.id, ["concurrent"])
    assert backend.run_action(paths, "rename", values).ok
    assert manager.get(profile.id).tags == ["concurrent"]
    assert backend.run_action(paths, "delete", values).category == "conflict"
    replace_identity(paths, profile)
    assert backend.run_action(paths, "rename", values).category == "conflict"
    assert manager.get(profile.id).name == "Renamed"


def test_batch_and_restore_approval_do_not_follow_replacements(env, tmp_path):
    paths, manager, profile, _ = env
    archive = tmp_path / "original.tar.gz"
    create_backup_archive([profile], paths, archive)
    backup = {"target": ALL_PROFILES, "output": str(tmp_path / "new.tar.gz")}
    restore = {"archive": str(archive), "force": True}
    for action, values in (("backup", backup), ("restore", restore)):
        plan = backend.preview_action(paths, action, values).plan
        assert not plan.blockers and "targets" not in plan.to_dict()
        values["_plan"] = plan
    replace_identity(paths, profile)
    before = paths.profiles_file.read_bytes()
    for action, values in (("backup", backup), ("restore", restore)):
        assert not backend.run_action(paths, action, values).ok
    assert not Path(backup["output"]).exists()
    assert paths.profiles_file.read_bytes() == before
    assert manager.get(profile.id).created_at != profile.created_at


def test_changed_identity_blocks_preview_and_final_archive_publication(env, monkeypatch, tmp_path):
    from profiledock import backup

    paths, _, profile, _ = env
    archive = tmp_path / "existing.tar.gz"
    archive.write_bytes(b"keep")
    original = backup._archive_profile
    values = {
        "target": profile.id,
        "output": str(archive),
        "force": True,
        "_selection": selection(paths, profile),
    }

    def interpose(*args, **kwargs):
        result = original(*args, **kwargs)
        replace_identity(paths, profile)
        return result

    monkeypatch.setattr(backup, "_archive_profile", interpose)
    assert backend.run_action(paths, "backup", values).category == "conflict"
    assert archive.read_bytes() == b"keep"
    assert not list(tmp_path.glob(".backup_tmp_*"))
    assert backend.preview_action(paths, "backup", values).plan.blockers
    assert backend.preview_action(
        paths, "delete", {"profile": profile.id, "_selection": values["_selection"]}
    ).plan.blockers


def test_launch_requires_review_after_preset_change(env, monkeypatch):
    paths, manager, profile, _ = env
    selected = replace(selection(paths, profile), launch_revision=presets.preset_revision(profile))
    manager.update_launch_config(profile.id, default_tabs=4)
    start = Mock()
    monkeypatch.setattr(backend, "start_direct_chrome", start)
    result = backend.run_action(paths, "launch", {"profile": profile.id, "_selection": selected})
    assert result.category == "conflict"
    start.assert_not_called()


def test_cli_confirmation_never_resolves_again(env, monkeypatch):
    paths, manager, profile, other = env

    def confirm(_):
        manager.delete(profile.id)
        return True

    monkeypatch.setattr("profiledock.commands.profiles.confirm", confirm)
    result = CliRunner().invoke(app, ["--data-root", str(paths.root), "delete", profile.name])
    assert result.exit_code == 1
    assert manager.get(other.id) == other
    assert manager.resolve(profile.id) == other


@pytest.mark.parametrize("engine", ["direct", "playwright"])
def test_launch_timestamp_never_redirects_after_start(env, monkeypatch, engine):
    paths, manager, profile, other = env

    def launch(data_dir, *args, **kwargs):
        assert data_dir == profile.data_dir
        manager.delete(profile.id)
        return {"pid": 123}

    monkeypatch.setattr(backend, "start_controller", launch)
    monkeypatch.setattr(backend, "start_direct_chrome", launch)
    result = backend.run_action(paths, "launch", {"profile": profile.id, "engine": engine})
    assert result.ok and "timestamp was not saved" in result.body.plain
    assert manager.get(other.id).last_launched_at is None


async def wait_for(pilot, condition):
    for _ in range(100):
        if condition():
            return
        await pilot.pause(0.06)
    assert condition()


@pytest.fixture
def tui(env, monkeypatch):
    pytest.importorskip("textual")
    from profiledock.tui.app import ProfileDockApp

    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: env[0]))
    monkeypatch.setattr(backend, "detect_browsers", list)
    return ProfileDockApp()


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["dark", "light"])
async def test_filtered_form_rejects_stale_profile_and_hides_command(env, tui, theme):
    _, manager, profile, other = env
    tui.theme = theme
    async with tui.run_test(size=(70, 18)) as pilot:
        await wait_for(pilot, lambda: len(tui._rows) == 2)
        await pilot.press("f3")
        tui.query_one("#profile-filter").value = "Work"
        await pilot.press("enter", "r")
        await wait_for(pilot, lambda: tui._mode == "form")
        form = tui.query_one("#form-pane")
        assert form.values()["profile"] == profile.id
        form.query_one("#field-new_name").value = "Draft"
        search = form.query_one("#picker-profile Input")
        search.value = "no-match"
        await pilot.pause()
        assert form.validate() and not form.values()["profile"]
        search.value = ""
        await pilot.pause()
        manager.delete(profile.id)
        tui.refresh_profiles()
        await wait_for(pilot, lambda: len(tui._rows) == 1)
        assert "unavailable" in form.preview_command(form.values()).lower()
        form.submit()
        await pilot.pause()
        assert tui._mode == "form" and form.values()["new_name"] == "Draft"
        assert manager.get(other.id) == other


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["selection", "root", "remove", "replace", "rename"])
async def test_delete_while_confirming_does_not_redirect(tui, env, tmp_path, change):
    paths, manager, profile, other = env
    async with tui.run_test(size=(90, 26)) as pilot:
        await wait_for(pilot, lambda: tui._rows)
        await tui.begin_action(ACTIONS_BY_ID["delete"], preselect=profile.id)
        form = tui.query_one("#form-pane")
        form.submit()
        form.submit()
        await wait_for(pilot, lambda: tui.screen.query("#confirm-input"))
        assert profile.id in str(tui.screen.query_one("#confirm-title").content)
        if change == "selection":
            form.query_one("#picker-profile").set_selection(other.id)
        elif change == "remove":
            manager.delete(profile.id)
        elif change == "root":
            tui._paths = resolve_data_root(tmp_path / "different")
            make_profile(tui._paths)
        elif change == "rename":
            manager.rename(profile.id, "Renamed")
        else:
            replace_identity(paths, profile)
        before = paths.profiles_file.read_bytes()
        tui.screen.query_one("#confirm-input").value = profile.name
        await pilot.press("enter")
        await wait_for(pilot, lambda: tui._pending is None and not tui._busy)
        assert manager.get(other.id) == other
        assert paths.profiles_file.read_bytes() == before
        if change == "root":
            assert ProfileManager(tui._paths).get(profile.id).name == profile.name
