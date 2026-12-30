from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from profiledock import doctor, restore, storage
from profiledock.backup import create_backup_archive
from profiledock.data_root import DataRootError, validate_path_component


@pytest.mark.parametrize("name", ["Café", "CAFÉ", "Cafe\u0301"])
def test_name_collision(manager, name):
    manager.create("Café")
    before = manager.profiles_file.read_bytes()
    with pytest.raises(ValueError):
        manager.create(name)
    assert manager.profiles_file.read_bytes() == before
    assert len(list(manager.profiles_dir.iterdir())) == 1


def test_concurrent_names(manager):
    def create(i):
        try:
            manager.create("کار")
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(create, range(2))) == 1


def test_reserved():
    with pytest.raises(DataRootError):
        validate_path_component("CON", "profile id")


def test_rename_collision(manager):
    manager.create("Work")
    target = manager.create("Other")
    before = manager.profiles_file.read_bytes()
    with pytest.raises(ValueError, match="duplicate"):
        manager.rename(target, " work ")
    assert manager.profiles_file.read_bytes() == before


def test_bad_encoding(manager):
    manager.create("A")
    manager.create("B")
    raw = b"\xffsecret"
    manager.profiles_file.write_bytes(raw)
    with pytest.raises(storage.MetadataCorruptedError):
        storage.load_metadata(manager.profiles_file)
    doctor.repair_environment(manager.root)
    assert storage.load_metadata(manager.profiles_file).profiles
    assert any(p.read_bytes() == raw for p in manager.profiles_file.parent.glob(".profiles.json.corrupt-*"))


def test_limits_and_schema(manager):
    from profiledock.process.state import state_file_is_unreadable
    from profiledock.structured_io import METADATA_LIMIT, STATE_LIMIT

    manager.create("A")
    manager.create("B")
    path = manager.profiles_file
    for raw in (b'{"schema_version":999,"profiles":[]}', b"[" * 5000):
        path.write_bytes(raw)
        with pytest.raises(storage.MetadataCorruptedError):
            storage.load_metadata(path)
        if b"999" in raw:
            doctor.repair_environment(manager.root)
            assert path.read_bytes() == raw
    with path.open("wb") as file:
        file.truncate(METADATA_LIMIT + 1)
    with pytest.raises(storage.MetadataUnreadableError):
        storage.load_metadata(path)
    with path.open("wb") as file:
        file.truncate(STATE_LIMIT + 1)
    assert state_file_is_unreadable(path)


def test_restore_residue(manager, tmp_path, monkeypatch):
    p = manager.create("Demo")
    marker = Path(p.data_dir) / "marker"
    marker.write_text("before")
    archive = tmp_path / "test.tar.gz"
    create_backup_archive([p], manager.paths, archive)
    marker.write_text("after")
    remove = restore.rmtree_with_retry

    def fail(path):
        if path.name.startswith(".quarantine_"):
            raise PermissionError("secret")
        remove(path)

    monkeypatch.setattr(restore, "rmtree_with_retry", fail)
    report = restore.restore_backup_archive(archive, manager.paths, overwrite=True)
    assert marker.read_text() == "before"
    assert "cleanup" in report.restored[0].message.lower()
    assert "secret" not in repr(report)


def test_delete_replacement_survives(manager, monkeypatch):
    from profiledock import profile_manager

    p = manager.create("Demo")
    check = profile_manager.ensure_tree_safe

    def swap(path, root):
        if path.name.startswith(".deleting-"):
            path.rename(path.with_name("preserved"))
            path.mkdir()
            (path / "external").write_bytes(b"private")
        return check(path, root)

    monkeypatch.setattr(profile_manager, "ensure_tree_safe", swap)
    with pytest.raises(storage.StorageError, match="Profile deleted, cleanup incomplete"):
        manager.delete(p)
    assert manager.list_profiles() == []
    assert next(manager.profiles_dir.glob(".deleting-*/external")).read_bytes() == b"private"
    assert doctor.check_recoverable_profile_data(manager.root).status == doctor.STATUS_WARNING


def test_collision_adapters(manager):
    from typer.testing import CliRunner

    from profiledock.cli import app
    from profiledock.commands.mcp_management import manage
    from profiledock.tui.backend import BackendError, _create

    manager.create("Straße")
    before = manager.profiles_file.read_bytes()
    result = CliRunner().invoke(app, ["--data-root", str(manager.root), "create", "STRASSE"])
    assert result.exit_code != 0 and "duplicate" in result.output
    with pytest.raises(BackendError, match="duplicate") as error:
        _create(manager, {"name": "STRASSE"})
    assert error.value.category == "invalid_input"
    with pytest.raises(ValueError, match="duplicate"):
        manage(manager, "profile_create", {"name": "STRASSE"})
    assert manager.profiles_file.read_bytes() == before


