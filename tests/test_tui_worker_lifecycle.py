import json
from threading import Event
from time import monotonic

import pytest
from rich.text import Text

from profiledock.data_root import resolve_data_root
from profiledock.process.state import RUNNING_STATE_PROTOCOL_VERSION
from profiledock.process_manager import state_path
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend
from profiledock.tui.app import ProfileDockApp


@pytest.fixture
def ui(tmp_path, monkeypatch):
    paths = resolve_data_root(tmp_path / "isolated")
    manager = ProfileManager(paths)
    manager.create("Alpha")
    manager.create("Beta")
    app = ProfileDockApp()
    monkeypatch.setattr(app, "_resolve_paths", lambda: paths)
    monkeypatch.setattr(backend, "detect_browsers", lambda: [])
    return app


async def until(pilot, predicate):
    deadline = monotonic() + 8
    while not predicate():
        assert monotonic() < deadline
        await pilot.pause(0.02)


def body(app):
    return str(app.query_one("#output-body").content)


def test_refresh_does_not_clean_runtime_or_migrate_metadata(tmp_path, monkeypatch):
    paths = resolve_data_root(tmp_path)
    profile = ProfileManager(paths).create("Test")
    state = state_path(profile.data_dir, paths.runtime_dir / profile.id)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps(
            dict(
                profile_id=profile.id,
                protocol_version=RUNNING_STATE_PROTOCOL_VERSION,
                engine="direct",
                pid=12345,
                launcher_pid=12345,
                tabs=1,
                channel="chrome",
                status="running",
                started_at=profile.created_at,
                process_create_time=100.0,
            )
        )
    )
    monkeypatch.setattr("profiledock.process_manager._is_matching_process", lambda *a, **kw: False)
    before = state.read_bytes()
    assert backend.list_profile_rows(paths)[0].status == "stale"
    assert state.read_bytes() == before
    paths.profiles_file.write_text(json.dumps([profile.to_dict()]))
    original = paths.profiles_file.read_bytes()
    assert backend.list_profile_rows(paths)[0].profile_id == profile.id
    assert paths.profiles_file.read_bytes() == original


@pytest.mark.asyncio
async def test_busy_mutation_keeps_result_and_blocks_exit(ui, monkeypatch):
    started, release = Event(), Event()
    calls = []

    def run(paths, action, values):
        calls.append(action)
        started.set()
        assert release.wait(12)
        return backend.ActionResult(0, Text("Rename complete"))

    monkeypatch.setattr(backend, "run_action", run)
    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        await pilot.press("r")
        form = ui.query_one("#form-pane")
        form.query_one("#field-new_name").value = "Changed"
        form.submit()
        form.submit()
        try:
            await until(pilot, started.is_set)
            await pilot.press("escape")
            assert ui._busy and ui._mode == "output"
            await pilot.press("q", "ctrl+c", "ctrl+q")
            ui.exit()
            assert ui.is_running and ui._busy and not ui._stopping
        finally:
            release.set()
        await until(pilot, lambda: not ui._busy)
        assert calls == ["rename"] and "Rename complete" in body(ui)


@pytest.mark.asyncio
async def test_failed_worker_hides_secrets_and_allows_next_action(ui, monkeypatch):
    def fail(*args):
        raise RuntimeError("private-cookie-42 token=secret")

    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        with monkeypatch.context() as patch:
            patch.setattr(backend, "run_action", fail)
            await pilot.press("l")
            await until(pilot, lambda: not ui._busy)
            assert "private-cookie" not in body(ui) and "secret" not in body(ui)
            assert "internal_error" in body(ui)
        await pilot.press("escape", "s")
        await until(pilot, lambda: not ui._busy)
        assert "Alpha" in body(ui)


@pytest.mark.asyncio
async def test_dismissed_read_cannot_release_new_action(ui, monkeypatch):
    started, release = Event(), Event()

    def run(paths, action, values):
        if action == "list":
            started.set()
            assert release.wait(12)
            return backend.ActionResult(1, Text("old result"))
        return backend.ActionResult(0, Text("new result"))

    monkeypatch.setattr(backend, "run_action", run)
    async with ui.run_test() as pilot:
        try:
            await pilot.press("l")
            await until(pilot, started.is_set)
            await pilot.press("escape", "s")
            assert ui._mode == "output" and "new result" in body(ui)
        finally:
            release.set()
        await ui.workers.wait_for_complete()
        assert "new result" in body(ui) and not ui._busy


