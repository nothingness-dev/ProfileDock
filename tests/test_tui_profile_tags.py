import json
from contextlib import contextmanager
from threading import Event, get_ident

import pytest
from typer.testing import CliRunner

from profiledock import storage
from profiledock.cli import app as cli_app
from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend, tags
from profiledock.tui.actions import ACTIONS_BY_ID, ALL_PROFILES
from profiledock.tui.preview import command_preview


def test_guarded_save_reads_tags_under_lock_and_preserves_other_fields(tmp_path, monkeypatch):
    paths = resolve_data_root(tmp_path / "tags")
    manager = ProfileManager(paths)
    profile = manager.create("Work")
    manager.set_tags(profile.id, ["original"])
    loaded = tags.load_tags(paths, profile.id).snapshot
    assert loaded is not None
    acquire = storage.metadata_lock
    interposed = False

    @contextmanager
    def lock(path, *args, **kwargs):
        nonlocal interposed
        if not interposed:
            interposed = True
            manager.rename(profile.id, "Renamed")
            manager.set_tags(profile.id, ["concurrent"])
        with acquire(path, *args, **kwargs):
            yield

    monkeypatch.setattr(storage, "metadata_lock", lock)
    assert tags.save_tags(paths, loaded, "draft").category == "conflict"
    other = manager.get(profile.id)
    assert (other.name, other.tags) == ("Renamed", ["concurrent"])

    loaded = tags.load_tags(paths, profile.id).snapshot
    assert loaded is not None
    manager.update_launch_config(profile.id, default_tabs=4)
    result = tags.save_tags(paths, loaded, "  qa,ops \nO'Reilly\nqa,ops\n\n[b]literal[/]")
    assert result.snapshot is not None
    assert result.snapshot.tags == ("qa,ops", "O'Reilly", "[b]literal[/]")
    updated = manager.get(profile.id)
    assert updated.name == "Renamed"
    assert updated.launch_config.default_tabs == 4
    assert (
        command_preview(ACTIONS_BY_ID["edit-tags"], {"profile": profile.id}, paths.root)
        == tags.TAG_SAVE_NOTICE
    )


def test_guarded_save_checks_exact_id_and_data_root(tmp_path):
    paths = resolve_data_root(tmp_path / "source")
    manager = ProfileManager(paths)
    profile = manager.create("Work")
    loaded = tags.load_tags(paths, profile.id).snapshot
    assert loaded is not None
    other_paths = resolve_data_root(tmp_path / "other")
    assert tags.save_tags(other_paths, loaded, "draft").category == "conflict"
    assert not other_paths.profiles_file.exists()
    manager.delete(profile.id)
    replacement = manager.create(profile.id)
    before = paths.profiles_file.read_bytes()
    assert tags.save_tags(paths, loaded, "draft").category == "not_found"
    assert paths.profiles_file.read_bytes() == before
    assert [entry.id for entry in manager.list_profiles()] == [replacement.id]


@pytest.fixture
def tag_env(tmp_path, monkeypatch):
    pytest.importorskip("textual")
    from profiledock.tui.app import ProfileDockApp

    paths = resolve_data_root(tmp_path / "data root")
    manager = ProfileManager(paths)
    work = manager.create("Ops[b]")
    personal = manager.create("Personal")
    manager.set_tags(work.id, ["fleet", "work,day", "O'Reilly", "[red]literal[/]"])
    manager.set_tags(personal.id, ["fleet", "personal-only"])
    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: paths))
    monkeypatch.setattr(backend, "detect_browsers", lambda: [])
    return ProfileDockApp(), paths, manager, work, personal


async def wait_for(pilot, condition):
    for _ in range(100):
        if condition():
            return
        await pilot.pause(0.05)
    assert condition(), "The TUI did not reach the expected tag or filter state"


async def tab_to(app, pilot, selector):
    widget = app.query_one(selector)
    for _ in app.screen.focus_chain:
        if app.focused is widget:
            break
        await pilot.press("tab")
    assert app.focused is widget
    await wait_for(pilot, lambda: app.screen.can_view_entire(widget))
    return widget


async def open_editor(app, pilot):
    await wait_for(pilot, lambda: app._rows)
    await pilot.press("h")
    await wait_for(pilot, lambda: app._mode == "tags" and not app.query_one("#tag-save").disabled)


def status(app):
    return str(app.query_one("#tag-status").content)