def test_cleanup_stops_on_replacement_during_retry(tmp_path, monkeypatch):
    from profiledock import fsops

    target = tmp_path / "owned"
    target.mkdir()

    def replace_before_retry(path, **kwargs):
        path.rename(tmp_path / "moved")
        path.mkdir()
        (path / "external").touch()
        raise PermissionError

    monkeypatch.setattr(fsops.shutil, "rmtree", replace_before_retry)
    with pytest.raises(DataRootError):
        fsops.rmtree_with_retry(target)
    assert (target / "external").exists()


@pytest.mark.parametrize("writer", ["storage", "state", "fsops"])
def test_temp_collision_never_removed(writer, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from profiledock import fsops
    from profiledock.process import state

    target = tmp_path / "profiles.json"
    other = tmp_path / ".profiles.json.fixed.tmp"
    other.write_bytes(b"other operation")
    module = {"storage": storage, "state": state, "fsops": fsops}[writer]
    monkeypatch.setattr(module, "uuid4", lambda: SimpleNamespace(hex="fixed"))
    with pytest.raises((storage.StorageError, OSError)):
        if writer == "storage":
            storage._atomic_write(target, "{}", tmp_path)
        elif writer == "state":
            state._atomic_private_json(target, {})
        else:
            fsops.write_private_json(target, {})
    assert other.read_bytes() == b"other operation"
    assert not target.exists()


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b" ",
        b"[",
        b"[]\x00",
        b"[]\xff",
        b"\xef\xbb\xbf[]",
        b"null",
        b'{"schema_version":2,"profiles":[],"profiles":[]}',
        b'{"schema_version":1,"profiles":[{}]}',
    ],
)
def test_invalid_document_never_becomes_empty(manager, raw):
    manager.profiles_file.write_bytes(raw)
    with pytest.raises(storage.MetadataCorruptedError):
        storage.load_metadata(manager.profiles_file)
    assert manager.profiles_file.read_bytes() == raw


@pytest.mark.parametrize("bulk", [True, False])
def test_mutation_cannot_hide_collision(manager, bulk):
    manager.create("Work")
    manager.create("Home")
    before = manager.profiles_file.read_bytes()

    def change(doc):
        doc.profiles[1].name = "WORK"
        return doc

    with pytest.raises(ValueError, match="duplicate"):
        if bulk:
            storage.save_metadata(
                change(storage.load_metadata(manager.profiles_file)),
                manager.profiles_file,
                manager.profiles_dir,
            )
        else:
            storage.atomic_update_metadata(manager.profiles_file, manager.profiles_dir, change)
    assert before == manager.profiles_file.read_bytes()


def test_incremental_recovery(manager):
    first = manager.create("Shared")
    second = manager.create("Second")
    manager.profiles_file.write_bytes(manager.profiles_file.read_bytes().replace(b"Second", b"SHARED"))
    before = manager.profiles_file.read_bytes()
    assert doctor.check_metadata_schema(manager.root).status == doctor.STATUS_WARNING
    assert before == manager.profiles_file.read_bytes()
    manager.rename(second.id, "Separate")
    assert manager.get(first.id).name == "Shared"
    assert manager.get(second.id).name == "Separate"


@pytest.mark.parametrize("limit,reason", [(2, "size limit"), (3, "changed during read")])
def test_structured_read_rejects_growth_after_initial_size_check(tmp_path, monkeypatch, limit, reason):
    import os

    from profiledock.structured_io import read_document

    path = tmp_path / "profiles.json"
    path.write_bytes(b"[]")
    original = os.fstat

    def grow(fd):
        info = original(fd)
        if os.path.samestat(info, path.stat()):
            with path.open("ab") as writer:
                writer.write(b" ")
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", grow)
        with pytest.raises(OSError, match=reason):
            read_document(path, limit)
    assert path.read_bytes() == b"[] "


def test_private_staging_cleanup_keeps_replacement_and_tolerates_absence(tmp_path):
    from profiledock.fsops import cleanup_staging_file

    path = tmp_path / "private.tmp"
    path.write_bytes(b"original")
    identity = path.lstat()
    path.rename(tmp_path / "held")
    cleanup_staging_file(path, identity)
    path.write_bytes(b"another writer")
    with pytest.raises(OSError, match="Private staging file may remain"):
        cleanup_staging_file(path, identity)
    assert path.read_bytes() == b"another writer"
    assert (tmp_path / "held").read_bytes() == b"original"
