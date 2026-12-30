import json
from threading import Event, get_ident

import pytest
from typer.testing import CliRunner

from profiledock.cli import app as cli_app
from profiledock.data_root import DataPaths, resolve_data_root
from profiledock.process_manager import BrowserLaunchError
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend, tag_launch
from profiledock.tui.actions import ACTIONS_BY_ID
from profiledock.tui.preview import command_preview

TAG = "qa,[stage]'owner"
PROXY = "http://user:batch-example-secret@127.0.0.1:8001"


@pytest.fixture
def group(tmp_path, monkeypatch):
    monkeypatch.setattr("profiledock.capabilities.executable_candidate", lambda _: True)
    paths = resolve_data_root(tmp_path / "isolated data")
    manager = ProfileManager(paths)
    direct = manager.create("Lab [b]", engine="direct")
    playwright = manager.create("Playwright", engine="playwright")
    other = manager.create("Other", engine="direct")
    manager.set_tags(direct.id, [TAG])
    manager.set_tags(playwright.id, [TAG])
    manager.set_tags(other.id, [TAG.upper()])
    manager.update_launch_config(direct.id, default_tabs=2, browser="chrome", start_urls=["about:blank"])
    manager.update_launch_config(
        playwright.id,
        default_tabs=3,
        browser="chromium",
        proxy=PROXY,
        start_urls=["about:blank"],
        window_width=1000,
        window_height=600,
        user_agent="Synthetic User Agent",
        locale="en-GB",
        timezone="Europe/London",
    )
    manager.update_launch_config(other.id, default_tabs=1)
    return paths, manager, direct, playwright, other


def snapshot(root):
    return {
        path.relative_to(root): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }


def test_preview_is_read_only_and_preserves_exact_membership(group, monkeypatch):
    paths, _, direct, playwright, other = group
    runtime = paths.runtime_dir / direct.id
    runtime.mkdir()
    (runtime / "running.json").write_text(
        json.dumps({"pid": 345678, "port": 12345, "token": "a" * 32, "tabs": 2}), encoding="utf-8"
    )
    monkeypatch.setattr("profiledock.process_manager._alive", lambda pid: pid == 345678)
    monkeypatch.setattr("profiledock.process_manager._controller_available", lambda _state: False)
    before = snapshot(paths.root)
    preview = backend.preview_action(paths, "launch-tag", {"tag": f" {TAG} ", "tabs": ""})
    assert preview.tag_batch.data_root == paths.root
    assert preview.tag_batch.tag == TAG
    assert [row.profile_id for row in preview.tag_batch.targets] == [direct.id, playwright.id]
    first, second = preview.tag_batch.targets
    assert (first.status, first.engine, first.browser, first.tabs) == ("running", "direct", "chrome", 2)
    assert not first.eligible and second.eligible
    assert (second.status, second.engine, second.browser, second.tabs) == (
        "stopped",
        "playwright",
        "chromium",
        3,
    )
    assert not preview.plan.blockers
    rendered = backend.render_action_preview(preview).plain
    assert "1 of 2" in rendered and other.id not in rendered
    assert "Lab [b]" in rendered and TAG in rendered
    assert PROXY not in rendered and "batch-example-secret" not in repr(preview)
    assert "TUI only" in command_preview(ACTIONS_BY_ID["launch-tag"], {"tag": TAG}, paths.root)
    assert snapshot(paths.root) == before


def test_missing_tab_count_and_batch_override(group):
    paths, manager, direct, playwright, other = group
    manager.set_tags(other.id, [TAG])
    manager.update_launch_config(other.id, default_tabs=None)
    inherited = tag_launch.plan_tag_launch(paths, TAG, "")
    assert [(row.profile_id, row.tabs) for row in inherited.targets] == [
        (direct.id, 2),
        (playwright.id, 3),
        (other.id, None),
    ]
    assert "Set Tabs" in inherited.targets[-1].blocker
    explicit = tag_launch.plan_tag_launch(paths, TAG, "4")
    assert all(row.tabs == 4 and row.eligible for row in explicit.targets)
    missing = backend.preview_action(paths, "launch-tag", {"tag": "removed"})
    assert not missing.tag_batch.targets
    assert missing.plan.blockers == ["No profiles currently have this tag."]
    bad = backend.preview_action(paths, "launch-tag", {"tag": TAG, "tabs": "0"})
    assert bad.plan.blockers == ["Tabs must be a positive integer."]


