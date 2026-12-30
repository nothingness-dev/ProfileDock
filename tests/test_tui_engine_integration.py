import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend, presets, tag_launch
from profiledock.tui.actions import ACTIONS_BY_ID
from profiledock.tui.preview import command_preview


@pytest.fixture
def env(tmp_path):
    paths = resolve_data_root(tmp_path / "synthetic root")
    manager = ProfileManager(paths)
    profile = manager.create("پروفایل", engine="playwright")
    manager.update_launch_config(
        profile.id, default_tabs=2, proxy="http://user:private@localhost:1234", locale="en-GB"
    )
    return paths, manager, manager.get(profile.id)


def test_incremental_recovery(env):
    paths, manager, p = env
    data = json.loads(paths.profiles_file.read_text())
    data["profiles"][0]["engine"] = "manual"
    paths.profiles_file.write_text(json.dumps(data))
    baseline = presets.load_preset(paths, p.id).preset
    before = paths.profiles_file.read_bytes()
    rejected = presets.save_preset(paths, baseline, replace(baseline.draft, tabs="4"))
    assert rejected.category == "invalid_input" and "Manual" in rejected.message
    assert paths.profiles_file.read_bytes() == before
    assert "private" not in repr(baseline) + baseline.launch_note
    for name in ("proxy", "locale"):
        result = presets.save_preset(paths, baseline, replace(baseline.draft, **{name: "-"}))
        assert result.preset, result.message
        baseline = result.preset
        assert getattr(manager.get_launch_config(p.id), name) is None
    assert manager.get(p.id).identity == p.identity


def test_manual_never_dispatches(env, monkeypatch):
    paths, manager, _ = env
    p = manager.create("native", engine="manual")
    send = Mock(return_value={"tabs": []})
    monkeypatch.setattr(backend, "send_controller_command", send)
    for action in ("tabs", "open-tab", "read", "shot", "cookies"):
        result = backend.run_action(paths, action, {"profile": p.id})
        assert result.exit_code and "Manual" in result.body.plain
    assert "Manual" in backend.list_tab_choices(paths, p.id).message
    send.assert_not_called()


def test_preview_and_temporary_clear(env, monkeypatch):
    paths, manager, p = env
    monkeypatch.setattr("profiledock.capabilities.executable_candidate", lambda _: True)
    launch = Mock(return_value={"pid": 1})
    monkeypatch.setattr(backend, "start_direct_chrome", launch)
    values = {"profile": p.id, "engine": "manual", "proxy": "-", "locale": "-"}
    before = paths.profiles_file.read_bytes()
    review = backend.preview_action(paths, "launch", values)
    assert not review.plan.blockers
    assert "manual" in backend.render_action_preview(review).plain
    assert paths.profiles_file.read_bytes() == before
    launch.assert_not_called()
    command = command_preview(ACTIONS_BY_ID["launch"], values, paths.root, p)
    assert "--proxy ''" in command or "ProcessStartInfo" in command
    assert backend.run_action(paths, "launch", values).exit_code == 0
    assert launch.call_args.kwargs["manual"] and "proxy" not in launch.call_args.kwargs
    assert manager.get_launch_config(p.id) == p.launch_config


def test_invalid_candidate(env, tmp_path, executable_stub):
    paths, manager, p = env
    path = executable_stub(tmp_path / "Fake Browser.exe")
    manager.update_launch_config(p.id, browser=str(path))
    path.write_text("ordinary text")
    path.chmod(0o755)
    manager.set_tags(p.id, ["group"])
    assert not tag_launch.plan_tag_launch(paths, "group", "").targets[0].eligible
    assert backend.preview_action(paths, "launch", {"profile": p.id}).plan.blockers


def test_blocked_runtime(env, monkeypatch):
    paths, manager, p = env
    from profiledock import capabilities

    report = capabilities.runtime_report(p, paths.runtime_dir / p.id)
    report.update(
        state="running",
        automation_state="blocked",
        browser_available=True,
        startup_failures=[{"index": 1, "category": "ACCESS_RESTRICTED"}],
    )
    monkeypatch.setattr(capabilities, "runtime_report", lambda *_: report)
    send = Mock(return_value={"tabs": []})
    monkeypatch.setattr(backend, "send_controller_command", send)
    result = backend.run_action(paths, "open-tab", {"profile": p.id})
    assert result.exit_code and "dialog" in result.body.plain
    send.assert_not_called()
    assert backend.run_action(paths, "tabs", {"profile": p.id}).exit_code == 0
    card = dict(backend.profile_card(paths, backend.ProfileRow(p, "running")))
    assert "blocked" in card["Automation"].plain and "ACCESS_RESTRICTED" in card["Startup"].plain


