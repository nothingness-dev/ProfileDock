import io
import json
import tarfile
from pathlib import Path

import pytest

from profiledock import backup, restore
from profiledock.data_root import resolve_data_root
from profiledock.operation_plans import plan_backup, plan_restore
from profiledock.profile_manager import ProfileManager

TAGS = ["Work", "work", "نمونه", "🍀", "[bold]", "a,$;'"]


@pytest.fixture
def roots(tmp_path):
    src, dst = (ProfileManager(resolve_data_root(tmp_path / k)) for k in ("src", "dst"))
    for engine in ("manual", "direct", "playwright"):
        p = src.create(engine, engine=engine)
        (Path(p.data_dir) / "Preferences").write_text(p.id)
        if engine != "direct":
            src.set_tags(p.id, TAGS if engine == "manual" else ["x" * 500])
    return src, dst, tmp_path / "backup"


@pytest.mark.parametrize("key", [None, "fixture"])
def test_tagged_roundtrip(roots, key):
    src, dst, path = roots
    profiles = src.list_profiles()
    report = backup.create_backup_archive(profiles, src.paths, path, passphrase=key)
    assert report.format_version == 2
    assert backup.verify_backup_archive(path, key).format_version == 2
    inspected = restore.inspect_restore_archive(path, key)
    assert [p["tags"] for p in inspected] == [p.tags for p in profiles]
    assert restore.restore_backup_archive(path, dst.paths, passphrase=key).format_version == 2
    assert len(restore.restore_backup_archive(path, dst.paths, passphrase=key).skipped) == 3
    for p in profiles:
        copied = ProfileManager(dst.paths).resolve(p.id)
        assert (copied.created_at, copied.tags, copied.engine) == (p.created_at, p.tags, p.engine)
        assert (Path(copied.data_dir) / "Preferences").read_text() == p.id


def test_tag_only_conflict_and_explicit_clear(roots):
    src, dst, path = roots
    backup.create_backup_archive(src.list_profiles(), src.paths, path)
    restore.restore_backup_archive(path, dst.paths)
    dst.set_tags("manual", TAGS[::-1])
    dst.set_tags("direct", ["local"])
    before = dst.paths.profiles_file.read_bytes()
    assert plan_restore(dst.paths, path).blockers
    with pytest.raises(restore.RestoreConflictError):
        restore.restore_backup_archive(path, dst.paths)
    assert dst.paths.profiles_file.read_bytes() == before
    assert not plan_restore(dst.paths, path, force=True).blockers
    restore.restore_backup_archive(path, dst.paths, overwrite=True)
    assert dst.get_tags("manual") == TAGS and dst.get_tags("direct") == []


def test_legacy_omission_preserves_local_tags(roots):
    src, dst, path = roots
    p = src.resolve("direct")
    assert backup.create_backup_archive([p], src.paths, path).format_version == 1
    restore.restore_backup_archive(path, dst.paths)
    assert dst.get_tags(p.id) == []
    dst.set_tags(p.id, TAGS)
    assert plan_restore(dst.paths, path).actions[0]["operation"] == "skip"
    assert restore.restore_backup_archive(path, dst.paths).skipped
    restore.restore_backup_archive(path, dst.paths, overwrite=True)
    assert dst.get_tags(p.id) == TAGS


