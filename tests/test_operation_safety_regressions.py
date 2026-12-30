import errno
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from profiledock import backup, profile_manager
from profiledock.backup import BackupError, TargetExistsError, create_backup_archive, verify_backup_archive
from profiledock.cli import app
from profiledock.data_root import DataRootError, resolve_data_root
from profiledock.models import METADATA_SCHEMA_VERSION, MetadataDocument, Profile
from profiledock.operation_plans import plan_delete, plan_restore
from profiledock.profile_manager import ProfileManager
from profiledock.restore import RestoreConflictError, restore_backup_archive
from profiledock.storage import save_metadata


def environment(root, entries=(("p1", "Work"),)):
    paths = resolve_data_root(root)
    profiles = []
    for profile_id, name in entries:
        data = paths.profiles_dir / profile_id / "browser-data"
        data.mkdir(parents=True)
        (data / "state.txt").write_bytes(f"original {profile_id}".encode())
        profiles.append(Profile(profile_id, name, "2026-01-01T00:00:00+00:00", str(data), engine="direct"))
    doc = MetadataDocument(METADATA_SCHEMA_VERSION, profiles)
    if len({p.name for p in profiles}) != len(profiles):
        # Only a historical document can contain this fixture's ambiguous display names.
        paths.profiles_file.write_text(json.dumps(doc.to_dict()), encoding="utf-8")
    else:
        save_metadata(doc, paths.profiles_file, paths.profiles_dir)
    return SimpleNamespace(paths=paths, profiles=profiles, manager=ProfileManager(paths))


@pytest.mark.parametrize("entrypoint", ["manager", "cli"])
@pytest.mark.parametrize("unsafe", ["file", "child_link", "root_link"])
def test_delete_validates_cleanup_before_removing_data(tmp_path, monkeypatch, entrypoint, unsafe):
    env = environment(tmp_path)
    runtime = env.paths.runtime_dir / "p1"
    if unsafe == "file":
        runtime.write_bytes(b"runtime entry is a file")
    else:
        runtime.mkdir()
        (runtime / "diagnostic.txt").write_bytes(b"preserve diagnostic")
        if unsafe == "child_link":
            from profiledock import data_root

            original = data_root._is_link
            monkeypatch.setattr(
                data_root, "_is_link", lambda path: path == runtime / "diagnostic.txt" or original(path)
            )
        else:
            original = profile_manager._is_link
            monkeypatch.setattr(profile_manager, "_is_link", lambda path: path == runtime or original(path))
    before = env.paths.profiles_file.read_bytes()
    original_data = Path(env.profiles[0].data_dir) / "state.txt"
    remove = MagicMock(wraps=profile_manager.remove_profile_atomic)
    cleanup = MagicMock(wraps=profile_manager.rmtree_with_retry)
    monkeypatch.setattr(profile_manager, "remove_profile_atomic", remove)
    monkeypatch.setattr(profile_manager, "rmtree_with_retry", cleanup)
    if entrypoint == "manager":
        with pytest.raises(DataRootError):
            env.manager.delete("p1")
    else:
        result = CliRunner().invoke(app, ["--data-root", str(tmp_path), "delete", "p1", "--yes"])
        assert result.exit_code == 1
    assert original_data.read_bytes() == b"original p1"
    assert env.paths.profiles_file.read_bytes() == before
    assert not list(env.paths.profiles_dir.glob(".deleting-*"))
    remove.assert_not_called()
    cleanup.assert_not_called()


def test_delete_removes_valid_stopped_runtime_tree(tmp_path):
    env = environment(tmp_path)
    runtime = env.paths.runtime_dir / "p1"
    (runtime / "nested").mkdir(parents=True)
    (runtime / "nested/diagnostic.txt").write_bytes(b"stopped runtime diagnostic")
    assert not plan_delete(env.paths, "p1").blockers
    env.manager.delete("p1")
    assert not runtime.exists()
    assert not Path(env.profiles[0].data_dir).exists()
    assert not env.manager.list_profiles()


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("passphrase", [None, "encryption-secret"])
def test_backup_checks_destination_created_during_archiving(tmp_path, monkeypatch, force, passphrase):
    if passphrase is not None:
        pytest.importorskip("cryptography")
    env = environment(tmp_path / "data")
    output = tmp_path / "out.tar.gz"
    original = backup._verify_archive_structure

    def other_writer(temporary):
        original(temporary)
        output.write_bytes(b"competing writer")

    monkeypatch.setattr(backup, "_verify_archive_structure", other_writer)
    if force:
        create_backup_archive(env.profiles, env.paths, output, force=True, passphrase=passphrase)
        assert not verify_backup_archive(output, passphrase).checksum_failures
    else:
        with pytest.raises(TargetExistsError):
            create_backup_archive(env.profiles, env.paths, output, passphrase=passphrase)
        assert output.read_bytes() == b"competing writer"
    assert not list(tmp_path.glob(".backup_tmp_*"))


@pytest.mark.parametrize("publication", ["native", "posix_link"])
def test_backup_does_not_replace_file_created_at_publication(tmp_path, monkeypatch, publication):
    env = environment(tmp_path / "data")
    output = tmp_path / "out.tar.gz"
    if publication == "posix_link":
        monkeypatch.setattr(backup, "sys", SimpleNamespace(platform="linux"))
    if publication == "native" and sys.platform == "win32":
        original = Path.rename

        def competing_rename(temporary, destination):
            output.write_bytes(b"competing writer")
            return original(temporary, destination)

        monkeypatch.setattr(Path, "rename", competing_rename)
    else:
        original = backup.os.link

        def competing_link(temporary, destination):
            output.write_bytes(b"competing writer")
            return original(temporary, destination)

        monkeypatch.setattr(backup.os, "link", competing_link)
    with pytest.raises(TargetExistsError):
        create_backup_archive(env.profiles, env.paths, output)
    assert output.read_bytes() == b"competing writer"
    assert not list(tmp_path.glob(".backup_tmp_*"))


