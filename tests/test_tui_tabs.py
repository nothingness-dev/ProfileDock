import asyncio
from dataclasses import replace
from threading import Event, get_ident
from unittest.mock import Mock

import pytest

from profiledock.data_root import resolve_data_root
from profiledock.process.tabs import (
    CLOSE_SELECTED_TAB,
    READ_SELECTED_TAB,
    SCREENSHOT_SELECTED_TAB,
    SELECTABLE_TABS,
    TAB_RELAUNCH,
    StaleTabError,
    TabCommandError,
)
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend
from profiledock.tui.actions import ACTIONS_BY_ID, DEFAULT_TAB
from profiledock.tui.preview import command_preview


@pytest.fixture
def profiles(tmp_path):
    paths = resolve_data_root(tmp_path / "profiles with spaces")
    manager = ProfileManager(paths)
    return paths, manager.create("Work"), manager.create("Personal")


@pytest.fixture
def tui(profiles, monkeypatch):
    pytest.importorskip("textual")
    from profiledock.tui.app import ProfileDockApp

    paths, _, _ = profiles
    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: paths))
    monkeypatch.setattr(backend, "detect_browsers", list)
    return ProfileDockApp()


def tab(index, ref="a" * 64, title="[red]Same title[/]"):
    return {"index": index, "title": title, "url": "http://localhost/page", "tab_ref": ref}


async def wait_for(pilot, condition):
    for _ in range(80):
        if condition():
            return
        await pilot.pause(0.1)
    assert condition(), "TUI did not reach the expected state"


async def open_form(tui, pilot, action, profile_id):
    await wait_for(pilot, lambda: tui._rows)
    await tui.begin_action(ACTIONS_BY_ID[action], preselect=profile_id)
    await pilot.pause()
    return tui.query_one("#form-pane")


def status(tui):
    return str(tui.query_one("#tabs-status").content)


def select_option(widget, index):
    widget.focus()
    widget.highlighted = index
    widget.action_select()


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["dark", "light"])
async def test_read_picker_can_choose_duplicate_tabs_by_keyboard_at_minimum_size(
    tui, profiles, monkeypatch, theme
):
    paths, work, _ = profiles
    main_thread = get_ident()
    calls = []

    def send(data_dir, cmd, args=None, **options):
        assert get_ident() != main_thread
        assert data_dir == work.data_dir
        assert options["runtime_dir"] == paths.runtime_dir / work.id
        assert options["auto_start_headless"] is False
        calls.append((cmd, args))
        if cmd == SELECTABLE_TABS:
            first = dict(tab(0), url="http://user:pass@localhost/page")
            return {"status": "ok", "tabs": [first, tab(1, "b" * 64)]}
        assert cmd == READ_SELECTED_TAB
        return {"status": "ok", "content": "The selected tab was read"}

    monkeypatch.setattr(backend, "send_controller_command", send)
    tui.theme = theme
    async with tui.run_test(size=(70, 18)) as pilot:
        form = await open_form(tui, pilot, "read", work.id)
        options = form.query_one("#tab-options")
        await wait_for(pilot, lambda: options.option_count == 3)
        assert calls == [(SELECTABLE_TABS, None)]
        assert "0  [red]Same title[/]" in options.get_option_at_index(1).prompt.plain
        assert "1  [red]Same title[/]" in options.get_option_at_index(2).prompt.plain
        assert "user:pass" not in options.get_option_at_index(1).prompt.plain
        assert "http://localhost/page" in options.get_option_at_index(2).prompt.plain
        assert not options.get_option_at_index(2).prompt.spans
        assert form.values()["tab"] is None

        for _ in tui.screen.focus_chain:
            if tui.focused is options:
                break
            await pilot.press("tab")
        assert tui.focused is options
        await pilot.press("end", "enter")
        assert form.values()["tab"].index == 1
        assert form.preview_command(form.values()).startswith("TUI only.")
        assert "b" * 64 not in repr(form.values())
        url = form.query_one("#field-url")
        url.value = "http://localhost/override"
        await pilot.press("tab", "enter")
        await wait_for(pilot, lambda: len(calls) == 2 and options.option_count == 3)
        assert form.values()["tab"] is None
        assert url.value == "http://localhost/override"
        await pilot.press("shift+tab", "end", "enter", "tab", "tab")
        assert tui.focused is url
        await pilot.press("enter")
        await wait_for(pilot, lambda: tui._mode == "output" and not tui._busy)
        assert calls[-1] == (
            READ_SELECTED_TAB,
            {"tab": 1, "tab_ref": "b" * 64, "url": "http://localhost/override"},
        )
        assert "The selected tab was read" in str(tui.query_one("#output-body").content)


