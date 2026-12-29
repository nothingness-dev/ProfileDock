import io
import json
import tarfile
from pathlib import Path

import pytest

from profiledock import backup, restore
from profiledock.data_root import resolve_data_root
from profiledock.operation_plans import plan_backup
from profiledock.profile_manager import ProfileManager


@pytest.fixture(params=[False, True], ids=["legacy", "tagged"])
def sample(tmp_path, monkeypatch, request):
    monkeypatch.setattr(backup, "utc_now", lambda: "2026-01-01T00:00:00+00:00")
    manager = ProfileManager(resolve_data_root(tmp_path / "root"))
    profile = manager.create("Sample", engine="manual")
    if request.param:
        profile = manager.set_tags(profile.id, ["Work", "نمونه"])
    (Path(profile.data_dir) / "نام.txt").write_bytes(b"abc")
    path = tmp_path / "valid.tar.gz"
    backup.create_backup_archive([profile], manager.paths, path)
    return manager.paths, profile, path


def rewrite(path, defect):
    with tarfile.open(path) as tar:
        raw = tar.extractfile("backup_manifest.json").read()
        member = next(m for m in tar if m.name != "backup_manifest.json")
        data = tar.extractfile(member).read()
    doc = json.loads(raw)
    if defect == "bool":
        doc["format_version"] = True
    if defect == "float":
        doc["total_files"] = 1.0
    if defect == "unknown":
        doc["extra"] = True
    raw = json.dumps(doc).encode()
    if defect == "duplicate-key":
        raw = b'{"total_files": 0,' + raw[1:]
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo("backup_manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
        if defect == "duplicate-manifest":
            tar.addfile(info, io.BytesIO(raw))
        tar.addfile(member, io.BytesIO(data))
        if defect == "duplicate":
            tar.addfile(member, io.BytesIO(data))
        if defect in ("link", "fifo", "traversal"):
            extra = tarfile.TarInfo("../bad" if defect == "traversal" else "extra")
            extra.type = {"link": tarfile.SYMTYPE, "fifo": tarfile.FIFOTYPE, "traversal": tarfile.DIRTYPE}[
                defect
            ]
            tar.addfile(extra)


@pytest.mark.parametrize(
    "defect",
    [
        "bool",
        "float",
        "unknown",
        "duplicate-key",
        "duplicate-manifest",
        "duplicate",
        "link",
        "fifo",
        "traversal",
    ],
)
def test_structural_rejection(sample, defect):
    paths, _, path = sample
    before = paths.profiles_file.read_bytes()
    rewrite(path, defect)
    with pytest.raises(backup.BackupError):
        backup.verify_backup_archive(path)
    with pytest.raises(restore.RestoreError):
        restore.inspect_restore_archive(path)
    with pytest.raises(restore.RestoreError):
        restore.restore_backup_archive(path, paths, overwrite=True)
    assert paths.profiles_file.read_bytes() == before


@pytest.mark.parametrize(
    "limit",
    ["MAX_ARCHIVE_MEMBERS", "MAX_MANIFEST_SIZE_BYTES", "MAX_TOTAL_EXTRACT_BYTES", "MAX_MEMBER_SIZE_BYTES"],
)
@pytest.mark.parametrize("margin", [-1, 0, 1])
def test_exact_limits(sample, limit, margin, monkeypatch, tmp_path):
    paths, profile, path = sample
    with tarfile.open(path) as tar:
        size = tar.getmember("backup_manifest.json").size
    actual = {
        "MAX_ARCHIVE_MEMBERS": 2,
        "MAX_MANIFEST_SIZE_BYTES": size,
        "MAX_TOTAL_EXTRACT_BYTES": size + 3,
        "MAX_MEMBER_SIZE_BYTES": size,
    }[limit]
    monkeypatch.setattr(restore, limit, actual + margin)
    if margin < 0:
        before = path.read_bytes()
        with pytest.raises(backup.BackupError):
            backup.create_backup_archive([profile], paths, path, force=True)
        assert path.read_bytes() == before and not list(tmp_path.glob(".backup_tmp_*"))
        with pytest.raises(backup.BackupError):
            backup.verify_backup_archive(path)
        with pytest.raises(restore.RestoreError):
            restore.inspect_restore_archive(path)
        assert plan_backup(paths, profile.id, False, tmp_path / "out").blockers
    else:
        backup.create_backup_archive([profile], paths, path, force=True)
        assert not backup.verify_backup_archive(path).checksum_failures
        assert restore.inspect_restore_archive(path)
        dest = resolve_data_root(tmp_path / "dest")
        dest.prepare()
        restore.restore_backup_archive(path, dest)
        assert (dest.profiles_dir / profile.id / "browser-data" / "نام.txt").read_bytes() == b"abc"


def test_early_member_limit(sample, monkeypatch):
    _, _, path = sample
    monkeypatch.setattr(restore, "MAX_ARCHIVE_MEMBERS", 1)
    with tarfile.open(path) as tar:
        original = tar.next

        def bounded():
            assert len(tar.members) < 2, "read beyond limit"
            return original()

        monkeypatch.setattr(tar, "next", bounded)
        with pytest.raises(restore.DecompressionSecurityError):
            restore._read_restore_profiles(tar)


@pytest.mark.parametrize("as_json", [False, True])
def test_interfaces_reject_invalid_archive(sample, as_json):
    from typer.testing import CliRunner

    from profiledock.cli import app
    from profiledock.tui import backend

    paths, _, path = sample
    before = paths.profiles_file.read_bytes()
    rewrite(path, "duplicate")
    for command in (["verify", str(path)], ["restore", str(path), "--dry-run"]):
        result = CliRunner().invoke(
            app, ["--data-root", str(paths.root), *command] + (["--json"] if as_json else [])
        )
        assert result.exit_code == 1 and "duplicate" in result.output
    assert backend.preview_action(paths, "restore", {"archive": str(path)}).plan.blockers
    assert paths.profiles_file.read_bytes() == before


@pytest.mark.parametrize("encrypted", [False, True])
def test_multi_profile_boundary(sample, tmp_path, monkeypatch, encrypted):
    paths, profile, _ = sample
    manager = ProfileManager(paths)
    direct = manager.create("Other", engine="direct")
    empty = manager.create("Empty", engine="playwright")
    (Path(direct.data_dir) / "Cache").mkdir()
    (Path(direct.data_dir) / "Cache" / "ignored").touch()
    (Path(direct.data_dir) / "required").write_bytes(b"test")
    profiles = [profile, direct, empty]
    key = "synthetic" if encrypted else None
    out = tmp_path / "multi.tar.gz"
    monkeypatch.setattr(restore, "MAX_ARCHIVE_MEMBERS", 2)
    assert plan_backup(paths, None, True, out, exclude_cache=True).blockers
    with pytest.raises(backup.BackupError):
        backup.create_backup_archive(profiles, paths, out, exclude_cache=True, passphrase=key)
    assert not out.exists()
    monkeypatch.setattr(restore, "MAX_ARCHIVE_MEMBERS", 3)
    backup.create_backup_archive(profiles, paths, out, exclude_cache=True, passphrase=key)
    assert not backup.verify_backup_archive(out, key).checksum_failures
    dest = resolve_data_root(tmp_path / "dest")
    dest.prepare()
    assert restore.restore_backup_archive(out, dest, passphrase=key).total_restored == 3
    assert (dest.profiles_dir / direct.id / "browser-data" / "required").read_bytes() == b"test"


def test_incompatible_filename_is_blocked_before_writing(sample, monkeypatch, tmp_path):
    paths, profile, _ = sample
    inventory = backup._collect_profile_files(Path(profile.data_dir))
    inventory.files["CON.txt"] = next(iter(inventory.files.values()))
    monkeypatch.setattr(backup, "_collect_profile_files", lambda *args, **kwargs: inventory)
    out = tmp_path / "missing" / "output.tar.gz"
    assert plan_backup(paths, profile.id, False, out).blockers
    with pytest.raises(backup.BackupError, match="incompatible"):
        backup.create_backup_archive([profile], paths, out)
    assert not out.parent.exists()


@pytest.mark.parametrize("margin", [-1, 0, 1])
def test_complete_envelope_limit(sample, monkeypatch, margin):
    from profiledock import crypto

    _, _, path = sample
    key = "synthetic-passphrase"
    raw = path.read_bytes()
    envelope = crypto.encrypt_payload(raw, key)
    path.write_bytes(envelope)
    monkeypatch.setattr(crypto, "MAX_ENCRYPTED_PAYLOAD_BYTES", len(envelope) + margin)
    if margin < 0:
        with pytest.raises(backup.BackupError):
            crypto.encrypt_payload(raw, key)
        with pytest.raises(backup.BackupError):
            backup.verify_backup_archive(path, key)
        with pytest.raises(restore.InvalidArchiveError):
            restore.inspect_restore_archive(path, key)
    else:
        assert len(crypto.encrypt_payload(raw, key)) == len(envelope)
        assert not backup.verify_backup_archive(path, key).checksum_failures
        assert restore.inspect_restore_archive(path, key)


@pytest.mark.parametrize("relative", ["a/./b", "a//b", "./file", "a/../file", "C:/file", "nul.txt", "a\\b"])
def test_unsafe_path_aliases(relative):
    with pytest.raises(restore.DecompressionSecurityError):
        restore._validate_safe_member_path(relative)


def test_file_cannot_be_a_parent(sample):
    _, _, path = sample
    with tarfile.open(path) as tar:
        raw = tar.extractfile("backup_manifest.json").read()
        member = next(m for m in tar if m.name != "backup_manifest.json")
    with tarfile.open(path, "w:gz") as tar:
        info = tarfile.TarInfo("backup_manifest.json")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
        tar.addfile(member, io.BytesIO(b"abc"))
        child = tarfile.TarInfo(member.name + "/nested")
        child.type = tarfile.DIRTYPE
        tar.addfile(child)
    with pytest.raises(backup.BackupError, match="parent directory"):
        backup.verify_backup_archive(path)
    with pytest.raises(restore.InvalidArchiveError, match="parent directory"):
        restore.inspect_restore_archive(path)