def test_concurrent_backups_without_force_have_one_winner(tmp_path, monkeypatch):
    env = environment(tmp_path / "data")
    output = tmp_path / "out.tar.gz"
    ready = threading.Barrier(2)
    original = backup._verify_archive_structure

    def wait_for_both(temporary):
        original(temporary)
        ready.wait(timeout=10)

    monkeypatch.setattr(backup, "_verify_archive_structure", wait_for_both)

    def write_archive():
        try:
            create_backup_archive(env.profiles, env.paths, output)
            return "published"
        except TargetExistsError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: write_archive(), range(2)))
    assert sorted(results) == ["conflict", "published"]
    assert not verify_backup_archive(output).checksum_failures
    assert not list(tmp_path.glob(".backup_tmp_*"))


def test_unsupported_exclusive_publication_never_falls_back_to_replacement(tmp_path, monkeypatch):
    env = environment(tmp_path / "data")
    output = tmp_path / "out.tar.gz"
    monkeypatch.setattr(backup, "sys", SimpleNamespace(platform="linux"))

    def unsupported(*args):
        raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

    monkeypatch.setattr(backup.os, "link", unsupported)
    with pytest.raises(BackupError, match="could not publish"):
        create_backup_archive(env.profiles, env.paths, output)
    assert not output.exists()
    assert not list(tmp_path.glob(".backup_tmp_*"))


@pytest.mark.parametrize("conflict", [False, True])
def test_publication_cleanup_preserves_original_error_and_published_archive(tmp_path, monkeypatch, conflict):
    env = environment(tmp_path / "data")
    output = tmp_path / "out.tar.gz"
    monkeypatch.setattr(backup, "sys", SimpleNamespace(platform="linux"))
    original_unlink, original_link = Path.unlink, backup.os.link

    def cannot_remove(temporary, *args, **kwargs):
        if temporary.name.startswith(".backup_tmp_"):
            raise PermissionError("staging cleanup denied")
        return original_unlink(temporary, *args, **kwargs)

    def link(temporary, destination):
        if conflict:
            output.write_bytes(b"competing writer")
        return original_link(temporary, destination)

    monkeypatch.setattr(Path, "unlink", cannot_remove)
    monkeypatch.setattr(backup.os, "link", link)
    expected = TargetExistsError if conflict else BackupError
    with pytest.raises(expected, match="already exists" if conflict else "was published"):
        create_backup_archive(env.profiles, env.paths, output)
    if conflict:
        assert output.read_bytes() == b"competing writer"
    else:
        assert not verify_backup_archive(output).checksum_failures


@pytest.mark.parametrize("ids", [("p1", "p2"), ("p2", "p1"), ("p2", "p1", "p3")])
def test_restore_name_conflicts_match_preview_for_every_metadata_order(tmp_path, ids):
    source = environment(tmp_path / "source", (("p1", "Shared"),))
    (Path(source.profiles[0].data_dir) / "state.txt").write_bytes(b"incoming data")
    archive = tmp_path / "archive.tar.gz"
    create_backup_archive(source.profiles, source.paths, archive)
    destination = environment(tmp_path / "destination", tuple((pid, "Shared") for pid in ids))
    before = destination.paths.profiles_file.read_bytes()
    preview = plan_restore(destination.paths, archive, force=True)
    assert preview.blockers and "name" in " ".join(preview.blockers)
    with pytest.raises(RestoreConflictError, match="profile name"):
        restore_backup_archive(archive, destination.paths, overwrite=True)
    assert destination.paths.profiles_file.read_bytes() == before
    for profile in destination.profiles:
        assert (Path(profile.data_dir) / "state.txt").read_bytes() == f"original {profile.id}".encode()
    assert not list(destination.paths.profiles_dir.glob(".temp_restore_*"))
    assert not list(destination.paths.profiles_dir.glob(".quarantine_*"))


def test_restore_allows_matching_id_when_other_names_differ(tmp_path):
    source = environment(tmp_path / "source")
    (Path(source.profiles[0].data_dir) / "state.txt").write_bytes(b"incoming data")
    archive = tmp_path / "archive.tar.gz"
    create_backup_archive(source.profiles, source.paths, archive)
    destination = environment(tmp_path / "destination", (("p1", "Work"), ("p2", "Another")))
    assert not plan_restore(destination.paths, archive, force=True).blockers
    restore_backup_archive(archive, destination.paths, overwrite=True)
    assert (Path(destination.profiles[0].data_dir) / "state.txt").read_bytes() == b"incoming data"
    assert (Path(destination.profiles[1].data_dir) / "state.txt").read_bytes() == b"original p2"


def test_identical_restore_remains_a_skip_with_ambiguous_names(tmp_path):
    destination = environment(tmp_path / "destination", (("p1", "Shared"), ("p2", "Shared")))
    archive = tmp_path / "archive.tar.gz"
    create_backup_archive([destination.profiles[0]], destination.paths, archive)
    preview = plan_restore(destination.paths, archive)
    assert not preview.blockers and preview.actions[0]["operation"] == "skip"
    result = restore_backup_archive(archive, destination.paths)
    assert len(result.skipped) == 1 and not result.restored
