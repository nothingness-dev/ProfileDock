from __future__ import annotations

import asyncio
import json
from pathlib import Path
from threading import Event, get_ident

import pytest

from profiledock.backup import create_backup_archive, is_encrypted_archive, verify_backup_archive
from profiledock.data_root import DataPaths, resolve_data_root
from profiledock.operation_plans import OperationPlan, plan_restore
from profiledock.profile_manager import ProfileManager
from profiledock.tui import backend
from profiledock.tui.actions import ALL_PROFILES


@pytest.fixture
def work_profile(tmp_path):
    paths = resolve_data_root(tmp_path / "data")
    manager = ProfileManager(paths)
    profile = manager.create("Work", engine="direct")
    (Path(profile.data_dir) / "marker.txt").write_bytes(b"some browser data")
    return paths, manager, profile


@pytest.fixture
def tui(monkeypatch, work_profile):
    pytest.importorskip("textual")
    from profiledock.tui.app import ProfileDockApp

    paths, _, _ = work_profile
    monkeypatch.setattr(ProfileDockApp, "_resolve_paths", staticmethod(lambda: paths))
    return ProfileDockApp()


def snapshot(root):
    return {
        str(path.relative_to(root)): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }


async def wait_for(pilot, condition):
    for _ in range(80):
        if condition():
            return
        await pilot.pause(0.1)
    assert condition(), "TUI did not reach the expected state"