def test_batch_runs_approved_profiles_only_and_continues_after_failure(group, monkeypatch):
    paths, manager, direct, playwright, other = group
    changed = manager.create("Settings change", engine="direct")
    remaining = manager.create("Remaining", engine="playwright")
    for profile in (changed, remaining):
        manager.set_tags(profile.id, [TAG])
        manager.update_launch_config(profile.id, default_tabs=4)
    plan = tag_launch.plan_tag_launch(paths, TAG, "")
    attempted = []

    def fail(data_dir, tabs, **kwargs):
        attempted.append((data_dir, tabs, kwargs))
        manager.delete(playwright.id)
        replacement = manager.create(playwright.id)
        manager.set_tags(replacement.id, [TAG])
        manager.set_tags(other.id, [TAG])
        manager.update_launch_config(changed.id, default_tabs=6)
        raise BrowserLaunchError(f"synthetic launcher error {PROXY}")

    def start(data_dir, tabs, **kwargs):
        attempted.append((data_dir, tabs, kwargs))

    monkeypatch.setattr(tag_launch, "start_direct_chrome", fail)
    monkeypatch.setattr(tag_launch, "start_controller", start)
    progress = []
    output = backend.run_tag_launch(paths, plan, lambda index, total: progress.append((index, total)))
    assert [(data_dir, tabs) for data_dir, tabs, _ in attempted] == [
        (direct.data_dir, 2),
        (remaining.data_dir, 4),
    ]
    assert attempted[0][2]["start_urls"] == ["about:blank"]
    assert attempted[-1][2]["runtime_dir"] == paths.runtime_dir / remaining.id
    assert progress == [(1, 4), (2, 4), (3, 4), (4, 4)]
    assert "1 started, 2 skipped, 1 failed" in output.body.plain
    assert "removed or no longer" in output.body.plain and "settings changed" in output.body.plain
    assert "batch-example-secret" not in output.body.plain
    assert "batch-example-secret" not in (paths.logs_dir / "profiledock.log").read_text(encoding="utf-8")
    assert manager.get(remaining.id).last_launched_at
    assert manager.resolve(playwright.id).last_launched_at is None
    assert manager.get(other.id).last_launched_at is None


def test_presets_pass_through_to_both_engines_and_batch_keeps_its_root(group, tmp_path, monkeypatch):
    paths, _, direct, playwright, _ = group
    batch = tag_launch.plan_tag_launch(paths, TAG, "")
    starts = []

    def start(data_dir, tabs, **kwargs):
        starts.append((data_dir, tabs, kwargs))

    monkeypatch.setattr(tag_launch, "start_direct_chrome", start)
    monkeypatch.setattr(tag_launch, "start_controller", start)
    with pytest.raises(ValueError, match="data root changed"):
        tag_launch.run_tag_launch(DataPaths.from_root(tmp_path / "different"), batch, lambda *_: None)
    assert not starts
    outcomes = tag_launch.run_tag_launch(paths, batch, lambda *_: None)
    assert [outcome.status for outcome in outcomes] == ["started", "started"]
    assert starts == [
        (
            direct.data_dir,
            2,
            {
                "runtime_dir": paths.runtime_dir / direct.id,
                "browser": "chrome",
                "start_urls": ["about:blank"],
            },
        ),
        (
            playwright.data_dir,
            3,
            {
                "runtime_dir": paths.runtime_dir / playwright.id,
                "headless": False,
                "startup_timeout": 30.0,
                "browser_channel": "chromium",
                "start_urls": ["about:blank"],
                "window_width": 1000,
                "window_height": 600,
                "proxy": PROXY,
                "user_agent": "Synthetic User Agent",
                "locale": "en-GB",
                "timezone": "Europe/London",
            },
        ),
    ]


def test_cli_tag_batch_still_prompts_for_missing_tabs_and_reports_json(group, monkeypatch):
    paths, manager, direct, playwright, other = group
    manager.set_tags(other.id, [TAG])
    manager.update_launch_config(other.id, default_tabs=None)
    starts = []

    def start(data_dir, tabs, **_kwargs):
        starts.append((data_dir, tabs))
        return {"pid": 123}

    monkeypatch.setattr("profiledock.cli.start_direct_chrome", start)
    monkeypatch.setattr("profiledock.cli.start_controller", start)
    runner = CliRunner()
    args = ["--data-root", str(paths.root)]
    command = ["launch", "--tag", TAG]
    non_interactive = runner.invoke(cli_app, [*args, "--non-interactive", *command, "--json"])
    assert non_interactive.exit_code == 0, non_interactive.output
    data = json.loads(non_interactive.output)["data"]
    assert (data["started"], data["failed"]) == (2, 1)
    assert data["outcomes"][-1]["profile"] == other.id
    assert "tab count is required" in data["outcomes"][-1]["error"]
    assert starts == [(direct.data_dir, 2), (playwright.data_dir, 3)]
    starts.clear()
    interactive = runner.invoke(cli_app, [*args, *command], input="5\n")
    assert interactive.exit_code == 0, interactive.output
    assert "How many tabs" in interactive.output and "3 started, 0 failed" in interactive.output
    assert starts == [(direct.data_dir, 2), (playwright.data_dir, 3), (other.data_dir, 5)]