def terminal_text(app):
    return "\n".join(line.text for line in app.screen._compositor.render_strips())


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["dark", "light"])
async def test_keyboard_filter_and_tag_edit_at_minimum_size(tag_env, theme, monkeypatch):
    app, paths, manager, work, _ = tag_env
    app.theme = theme
    async with app.run_test(size=(70, 18)) as pilot:
        await wait_for(pilot, lambda: app._rows)
        rail = app.query_one("#rail")
        await pilot.press("f3", "w", "o", "r", "k", "comma", "d", "a", "y")
        await wait_for(pilot, lambda: [row.profile_id for row in rail.rows] == [work.id])
        assert app.query_one("#profile-filter").has_focus
        assert not app.query_one("#deck-filter").display
        await wait_for(pilot, lambda: "[red]literal[/]" in terminal_text(app))
        assert "Profile: Ops[b]" in terminal_text(app)
        await pilot.press("enter")
        assert rail.has_focus
        await open_editor(app, pilot)
        assert app.query_one("#tag-profile").value == work.id
        option = app.query_one("#tag-profile OptionList").get_option(work.id)
        assert "Ops[b]" in option.prompt.plain
        assert str(app.query_one("#tag-notice").content) == tags.TAG_SAVE_NOTICE
        values = await tab_to(app, pilot, "#tag-values")
        assert values.text == "fleet\nwork,day\nO'Reilly\n[red]literal[/]"

        await pilot.press("home", "shift+end", "delete", "delete", "down", "down", "end", "enter", "q", "a")
        assert values.text == "work,day\nO'Reilly\n[red]literal[/]\nqa"
        await tab_to(app, pilot, "#tag-save")
        await pilot.press("enter")
        await wait_for(pilot, lambda: status(app) == "Tags saved.")
        expected = ["work,day", "O'Reilly", "[red]literal[/]", "qa"]
        assert manager.get_tags(work.id) == expected
        monkeypatch.setattr("profiledock.cli.start_direct_chrome", lambda *args, **kwargs: None)
        found = CliRunner().invoke(
            cli_app,
            [
                "--data-root",
                str(paths.root),
                "launch",
                "--tag",
                "O'Reilly",
                "--engine",
                "direct",
                "--tabs",
                "1",
                "--json",
            ],
        )
        assert found.exit_code == 0, found.output
        assert json.loads(found.output)["data"]["outcomes"] == [
            {"profile": work.id, "name": work.name, "status": "started"}
        ]

        values.load_text("")
        save = await tab_to(app, pilot, "#tag-save")
        await wait_for(pilot, lambda: not save.has_class("-active"))
        await pilot.press("enter")
        await wait_for(pilot, lambda: bool(app.screen.query("#confirm-ok")))
        assert str(app.screen.query_one("#confirm-title").content) == "Clear all tags?"
        await pilot.press("escape")
        assert manager.get_tags(work.id) == expected
        await tab_to(app, pilot, "#tag-save")
        await wait_for(pilot, lambda: not save.has_class("-active"))
        await pilot.press("enter")
        await wait_for(pilot, lambda: bool(app.screen.query("#confirm-ok")))
        await pilot.press("y")
        await wait_for(pilot, lambda: status(app) == "Tags saved.")
        assert manager.get_tags(work.id) == []

        await pilot.press("escape")
        await wait_for(pilot, lambda: app._mode == "browse" and not rail.rows)
        assert rail.current_row is None
        assert "No profiles match" in str(rail.get_option_at_index(0).prompt)
        assert not str(app.query_one("#cards").content)
        await pilot.press("escape", "/")
        assert not app.query_one("#profile-filter").display
        assert app.query_one("#deck-filter").has_focus