async def click_ready(tui, pilot, selector):
    def ready():
        button = tui.screen.query(selector).first() if tui.screen.query(selector) else None
        return (
            button is not None
            and not button.disabled
            and not button.has_class("-active")
            and button.region.area > 0
            and tui.get_widget_at(*button.region.center)[0] is button
        )

    await wait_for(pilot, ready)
    button = tui.screen.query_one(selector)
    assert await pilot.click(button, offset=(button.region.width // 2, button.region.height // 2))


def preview_text(tui):
    return str(tui.query_one("#output-body").content)


async def open_form(tui, pilot, hotkey):
    await wait_for(pilot, lambda: tui._rows)
    await pilot.press(hotkey)
    await wait_for(pilot, lambda: tui._mode == "form")
    return tui.query_one("#form-pane")


def test_delete_preview_blocks_running_profile_without_upgrading_state(tmp_path, monkeypatch, work_profile):
    paths, _, profile = work_profile
    runtime = paths.runtime_dir / profile.id
    runtime.mkdir()
    (runtime / "running.json").write_text(
        json.dumps({"pid": 345678, "port": 12345, "token": "a" * 32, "tabs": 1}),
        encoding="utf-8",
    )
    monkeypatch.setattr("profiledock.process_manager._alive", lambda pid: pid == 345678)
    monkeypatch.setattr("profiledock.process_manager._controller_available", lambda state: False)
    before = snapshot(tmp_path)

    preview = backend.preview_action(paths, "delete", {"profile": profile.id})
    text = backend.render_operation_plan(preview.plan).plain
    assert "active or ambiguous runtime" in text
    assert str(Path(profile.data_dir).parent) in text
    assert str(runtime) in text
    assert str(paths.profiles_file) in text
    assert snapshot(tmp_path) == before


def test_backup_preview_keeps_flags_and_tui_encryption_policy(tmp_path, monkeypatch, work_profile):
    paths, manager, profile = work_profile
    second = manager.create("Personal")
    cache = Path(profile.data_dir) / "Cache"
    cache.mkdir()
    (cache / "cached.bin").write_bytes(b"cache")
    output = tmp_path / "existing.tar.gz"
    output.write_bytes(b"previous archive")
    passphrase = "example-passphrase"
    monkeypatch.setenv("PROFILEDOCK_BACKUP_PASSPHRASE", passphrase)
    values = {"target": ALL_PROFILES, "output": str(output), "exclude_cache": True}
    before = snapshot(tmp_path)

    denied = backend.preview_action(paths, "backup", values).plan
    assert "already exists" in denied.blockers[0]
    approved_values = {**values, "force": True}
    accepted = backend.preview_action(paths, "backup", approved_values).plan
    assert not accepted.blockers
    assert {action["profile_id"] for action in accepted.actions} == {profile.id, second.id}
    assert sum(action["files"] for action in accepted.actions) == 1
    text = backend.render_operation_plan(accepted).plain
    assert "Cache excluded" in text and "Overwrite existing archive" in text
    assert "Unencrypted archive" in text and passphrase not in text
    assert snapshot(tmp_path) == before

    result = backend.run_action(paths, "backup", approved_values)
    assert result.ok, result.body
    assert passphrase not in result.body.plain
    assert not is_encrypted_archive(output)
    assert not verify_backup_archive(output).checksum_failures


def test_restore_preview_conflict_skip_and_planner_errors(tmp_path, work_profile):
    paths, _, profile = work_profile
    archive = tmp_path / "work.tar.gz"
    create_backup_archive([profile], paths, archive)
    destination = resolve_data_root(tmp_path / "conflict")
    ProfileManager(destination).create("Work")
    corrupt = tmp_path / "corrupt.tar.gz"
    corrupt.write_bytes(b"not an archive")
    untouched = DataPaths.from_root(tmp_path / "untouched")
    before = snapshot(tmp_path)

    values = {"archive": str(archive)}
    skip = backend.preview_action(paths, "restore", values).plan
    assert not skip.blockers and skip.actions[0]["operation"] == "skip"
    replace = backend.preview_action(paths, "restore", {**values, "force": True}).plan
    assert not replace.blockers and replace.actions[0]["operation"] == "replace"
    conflict = backend.preview_action(destination, "restore", {**values, "force": True}).plan
    assert "already belongs to another ID" in conflict.blockers[0]
    create = backend.preview_action(untouched, "restore", values).plan
    assert not create.blockers and create.actions[0]["operation"] == "restore"
    assert backend.preview_action(untouched, "restore", {"archive": str(corrupt)}).plan.blockers
    assert snapshot(tmp_path) == before


def test_restore_preview_detects_different_content_with_same_plan_summary(tmp_path, work_profile):
    paths, _, profile = work_profile
    archive = tmp_path / "work.tar.gz"
    destination = DataPaths.from_root(tmp_path / "untouched")
    create_backup_archive([profile], paths, archive)
    first = plan_restore(destination, archive)
    (Path(profile.data_dir) / "marker.txt").write_bytes(b"other browser dat")
    create_backup_archive([profile], paths, archive, force=True)
    second = plan_restore(destination, archive)
    assert first.to_dict() == second.to_dict()
    assert first != second


def test_encrypted_restore_preview_reports_cli_guidance_without_password(tmp_path, monkeypatch, work_profile):
    pytest.importorskip("cryptography")
    paths, _, profile = work_profile
    archive = tmp_path / "encrypted.tar.gz"
    passphrase = "example-secret"
    create_backup_archive([profile], paths, archive, passphrase=passphrase)
    monkeypatch.setenv("PROFILEDOCK_BACKUP_PASSPHRASE", passphrase)
    destination = resolve_data_root(tmp_path / "destination")
    before = snapshot(tmp_path)
    values = {"archive": str(archive)}

    preview = backend.preview_action(destination, "restore", values).plan
    text = backend.render_operation_plan(preview).plain
    assert preview.blockers and "Restore it with the ProfileDock CLI" in text
    assert passphrase not in text
    result = backend.run_action(destination, "restore", values)
    assert not result.ok and passphrase not in result.body.plain
    assert snapshot(tmp_path) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
async def test_backup_review_detects_new_overwrite_and_runs_after_fresh_approval(tmp_path, tui, force):
    output = tmp_path / "archive with spaces.tar.gz"
    async with tui.run_test(size=(70, 28)) as pilot:
        form = await open_form(tui, pilot, "b")
        form.query_one("#field-output").value = str(output)
        form.query_one("#toggle-force").value = force
        await pilot.pause()
        assert await pilot.click("#form-dry-run")
        await wait_for(pilot, lambda: "Ready" in preview_text(tui))
        assert "Cache excluded" in preview_text(tui)
        assert not output.exists()

        output.write_bytes(b"appeared after review")
        assert await pilot.click("#operation-preview-continue")
        await wait_for(pilot, lambda: "The plan changed" in preview_text(tui))
        if not force:
            assert "already exists" in preview_text(tui)
            assert tui.query_one("#operation-preview-continue").disabled
            await pilot.click("#operation-preview-back")
            assert form.query_one("#field-output").value == str(output)
            form.query_one("#toggle-force").value = True
            await pilot.click("#form-dry-run")
            await wait_for(pilot, lambda: "Ready" in preview_text(tui))
        assert "Overwrite existing archive" in preview_text(tui)
        assert output.read_bytes() == b"appeared after review"

        proceed = tui.query_one("#operation-preview-continue")
        await wait_for(pilot, lambda: not proceed.has_class("-active"))
        assert await pilot.click("#operation-preview-continue")
        await wait_for(pilot, lambda: "Backup created successfully" in preview_text(tui))
        assert not verify_backup_archive(output).checksum_failures


@pytest.mark.asyncio
async def test_delete_review_requires_typed_confirmation_again_if_profile_changes(tui, work_profile):
    _, manager, profile = work_profile
    async with tui.run_test(size=(110, 32)) as pilot:
        await open_form(tui, pilot, "x")
        await pilot.click("#form-dry-run")
        await wait_for(pilot, lambda: "Ready" in preview_text(tui))
        await pilot.click("#operation-preview-continue")
        await wait_for(pilot, lambda: tui.screen.query("#confirm-input"))
        tui.screen.query_one("#confirm-input").value = "Other"
        await pilot.press("enter")
        assert tui.screen.query("#confirm-input")
        assert Path(profile.data_dir).exists()

        manager.rename(profile.id, "Renamed")
        tui.screen.query_one("#confirm-input").value = "Work"
        await pilot.press("enter")
        await wait_for(pilot, lambda: "The plan changed" in preview_text(tui))
        assert "Delete Renamed" in preview_text(tui)
        assert Path(profile.data_dir).exists()

        await pilot.click("#operation-preview-continue")
        await wait_for(pilot, lambda: tui.screen.query("#confirm-input"))
        tui.screen.query_one("#confirm-input").value = "Renamed"
        await pilot.press("enter")
        await wait_for(pilot, lambda: "Deleted 'Renamed'" in preview_text(tui))
        assert not Path(profile.data_dir).exists()


@pytest.mark.asyncio
async def test_restore_preview_keeps_confirmation_and_returns_to_form(tmp_path, tui, work_profile):
    paths, manager, _ = work_profile
    source = resolve_data_root(tmp_path / "source")
    profile = ProfileManager(source).create("Imported")
    (Path(profile.data_dir) / "marker.txt").write_bytes(b"imported archive data")
    archive = tmp_path / "import.tar.gz"
    create_backup_archive([profile], source, archive)
    async with tui.run_test(size=(112, 32)) as pilot:
        form = await open_form(tui, pilot, "u")
        form.query_one("#field-archive").value = str(archive)
        before = snapshot(tmp_path)
        await click_ready(tui, pilot, "#form-dry-run")
        await wait_for(pilot, lambda: "Create Imported" in preview_text(tui))
        assert snapshot(tmp_path) == before

        await click_ready(tui, pilot, "#operation-preview-continue")
        await click_ready(tui, pilot, "#confirm-cancel")
        await wait_for(pilot, lambda: tui._pending is None)
        await click_ready(tui, pilot, "#operation-preview-back")
        assert form.query_one("#field-archive").value == str(archive)
        assert snapshot(tmp_path) == before

        await click_ready(tui, pilot, "#form-dry-run")
        await wait_for(pilot, lambda: "Ready" in preview_text(tui))
        await click_ready(tui, pilot, "#operation-preview-continue")
        await click_ready(tui, pilot, "#confirm-ok")
        await wait_for(pilot, lambda: "Restore completed" in preview_text(tui))
        imported = manager.resolve(profile.id)
        assert (paths.profiles_dir / imported.id / "browser-data" / "marker.txt").read_bytes() == (
            b"imported archive data"
        )


@pytest.mark.asyncio
async def test_cancelled_worker_cannot_overwrite_later_preview(tmp_path, monkeypatch, tui):
    first_path = tmp_path / "first.tar.gz"
    second_path = tmp_path / "second.tar.gz"
    started, release = Event(), Event()
    main_thread = get_ident()
    preview = backend.preview_action
    calls, deliveries = [], []
    original_delivery = tui._show_operation_preview

    def prepare(paths, action_id, values):
        assert get_ident() != main_thread
        calls.append(values["output"])
        if values["output"] == str(first_path):
            started.set()
            assert release.wait(15)
            return backend.ActionPreview(OperationPlan(action_id, blockers=["obsolete preview"]))
        return preview(paths, action_id, values)

    def deliver(review, result, approved):
        original_delivery(review, result, approved)
        deliveries.append(review.values["output"])

    monkeypatch.setattr(backend, "preview_action", prepare)
    monkeypatch.setattr(tui, "_show_operation_preview", deliver)
    async with tui.run_test(size=(110, 32)) as pilot:
        try:
            form = await open_form(tui, pilot, "b")
            target = form.query_one("#field-output")
            target.value = str(first_path)
            form.submit(preview=True)
            form.submit(preview=True)
            assert await asyncio.to_thread(started.wait, 10)
            assert "Preparing preview" in preview_text(tui)
            await pilot.press("escape")
            assert tui._mode == "form" and target.value == str(first_path)
            target.value = str(second_path)
            await pilot.click("#form-dry-run")
            await wait_for(pilot, lambda: "Ready" in preview_text(tui))
            release.set()
            await wait_for(pilot, lambda: str(first_path) in deliveries)
            assert "obsolete preview" not in preview_text(tui)
            assert str(second_path) in preview_text(tui)
            assert calls == [str(first_path), str(second_path)]
            assert not first_path.exists() and not second_path.exists()
        finally:
            release.set()