def test_launch_timestamp_uses_the_started_profile_id(group, monkeypatch):
    paths, manager, direct, _, other = group
    plan = tag_launch.plan_tag_launch(paths, TAG.upper(), "")
    assert plan.targets[0].profile_id == other.id

    def replace_started_profile(*_args, **_kwargs):
        manager.delete(other.id)
        manager.rename(direct.id, other.id)

    monkeypatch.setattr(tag_launch, "start_direct_chrome", replace_started_profile)
    (outcome,) = tag_launch.run_tag_launch(paths, plan, lambda *_: None)
    assert outcome.status == "started"
    assert "timestamp could not be saved" in outcome.message
    assert manager.get(direct.id).last_launched_at is None


@pytest.fixture
def tui(group, monkeypatch):
    pytest.importorskip("textual")
    from profiledock.tui.app import ProfileDockApp

    paths, *_ = group
    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: paths))
    monkeypatch.setattr(backend, "detect_browsers", lambda: [])
    return ProfileDockApp()


async def wait_for(pilot, condition):
    for _ in range(100):
        if condition():
            return
        await pilot.pause(0.06)
    assert condition(), "The launch-by-tag workflow did not reach the expected state"


async def tab_to(tui, pilot, selector):
    target = tui.query_one(selector)
    for _ in tui.screen.focus_chain:
        if tui.focused is target:
            break
        await pilot.press("tab")
    assert tui.focused is target
    await wait_for(pilot, lambda: tui.screen.can_view_entire(target))


async def open_form(tui, pilot):
    await wait_for(pilot, lambda: tui._rows)
    await pilot.press("y")
    await wait_for(pilot, lambda: tui._mode == "form" and tui.query_one("#tag-options").option_count > 1)


def select_tag(tui, tag):
    options = tui.query_one("#tag-options")
    options.highlighted = options.get_option_index(tag)
    options.action_select()


async def preview_batch(tui, pilot):
    tui.query_one("#form-dry-run").press()
    await wait_for(pilot, lambda: tui._mode == "preview" and tui._operation_review.result is not None)


def output_text(tui):
    return str(tui.query_one("#output-body").content)


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["dark", "light"])
async def test_keyboard_workflow_at_minimum_size_uses_saved_tag_across_rail_filter(
    tui, group, monkeypatch, theme
):
    _, manager, direct, playwright, other = group
    started = []
    main_thread = get_ident()

    def start(data_dir, tabs, **_kwargs):
        assert get_ident() != main_thread
        started.append((data_dir, tabs))

    monkeypatch.setattr(tag_launch, "start_direct_chrome", start)
    monkeypatch.setattr(tag_launch, "start_controller", start)
    tui.theme = theme
    async with tui.run_test(size=(70, 18)) as pilot:
        await wait_for(pilot, lambda: tui._rows)
        await pilot.press("f3")
        tui.query_one("#profile-filter").value = other.id
        await pilot.press("enter")
        assert [row.profile_id for row in tui.query_one("#rail").rows] == [other.id]
        await pilot.press("/")
        deck = tui.query_one("#deck")
        deck_filter = tui.query_one("#deck-filter")
        deck_filter.value = "launch"
        await wait_for(pilot, lambda: deck.current_spec is not None and deck.current_spec.id == "launch")
        deck_filter.value = "Launch by Tag"
        await wait_for(pilot, lambda: tui.query_one("#deck").match_count == 1)
        await pilot.press("enter")
        await wait_for(pilot, lambda: tui._mode == "form" and tui.query_one("#tag-options").option_count > 1)
        form = tui.query_one("#form-pane")
        assert form.values()["tag"] == ""
        assert not tui.query("#form-submit")
        await tab_to(tui, pilot, "#tag-search")
        tui.query_one("#tag-search").value = "stage"
        await pilot.press("enter")
        options = tui.query_one("#tag-options")
        assert tui.focused is options
        offset = options.get_option_index(TAG) - (options.highlighted or 0)
        if offset:
            await pilot.press(*(["down" if offset > 0 else "up"] * abs(offset)))
        await pilot.press("enter")
        assert form.values()["tag"] == TAG
        assert TAG in options.get_option(TAG).prompt.plain
        await tab_to(tui, pilot, "#form-dry-run")
        await pilot.press("enter")
        await wait_for(pilot, lambda: tui._mode == "preview" and "2 of 2" in output_text(tui))
        assert direct.id in output_text(tui) and other.id not in output_text(tui)
        assert "TUI only" in output_text(tui)
        assert started == []
        await pilot.press("escape")
        assert tui._mode == "form" and form.values()["tag"] == TAG
        assert started == []
        await tab_to(tui, pilot, "#form-dry-run")
        await pilot.press("enter")
        await wait_for(
            pilot,
            lambda: tui._mode == "preview" and not tui.query_one("#operation-preview-continue").disabled,
        )
        await tab_to(tui, pilot, "#operation-preview-continue")
        await pilot.press("enter")
        await wait_for(pilot, lambda: tui._mode == "output" and not tui._busy)
        assert started == [(direct.data_dir, 2), (playwright.data_dir, 3)]
        assert "2 started, 0 skipped, 0 failed" in output_text(tui)
        assert manager.get(direct.id).last_launched_at and manager.get(playwright.id).last_launched_at