@pytest.mark.parametrize("action,cmd", [("read", "read_page"), ("shot", "screenshot")])
@pytest.mark.parametrize("engine", ["playwright", "direct"])
def test_default_tab_retains_copyable_cli_and_startup_behavior(
    profiles, tmp_path, monkeypatch, action, cmd, engine
):
    paths, work, _ = profiles
    ProfileManager(paths).set_engine(work, engine)
    dispatch = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(backend, "send_controller_command", dispatch)
    monkeypatch.setattr(backend, "_identity_preset_kwargs", lambda profile: {"locale": "fa-IR"})
    values = {"profile": work.id, "tab": DEFAULT_TAB, "url": "http://localhost/page"}
    if action == "shot":
        values.update(output=str(tmp_path / "example shot.png"), full_page=True)
    preview = command_preview(ACTIONS_BY_ID[action], values, paths.root)
    assert f"--data-root '{paths.root}' {action} {work.id} http://localhost/page" in preview
    assert ("--full-page" in preview) == (action == "shot")

    assert backend.run_action(paths, action, values).ok
    assert dispatch.call_args.kwargs["cmd"] == cmd
    assert dispatch.call_args.kwargs["auto_start_headless"] is (engine == "playwright")
    assert dispatch.call_args.kwargs["locale"] == "fa-IR"
    args = dispatch.call_args.kwargs["args"]
    assert args["tab"] == 0 and args["url"] == values["url"]
    assert "tab_ref" not in args
    if action == "shot":
        assert args["output"] == values["output"] and args["full_page"] is True


@pytest.mark.parametrize("different", ["profile", "root"])
def test_explicit_tab_cannot_be_reused_in_another_scope(profiles, tmp_path, monkeypatch, different):
    paths, work, personal = profiles
    selected = backend.TabChoice(paths.root, work.id, 0, "Tab", "http://localhost", "a" * 64)
    if different == "root":
        selected = replace(selected, data_root=tmp_path / "other")
    else:
        selected = replace(selected, profile_id=personal.id)
    dispatch = Mock()
    monkeypatch.setattr(backend, "send_controller_command", dispatch)
    result = backend.run_action(paths, "close-tab", {"profile": work.id, "tab": selected})
    assert result.category == "stale_tab"
    assert selected.ref not in result.body.plain
    dispatch.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["profile", "refresh", "form"])
async def test_tab_picker_discards_late_worker_results(tui, profiles, monkeypatch, change):
    paths, work, personal = profiles
    started, release = Event(), Event()
    calls = []
    deliveries = []
    launch = tui._launch_worker

    def list_tabs(paths, profile_id, expected):
        assert expected.profile_id == profile_id
        calls.append(profile_id)
        if len(calls) == 1:
            started.set()
            assert release.wait(12)
            return backend.TabListing(message="Old result")
        return backend.TabListing(
            (backend.TabChoice(paths.root, profile_id, 0, "Fresh tab", "http://localhost", "b" * 64),),
            "Fresh result",
        )

    def launch_worker(fn, on_done, group):
        if group != "tabs":
            return launch(fn, on_done, group)

        def finish(result):
            on_done(result)
            deliveries.append(result.message)

        return launch(fn, finish, group)

    monkeypatch.setattr(backend, "list_tab_choices", list_tabs)
    monkeypatch.setattr(tui, "_launch_worker", launch_worker)
    async with tui.run_test(size=(110, 30)) as pilot:
        try:
            form = await open_form(tui, pilot, "read", work.id)
            assert await asyncio.to_thread(started.wait, 6)
            assert "Loading tabs" in status(tui)
            profile_id = work.id
            if change == "profile":
                profile_id = personal.id
                chooser = form.query_one("#picker-profile VimOptionList")
                select_option(chooser, chooser.get_option_index(profile_id))
            elif change == "refresh":
                form.query_one("#refresh-tabs").press()
            else:
                await pilot.press("escape")
                form = await open_form(tui, pilot, "shot", work.id)
            await wait_for(pilot, lambda: "Fresh result" in status(tui))
            release.set()
            await wait_for(pilot, lambda: "Old result" in deliveries)
            assert "Fresh result" in status(tui)
            assert calls == [work.id, profile_id]
            assert form.values()["tab"] is None
            select_option(form.query_one("#tab-options"), 1)
            await pilot.pause()
            assert form.values()["tab"].profile_id == profile_id
        finally:
            release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("session", ["empty", "stopped", "older", "failed"])
