import asyncio
from threading import Event, get_ident

import pytest

from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend, presets


@pytest.fixture
def editor_env(tmp_path, monkeypatch):
    pytest.importorskip("textual")
    from profiledock.tui.app import ProfileDockApp

    paths = resolve_data_root(tmp_path / "data")
    manager = ProfileManager(paths)
    work = manager.create("Work", engine="playwright")
    personal = manager.create("Personal", engine="direct")
    manager.update_launch_config(work.id, default_tabs=3, browser="chromium", start_urls=["about:blank"])
    manager.update_launch_config(personal.id, default_tabs=8)
    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: paths))
    monkeypatch.setattr(
        backend, "detect_browsers", lambda: [backend.BrowserInfo("system", "detected-browser-path")]
    )
    return ProfileDockApp(), paths, manager, work, personal


async def wait_for(pilot, condition):
    for _ in range(100):
        if condition():
            return
        await pilot.pause(0.06)
    assert condition(), "The preset editor did not reach the expected state"


async def open_editor(app, pilot):
    await wait_for(pilot, lambda: app._rows)
    app.query_one("#deck").focus()
    await pilot.press("v")
    await wait_for(pilot, lambda: app._mode == "preset" and not app.query_one("#preset-save").disabled)


async def tab_to(app, pilot, selector):
    target = app.query_one(selector)
    for _ in app.screen.focus_chain:
        if app.focused is target:
            break
        await pilot.press("tab")
    assert app.focused is target
    await wait_for(pilot, lambda: app.screen.can_view_entire(target))
    return target


def press(app, name):
    app.query_one(f"#preset-{name}").press()


def status(app):
    return str(app.query_one("#preset-status").content)


def change_profile(app, profile_id):
    options = app.query_one("#preset-profile VimOptionList")
    options.highlighted = options.get_option_index(profile_id)
    options.action_select()


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["dark", "light"])
async def test_keyboard_workflow_at_minimum_size_and_launch_inherits_saved_browser(editor_env, theme):
    app, _, manager, work, _ = editor_env
    app.theme = theme
    async with app.run_test(size=(70, 18)) as pilot:
        await open_editor(app, pilot)
        assert app.theme == theme
        assert "saved" in str(app.query_one("#preset-label-tabs").content)
        assert "inherited" in str(app.query_one("#preset-label-width").content)
        assert "playwright" in str(app.query_one("#preset-engine").content)
        assert presets.PRESET_SAVE_NOTICE in {
            str(widget.content) for widget in app.query("LaunchPresetEditor Static")
        }

        tabs = await tab_to(app, pilot, "#preset-tabs")
        await pilot.press("end", "backspace", "5")
        assert tabs.value == "5"
        browser = await tab_to(app, pilot, "#preset-browser")
        browser.value = "chrome"
        width = await tab_to(app, pilot, "#preset-width")
        await pilot.press("1", "2", "0", "0")
        assert width.value == "1200"
        height = await tab_to(app, pilot, "#preset-height")
        await pilot.press("8", "0", "0")
        assert height.value == "800"
        urls = await tab_to(app, pilot, "#preset-urls")
        await pilot.press("end", "enter")
        assert urls.text == "about:blank\n"
        urls.load_text(urls.text + "https://example.test/a,b?next=x,y")
        await tab_to(app, pilot, "#preset-save")
        await pilot.press("enter")
        await wait_for(pilot, lambda: status(app) == "Launch preset saved.")
        await wait_for(
            pilot,
            lambda: any(
                row.name == "Work" and row.profile.launch_config.browser == "chrome" for row in app._rows
            ),
        )
        cfg = manager.resolve(work.id).launch_config
        assert (cfg.default_tabs, cfg.browser, cfg.window_width, cfg.window_height) == (
            5,
            "chrome",
            1200,
            800,
        )
        assert cfg.start_urls == ["about:blank", "https://example.test/a,b?next=x,y"]

        await tab_to(app, pilot, "#preset-reload")
        await pilot.press("enter")
        await wait_for(pilot, lambda: not app.query_one("#preset-save").disabled)
        assert app.query_one("#preset-urls").text.endswith("a,b?next=x,y")
        await tab_to(app, pilot, "#preset-cancel")
        await pilot.press("enter")
        await wait_for(pilot, lambda: app._mode == "browse")
        await pilot.press("o")
        await wait_for(pilot, lambda: app._mode == "form")
        await pilot.press("ctrl+o")
        await wait_for(pilot, lambda: app._mode == "form" and app.query_one("#form-pane").advanced_visible)
        form = app.query_one("#form-pane")
        assert form.values()["browser"] == ""
        command = form.preview_command(form.values())
        assert "--data-root" in command
        assert "--browser" not in command and "--tabs" not in command


