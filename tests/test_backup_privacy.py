import os
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from profiledock import backup, crypto
from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager


@pytest.fixture
def sample(tmp_path):
    manager = ProfileManager(resolve_data_root(tmp_path / "data"))
    profile = manager.create("Fixture", engine="manual")
    (Path(profile.data_dir) / "Cookies").write_bytes(b"synthetic-cookie")
    return [profile], manager.paths, tmp_path / "archive"


@pytest.mark.parametrize("encrypted", [False, True])
def test_staging_private_during_verification(sample, monkeypatch, encrypted):
    profiles, paths, output = sample
    original = backup._verify_archive_structure
    observed = []

    def inspect(archive):
        original(archive)
        files = list(output.parent.glob(".backup_tmp_*"))
        assert len(files) == 1
        stage = files[0]
        observed.append(stage.stat().st_mode)
        if encrypted:
            assert not tarfile.is_tarfile(stage)
        if os.name == "posix":
            assert not stage.stat().st_mode & 0o077

    monkeypatch.setattr(backup, "_verify_archive_structure", inspect)
    key = "test-only" if encrypted else None
    backup.create_backup_archive(profiles, paths, output, passphrase=key)
    assert observed and not backup.verify_backup_archive(output, key).checksum_failures
    assert backup.is_encrypted_archive(output) == encrypted


@pytest.mark.parametrize("kind", ["existing", "directory", "symlink", "dangling", "hardlink"])
def test_failed_creation_never_owns_colliding_name(sample, monkeypatch, kind):
    _, _, out = sample
    fixed = "a" * 12
    monkeypatch.setattr(backup, "uuid4", lambda: SimpleNamespace(hex=fixed))
    other = out.parent / "other"
    other.write_bytes(b"other data")
    stage = out.parent / f".backup_tmp_{fixed}.tar.gz"
    if kind == "directory":
        stage.mkdir()
    elif kind == "hardlink":
        os.link(other, stage)
    elif kind in ("symlink", "dangling"):
        if os.name == "nt":
            stage.write_bytes(b"existing")
        else:
            stage.symlink_to(other if kind == "symlink" else out.parent / "missing")
    else:
        stage.write_bytes(b"existing")
    before = stage.lstat()
    with pytest.raises(backup.BackupError):
        backup.create_backup_archive(*sample, force=True)
    assert os.path.samestat(before, stage.lstat()) and other.read_bytes() == b"other data"
    assert not out.exists() and not (out.parent / "missing").exists()


@pytest.mark.parametrize("reason", ["interrupt", "replace", "failure"])
def test_staging_cleanup_is_identity_bound(sample, monkeypatch, reason):
    _, _, out = sample
    out.write_bytes(b"previous")
    original = backup._recheck_contents

    def intervene(*args):
        original(*args)
        if reason == "interrupt":
            raise KeyboardInterrupt
        (stage,) = out.parent.glob(".backup_tmp_*")
        stage.rename(out.parent / "moved")
        stage.write_bytes(b"unrelated")
        if reason == "failure":
            raise backup.BackupError("synthetic failure")

    monkeypatch.setattr(backup, "_recheck_contents", intervene)
    with pytest.raises(KeyboardInterrupt if reason == "interrupt" else backup.BackupError):
        backup.create_backup_archive(*sample, force=True)
    assert out.read_bytes() == b"previous"
    assert [p.read_bytes() for p in out.parent.glob(".backup_tmp_*")] == (
        [] if reason == "interrupt" else [b"unrelated"]
    )


@pytest.mark.parametrize("reason", ["empty", "missing"])
def test_encryption_preflight_before_writing(sample, monkeypatch, reason):
    def missing():
        raise backup.BackupError("dependency missing")

    monkeypatch.setattr(crypto, "_require_cryptography", missing)
    monkeypatch.setattr(backup, "_archive_profile", lambda *a: pytest.fail("started writing"))
    with pytest.raises(backup.BackupError, match=reason):
        backup.create_backup_archive(*sample, passphrase="" if reason == "empty" else "test")
    assert not sample[-1].exists()