def test_presets_preserve_credentials_and_reject_dormant_conflicts(env):
    paths, manager, p = env
    baseline = presets.load_preset(paths, p.id).preset
    updated = presets.save_preset(
        paths, baseline, replace(baseline.draft, engine="playwright", user_agent="Agent", timezone="UTC")
    )
    assert updated.preset and "private" not in repr(updated)
    manager.set_engine(p, "manual")
    baseline = presets.load_preset(paths, p.id).preset
    assert baseline.inherited_engine == "manual" and baseline.engine == "playwright"
    original = paths.profiles_file.read_bytes()
    for change in ({"engine": "-"}, {"engine": "manual"}, {"proxy": "***"}, {"timezone": "bad/zone"}):
        result = presets.save_preset(paths, baseline, replace(baseline.draft, **change))
        assert result.category == "invalid_input" and "private" not in result.message
        assert original == paths.profiles_file.read_bytes()
    assert manager.get_launch_config(p.id).proxy == p.launch_config.proxy


@pytest.mark.parametrize(
    "overrides",
    [
        {"tabs": "0"},
        {"tabs": "-1"},
        {"tabs": "1", "urls": "about:blank,about:blank"},
        {"engine": "unknown"},
        {"flags": ["--remote-debugging-port=1"]},
        {"engine": "manual", "proxy": "-", "locale": "-", "headless": True},
    ],
)
def test_invalid_preview_matches_execution(env, overrides, monkeypatch):
    paths, manager, p = env
    values = {"profile": p.id, **overrides}
    launch = Mock()
    monkeypatch.setattr(backend, "start_controller", launch)
    monkeypatch.setattr(backend, "start_direct_chrome", launch)
    assert backend.preview_action(paths, "launch", values).plan.blockers
    assert not backend.run_action(paths, "launch", values).ok
    launch.assert_not_called()


def test_cancel_after_first_launch(env, monkeypatch):
    monkeypatch.setattr("profiledock.capabilities.executable_candidate", lambda _: True)
    from profiledock.tui.workers import ActionRequest

    paths, manager, p = env
    for target in (p, manager.create("D", engine="direct"), manager.create("M", engine="manual")):
        manager.set_tags(target.id, ["group"])
    request = ActionRequest("launch-tag", {})
    assert request.start()

    def start(*args, **kwargs):
        assert not request.dismiss()
        return {}

    monkeypatch.setattr(tag_launch, "start_controller", start)
    direct = Mock()
    monkeypatch.setattr(tag_launch, "start_direct_chrome", direct)
    result = backend.run_tag_launch(
        paths,
        tag_launch.plan_tag_launch(paths, "group", "2"),
        tag_launch.BatchProgress(lambda *_: None, lambda: request.cancel_remaining),
    )
    assert "1 started" in result.body.plain and "2 cancelled" in result.body.plain
    assert not result.ok and manager.get(p.id).last_launched_at
    direct.assert_not_called()


@pytest.mark.parametrize("state", ["starting", "closing", "error", "stale", "crashed", "running"])
def test_unavailable_runtime_never_sends(env, monkeypatch, state):
    from profiledock import capabilities

    paths, _, p = env
    report = capabilities.runtime_report(p, paths.runtime_dir / p.id)
    report.update(state=state, automation_state="unavailable")
    monkeypatch.setattr(capabilities, "runtime_report", lambda *_: report)
    send = Mock()
    monkeypatch.setattr(backend, "send_controller_command", send)
    for action in ("read", "shot", "open-tab", "tabs", "cookies"):
        assert not backend.run_action(paths, action, {"profile": p.id}).ok
    send.assert_not_called()


def test_missing_dependency_and_launcher(env, monkeypatch, tmp_path):
    paths, _, p = env
    monkeypatch.setattr("profiledock.capabilities.find_spec", lambda _: None)
    assert "dependency" in backend.preview_action(paths, "launch", {"profile": p.id}).plan.blockers[0]
    launcher = tmp_path / "Launcher"
    launcher.write_text("#!/bin/sh\ntouch " + str(tmp_path / "ran"))
    launcher.chmod(0o755)
    monkeypatch.setattr(backend, "system_browser_executable", lambda _: launcher)
    assert all("unverified" in b.label() for b in backend.detect_browsers())
    assert not (tmp_path / "ran").exists()