@pytest.mark.asyncio
async def test_confirmation_rechecks_membership_and_presets_before_dispatch(tui, group, monkeypatch):
    _, manager, direct, playwright, other = group
    started = []

    def start(data_dir, tabs, **_kwargs):
        started.append((data_dir, tabs))

    monkeypatch.setattr(tag_launch, "start_direct_chrome", start)
    monkeypatch.setattr(tag_launch, "start_controller", start)
    async with tui.run_test(size=(100, 26)) as pilot:
        await open_form(tui, pilot)
        select_tag(tui, TAG)
        await preview_batch(tui, pilot)
        manager.set_tags(other.id, [TAG])
        manager.update_launch_config(direct.id, default_tabs=5)
        proceed = tui.query_one("#operation-preview-continue")
        proceed.press()
        await wait_for(pilot, lambda: "The launch preview changed" in output_text(tui))
        assert "3 of 3" in output_text(tui) and "Tabs 5" in output_text(tui)
        assert not started
        proceed.press()
        await wait_for(pilot, lambda: tui._mode == "output" and not tui._busy)
        assert started == [(direct.data_dir, 5), (playwright.data_dir, 3), (other.data_dir, 1)]


@pytest.mark.asyncio
async def test_cancelled_preview_cannot_replace_the_next_selection(tui, monkeypatch):
    started, release, completed = Event(), Event(), Event()
    preview = backend.preview_action
    main_thread = get_ident()

    def delay(paths, action_id, values):
        assert get_ident() != main_thread
        result = preview(paths, action_id, values)
        if values["tag"] == TAG:
            started.set()
            assert release.wait(12)
            completed.set()
        return result

    monkeypatch.setattr(backend, "preview_action", delay)
    async with tui.run_test(size=(100, 26)) as pilot:
        try:
            await open_form(tui, pilot)
            select_tag(tui, TAG)
            tui.query_one("#form-dry-run").press()
            await wait_for(pilot, started.is_set)
            await pilot.press("escape")
            assert tui._mode == "form"
            select_tag(tui, TAG.upper())
            await preview_batch(tui, pilot)
            assert "1 of 1" in output_text(tui)
        finally:
            release.set()
        await wait_for(pilot, completed.is_set)
        await wait_for(pilot, lambda: not any(worker.group == "operation-preview" for worker in tui.workers))
        assert tui._operation_review.result.tag_batch.tag == TAG.upper()


@pytest.mark.asyncio
async def test_repeated_confirmation_dispatches_one_batch(tui, group, monkeypatch):
    from textual.widgets import Button

    _, _, direct, playwright, _ = group
    entered, release = Event(), Event()
    starts = []

    def start(data_dir, _tabs, **_kwargs):
        starts.append(data_dir)
        entered.set()
        assert release.wait(12)

    monkeypatch.setattr(tag_launch, "start_direct_chrome", start)
    monkeypatch.setattr(tag_launch, "start_controller", start)
    async with tui.run_test(size=(100, 26)) as pilot:
        try:
            await open_form(tui, pilot)
            select_tag(tui, TAG)
            await preview_batch(tui, pilot)
            proceed = tui.query_one("#operation-preview-continue", Button)
            proceed.press()
            proceed.post_message(Button.Pressed(proceed))
            await wait_for(pilot, entered.is_set)
            proceed.post_message(Button.Pressed(proceed))
            assert "launch 1 of 2" in output_text(tui)
        finally:
            release.set()
        await wait_for(pilot, lambda: tui._mode == "output" and not tui._busy)
        assert starts == [direct.data_dir, playwright.data_dir]


