import io
import json
import os
import stat
import tarfile
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from profiledock.backup import create_backup_archive
from profiledock.cli import app
from profiledock.data_root import DataPaths, resolve_data_root
from profiledock.models import METADATA_SCHEMA_VERSION, LaunchConfig, MetadataDocument, Profile
from profiledock.restore import RestoreConflictError, restore_backup_archive
from profiledock.storage import save_metadata

runner = CliRunner()


def make_root(root, *, name="Work", profile_id="p1", content="session-secret"):
    paths = resolve_data_root(root)
    data = paths.profiles_dir / profile_id / "browser-data"
    data.mkdir(parents=True)
    (data / "state.txt").write_text(content, encoding="utf-8")
    profile = Profile(
        profile_id,
        name,
        "2026-01-01T00:00:00+00:00",
        str(data),
        engine="direct",
        launch_config=LaunchConfig(proxy="http://user:proxy-secret@127.0.0.1:8080"),
    )
    save_metadata(
        MetadataDocument(METADATA_SCHEMA_VERSION, [profile]), paths.profiles_file, paths.profiles_dir
    )
    return SimpleNamespace(paths=paths, profile=profile, data=data)


def snapshot(root):
    result = {}
    for path in [root, *root.rglob("*")]:
        info = path.lstat()
        result[str(path.relative_to(root))] = (
            stat.S_IMODE(info.st_mode),
            info.st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
    return result


def invoke(root, *arguments):
    return runner.invoke(app, ["--data-root", str(root), "--non-interactive", *arguments])


def plan(result, expected_exit=0):
    assert result.exit_code == expected_exit, (result.output, result.exception)
    assert result.stderr == ""
    report = json.loads(result.stdout)
    assert report["output_version"] == 1
    assert report["data"]["dry_run"] is True
    assert report["data"]["ready"] is (expected_exit == 0)
    assert "proxy-secret" not in result.output and "session-secret" not in result.output
    return report["data"]


def forbid_mutations(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("preview attempted a mutation")

    for target in [
        "profiledock.data_root.DataPaths.prepare",
        "profiledock.storage._atomic_write",
        "profiledock.storage._backup_metadata",
        "profiledock.profile_manager.migrate_metadata",
        "profiledock.process.state._atomic_private_bytes",
        "profiledock.process_manager._atomic_private_json",
        "profiledock.process.manager._reap_recorded_browser",
        "profiledock.cli.start_controller",
        "profiledock.cli.start_direct_chrome",
        "tarfile.TarFile.extract",
        "tarfile.TarFile.extractall",
        "profiledock.commands.profiles.write_log_entry",
        "profiledock.commands.backup.write_log_entry",
        "profiledock.logger.write_log_entry",
        "profiledock.cli.confirm",
    ]:
        monkeypatch.setattr(target, forbidden)


@pytest.fixture
def no_mutation(monkeypatch):
    forbid_mutations(monkeypatch)


def test_delete_preview_has_paths_without_confirmation_or_changes(tmp_path, monkeypatch):
    env = make_root(tmp_path / "data")
    before = snapshot(tmp_path)
    with monkeypatch.context() as guard:
        guard.setattr(DataPaths, "prepare", lambda *args: pytest.fail("prepared data root"))
        result = invoke(env.paths.root, "delete", "Wo", "--dry-run", "--json")
    # Names are exact; prefixes apply to IDs.
    plan(result, 1)
    result = invoke(env.paths.root, "delete", "Work", "--dry-run", "--json")
    action = plan(result)["actions"][0]
    assert action["profile_id"] == "p1"
    assert action["paths"] == [str(env.paths.profiles_dir / "p1"), str(env.paths.runtime_dir / "p1")]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("command", ["delete", "backup", "restore", "migrate"])
def test_preview_never_creates_destination_or_logs(tmp_path, no_mutation, command):
    destination = tmp_path / "absent"
    args = {
        "delete": ["delete", "missing"],
        "backup": ["backup", "--all", "-o", str(tmp_path / "out/archive.tar.gz")],
        "restore": ["restore", str(tmp_path / "missing.tar.gz")],
        "migrate": ["migrate", "--from-project", str(tmp_path / "missing")],
    }[command]
    before = snapshot(tmp_path)
    plan(invoke(destination, *args, "--dry-run", "--json"), 1)
    assert snapshot(tmp_path) == before
    assert not destination.exists()


@pytest.mark.parametrize("command", ["delete", "backup", "restore"])
def test_legacy_metadata_and_runtime_are_interpreted_without_upgrade(tmp_path, monkeypatch, command):
    env = make_root(tmp_path / "data")
    env.paths.profiles_file.write_text(json.dumps([env.profile.to_dict()]), encoding="utf-8")
    env.paths.backup_file.write_bytes(b"previous backup")
    runtime = env.paths.runtime_dir / "p1"
    runtime.mkdir()
    (runtime / "running.json").write_text(
        json.dumps({"pid": 345678, "port": 12345, "token": "t" * 32, "tabs": 1})
    )
    monkeypatch.setattr("profiledock.process_manager._alive", lambda pid: False)
    monkeypatch.setattr("profiledock.process_manager._controller_available", lambda state: False)
    archive = tmp_path / "archive.tar.gz"
    # Creating the fixture does not inspect the legacy runtime.
    monkeypatch.setattr("profiledock.backup.is_active_for_mutation", lambda *args, **kwargs: False)
    create_backup_archive([env.profile], env.paths, archive)
    args = {
        "delete": ["delete", "p1"],
        "backup": ["backup", "p1", "-o", str(tmp_path / "out/new.tar.gz")],
        "restore": ["restore", str(archive), "--force"],
    }[command]
    before = snapshot(tmp_path)
    report = plan(invoke(env.paths.root, *args, "--dry-run", "--json"))
    assert report["actions"]
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "state", [b"{}", b"not json", b'{"protocol_version":999}', b'{"engine":"direct","pid":0}']
)
@pytest.mark.parametrize("command", ["delete", "backup", "restore"])
def test_ambiguous_runtime_blocks_preview_without_cleanup(tmp_path, command, state, monkeypatch):
    env = make_root(tmp_path / "data")
    archive = tmp_path / "archive.tar.gz"
    create_backup_archive([env.profile], env.paths, archive)
    runtime = env.paths.runtime_dir / "p1"
    runtime.mkdir()
    (runtime / "running.json").write_bytes(state)
    args = {
        "delete": ["delete", "p1"],
        "backup": ["backup", "--all", "-o", str(tmp_path / "new.tar.gz")],
        "restore": ["restore", str(archive), "--force"],
    }[command]
    before = snapshot(tmp_path)
    report = plan(invoke(env.paths.root, *args, "--dry-run", "--json"), 1)
    assert "runtime" in " ".join(report["blockers"])
    assert snapshot(tmp_path) == before


def test_delete_execution_rechecks_runtime_after_preview(tmp_path):
    env = make_root(tmp_path / "data")
    plan(invoke(env.paths.root, "delete", "p1", "--dry-run", "--json"))
    runtime = env.paths.runtime_dir / "p1"
    runtime.mkdir()
    (runtime / "running.json").write_text("{}")
    result = invoke(env.paths.root, "delete", "p1", "--yes")
    assert result.exit_code == 1
    assert env.data.is_dir()


def test_backup_preview_counts_cache_selection_and_overwrite(tmp_path, monkeypatch):
    env = make_root(tmp_path / "data")
    (env.data / "Cache").mkdir()
    (env.data / "Cache" / "cache.bin").write_bytes(b"cache")
    output = tmp_path / "out.tar.gz"
    output.write_bytes(b"existing archive")
    before = snapshot(tmp_path)
    plan(invoke(env.paths.root, "backup", "--all", "-o", str(output), "--dry-run", "--json"), 1)
    monkeypatch.setenv("PROFILEDOCK_BACKUP_PASSPHRASE", "encryption-secret")
    pytest.importorskip("cryptography")
    result = invoke(
        env.paths.root, "backup", "p1", "-o", str(output), "--force", "--exclude-cache", "--dry-run", "--json"
    )
    action = plan(result)["actions"][0]
    assert action["files"] == 1 and action["bytes"] == len(b"session-secret")
    assert action["replace_output"] and action["encrypted"]
    assert "encryption-secret" not in result.output
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("protected", ["metadata", "runtime", "profiles", "logs", "metadata_backup"])
def test_backup_cannot_overwrite_managed_state_in_preview_or_execution(tmp_path, protected):
    env = make_root(tmp_path / "data")
    output = (
        env.paths.backup_file if protected == "metadata_backup" else env.paths.root / protected / "protected"
    )
    if protected != "metadata_backup":
        output.write_bytes(b"preserve")
    plan(invoke(env.paths.root, "backup", "p1", "-o", str(output), "--force", "--dry-run", "--json"), 1)
    before = output.read_bytes() if output.exists() else None
    result = invoke(env.paths.root, "backup", "p1", "-o", str(output), "--force")
    assert result.exit_code == 1
    assert (output.read_bytes() if output.exists() else None) == before


def test_restore_previews_new_destination_and_overwrite_without_extracting(tmp_path, monkeypatch):
    env = make_root(tmp_path / "source")
    archive = tmp_path / "backup.tar.gz"
    create_backup_archive([env.profile], env.paths, archive)
    destination = tmp_path / "destination"
    before = snapshot(tmp_path)
    monkeypatch.setattr(tarfile.TarFile, "extractall", lambda *a, **kw: pytest.fail("archive extracted"))
    action = plan(invoke(destination, "restore", str(archive), "--dry-run", "--json"))["actions"][0]
    assert action["operation"] == "restore"
    assert not destination.exists() and snapshot(tmp_path) == before
    assert (
        plan(invoke(env.paths.root, "restore", str(archive), "--dry-run", "--json"))["actions"][0][
            "operation"
        ]
        == "skip"
    )
    action = plan(invoke(env.paths.root, "restore", str(archive), "--force", "--dry-run", "--json"))[
        "actions"
    ][0]
    assert action["operation"] == "replace"
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("corruption", ["checksum", "traversal", "link", "duplicate"])
def test_restore_preview_rejects_corrupted_or_unsafe_archives(tmp_path, corruption):
    env = make_root(tmp_path / "source")
    archive = tmp_path / "backup.tar.gz"
    create_backup_archive([env.profile], env.paths, archive)
    with tarfile.open(archive, "r:gz") as tar:
        members = [(member, tar.extractfile(member).read()) for member in tar.getmembers() if member.isfile()]
    with tarfile.open(archive, "w:gz") as tar:
        for member, data in members:
            if corruption == "checksum" and member.name.endswith("state.txt"):
                data = b"X" * len(data)
            tar.addfile(member, io.BytesIO(data))
        if corruption == "traversal":
            tar.addfile(tarfile.TarInfo("../escape"), io.BytesIO(b""))
        elif corruption == "link":
            member = tarfile.TarInfo("unsafe-link")
            member.type, member.linkname = tarfile.SYMTYPE, "../escape"
            tar.addfile(member)
        elif corruption == "duplicate":
            tar.addfile(members[0][0], io.BytesIO(members[0][1]))
    before = snapshot(tmp_path)
    report = plan(invoke(tmp_path / "destination", "restore", str(archive), "--dry-run", "--json"), 1)
    assert report["blockers"] and snapshot(tmp_path) == before


@pytest.mark.parametrize("remove_source", [False, True])
def test_migration_preview_includes_source_removal_without_confirming(tmp_path, remove_source, monkeypatch):
    source = make_root(tmp_path / "source")
    destination = tmp_path / "destination"
    before = snapshot(tmp_path)
    monkeypatch.setattr(DataPaths, "prepare", lambda *args: pytest.fail("prepared destination"))
    args = ["migrate", "--from-project", str(source.paths.root), "--dry-run", "--json"]
    if remove_source:
        args.append("--remove-source")
    actions = plan(invoke(destination, *args))["actions"]
    assert actions[0]["operation"] == "copy"
    assert any(action["operation"] == "remove_source" for action in actions) is remove_source
    assert snapshot(tmp_path) == before and not destination.exists()


def test_migration_preview_handles_skips_conflicts_and_untracked_source(tmp_path):
    source = make_root(tmp_path / "source")
    destination = make_root(tmp_path / "destination")
    args = ["migrate", "--from-project", str(source.paths.root), "--dry-run", "--json"]
    before = snapshot(tmp_path)
    assert plan(invoke(destination.paths.root, *args))["actions"][0]["operation"] == "skip"
    assert snapshot(tmp_path) == before
    (destination.data / "state.txt").write_text("different")
    plan(invoke(destination.paths.root, *args), 1)
    (source.paths.profiles_dir / "untracked").mkdir()
    plan(invoke(tmp_path / "empty", *args, "--remove-source"), 1)


def test_migration_preview_preserves_legacy_runtime_and_recovery_data(tmp_path, monkeypatch):
    source = make_root(tmp_path / "source")
    runtime = source.paths.runtime_dir / "p1"
    runtime.mkdir()
    (runtime / "running.json").write_text(
        json.dumps({"pid": 345678, "port": 12345, "token": "t" * 32, "tabs": 1})
    )
    monkeypatch.setattr("profiledock.process_manager._alive", lambda pid: False)
    monkeypatch.setattr("profiledock.migration._alive", lambda pid: False)
    monkeypatch.setattr("profiledock.process_manager._controller_available", lambda state: False)
    before = snapshot(tmp_path)
    plan(
        invoke(
            tmp_path / "destination",
            "migrate",
            "--from-project",
            str(source.paths.root),
            "--remove-source",
            "--dry-run",
            "--json",
        )
    )
    assert snapshot(tmp_path) == before
    (source.paths.profiles_dir / ".quarantine_p1_original").mkdir()
    before = snapshot(tmp_path)
    plan(
        invoke(
            tmp_path / "destination",
            "migrate",
            "--from-project",
            str(source.paths.root),
            "--remove-source",
            "--dry-run",
            "--json",
        ),
        1,
    )
    assert snapshot(tmp_path) == before


def test_human_preview_is_explicit_and_delete_json_requires_dry_run(tmp_path):
    env = make_root(tmp_path / "data")
    result = invoke(env.paths.root, "delete", "p1", "--dry-run")
    assert result.exit_code == 0 and "Dry run: delete (ready)" in result.stdout
    assert "no changes made" in result.stdout
    result = invoke(env.paths.root, "delete", "p1", "--json")
    assert result.exit_code == 1 and "requires --dry-run" in result.stderr


@pytest.mark.parametrize("command", ["delete", "backup", "restore", "migrate"])
def test_successful_previews_do_not_call_mutating_dependencies(tmp_path, monkeypatch, command):
    env = make_root(tmp_path / "source")
    archive = tmp_path / "archive.tar.gz"
    create_backup_archive([env.profile], env.paths, archive)
    env.paths.profiles_file.write_text(json.dumps([env.profile.to_dict()]))
    env.paths.backup_file.write_bytes(b"previous metadata backup")
    runtime = env.paths.runtime_dir / "p1"
    runtime.mkdir()
    (runtime / "running.json").write_text(
        json.dumps({"pid": 345678, "port": 12345, "token": "t" * 32, "tabs": 1})
    )
    monkeypatch.setattr("profiledock.process_manager._alive", lambda pid: False)
    monkeypatch.setattr("profiledock.migration._alive", lambda pid: False)
    monkeypatch.setattr("profiledock.process_manager._controller_available", lambda state: False)
    destination = env.paths.root if command in {"delete", "backup"} else tmp_path / "destination"
    args = {
        "delete": ["delete", "p"],
        "backup": ["backup", "--all", "-o", str(tmp_path / "out/new.tar.gz")],
        "restore": ["restore", str(archive), "--force"],
        "migrate": ["migrate", "--from-project", str(env.paths.root), "--remove-source"],
    }[command]
    before = snapshot(tmp_path)
    forbid_mutations(monkeypatch)
    assert plan(invoke(destination, *args, "--dry-run", "--json"))["actions"]
    assert snapshot(tmp_path) == before


def test_live_legacy_controller_is_blocked_without_upgrading_or_signalling(tmp_path, monkeypatch):
    env = make_root(tmp_path / "data")
    runtime = env.paths.runtime_dir / "p1"
    runtime.mkdir()
    (runtime / "running.json").write_text(
        json.dumps({"pid": os.getpid(), "port": 12345, "token": "t" * 32, "tabs": 1})
    )
    before = snapshot(tmp_path)
    forbid_mutations(monkeypatch)
    plan(invoke(env.paths.root, "delete", "p1", "--dry-run", "--json"), 1)
    assert snapshot(tmp_path) == before


def test_restore_encrypted_preview_uses_environment_and_never_echoes_passphrase(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    env = make_root(tmp_path / "source")
    archive = tmp_path / "encrypted.tar.gz"
    create_backup_archive([env.profile], env.paths, archive, passphrase="archive-secret")
    monkeypatch.setenv("PROFILEDOCK_BACKUP_PASSPHRASE", "archive-secret")
    before = snapshot(tmp_path)
    forbid_mutations(monkeypatch)
    result = invoke(tmp_path / "destination", "restore", str(archive), "--dry-run", "--json")
    assert plan(result)["actions"][0]["operation"] == "restore"
    assert "archive-secret" not in result.output
    monkeypatch.setenv("PROFILEDOCK_BACKUP_PASSPHRASE", "wrong-secret")
    result = invoke(tmp_path / "destination", "restore", str(archive), "--dry-run", "--json")
    plan(result, 1)
    assert "wrong-secret" not in result.output
    assert snapshot(tmp_path) == before


def test_migration_execution_rechecks_source_removal_scope(tmp_path):
    env = make_root(tmp_path / "source")
    args = ["migrate", "--from-project", str(env.paths.root), "--remove-source"]
    plan(invoke(tmp_path / "destination", *args, "--dry-run", "--json"))
    recovery = env.paths.profiles_dir / ".quarantine_p1_original"
    recovery.mkdir()
    result = invoke(tmp_path / "destination", *args, "--yes", "--json")
    assert result.exit_code == 1
    assert env.data.is_dir() and recovery.is_dir()
    assert not (tmp_path / "destination/profiles/p1").exists()


def test_restore_name_conflict_is_not_overridden_by_force(tmp_path):
    source = make_root(tmp_path / "source")
    destination = make_root(tmp_path / "destination", profile_id="p2")
    archive = tmp_path / "archive.tar.gz"
    create_backup_archive([source.profile], source.paths, archive)
    before = snapshot(tmp_path)
    report = plan(
        invoke(destination.paths.root, "restore", str(archive), "--force", "--dry-run", "--json"), 1
    )
    assert "name" in " ".join(report["blockers"])
    assert snapshot(tmp_path) == before


def test_restore_preserves_untracked_destination_until_force_is_explicit(tmp_path):
    source = make_root(tmp_path / "source")
    paths = resolve_data_root(tmp_path / "destination")
    original = paths.profiles_dir / "p1/browser-data/state.txt"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"untracked original data")
    archive = tmp_path / "archive.tar.gz"
    create_backup_archive([source.profile], source.paths, archive)
    before = snapshot(tmp_path)
    report = plan(invoke(paths.root, "restore", str(archive), "--dry-run", "--json"), 1)
    assert "without metadata" in " ".join(report["blockers"])
    with pytest.raises(RestoreConflictError, match="without metadata"):
        restore_backup_archive(archive, paths)
    assert original.read_bytes() == b"untracked original data"
    # Real execution acquires the metadata lock; preview never creates it.
    before = snapshot(tmp_path)
    report = plan(invoke(paths.root, "restore", str(archive), "--force", "--dry-run", "--json"))
    assert report["actions"][0]["operation"] == "replace"
    assert snapshot(tmp_path) == before
    restore_backup_archive(archive, paths, overwrite=True)
    assert original.read_bytes() == b"session-secret"