async def wait_until(pilot, condition):
    for _ in range(150):
        if condition():
            return
        await pilot.pause(0.05)
    assert condition()


@pytest.mark.asyncio
async def test_manual_form_and_recovery_pilot(env, monkeypatch):
    from profiledock.tui.app import ProfileDockApp

    paths, manager, p = env
    manual = manager.create("Native", engine="manual")
    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: paths))
    app = ProfileDockApp()
    async with app.run_test(size=(70, 18)) as pilot:
        await wait_until(pilot, lambda: len(app._rows) == 2)
        await app.begin_action(ACTIONS_BY_ID["launch-preset"], p.id)
        await wait_until(pilot, lambda: not app.query_one("#preset-save").disabled)
        assert not app.query_one("#preset-proxy").value
        app.query_one("#preset-proxy").value = "-"
        app.query_one("#preset-locale").value = "-"
        app.query_one("#preset-engine-input").value = "manual"
        app.query_one("#preset-save").press()
        await wait_until(pilot, lambda: "saved." in str(app.query_one("#preset-status").content))
        cfg = manager.get_launch_config(p.id)
        assert cfg.engine == "manual" and cfg.proxy is None and cfg.locale is None
        await pilot.press("escape")
        await wait_until(pilot, lambda: app._mode == "browse")
        await pilot.resize_terminal(125, 40)
        await app.begin_action(ACTIONS_BY_ID["cookies"], manual.id)
        await wait_until(pilot, lambda: app.query_one("#form-submit").disabled)
        assert "Manual" in str(app.query_one("#form-validation").content)
        await pilot.press("escape")
        await wait_until(pilot, lambda: app._mode == "browse")


@pytest.mark.asyncio
async def test_launch_switch_preview_pilot(env, monkeypatch):
    from profiledock.tui.app import ProfileDockApp

    paths, manager, p = env
    manual = manager.create("Native", engine="manual")
    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: paths))
    monkeypatch.setattr("profiledock.capabilities.executable_candidate", lambda _: True)
    spawn = Mock(return_value={"pid": 1})
    monkeypatch.setattr(backend, "start_direct_chrome", spawn)
    app = ProfileDockApp()
    async with app.run_test(size=(100, 32)) as pilot:
        await wait_until(pilot, lambda: len(app._rows) == 2)
        await app.begin_action(ACTIONS_BY_ID["launch"], p.id)
        await pilot.pause()
        await pilot.press("ctrl+o")
        editor = app.query_one("#field-urls")
        editor.focus()
        url = "https://example.test/a,b?next=x,y"
        editor.load_text(url)
        editor.move_cursor((0, len(url)))
        await pilot.press("enter")
        editor.insert("about:blank")
        await pilot.pause()
        assert app.query_one("#form-pane").values()["urls"] == [url, "about:blank"]
        await pilot.press("tab")
        assert app.focused is not editor
        app.query_one("#field-tabs").value = "7"
        app.query_one("#field-proxy").value = "http://user:private@localhost"
        app.query_one("#toggle-headless").value = True
        options = app.query_one("#picker-profile VimOptionList")
        options.highlighted = options.get_option_index(manual.id)
        options.action_select()
        await pilot.pause()
        form = app.query_one("#form-pane")
        values = form.values()
        assert (
            values["profile"] == manual.id
            and not values["proxy"]
            and not values["headless"]
            and not values["tabs"]
            and not values["urls"]
        )
        assert app.query_one("#field-proxy").disabled
        app.query_one("#form-dry-run").press()
        await wait_until(pilot, lambda: app._operation_review and app._operation_review.result)
        assert "private" not in str(app.query_one("#output-body").content)
        spawn.assert_not_called()
        assert not app._operation_review.result.plan.blockers
        app.query_one("#operation-preview-continue").press()
        await wait_until(pilot, lambda: app._mode == "output" and not app._busy)
        assert spawn.call_count == 1 and spawn.call_args.kwargs["manual"]


def test_saved_url_secrets_and_masked_proxy_are_never_written_back(env):
    paths, manager, p = env
    urls = ["http://u:synthetic@localhost/path?token=synthetic#private", "about:blank"]
    manager.update_launch_config(p.id, start_urls=urls)
    baseline = presets.load_preset(paths, p.id).preset
    assert "synthetic" not in baseline.draft.urls
    before = paths.profiles_file.read_bytes()
    result = presets.save_preset(
        paths, baseline, replace(baseline.draft, proxy="http://user:***@localhost:1234")
    )
    assert result.category == "invalid_input" and paths.profiles_file.read_bytes() == before
    saved = presets.save_preset(paths, baseline, replace(baseline.draft, tabs="3")).preset
    assert saved and manager.get_launch_config(p.id).start_urls == urls
    assert presets.save_preset(paths, saved, replace(saved.draft, urls="-")).preset
    assert not manager.get_launch_config(p.id).start_urls