@pytest.mark.asyncio
async def test_cli_changes_refresh_filter_and_guarded_editor(tag_env):
    app, paths, manager, work, _ = tag_env
    runner = CliRunner()

    def set_cli_tags(*values):
        result = runner.invoke(cli_app, ["--data-root", str(paths.root), "tags", work.id, *values])
        assert result.exit_code == 0, result.output

    async with app.run_test(size=(100, 26)) as pilot:
        await wait_for(pilot, lambda: app._rows)
        await pilot.press("f3")
        app.query_one("#profile-filter").value = "changed,by-cli"
        rail = app.query_one("#rail")
        await wait_for(pilot, lambda: not rail.rows)
        set_cli_tags("changed,by-cli", "O'Reilly")
        app._periodic_refresh()
        await wait_for(pilot, lambda: rail.current_row is not None)
        assert rail.current_row.profile_id == work.id
        await pilot.press("enter")
        await open_editor(app, pilot)
        values = app.query_one("#tag-values")
        assert values.text == "changed,by-cli\nO'Reilly"
        values.load_text("my-draft")
        set_cli_tags("elsewhere")
        app.query_one("#tag-save").press()
        await wait_for(pilot, lambda: "Reload before saving" in status(app))
        assert values.text == "my-draft"
        assert app.query_one("#tag-save").disabled
        assert manager.get_tags(work.id) == ["elsewhere"]

        app.query_one("#tag-reload").press()
        await wait_for(pilot, lambda: bool(app.screen.query("#confirm-ok")))
        await pilot.press("escape")
        assert values.text == "my-draft"
        app.query_one("#tag-reload").press()
        await wait_for(pilot, lambda: bool(app.screen.query("#confirm-ok")))
        await pilot.press("y")
        await wait_for(pilot, lambda: values.text == "elsewhere")
        assert not app.query_one("#tag-save").disabled
        values.load_text("discard-this")
        app.query_one("#tag-cancel").press()
        await wait_for(pilot, lambda: app._mode == "browse")
        assert manager.get_tags(work.id) == ["elsewhere"]
        assert app.query_one("#tag-values").text == ""


@pytest.mark.asyncio
async def test_validation_lock_error_and_deleted_profile_keep_draft(tag_env, monkeypatch):
    app, _, manager, work, _ = tag_env
    async with app.run_test(size=(100, 26)) as pilot:
        await open_editor(app, pilot)
        values = app.query_one("#tag-values")
        save = app.query_one("#tag-save")
        values.load_text("bad tag")
        save.press()
        await wait_for(pilot, lambda: "one tag per line" in status(app))
        assert values.text == "bad tag"
        assert not save.disabled

        def locked(*_args, **_kwargs):
            raise storage.MetadataLockedError("synthetic lock failure")

        values.load_text("good-tag")
        with monkeypatch.context() as context:
            context.setattr(storage, "metadata_lock", locked)
            save.press()
            await wait_for(pilot, lambda: "metadata is locked" in status(app))
        assert values.text == "good-tag"
        assert not save.disabled

        manager.delete(work.id)
        save.press()
        await wait_for(pilot, lambda: "Profile was removed" in status(app))
        assert values.text == "good-tag"
        assert save.disabled
        assert all(profile.id != work.id for profile in manager.list_profiles())
        await pilot.press("escape")
        await wait_for(pilot, lambda: app._mode == "browse")
        assert not values.text


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["switch", "cancel"])
async def test_late_tag_load_cannot_replace_current_draft(tag_env, monkeypatch, cancel):
    app, _, _, work, personal = tag_env
    started, release, completed = Event(), Event(), Event()
    load = tags.load_tags
    main_thread = get_ident()

    def delay(paths, profile_id):
        assert get_ident() != main_thread
        result = load(paths, profile_id)
        if profile_id == work.id:
            started.set()
            assert release.wait(12)
            completed.set()
        return result

    monkeypatch.setattr(tags, "load_tags", delay)
    async with app.run_test(size=(100, 26)) as pilot:
        try:
            await wait_for(pilot, lambda: app._rows)
            await pilot.press("h")
            await wait_for(pilot, started.is_set)
            assert app.query_one("#tag-save").disabled
            if cancel:
                await pilot.press("escape")
                await wait_for(pilot, lambda: app._mode == "browse")
            else:
                options = app.query_one("#tag-profile OptionList")
                options.highlighted = options.get_option_index(personal.id)
                options.action_select()
                await wait_for(pilot, lambda: app.query_one("#tag-values").text == "fleet\npersonal-only")
                app.query_one("#tag-values").load_text("personal-draft")
        finally:
            release.set()
        await wait_for(pilot, completed.is_set)
        await pilot.pause()
        assert app.query_one("#tag-values").text == ("" if cancel else "personal-draft")


@pytest.mark.asyncio
async def test_only_one_tag_save_runs_while_save_is_pending(tag_env, monkeypatch):
    from textual.widgets import Button

    app, _, manager, work, _ = tag_env
    save = tags.save_tags
    main_thread = get_ident()
    started, release = Event(), Event()
    calls = []

    def delay(paths, baseline, draft):
        assert get_ident() != main_thread
        calls.append((baseline.profile_id, draft))
        started.set()
        assert release.wait(12)
        return save(paths, baseline, draft)

    monkeypatch.setattr(tags, "save_tags", delay)
    async with app.run_test(size=(100, 26)) as pilot:
        try:
            await open_editor(app, pilot)
            app.query_one("#tag-values").load_text("new-tag")
            button = app.query_one("#tag-save", Button)
            button.press()
            await wait_for(pilot, started.is_set)
            button.post_message(Button.Pressed(button))
            await pilot.press("escape")
            assert app._mode == "tags"
            assert app.query_one("#tag-profile").disabled
        finally:
            release.set()
        await wait_for(pilot, lambda: status(app) == "Tags saved.")
        assert calls == [(work.id, "new-tag")]
        assert manager.get_tags(work.id) == ["new-tag"]