@pytest.mark.asyncio
async def test_refresh_coalesces_bursts_and_recovers(ui, monkeypatch):
    started, release = Event(), Event()
    calls = []
    read = backend.list_profile_rows

    def slow(paths, with_sizes):
        calls.append(with_sizes)
        if len(calls) == 1:
            started.set()
            assert release.wait(12)
            return []
        return read(paths, with_sizes)

    def locked(*args, **kwargs):
        from profiledock.storage import MetadataLockedError

        raise MetadataLockedError("locked")

    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        with monkeypatch.context() as patch:
            patch.setattr(backend, "list_profile_rows", locked)
            ui.refresh_profiles()
            await until(pilot, lambda: ui._refresh_failed)
            assert len(ui._rows) == 2
        monkeypatch.setattr(backend, "list_profile_rows", slow)
        ui._periodic_refresh()
        try:
            await until(pilot, started.is_set)
            for _ in range(50):
                ui._periodic_refresh()
                ui.refresh_profiles()
            ui.refresh_profiles(with_sizes=True)
            assert sum(worker.group == "profiles" for worker in ui.workers) == 1
            ProfileManager(ui._paths).delete("Beta")
        finally:
            release.set()
        await until(pilot, lambda: not ui._jobs.active("profiles"))
        assert calls == [False, True] and not ui._refresh_failed
        assert [row.name for row in ui._rows] == ["Alpha"]


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["dark", "light"])
async def test_aba_inspector_latest_request_wins(ui, monkeypatch, theme):
    started, release = Event(), Event()
    delivered = []
    calls = []

    def card(paths, row):
        calls.append(row.name)
        if len(calls) == 1:
            started.set()
            assert release.wait(12)
            raise RuntimeError("obsolete")
        return [("name", Text(row.name))]

    monkeypatch.setattr(backend, "profile_card", card)
    ui.theme = theme
    async with ui.run_test(size=(70, 18)) as pilot:
        try:
            await until(pilot, started.is_set)
            rail = ui.query_one("#rail")
            cards = ui.query_one("#cards")
            monkeypatch.setattr(cards, "show_entries", lambda title, *args: delivered.append(title))
            rail.focus()
            await pilot.press("down")
            await until(pilot, lambda: "Profile: Beta" in delivered)
            await pilot.press("up")
            await until(pilot, lambda: delivered[-1] == "Profile: Alpha")
        finally:
            release.set()
        await ui.workers.wait_for_complete()
        assert delivered == ["Profile: Beta", "Profile: Alpha"]
        assert "Could not read" not in str(cards.content) and rail.has_focus


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        "launch",
        "launch-tag",
        "backup",
        "restore",
        "delete",
        "close-tab",
        "cookies",
        "shot",
        "read",
        "close",
        "open-tab",
    ],
)
async def test_duplicate_dispatch_and_late_progress(ui, monkeypatch, action):
    from profiledock.tui.actions import ACTIONS_BY_ID

    started, release = Event(), Event()
    calls = []
    progress = []

    def run(*args):
        calls.append(action)
        if action == "launch-tag":
            progress.append(args[-1])
            args[-1](1, 1)
        started.set()
        assert release.wait(12)
        return backend.ActionResult(0, Text("Finished"))

    monkeypatch.setattr(backend, "run_action", run)
    monkeypatch.setattr(backend, "run_tag_launch", run)
    async with ui.run_test(size=(120, 36)) as pilot:
        await until(pilot, lambda: ui._rows)
        opts = {"cookies": {"clear_all": True}, "read": {"url": "http://localhost/"}}.get(action, {})
        batch = object() if action == "launch-tag" else None
        try:
            for _ in range(3):
                ui._execute(ACTIONS_BY_ID[action], opts, batch)
            await until(pilot, started.is_set)
            ui.action_step_back()
            assert ui._busy and ui._mode == "output"
        finally:
            release.set()
        await until(pilot, lambda: not ui._busy)
        for callback in progress:
            callback(1, 1)
        await pilot.pause()
        assert "Finished" in body(ui) and calls == [action]
        assert ui.query_one("#output-pane")._busy_timer is None


@pytest.mark.asyncio
async def test_queue_dismissal_and_root_change_prevent_mutation(ui, monkeypatch, tmp_path):
    pending = []
    calls = []
    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        submit = ui._launch_worker

        def hold(fn, on_done, group):
            if group == "action":
                pending.append((fn, on_done))
            else:
                submit(fn, on_done, group)

        monkeypatch.setattr(ui, "_launch_worker", hold)
        monkeypatch.setattr(backend, "run_action", lambda *args: calls.append(args))
        for _ in range(2):
            await pilot.press("r")
            form = ui.query_one("#form-pane")
            form.query_one("#field-new_name").value = "Changed"
            form.submit()
            await until(pilot, lambda: ui._busy)
            if len(pending) == 1:
                await pilot.press("escape")
        fn, deliver = pending[0]
        deliver(fn())
        assert ui._busy and ui._mode == "output"
        ui._paths = resolve_data_root(tmp_path / "second")
        fn, deliver = pending[1]
        deliver(fn())
        assert not ui._busy and not calls and not body(ui)