def test_manual_launch_from_form_and_tag(group, monkeypatch):
    paths, manager, _, _, _ = group
    manual = manager.create("Human", engine="manual")
    manager.set_tags(manual.id, ["personal"])
    calls = []

    def launch(*args, **kwargs):
        calls.append((args, kwargs))
        return {"pid": 42}

    monkeypatch.setattr(backend, "start_direct_chrome", launch)
    monkeypatch.setattr(tag_launch, "start_direct_chrome", launch)
    result = backend.run_action(paths, "launch", {"profile": manual.id, "tabs": "1", "engine": "manual"})
    assert result.ok
    plan = tag_launch.plan_tag_launch(paths, "personal", "1")
    assert plan.targets[0].engine == "manual"
    tag_launch.run_tag_launch(paths, plan, lambda *_: None)
    assert len(calls) == 2
    for args, kwargs in calls:
        assert args == (manual.data_dir, 1)
        assert kwargs == {"runtime_dir": manager.runtime_path(manual.id), "manual": True}


def test_unavailable_browser_is_blocked(manager, monkeypatch):
    p = manager.create("Demo", engine="manual")
    manager.set_tags(p.id, ["group"])
    monkeypatch.setattr(tag_launch, "browser_note", lambda _: (None, "unverified"))
    plan = tag_launch.plan_tag_launch(manager.paths, "group", "1")
    assert plan.targets[0].eligible
    monkeypatch.setattr(tag_launch, "browser_note", lambda _: (False, "unavailable"))
    blocked = tag_launch.plan_tag_launch(manager.paths, "group", "1")
    assert not blocked.targets[0].eligible
    assert blocked.targets[0].blocker == "unavailable"
    assert tag_launch.run_tag_launch(manager.paths, plan, lambda *_: True)[0].status == "skipped"


def test_mixed_availability(group, monkeypatch):
    paths, _, direct, playwright, _ = group
    monkeypatch.setattr("profiledock.capabilities._playwright_candidate", lambda *_: False)
    plan = tag_launch.plan_tag_launch(paths, TAG, "")
    first, second = plan.targets
    assert first.profile_id == direct.id and first.eligible
    assert second.profile_id == playwright.id and not second.eligible
    assert "unavailable" in second.blocker
    monkeypatch.setattr(tag_launch, "start_direct_chrome", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(tag_launch, "start_controller", lambda *_args, **_kwargs: pytest.fail("unavailable"))
    assert [o.status for o in tag_launch.run_tag_launch(paths, plan, lambda *_: True)] == [
        "started",
        "skipped",
    ]


def test_recheck_each_launch_when_browser_disappears(manager, monkeypatch):
    for name in ("One", "Two"):
        p = manager.create(name, engine="direct")
        manager.set_tags(p.id, ["group"])
    checks = iter([(True, "candidate"), (True, "candidate"), (False, "missing")])
    monkeypatch.setattr(tag_launch, "browser_note", lambda _: next(checks))
    plan = tag_launch.plan_tag_launch(manager.paths, "group", "1")
    started = []
    monkeypatch.setattr(
        tag_launch, "start_direct_chrome", lambda data, *args, **kwargs: started.append(data) or {}
    )
    outcomes = tag_launch.run_tag_launch(manager.paths, plan, lambda *_: True)
    assert [o.status for o in outcomes] == ["started", "skipped"]
    assert len(started) == 1 and outcomes[1].message == "missing"


@pytest.mark.parametrize("missing", ["playwright", "cryptography"])
def test_tag_requires_controller_dependencies_only_for_playwright(
    manager, monkeypatch, missing, tmp_path, executable_stub
):
    path = executable_stub(tmp_path / "Portable Browser.exe")
    for engine in ("manual", "playwright", "direct"):
        p = manager.create(engine, engine=engine)
        manager.update_launch_config(p, browser=str(path))
        manager.set_tags(p.id, ["group"])
    monkeypatch.setattr(
        "profiledock.capabilities.find_spec", lambda name: None if name == missing else object()
    )
    plan = tag_launch.plan_tag_launch(manager.paths, "group", "1")
    assert [t.eligible for t in plan.targets] == [True, False, True]
    assert missing in plan.targets[1].blocker