async def test_unavailable_tabs_cannot_be_closed(tui, profiles, monkeypatch, session):
    _, work, _ = profiles
    expected = "Session stopped"
    if session != "stopped":
        if session == "empty":
            reply = Mock(return_value={"tabs": []})
            expected = "No open tabs"
        elif session == "older":
            reply = Mock(side_effect=TabCommandError(TAB_RELAUNCH))
            expected = "Close and relaunch"
        else:
            reply = Mock(side_effect=RuntimeError("private target identifier"))
            expected = "Could not read the open tabs"
        monkeypatch.setattr(backend, "send_controller_command", reply)
    async with tui.run_test(size=(100, 26)) as pilot:
        form = await open_form(tui, pilot, "close-tab", work.id)
        await wait_for(pilot, lambda: expected in status(tui))
        assert "private target identifier" not in status(tui)
        assert not form.query_one("#tab-options").display
        form.submit()
        await pilot.pause()
        assert tui._mode == "form" and tui._pending is None


@pytest.mark.asyncio
async def test_close_confirmation_preserves_selection_and_rejects_tab_changed_while_open(
    tui, profiles, monkeypatch
):
    from profiledock.tui.widgets.overlays import ConfirmModal

    _, work, _ = profiles
    tabs = [tab(0), tab(1, "b" * 64)]
    close_requests = []

    def send(data_dir, cmd, args=None, **options):
        if cmd == SELECTABLE_TABS:
            return {"status": "ok", "tabs": [dict(item, index=index) for index, item in enumerate(tabs)]}
        assert cmd == CLOSE_SELECTED_TAB
        index = args["tab"]
        close_requests.append(index)
        if index >= len(tabs) or args["tab_ref"] != tabs[index]["tab_ref"]:
            raise StaleTabError
        tabs.pop(index)
        return {"status": "ok", "remaining_tabs": len(tabs)}

    monkeypatch.setattr(backend, "send_controller_command", send)
    async with tui.run_test(size=(70, 18)) as pilot:
        form = await open_form(tui, pilot, "close-tab", work.id)
        options = form.query_one("#tab-options")
        await wait_for(pilot, lambda: options.option_count == 2)
        select_option(options, 1)
        await pilot.pause()
        chosen = form.values()["tab"]
        form.submit()
        await wait_for(pilot, lambda: isinstance(tui.screen, ConfirmModal))
        message = str(tui.screen.query_one("#confirm-message").content)
        assert "Work" in message and "Tab 1" in message and "http://localhost/page" in message
        assert chosen.ref not in message and "[red]Same title[/]" in message
        button = tui.screen.query_one("#confirm-cancel")
        await wait_for(
            pilot, lambda: button.region.area > 0 and tui.get_widget_at(*button.region.center)[0] is button
        )
        assert await pilot.click(button, offset=(button.region.width // 2, button.region.height // 2))
        await wait_for(pilot, lambda: tui._pending is None)
        assert form.values()["tab"] == chosen and close_requests == []

        form.submit()
        await wait_for(pilot, lambda: isinstance(tui.screen, ConfirmModal))
        tabs.pop(0)
        button = tui.screen.query_one("#confirm-ok")
        await wait_for(
            pilot, lambda: button.region.area > 0 and tui.get_widget_at(*button.region.center)[0] is button
        )
        assert await pilot.click(button, offset=(button.region.width // 2, button.region.height // 2))
        await wait_for(pilot, lambda: tui._mode == "form" and "Choose again" in status(tui))
        await wait_for(pilot, lambda: options.option_count == 1)
        assert form.values()["tab"] is None and len(tabs) == 1
        assert close_requests == [1]
        select_option(options, 0)
        await pilot.pause()
        form.submit()
        await wait_for(pilot, lambda: isinstance(tui.screen, ConfirmModal))
        await pilot.press("y")
        await wait_for(pilot, lambda: tui._mode == "output" and not tui._busy)
        assert close_requests == [1, 0] and tabs == []
        assert "Tab closed" in str(tui.query_one("#output-body").content)


def test_selected_screenshot_keeps_output_options(profiles, tmp_path, monkeypatch):
    paths, work, _ = profiles
    choice = backend.TabChoice(paths.root, work.id, 1, "Tab", "http://localhost", "a" * 64)
    dispatch = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(backend, "send_controller_command", dispatch)
    output = str(tmp_path / "a screenshot.png")
    values = {"profile": work.id, "tab": choice, "output": output, "full_page": True}
    assert backend.run_action(paths, "shot", values).ok
    assert dispatch.call_args.args[1] == SCREENSHOT_SELECTED_TAB
    assert dispatch.call_args.kwargs["args"] == {
        "tab": 1,
        "tab_ref": choice.ref,
        "output": output,
        "full_page": True,
        "url": None,
    }