@pytest.mark.asyncio
async def test_confirmation_callback_cannot_approve_newer_dialog(ui, monkeypatch):
    callbacks = []
    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        await pilot.press("x")
        form = ui.query_one("#form-pane")
        monkeypatch.setattr(ui, "push_screen", lambda modal, callback: callbacks.append(callback))
        form.submit()
        await until(pilot, lambda: len(callbacks) == 1)
        callbacks[0](False)
        form.submit()
        await until(pilot, lambda: len(callbacks) == 2)
        callbacks[0](True)
        assert ui._pending and not ui._busy
        callbacks[1](False)
        assert not ui._pending
        assert len(ProfileManager(ui._paths).list_profiles()) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["schedule", "deliver", "cancel"])
async def test_action_error_boundaries(ui, monkeypatch, failure):
    import asyncio

    def fail(*args, **kwargs):
        if failure == "cancel":
            raise asyncio.CancelledError
        raise RuntimeError("do-not-log")

    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        with monkeypatch.context() as patch:
            if failure == "schedule":
                patch.setattr(ui, "run_worker", fail)
            elif failure == "deliver":
                patch.setattr(ui, "_apply_result", fail)
            else:
                patch.setattr(backend, "run_action", fail)
            await pilot.press("s")
            await until(pilot, lambda: not ui._busy)
            assert "do-not-log" not in body(ui)
            assert "before retrying" in body(ui)
            assert ui.query_one("#output-pane")._busy_timer is None
        await pilot.press("escape", "s")
        await until(pilot, lambda: "Alpha" in body(ui))


@pytest.mark.asyncio
@pytest.mark.parametrize("editor,view", [("edit-tags", "tag"), ("launch-preset", "preset")])
async def test_editor_start_failure_and_draft_recovery(ui, monkeypatch, editor, view):
    from profiledock.tui.actions import ACTIONS_BY_ID

    def fail(*args, **kwargs):
        raise RuntimeError("do-not-log")

    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        await ui.begin_action(ACTIONS_BY_ID[editor])
        widget = ui.query_one(f"#{view}-view")
        await until(pilot, lambda: widget._baseline is not None)
        if view == "tag":
            widget.query_one("#tag-values").load_text("draft")
        else:
            widget.query_one("#preset-tabs").value = "7"
        with monkeypatch.context() as patch:
            patch.setattr(widget, "run_worker", fail)
            widget._save()
            assert not widget._saving and not widget._loading
            assert "do-not-log" not in str(widget.query_one(f"#{view}-status").content)
        widget._save()
        await until(pilot, lambda: not widget._saving)
        current = ProfileManager(ui._paths).resolve("Alpha")
        if view == "tag":
            assert current.tags == ["draft"]
        else:
            assert current.launch_config.default_tabs == 7


@pytest.mark.asyncio
async def test_preview_failure_and_recovery(ui, monkeypatch, tmp_path):
    def fail(*args):
        raise RuntimeError("private-value")

    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        await pilot.press("b")
        form = ui.query_one("#form-pane")
        archive = tmp_path / "archive.tar.gz"
        form.query_one("#field-output").value = str(archive)
        with monkeypatch.context() as patch:
            patch.setattr(backend, "preview_action", fail)
            form.submit(preview=True)
            await until(pilot, lambda: "Preview failed" in body(ui))
            assert ui.query_one("#operation-preview-continue").disabled
            assert "private-value" not in body(ui)
        await pilot.press("escape")
        form.submit(preview=True)
        await until(pilot, lambda: "Ready" in body(ui))
        assert not archive.exists()


@pytest.mark.asyncio
async def test_exit_discards_pending_refresh(ui, monkeypatch):
    import asyncio

    started, release, completed = Event(), Event(), Event()

    def read(*args, **kwargs):
        started.set()
        assert release.wait(12)
        completed.set()
        return []

    try:
        async with ui.run_test() as pilot:
            await until(pilot, lambda: ui._rows)
            monkeypatch.setattr(backend, "list_profile_rows", read)
            ui.refresh_profiles()
            await until(pilot, started.is_set)
            ui.action_quit_app()
            assert ui._stopping
    finally:
        release.set()
    assert await asyncio.to_thread(completed.wait, 5)
    assert len(ui._rows) == 2


@pytest.mark.asyncio
async def test_initial_refresh_does_not_preselect_all(ui, monkeypatch):
    started, release = Event(), Event()
    read = backend.list_profile_rows

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(12)
        return read(*args, **kwargs)

    monkeypatch.setattr(backend, "list_profile_rows", slow)
    async with ui.run_test() as pilot:
        try:
            await until(pilot, started.is_set)
            await pilot.press("b")
            form = ui.query_one("#form-pane")
            assert form.values()["target"] == ""
        finally:
            release.set()
        await until(pilot, lambda: ui._rows)
        assert not form.values()["target"]
        assert form.validate()