@pytest.mark.asyncio
async def test_reload_and_escape_leave_metadata_unchanged(editor_env):
    app, paths, _, _, _ = editor_env
    async with app.run_test(size=(90, 28)) as pilot:
        await wait_for(pilot, lambda: app._rows)
        before = {
            file: (file.stat().st_mtime_ns, file.read_bytes())
            for file in paths.root.rglob("*")
            if file.is_file()
        }
        await open_editor(app, pilot)
        press(app, "reload")
        await pilot.pause()
        await wait_for(pilot, lambda: not app.query_one("#preset-save").disabled)
        app.query_one("#preset-browser").value = "chrome"
        await pilot.press("escape")
        await wait_for(pilot, lambda: app._mode == "browse")
        after = {
            file: (file.stat().st_mtime_ns, file.read_bytes())
            for file in paths.root.rglob("*")
            if file.is_file()
        }
        assert after == before
        await open_editor(app, pilot)
        assert app.query_one("#preset-browser").value == "chromium"


@pytest.mark.asyncio
async def test_conflict_requires_reload_and_discard_confirmation_preserves_the_draft(editor_env):
    app, _, manager, work, personal = editor_env
    async with app.run_test(size=(70, 18)) as pilot:
        await open_editor(app, pilot)
        app.query_one("#preset-tabs").value = "5"
        manager.update_launch_config(work.id, default_tabs=12)
        press(app, "save")
        await wait_for(pilot, lambda: "changed. Reload" in status(app))
        assert app.query_one("#preset-tabs").value == "5"
        assert app.query_one("#preset-save").disabled
        press(app, "reload")
        await wait_for(pilot, lambda: bool(app.screen.query("#confirm-ok")))
        await pilot.press("escape")
        await wait_for(pilot, lambda: not app.screen.query("#confirm-ok"))
        assert app.query_one("#preset-tabs").value == "5"

        change_profile(app, personal.id)
        await wait_for(pilot, lambda: bool(app.screen.query("#confirm-ok")))
        button = app.screen.query_one("#confirm-cancel")
        await wait_for(
            pilot, lambda: button.region.area > 0 and app.get_widget_at(*button.region.center)[0] is button
        )
        assert await pilot.click(button, offset=(button.region.width // 2, button.region.height // 2))
        await wait_for(pilot, lambda: not app.screen.query("#confirm-ok"))
        assert app.query_one("#preset-profile").value == work.id
        assert app.query_one("#preset-tabs").value == "5"

        press(app, "reload")
        await wait_for(pilot, lambda: bool(app.screen.query("#confirm-ok")))
        button = app.screen.query_one("#confirm-ok")
        await wait_for(
            pilot, lambda: button.region.area > 0 and app.get_widget_at(*button.region.center)[0] is button
        )
        assert await pilot.click(button, offset=(button.region.width // 2, button.region.height // 2))
        await wait_for(pilot, lambda: app.query_one("#preset-tabs").value == "12")
        change_profile(app, personal.id)
        await wait_for(pilot, lambda: app.query_one("#preset-tabs").value == "8")
        assert app.query_one("#preset-profile").value == personal.id


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["switch", "reload", "cancel"])
async def test_late_loads_cannot_replace_the_current_form(editor_env, monkeypatch, change):
    app, _, manager, work, personal = editor_env
    started, release, completed = Event(), Event(), Event()
    original = presets.load_preset
    main_thread = get_ident()
    calls = []

    def load(paths, profile_id):
        assert get_ident() != main_thread
        calls.append(profile_id)
        result = original(paths, profile_id)
        if len(calls) == 2:
            started.set()
            assert release.wait(12)
            completed.set()
        return result

    monkeypatch.setattr(presets, "load_preset", load)
    async with app.run_test(size=(100, 25)) as pilot:
        try:
            await open_editor(app, pilot)
            press(app, "reload")
            assert await asyncio.to_thread(started.wait, 6)
            assert "Loading" in status(app)
            manager.update_launch_config(work.id, default_tabs=11)
            if change == "switch":
                change_profile(app, personal.id)
                expected = "8"
            elif change == "reload":
                press(app, "reload")
                expected = "11"
            else:
                await pilot.press("escape")
                await wait_for(pilot, lambda: app._mode == "browse")
                await open_editor(app, pilot)
                expected = "11"
            await wait_for(pilot, lambda: app.query_one("#preset-tabs").value == expected)
            release.set()
            assert await asyncio.to_thread(completed.wait, 6)
            await pilot.pause()
            assert app.query_one("#preset-tabs").value == expected
            assert len(calls) == 3
        finally:
            release.set()


@pytest.mark.asyncio
async def test_saving_guards_the_approved_draft_and_recovers_after_failure(editor_env, monkeypatch):
    app, _, manager, work, _ = editor_env
    started, release = Event(), Event()
    original = presets.save_preset
    main_thread = get_ident()
    attempts = []

    def save(paths, baseline, draft):
        assert get_ident() != main_thread
        attempts.append(draft)
        if len(attempts) == 1:
            started.set()
            assert release.wait(12)
            return presets.PresetResult(message="Storage busy. Try saving again.", category="storage_error")
        return original(paths, baseline, draft)

    monkeypatch.setattr(presets, "save_preset", save)
    async with app.run_test(size=(100, 25)) as pilot:
        try:
            await open_editor(app, pilot)
            app.query_one("#preset-tabs").value = "6"
            press(app, "save")
            press(app, "save")
            assert await asyncio.to_thread(started.wait, 6)
            assert "Saving" in status(app)
            assert all(
                app.query_one(f"#preset-{name}").disabled for name in ("save", "reload", "cancel", "profile")
            )
            await pilot.press("escape")
            assert app._mode == "preset" and len(attempts) == 1
            release.set()
            await wait_for(pilot, lambda: "Storage busy" in status(app))
            assert app.query_one("#preset-tabs").value == "6"
            assert manager.get_launch_config(work.id).default_tabs == 3
            press(app, "save")
            await wait_for(pilot, lambda: "saved" in status(app))
            assert attempts[0] == attempts[1]
            assert manager.get_launch_config(work.id).default_tabs == 6
        finally:
            release.set()


@pytest.mark.asyncio
async def test_deleted_profile_is_reported_without_discarding_its_draft(editor_env):
    app, _, manager, work, personal = editor_env
    async with app.run_test(size=(100, 25)) as pilot:
        await open_editor(app, pilot)
        app.query_one("#preset-tabs").value = "7"
        manager.delete(work.id)
        press(app, "save")
        await wait_for(pilot, lambda: "no longer exists" in status(app))
        assert app.query_one("#preset-tabs").value == "7"
        assert app.query_one("#preset-save").disabled
        change_profile(app, personal.id)
        await wait_for(pilot, lambda: bool(app.screen.query("#confirm-ok")))
        await pilot.press("y")
        await wait_for(pilot, lambda: app.query_one("#preset-tabs").value == "8")
