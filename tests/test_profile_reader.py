import json
import subprocess
import sys

import pytest

from profiledock.data_root import DataPaths, DataRootError, resolve_data_root
from profiledock.models import METADATA_SCHEMA_VERSION, Profile
from profiledock.profile_manager import ProfileManager
from profiledock.profile_reader import load_profiles_read_only
from profiledock.storage import MetadataCorruptedError


def snapshot(root):
    return {
        str(path.relative_to(root)): (
            path.lstat().st_mode,
            path.lstat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in [root, *root.rglob("*")]
    }


@pytest.fixture
def forbid_writes(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("read-only loader attempted a write")

    for target in (
        "profiledock.storage.metadata_lock",
        "profiledock.storage._atomic_write",
        "profiledock.storage._backup_metadata",
        "profiledock.profile_manager.migrate_metadata",
    ):
        monkeypatch.setattr(target, forbidden)
    monkeypatch.setattr(DataPaths, "prepare", forbidden)


def test_absent_root_stays_absent(tmp_path, forbid_writes):
    paths = resolve_data_root(tmp_path / "missing", prepare=False)
    before = snapshot(tmp_path)
    assert load_profiles_read_only(paths) == []
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("version", [None, 1, METADATA_SCHEMA_VERSION])
def test_metadata_versions_read_without_mutation(tmp_path, forbid_writes, version):
    paths = resolve_data_root(tmp_path / "data", prepare=False)
    paths.metadata_dir.mkdir(parents=True)
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(paths.profiles_dir / "p1/browser-data"))
    raw = profile.to_dict()
    if version != METADATA_SCHEMA_VERSION:
        raw.pop("tags")
    value = [raw] if version is None else {"schema_version": version, "profiles": [raw]}
    paths.profiles_file.write_text(json.dumps(value), encoding="utf-8")
    paths.backup_file.parent.mkdir(parents=True)
    paths.backup_file.write_bytes(b"previous backup")
    before = snapshot(tmp_path)
    profiles = load_profiles_read_only(paths)
    assert len(profiles) == 1
    assert profiles[0].id == "p1"
    assert profiles[0].tags == []
    profiles[0].name = "In-memory change"
    assert load_profiles_read_only(paths)[0].name == "Work"
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("value", ["{", '{"schema_version":999,"profiles":[]}'])
def test_corrupt_metadata_is_not_repaired(tmp_path, forbid_writes, value):
    paths = resolve_data_root(tmp_path / "data", prepare=False)
    paths.metadata_dir.mkdir(parents=True)
    paths.profiles_file.write_text(value, encoding="utf-8")
    before = snapshot(tmp_path)
    with pytest.raises(MetadataCorruptedError):
        load_profiles_read_only(paths)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("name", ["metadata_dir", "profiles_dir", "runtime_dir", "logs_dir", "backups_dir"])
def test_managed_directory_cannot_be_a_file(tmp_path, forbid_writes, name):
    paths = resolve_data_root(tmp_path / "data", prepare=False)
    paths.root.mkdir()
    getattr(paths, name).write_bytes(b"keep")
    before = snapshot(tmp_path)
    with pytest.raises(DataRootError):
        load_profiles_read_only(paths)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("name", ["metadata", "backup", "lock"])
def test_metadata_paths_cannot_be_directories(tmp_path, forbid_writes, name):
    paths = resolve_data_root(tmp_path / "data", prepare=False)
    path = {
        "metadata": paths.profiles_file,
        "backup": paths.backup_file,
        "lock": paths.profiles_file.with_suffix(".lock"),
    }[name]
    path.mkdir(parents=True)
    before = snapshot(tmp_path)
    with pytest.raises(DataRootError):
        load_profiles_read_only(paths)
    assert snapshot(tmp_path) == before


def test_manager_still_migrates_legacy_metadata(tmp_path):
    paths = resolve_data_root(tmp_path / "data")
    paths.profiles_file.write_text("[]", encoding="utf-8")
    assert ProfileManager(paths).list_profiles() == []
    assert json.loads(paths.profiles_file.read_text())["schema_version"] == METADATA_SCHEMA_VERSION
    assert paths.backup_file.read_text() == "[]"


def test_linked_metadata_is_rejected(tmp_path, forbid_writes):
    paths = resolve_data_root(tmp_path / "data", prepare=False)
    outside = tmp_path / "outside.json"
    outside.write_text("[]", encoding="utf-8")
    paths.metadata_dir.mkdir(parents=True)
    try:
        paths.profiles_file.symlink_to(outside)
    except OSError:
        pytest.skip("symlink creation unavailable")
    before = snapshot(tmp_path)
    with pytest.raises(DataRootError) as error:
        load_profiles_read_only(paths)
    assert error.value.category == "security_violation"
    assert isinstance(error.value.__cause__, ValueError)
    assert snapshot(tmp_path) == before


def test_services_import_without_cli_dependencies():
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import profiledock.profile_reader; import profiledock.launch_service; assert 'profiledock.cli_support' not in sys.modules; assert 'typer' not in sys.modules",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