@pytest.mark.asyncio
async def test_cancelled_textual_waiter_cannot_release_running_mutation(ui, monkeypatch):
    started, release = Event(), Event()

    def run(*args):
        started.set()
        assert release.wait(12)
        return backend.ActionResult(0, Text("Completed once"))

    monkeypatch.setattr(backend, "run_action", run)
    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        await pilot.press("r")
        form = ui.query_one("#form-pane")
        form.query_one("#field-new_name").value = "Changed"
        form.submit()
        try:
            await until(pilot, started.is_set)
            next(w for w in ui.workers if w.group == "action").cancel()
            await pilot.press("escape")
            assert ui._busy and ui._mode == "output"
        finally:
            release.set()
        await until(pilot, lambda: not ui._busy)
        assert "Completed once" in body(ui)


@pytest.mark.asyncio
async def test_cancel_before_worker_starts_releases_guard(ui, monkeypatch):
    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        original = ui.run_worker

        def start(*args, **kwargs):
            worker = original(*args, **kwargs)
            if worker.group == "action":
                worker.cancel()
            return worker

        with monkeypatch.context() as patch:
            patch.setattr(ui, "run_worker", start)
            await pilot.press("l")
            await until(pilot, lambda: not ui._busy)
            assert "internal_error" in body(ui)
            assert not ui._jobs.active("action")
        await pilot.press("escape", "s")
        await until(pilot, lambda: "Alpha" in body(ui))


@pytest.mark.asyncio
async def test_restore_preflight_bound_to_form(ui, monkeypatch, tmp_path):
    from pathlib import Path
    from threading import get_ident

    entered, release = Event(), Event()
    archive = tmp_path / "test.tar.gz"
    main = get_ident()
    is_file = Path.is_file
    calls = []

    def slow(path):
        if path == archive:
            calls.append(get_ident())
            entered.set()
            assert release.wait(12)
            return True
        return is_file(path)

    async with ui.run_test() as pilot:
        await until(pilot, lambda: ui._rows)
        await pilot.press("u")
        form = ui.query_one("#form-pane")
        form.query_one("#field-archive").value = str(archive)
        monkeypatch.setattr(Path, "is_file", slow)
        try:
            form.submit()
            form.submit()
            await until(pilot, entered.is_set)
            await pilot.press("escape", "u")
            form.query_one("#field-archive").value = str(archive)
        finally:
            release.set()
        await until(pilot, lambda: not ui._jobs.active("archive-check"))
        assert len(calls) == 1 and calls[0] != main
        assert ui._pending is None
        missing = tmp_path / "missing.tar.gz"
        form.query_one("#field-archive").value = str(missing)
        await pilot.pause()
        form.submit()
        await until(pilot, lambda: "Archive unavailable" in str(form.query_one("#form-validation").content))
        assert not ui._pending and form.values()["archive"] == str(missing)


@pytest.mark.asyncio
async def test_backup_worker_rejects_late_changes_and_recovers(ui, tmp_path, monkeypatch):
    from pathlib import Path

    from profiledock import backup
    from profiledock.tui.actions import ACTIONS_BY_ID
    from profiledock.tui.backend import ALL_PROFILES

    paths = ui._resolve_paths()
    data = Path(ProfileManager(paths).list_profiles()[0].data_dir)
    output = tmp_path / "work.tar.gz"
    values = {"target": ALL_PROFILES, "output": str(output)}
    verify = backup._verify_archive_structure
    calls = []

    def mutate(path):
        verify(path)
        calls.append(path)
        if len(calls) == 1:
            (data / "new").write_text("synthetic-secret")

    monkeypatch.setattr(backup, "_verify_archive_structure", mutate)
    async with ui.run_test(size=(120, 36)) as pilot:
        await until(pilot, lambda: ui._rows)
        preview = backend.preview_action(paths, "backup", values)
        assert not preview.plan.blockers and not output.exists()
        values["_plan"] = preview.plan
        ui._execute(ACTIONS_BY_ID["backup"], values)
        ui._execute(ACTIONS_BY_ID["backup"], values)
        await until(pilot, lambda: not ui._busy)
        assert len(calls) == 1 and not output.exists()
        assert "changed during backup" in body(ui) and "synthetic-secret" not in body(ui)
        ui.action_step_back()
        values["_plan"] = backend.preview_action(paths, "backup", values).plan
        ui._execute(ACTIONS_BY_ID["backup"], values)
        await until(pilot, lambda: not ui._busy)
        assert output.exists() and "Backup created successfully" in body(ui)