@pytest.mark.asyncio
async def test_filtered_selection_survives_periodic_refresh_and_identifies_action(tag_env, monkeypatch):
    app, _, _, work, personal = tag_env
    read = backend.list_profile_rows
    started, release = Event(), Event()

    def delay(*args, **kwargs):
        rows = read(*args, **kwargs)
        started.set()
        assert release.wait(12)
        return rows

    async with app.run_test(size=(100, 26)) as pilot:
        await wait_for(pilot, lambda: app._rows)
        rail = app.query_one("#rail")
        assert rail.current_row.profile_id == work.id
        monkeypatch.setattr(backend, "list_profile_rows", delay)
        app._periodic_refresh()
        try:
            await wait_for(pilot, started.is_set)
            await pilot.press("f3")
            app.query_one("#profile-filter").value = "fleet"
            await pilot.press("enter", "down")
            assert rail.current_row.profile_id == personal.id
        finally:
            release.set()
        await wait_for(pilot, lambda: not any(worker.group == "profiles" for worker in app.workers))
        assert rail.current_row.profile_id == personal.id
        await pilot.press("enter")
        await wait_for(pilot, lambda: app._mode == "form")
        assert app.query_one("#form-pane").values()["profile"] == personal.id
        await pilot.press("escape", "f3")
        filt = app.query_one("#profile-filter")
        filt.value = work.id
        await wait_for(pilot, lambda: [row.profile_id for row in rail.rows] == [work.id])
        filt.value = "Ops[b]"
        await pilot.pause()
        assert [row.profile_id for row in rail.rows] == [work.id]


@pytest.mark.asyncio
async def test_empty_filter_discards_an_in_flight_inspector_result(tag_env, monkeypatch):
    app, _, _, _, _ = tag_env
    card = backend.profile_card
    started, release = Event(), Event()

    def delay(paths, row):
        started.set()
        assert release.wait(12)
        return card(paths, row)

    monkeypatch.setattr(backend, "profile_card", delay)
    async with app.run_test(size=(100, 26)) as pilot:
        try:
            await wait_for(pilot, started.is_set)
            await pilot.press("f3")
            app.query_one("#profile-filter").value = "no-such-profile"
            await pilot.press("enter", "enter")
            assert app._mode == "browse"
            assert app.query_one("#rail").current_row is None
        finally:
            release.set()
        await wait_for(pilot, lambda: not any(worker.group == "cards" for worker in app.workers))
        assert not str(app.query_one("#cards").content)


@pytest.mark.asyncio
async def test_backup_picker_tag_search_keeps_all_profiles_explicit(tag_env, tmp_path):
    app, paths, _, work, personal = tag_env
    async with app.run_test(size=(100, 26)) as pilot:
        await wait_for(pilot, lambda: app._rows)
        await pilot.press("f3")
        app.query_one("#profile-filter").value = "work,day"
        await pilot.press("enter", "b")
        await wait_for(pilot, lambda: app._mode == "form")
        picker = app.query_one("#picker-target")
        listing = picker.query_one("OptionList")
        assert picker.value == work.id
        search = picker.query_one("Input")
        search.focus()
        search.value = "no-such-profile"
        await pilot.press("enter")
        assert picker.value == work.id
        search.value = "personal-only"
        await pilot.press("enter")
        assert picker.value == personal.id
        listing.highlighted = listing.get_option_index(ALL_PROFILES)
        listing.action_select()
        await wait_for(pilot, lambda: picker.value == ALL_PROFILES)
        values = app.query_one("#form-pane").values()
        preview = backend.preview_action(paths, "backup", {**values, "output": str(tmp_path / "all.tar.gz")})
        assert not preview.plan.blockers
        assert {action["profile_id"] for action in preview.plan.actions} == {work.id, personal.id}

        await pilot.press("escape", "f3")
        app.query_one("#profile-filter").value = "no-such-profile"
        await pilot.press("enter", "b")
        await wait_for(pilot, lambda: app._mode == "form")
        assert app.query_one("#picker-target").value == ""
        assert "Target is required" in app.query_one("#form-pane").validate()