def fixture_archive(path, version=2, tags=None, omit=False):
    profiles = []
    for pid in ("one", "two"):
        entry = dict(
            id=pid,
            name=pid,
            created_at="2026-01-01T00:00:00+00:00",
            last_launched_at=None,
            engine=None,
            launch_config=None,
            files={},
            file_count=0,
            total_bytes=0,
        )
        if not omit:
            entry["tags"] = TAGS if pid == "one" else tags
        profiles.append(entry)
    raw = json.dumps(
        dict(
            format_version=version,
            profiledock_version="0.19.3",
            created_at="2026-01-02T00:00:00+00:00",
            total_profiles=2,
            total_files=0,
            total_bytes=0,
            profiles=profiles,
        )
    ).encode()
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo("backup_manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))


def test_independent_fixture(roots):
    _, dst, path = roots
    fixture_archive(path, tags=[])
    restore.restore_backup_archive(path, dst.paths)
    assert dst.get_tags("one") == TAGS and dst.get_tags("two") == []


@pytest.mark.parametrize(
    "tags",
    [
        None,
        {},
        42,
        "tag",
        [1],
        [None],
        [""],
        ["foo", "foo"],
        [" private"],
        ["foo\tbar"],
        ["secret-marker value"],
        ["x\ud800"],
    ],
)
def test_malformed_tags_fail_before_mutation(roots, tags):
    _, dst, path = roots
    fixture_archive(path, tags=tags)
    for check in (
        lambda: backup.verify_backup_archive(path),
        lambda: plan_restore(dst.paths, path),
        lambda: restore.restore_backup_archive(path, dst.paths),
    ):
        with pytest.raises((restore.InvalidArchiveError, backup.BackupError)) as error:
            check()
        assert "secret-marker" not in str(error.value)
    assert not dst.list_profiles() and not (dst.paths.profiles_dir / "one").exists()


@pytest.mark.parametrize(
    "version,omit",
    [(1, False), (2, True), (True, True), (2.0, False), ("2", False), (None, False), (3, False)],
)
def test_strict_format(roots, version, omit):
    _, dst, path = roots
    fixture_archive(path, version, [], omit)
    with pytest.raises(restore.InvalidArchiveError):
        restore.restore_backup_archive(path, dst.paths)


def test_manifest_budget_includes_tags(roots, monkeypatch):
    src, _, path = roots
    monkeypatch.setattr(restore, "MAX_MANIFEST_SIZE_BYTES", 1800)
    src.set_tags("manual", ["ت" * 500])
    assert plan_backup(src.paths, None, True, path).blockers
    with pytest.raises(backup.BackupError):
        backup.create_backup_archive(src.list_profiles(), src.paths, path)
    assert not path.exists()


def test_stale_terminal_plans(roots):
    from profiledock.tui import backend

    src, dst, path = roots
    preview = plan_backup(src.paths, None, True, path)
    src.set_tags("manual", ["new"])
    with pytest.raises(backend.BackendError, match="changed"):
        backend._backup(src.paths, src, {"target": backend.ALL_PROFILES, "output": path, "_plan": preview})
    assert not path.exists()
    backup.create_backup_archive(src.list_profiles(), src.paths, path)
    restore.restore_backup_archive(path, dst.paths)
    preview = plan_restore(dst.paths, path, force=True)
    dst.set_tags("manual", ["newer"])
    with pytest.raises(backend.BackendError, match="changed"):
        backend._restore(dst.paths, {"archive": path, "force": True, "_plan": preview})
    assert dst.get_tags("manual") == ["newer"]


def test_legacy_reused_id_rejects_tag_transfer(roots):
    src, dst, path = roots
    p = src.resolve("direct")
    backup.create_backup_archive([p], src.paths, path)
    restore.restore_backup_archive(path, dst.paths)
    dst.set_tags(p.id, ["private"])
    p.created_at = "2001-01-01T00:00:00+00:00"
    backup.create_backup_archive([p], src.paths, path, force=True)
    assert plan_restore(dst.paths, path, force=True).blockers
    with pytest.raises(restore.RestoreConflictError):
        restore.restore_backup_archive(path, dst.paths, overwrite=True)
    assert dst.get_tags(p.id) == ["private"]


def test_identical_skip_keeps_recovery_copy(roots):
    src, dst, path = roots
    backup.create_backup_archive(src.list_profiles(), src.paths, path)
    restore.restore_backup_archive(path, dst.paths)
    dst.set_tags("manual", ["before"])
    dst.set_tags("manual", TAGS)
    previous = dst.paths.backup_file.read_bytes()
    assert len(restore.restore_backup_archive(path, dst.paths).skipped) == 3
    assert dst.paths.backup_file.read_bytes() == previous


def test_tag_edit_during_encryption_keeps_previous_archive(roots, monkeypatch):
    from profiledock import crypto

    src, _, path = roots
    backup.create_backup_archive(src.list_profiles(), src.paths, path)
    before = path.read_bytes()
    encrypt = crypto.encrypt_payload

    def edit(payload, key):
        src.set_tags("manual", ["changed"])
        return encrypt(payload, key)

    monkeypatch.setattr(crypto, "encrypt_payload", edit)
    with pytest.raises(backup.BackupError, match="changed"):
        backup.create_backup_archive(
            src.list_profiles(), src.paths, path, passphrase="fixture", force=True, verify_selection=True
        )
    assert src.get_tags("manual") == ["changed"] and path.read_bytes() == before
    assert not list(path.parent.glob(".backup_tmp_*"))