def test_attached_session_never_requests_replacement(env, monkeypatch):
    from profiledock import capabilities

    paths, _, p = env
    report = capabilities.runtime_report(p, paths.runtime_dir / p.id)
    report.update(
        state="running", automation_state="ready", browser_available=True, capabilities=report["supported"]
    )
    monkeypatch.setattr(capabilities, "runtime_report", lambda *_: report)
    send = Mock(return_value={"cookies": []})
    monkeypatch.setattr(backend, "send_controller_command", send)
    for action in ("read", "shot", "open-tab", "cookies"):
        assert backend.run_action(paths, action, {"profile": p.id}).ok
        assert send.call_args.kwargs["auto_start_headless"] is False


@pytest.mark.asyncio
async def test_late_control_probe_cannot_disable_another_profile(env, monkeypatch):
    from threading import Event, get_ident

    from profiledock.tui.app import ProfileDockApp
    from profiledock.tui.runtime import session_report

    paths, manager, p = env
    manual = manager.create("Native", engine="manual")
    entered, release = Event(), Event()
    main_thread = get_ident()

    def probe(paths, profile):
        assert get_ident() != main_thread
        if profile.id == manual.id:
            entered.set()
            assert release.wait(10)
        return session_report(paths, profile)

    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: paths))
    monkeypatch.setattr("profiledock.tui.app.session_report", probe)
    app = ProfileDockApp()
    async with app.run_test(size=(90, 30)) as pilot:
        await wait_until(pilot, lambda: len(app._rows) == 2)
        try:
            await app.begin_action(ACTIONS_BY_ID["cookies"], manual.id)
            await wait_until(pilot, entered.is_set)
            options = app.query_one("#picker-profile VimOptionList")
            options.highlighted = options.get_option_index(p.id)
            options.action_select()
            await wait_until(pilot, lambda: app.query_one("#form-pane").values()["profile"] == p.id)
        finally:
            release.set()
        await app.workers.wait_for_complete()
        assert not app.query_one("#form-submit").disabled
        assert "Manual" not in str(app.query_one("#form-validation").content)


@pytest.mark.asyncio
async def test_manual_override_requires_explicit_clears_pilot(env, monkeypatch):
    from profiledock.tui.app import ProfileDockApp

    paths, _, p = env
    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: paths))
    app = ProfileDockApp()
    async with app.run_test(size=(80, 25)) as pilot:
        await wait_until(pilot, lambda: app._rows)
        await app.begin_action(ACTIONS_BY_ID["launch"], p.id)
        await pilot.pause()
        form = app.query_one("#form-pane")
        app.query_one("#choice-engine").set_value("manual")
        await pilot.pause()
        assert form.validate()
        assert app.query_one("#field-user_agent").disabled
        for key in ("proxy", "locale"):
            app.query_one("#field-" + key).value = "-"
        await pilot.pause()
        assert not form.validate()
        assert "private" not in form.preview_command(form.values())
        assert not form.values()["flags"] and not form.values()["headless"]


def test_launch_url_boundaries(env):
    from profiledock.tui.actions import build_argv
    from profiledock.tui.launch import form_plan

    _, _, p = env
    url = "https://example.test/a,b?next=x,y"
    for raw in (url, [url], url + "\r\nabout:blank"):
        values = {"tabs": "2", "urls": raw, "profile": p.id}
        expected = (url, "about:blank") if isinstance(raw, str) and "\n" in raw else (url,)
        assert form_plan(p, values)[0].urls == expected
        argv = build_argv(ACTIONS_BY_ID["launch"], values)
        assert tuple(argv[i + 1] for i, v in enumerate(argv) if v == "--url") == expected


def test_comma_before_scheme_is_part_of_query(env):
    from profiledock.tui.actions import build_argv
    from profiledock.tui.launch import form_plan

    _, _, p = env
    url = "https://example.test/a?list=x,https://example.test/b"
    for raw in (url, [url]):
        values = {"tabs": "1", "urls": raw, "profile": p.id}
        assert form_plan(p, values)[0].urls == (url,)
        assert build_argv(ACTIONS_BY_ID["launch"], values)[-2:] == ["--url", url]