_CHILD = """
import sys,os,stat
from pathlib import Path
from profiledock import backup, crypto
from profiledock.profile_manager import ProfileManager
from profiledock.data_root import resolve_data_root
root=Path(sys.argv[1])
manager=ProfileManager(resolve_data_root(root/"data"))
profile=manager.create("Synthetic",engine="direct")
(Path(profile.data_dir)/"Preferences").write_text("private")
os.umask(int(sys.argv[2],8))
mode=sys.argv[3]
def stop(*args):
    os._exit(73)
if mode=="crash":
    crypto.encrypt_payload=stop
elif mode=="sealed":
    backup._recheck_contents=stop
backup.create_backup_archive([profile],manager.paths,root/"out",force=True,
    passphrase=None if mode=="plain" else "fixture")
"""


@pytest.mark.parametrize("mask", ["000", "022", "077"])
@pytest.mark.parametrize("mode", ["plain", "encrypted", "crash", "sealed"])
def test_private_output_and_encryption_crash(tmp_path, mask, mode):
    out = tmp_path / "out"
    out.write_bytes(b"previous")
    result = subprocess.run([sys.executable, "-c", _CHILD, str(tmp_path), mask, mode], timeout=30)
    assert result.returncode == (73 if mode in ("crash", "sealed") else 0)
    if mode in ("crash", "sealed"):
        assert out.read_bytes() == b"previous"
        (stage,) = tmp_path.glob(".backup_tmp_*")
        assert not tarfile.is_tarfile(stage)
        if os.name == "posix":
            assert stat.S_IMODE(stage.stat().st_mode) == 0o600
        if mode == "sealed":
            assert not backup.verify_backup_archive(stage, "fixture").checksum_failures
        else:
            assert stage.stat().st_size == 0
    else:
        if os.name == "posix":
            assert stat.S_IMODE(out.stat().st_mode) == 0o600
        assert backup.is_encrypted_archive(out) == (mode == "encrypted")


def test_exclusive_creation_and_environment_snapshot(sample, monkeypatch):
    profiles, paths, out = sample
    opened = []
    original = os.open
    verify = backup._verify_archive_structure

    def track(path, flags, mode=0o777, **kwargs):
        fd = original(path, flags, mode, **kwargs)
        if Path(path).name.startswith(".backup_tmp_"):
            opened.append((flags, mode, os.fstat(fd)))
        return fd

    def change(stream):
        monkeypatch.setenv("PROFILEDOCK_BACKUP_PASSPHRASE", "later")
        verify(stream)

    monkeypatch.setenv("PROFILEDOCK_BACKUP_PASSPHRASE", "initial")
    monkeypatch.setattr(backup, "_verify_archive_structure", change)
    monkeypatch.setattr(os, "open", track)
    dest = out / "نام" / "archive"
    backup.create_backup_archive(profiles, paths, dest, use_env_passphrase=True)
    ((flags, mode, info),) = opened
    assert flags & os.O_EXCL and flags & os.O_CREAT and mode == 0o600
    assert info.st_size == 0 and os.path.samestat(info, dest.stat())
    if os.name == "posix":
        assert not (info.st_mode | out.stat().st_mode | dest.parent.stat().st_mode) & 0o077
    assert not backup.verify_backup_archive(dest, "initial").checksum_failures


@pytest.mark.parametrize("phase", ["fsync", "limit", "short", "interrupt", "close", "flush"])
def test_failed_stage_preserves_output(sample, monkeypatch, phase):
    out = sample[-1]
    out.write_bytes(b"previous")

    def fail(*args):
        raise OSError("private-diagnostic")

    def interrupt(*args):
        raise KeyboardInterrupt

    if phase == "fsync":
        monkeypatch.setattr(os, "fsync", fail)
    elif phase == "limit":
        monkeypatch.setattr(crypto, "MAX_ENCRYPTED_PAYLOAD_BYTES", 20)
        monkeypatch.setattr(crypto, "encrypt_payload", lambda *a: pytest.fail("too late"))
    elif phase == "interrupt":
        monkeypatch.setattr(crypto, "encrypt_payload", interrupt)
    else:
        original = os.fdopen

        def wrap(*args, **kwargs):
            h = original(*args, **kwargs)
            close = h.close

            def close_fail():
                close()
                fail()

            if phase == "close":
                h.close = close_fail
            elif phase == "flush":
                h.flush = fail
            else:
                h.write = lambda data: len(data) - 1
            return h

        monkeypatch.setattr(os, "fdopen", wrap)
    with pytest.raises(KeyboardInterrupt if phase == "interrupt" else backup.BackupError) as error:
        backup.create_backup_archive(*sample, passphrase="synthetic-key", force=True)
    assert "private-diagnostic" not in str(error.value)
    assert out.read_bytes() == b"previous" and not list(out.parent.glob(".backup_tmp_*"))
