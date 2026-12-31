import io
import json
import sys
import tarfile
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from profiledock.backup import (
    BACKUP_ARCHIVE_SCHEMA_VERSION,
    BackupError,
    FileLockedError,
    ProfileNotStoppedError,
    TargetExistsError,
    create_backup_archive,
)
from profiledock.cli import EXIT_SUCCESS, app
from profiledock.data_root import DataPaths
from profiledock.models import METADATA_SCHEMA_VERSION, MetadataDocument, Profile
from profiledock.storage import save_metadata

runner = CliRunner()


def make_paths(root: Path) -> DataPaths:
    layout = DataPaths.from_root(root)
    layout.prepare()
    return layout


def test_backup_single_profile_direct_engine(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "cookies.sqlite").write_text("sqlite-cookie-data", encoding="utf-8")
    (p_data / "Preferences").write_text("{}", encoding="utf-8")

    profile = Profile(
        id="p1",
        name="DirectWork",
        created_at="2026-01-01T00:00:00+00:00",
        data_dir=str(p_data),
        engine="direct",
    )
    doc = MetadataDocument(schema_version=METADATA_SCHEMA_VERSION, profiles=[profile])
    save_metadata(doc, paths.profiles_file, paths.profiles_dir)

    out_archive = tmp_path / "backups" / "work_backup.tar.gz"
    report = create_backup_archive([profile], paths, out_archive)

    assert report.total_profiles == 1
    assert report.total_files == 2
    assert report.profiles[0].engine == "direct"
    assert out_archive.exists()

    with tarfile.open(out_archive, "r:gz") as tar:
        manifest_file = tar.extractfile("backup_manifest.json")
        manifest = json.loads(manifest_file.read().decode("utf-8"))
        assert manifest["format_version"] == BACKUP_ARCHIVE_SCHEMA_VERSION
        assert manifest["profiles"][0]["id"] == "p1"
        assert manifest["profiles"][0]["engine"] == "direct"
        assert "cookies.sqlite" in manifest["profiles"][0]["files"]


def test_backup_all_profiles_mixed_engines(tmp_path):
    paths = make_paths(tmp_path)

    p1_data = paths.profiles_dir / "p1" / "browser-data"
    p1_data.mkdir(parents=True)
    (p1_data / "data1.txt").write_text("content1", encoding="utf-8")

    p2_data = paths.profiles_dir / "p2" / "browser-data"
    p2_data.mkdir(parents=True)
    (p2_data / "data2.txt").write_text("content2", encoding="utf-8")

    p1 = Profile("p1", "DirectP", "2026-01-01T00:00:00+00:00", str(p1_data), engine="direct")
    p2 = Profile("p2", "PlaywrightP", "2026-01-02T00:00:00+00:00", str(p2_data), engine="playwright")

    doc = MetadataDocument(schema_version=METADATA_SCHEMA_VERSION, profiles=[p1, p2])
    save_metadata(doc, paths.profiles_file, paths.profiles_dir)

    out_archive = tmp_path / "all_profiles.tar.gz"
    report = create_backup_archive([p1, p2], paths, out_archive)

    assert report.total_profiles == 2
    assert report.total_files == 2

    with tarfile.open(out_archive, "r:gz") as tar:
        manifest = json.loads(tar.extractfile("backup_manifest.json").read().decode("utf-8"))
        assert len(manifest["profiles"]) == 2
        engines = {p["id"]: p["engine"] for p in manifest["profiles"]}
        assert engines == {"p1": "direct", "p2": "playwright"}


def test_backup_excludes_runtime_and_temporary_files(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "state.txt").write_text("keep", encoding="utf-8")
    (p_data / "running.json").write_text("exclude", encoding="utf-8")
    (p_data / "controller.error").write_text("exclude", encoding="utf-8")
    (p_data / "file.tmp").write_text("exclude", encoding="utf-8")

    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(p_data), engine="direct")

    out_archive = tmp_path / "backup_clean.tar.gz"
    report = create_backup_archive([profile], paths, out_archive)
    assert report.total_files == 1

    with tarfile.open(out_archive, "r:gz") as tar:
        names = tar.getnames()
        assert "profiles/p1/browser-data/state.txt" in names
        assert not any("running.json" in n for n in names)
        assert not any("controller.error" in n for n in names)
        assert not any("file.tmp" in n for n in names)


def test_backup_refuses_when_profile_is_running(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    profile = Profile("p1", "RunningWork", "2026-01-01T00:00:00+00:00", str(p_data), engine="direct")

    with patch("profiledock.backup.is_active_for_mutation", return_value=True):
        with pytest.raises(ProfileNotStoppedError, match="must be stopped before creating a backup"):
            create_backup_archive([profile], paths, tmp_path / "out.tar.gz")


def test_backup_target_exists_without_force(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(p_data), engine="direct")

    out_file = tmp_path / "existing.tar.gz"
    out_file.write_text("dummy", encoding="utf-8")

    with pytest.raises(TargetExistsError, match="already exists"):
        create_backup_archive([profile], paths, out_file, force=False)

    report = create_backup_archive([profile], paths, out_file, force=True)
    assert report.total_profiles == 1


def test_backup_locked_file_raises_clear_error(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "Cookies").write_text("locked", encoding="utf-8")
    profile = Profile("p1", "LockedWork", "2026-01-01T00:00:00+00:00", str(p_data), engine="direct")

    with patch.object(Path, "open", side_effect=PermissionError("File locked by process")):
        with pytest.raises(FileLockedError, match="cannot read locked file"):
            create_backup_archive([profile], paths, tmp_path / "out.tar.gz")


def test_cli_backup_single_and_json(tmp_path):
    runner.invoke(app, ["--data-root", str(tmp_path), "create", "Work", "--engine", "direct"])
    out_archive = tmp_path / "work_cli.tar.gz"

    result = runner.invoke(
        app,
        ["--data-root", str(tmp_path), "backup", "Work", "--output", str(out_archive), "--json"],
    )
    assert result.exit_code == EXIT_SUCCESS
    data = json.loads(result.output)
    assert data["output_version"] == 1
    data = data["data"]
    assert data["format_version"] == 1
    assert data["total_profiles"] == 1
    assert data["profiles"][0]["name"] == "Work"
    assert data["profiles"][0]["engine"] == "direct"
    assert out_archive.exists()


def test_cli_backup_all_command(tmp_path):
    runner.invoke(app, ["--data-root", str(tmp_path), "create", "Work1", "--engine", "direct"])
    runner.invoke(app, ["--data-root", str(tmp_path), "create", "Work2", "--engine", "playwright"])
    out_archive = tmp_path / "all_cli.tar.gz"

    result = runner.invoke(
        app,
        ["--data-root", str(tmp_path), "backup", "--all", "--output", str(out_archive)],
    )
    assert result.exit_code == EXIT_SUCCESS
    assert "Backup created successfully" in result.output
    assert "Work1" in result.output
    assert "Work2" in result.output


def test_backup_rejects_output_inside_browser_data(tmp_path):
    paths = make_paths(tmp_path)
    data_dir = paths.profiles_dir / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(data_dir))

    with pytest.raises(BackupError, match="cannot be inside"):
        create_backup_archive([profile], paths, data_dir / "backup.tar.gz")


def test_backup_rejects_linked_profile_content(tmp_path):
    paths = make_paths(tmp_path)
    data_dir = paths.profiles_dir / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    linked_file = data_dir / "linked"
    linked_file.write_text("content", encoding="utf-8")
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(data_dir))

    with patch("profiledock.backup._is_link", side_effect=lambda path: path == linked_file):
        with pytest.raises(BackupError, match="unsafe file"):
            create_backup_archive([profile], paths, tmp_path / "backup.tar.gz")


def test_backup_rejects_profile_metadata_outside_data_root(tmp_path):
    paths = make_paths(tmp_path / "data")
    outside = tmp_path / "outside" / "browser-data"
    outside.mkdir(parents=True)
    profile = Profile(
        "p1",
        "Escaped",
        "2026-01-01T00:00:00+00:00",
        str(outside),
    )
    with pytest.raises(BackupError, match="unsafe profile path"):
        create_backup_archive([profile], paths, tmp_path / "backup.tar.gz")


def test_backup_with_exclude_cache(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "cookies.sqlite").write_text("cookie-data", encoding="utf-8")
    cache_dir = p_data / "Default" / "Cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "data_0").write_text("cache_blob", encoding="utf-8")

    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(p_data), engine="direct")

    out_archive = tmp_path / "backup_nocache.tar.gz"
    report = create_backup_archive([profile], paths, out_archive, exclude_cache=True)
    assert report.total_files == 1

    with tarfile.open(out_archive, "r:gz") as tar:
        names = tar.getnames()
        assert "profiles/p1/browser-data/cookies.sqlite" in names
        assert not any("Cache" in n for n in names)


def test_backup_parallel_scan_multiple_subdirectories(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    for branch_idx in range(4):
        branch = p_data / f"subfolder_{branch_idx}"
        branch.mkdir()
        for file_idx in range(3):
            (branch / f"item_{file_idx}.txt").write_text(f"val {branch_idx}_{file_idx}", encoding="utf-8")

    profile = Profile("p1", "MultiBranch", "2026-01-01T00:00:00+00:00", str(p_data), engine="direct")
    out_archive = tmp_path / "backup_multibranch.tar.gz"
    report = create_backup_archive([profile], paths, out_archive)
    assert report.total_files == 12

    with tarfile.open(out_archive, "r:gz") as tar:
        names = tar.getnames()
        for branch_idx in range(4):
            for file_idx in range(3):
                expected = f"profiles/p1/browser-data/subfolder_{branch_idx}/item_{file_idx}.txt"
                assert expected in names


def test_backup_rejects_file_exceeding_restore_member_limit(tmp_path):
    import profiledock.backup as backup_module

    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "huge_blob").write_text("x" * 1024, encoding="utf-8")

    profile = Profile(
        id="p1",
        name="BigProfile",
        created_at="2026-01-01T00:00:00+00:00",
        data_dir=str(p_data),
        engine="direct",
    )

    out_archive = tmp_path / "backup_limit.tar.gz"
    with patch.object(backup_module, "MAX_MEMBER_SIZE_BYTES", 16):
        with pytest.raises(BackupError, match="per-file restore limit"):
            create_backup_archive([profile], paths, out_archive)

    assert not out_archive.exists()
    leftovers = list(tmp_path.glob(".backup_tmp_*"))
    assert leftovers == []


def test_backup_rejects_total_exceeding_restore_total_limit(tmp_path):
    import profiledock.backup as backup_module

    paths = make_paths(tmp_path)
    profiles = []
    for pid in ("p1", "p2"):
        p_data = paths.profiles_dir / pid / "browser-data"
        p_data.mkdir(parents=True)
        (p_data / f"{pid}.blob").write_text("y" * 64, encoding="utf-8")
        profiles.append(
            Profile(
                id=pid,
                name=pid.upper(),
                created_at="2026-01-01T00:00:00+00:00",
                data_dir=str(p_data),
                engine="direct",
            )
        )

    out_archive = tmp_path / "backup_total.tar.gz"
    with patch.object(backup_module, "MAX_TOTAL_EXTRACT_BYTES", 100):
        with pytest.raises(BackupError, match="total restore limit"):
            create_backup_archive(profiles, paths, out_archive)

    assert not out_archive.exists()


def test_verify_backup_archive_passes_on_valid_archive(tmp_path):
    from profiledock.backup import verify_backup_archive

    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "cookies.sqlite").write_text("sqlite-cookie-data", encoding="utf-8")
    profile = Profile(
        id="p1",
        name="Work",
        created_at="2026-01-01T00:00:00+00:00",
        data_dir=str(p_data),
        engine="direct",
    )
    out_archive = tmp_path / "work.tar.gz"
    create_backup_archive([profile], paths, out_archive)

    report = verify_backup_archive(out_archive)
    assert report.checksum_failures == []
    payload = report.to_dict()
    assert payload["valid"] is True
    assert payload["total_profiles"] == 1
    assert payload["total_files"] == 1


def test_verify_backup_archive_detects_corrupted_content(tmp_path):
    import io as io_module

    from profiledock.backup import verify_backup_archive

    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "data.txt").write_text("original-content", encoding="utf-8")
    profile = Profile(
        id="p1",
        name="Work",
        created_at="2026-01-01T00:00:00+00:00",
        data_dir=str(p_data),
        engine="direct",
    )
    out_archive = tmp_path / "work.tar.gz"
    create_backup_archive([profile], paths, out_archive)

    corrupted = tmp_path / "corrupted.tar.gz"
    with tarfile.open(out_archive, "r:gz") as src, tarfile.open(corrupted, "w:gz") as dst:
        for member in src.getmembers():
            fileobj = src.extractfile(member) if member.isfile() else None
            if member.name.endswith("browser-data/data.txt"):
                dst.addfile(member, io_module.BytesIO(b"tampered-content"))
            else:
                dst.addfile(member, fileobj)

    report = verify_backup_archive(corrupted)
    assert report.checksum_failures
    assert report.checksum_failures[0].endswith("browser-data/data.txt")
    assert report.to_dict()["valid"] is False


def test_verify_backup_archive_missing_file_fails(tmp_path):
    from profiledock.backup import BackupError, verify_backup_archive

    with pytest.raises(BackupError, match="does not exist"):
        verify_backup_archive(tmp_path / "missing.tar.gz")


def test_cli_verify_reports_success_and_json(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "f.txt").write_text("x", encoding="utf-8")
    profile = Profile(
        id="p1",
        name="Work",
        created_at="2026-01-01T00:00:00+00:00",
        data_dir=str(p_data),
        engine="direct",
    )
    out_archive = tmp_path / "work.tar.gz"
    create_backup_archive([profile], paths, out_archive)

    result = runner.invoke(app, ["--data-root", str(tmp_path), "verify", str(out_archive)])
    assert result.exit_code == EXIT_SUCCESS
    assert "All checksums verified." in result.output

    json_result = runner.invoke(app, ["--data-root", str(tmp_path), "verify", str(out_archive), "--json"])
    assert json_result.exit_code == EXIT_SUCCESS
    payload = json.loads(json_result.output)
    assert payload["command"] == "verify"
    assert payload["data"]["valid"] is True


def test_cli_verify_missing_archive_fails(tmp_path):
    from profiledock.cli import EXIT_USER_ERROR

    result = runner.invoke(app, ["--data-root", str(tmp_path), "verify", str(tmp_path / "no.tar.gz")])
    assert result.exit_code == EXIT_USER_ERROR
    assert "Error [not_found]" in result.output


def test_verify_rejects_inconsistent_manifest_totals(tmp_path):
    from profiledock.backup import verify_backup_archive

    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "f.txt").write_text("content", encoding="utf-8")
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(p_data))
    archive = tmp_path / "good.tar.gz"
    create_backup_archive([profile], paths, archive)

    with tarfile.open(archive, "r:gz") as t:
        manifest = json.loads(t.extractfile("backup_manifest.json").read().decode("utf-8"))
        members = [(m, t.extractfile(m).read()) for m in t.getmembers() if m.name != "backup_manifest.json"]

    for field, delta in (("total_bytes", 5), ("total_files", 1), ("total_profiles", 2)):
        bad = dict(manifest)
        bad[field] = manifest[field] + delta
        bad_archive = tmp_path / f"bad_{field}.tar.gz"
        with tarfile.open(bad_archive, "w:gz") as dst:
            mb = json.dumps(bad).encode("utf-8")
            mi = tarfile.TarInfo("backup_manifest.json")
            mi.size = len(mb)
            dst.addfile(mi, io.BytesIO(mb))
            for m, data in members:
                dst.addfile(m, io.BytesIO(data))
        with pytest.raises(BackupError, match="total"):
            verify_backup_archive(bad_archive)


def test_verify_corrupted_archive_raises_backup_error(tmp_path):
    from profiledock.backup import verify_backup_archive

    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    p_data.mkdir(parents=True)
    (p_data / "f.txt").write_text("content", encoding="utf-8")
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(p_data))
    archive = tmp_path / "b.tar.gz"
    create_backup_archive([profile], paths, archive)
    truncated = tmp_path / "trunc.tar.gz"
    raw = archive.read_bytes()
    truncated.write_bytes(raw[: len(raw) // 2])

    with pytest.raises(BackupError, match="corrupted"):
        verify_backup_archive(truncated)


def _unreadable_walk(unreadable_names):
    """Mimic os.walk semantics when listing a directory raises PermissionError.

    Real os.walk calls onerror (if given) and otherwise silently skips the
    branch. The test environment runs as root, so real permission bits are
    not reliable; this injects the same error through the same path.
    """
    import os as _os

    real_walk = _os.walk

    def fake_walk(top, topdown=True, onerror=None, followlinks=False):
        if Path(top).name in unreadable_names:
            error = PermissionError(13, "Permission denied", str(top))
            if onerror is not None:
                onerror(error)
            return
        for root_dir, directory_names, filenames in real_walk(
            top, topdown=topdown, onerror=onerror, followlinks=followlinks
        ):
            yield root_dir, directory_names, filenames
            # After the caller had a chance to prune, any unreadable branch
            # that remains fails to list exactly like real os.walk.
            for name in list(directory_names):
                if name in unreadable_names:
                    directory_names.remove(name)
                    if onerror is not None:
                        onerror(PermissionError(13, "Permission denied", str(Path(root_dir) / name)))

    return fake_walk


def _profile_with_secret(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    (p_data / "secret").mkdir(parents=True)
    (p_data / "keep.txt").write_text("keep", encoding="utf-8")
    (p_data / "secret" / "hidden.txt").write_text("hidden", encoding="utf-8")
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(p_data), engine="direct")
    return paths, p_data, profile


def test_backup_rejects_unreadable_nested_directory(tmp_path):
    paths, p_data, profile = _profile_with_secret(tmp_path)
    out_archive = tmp_path / "out.tar.gz"

    with patch("profiledock.backup.os.walk", _unreadable_walk({"secret"})):
        with pytest.raises(BackupError, match="secret"):
            create_backup_archive([profile], paths, out_archive)

    assert not out_archive.exists()
    assert list(tmp_path.glob(".backup_tmp_*")) == []


def test_backup_failure_preserves_previous_archive_with_force(tmp_path):
    paths, p_data, profile = _profile_with_secret(tmp_path)
    out_archive = tmp_path / "out.tar.gz"
    create_backup_archive([profile], paths, out_archive)
    previous = out_archive.read_bytes()

    with patch("profiledock.backup.os.walk", _unreadable_walk({"secret"})):
        with pytest.raises(BackupError, match="secret"):
            create_backup_archive([profile], paths, out_archive, force=True)

    assert out_archive.read_bytes() == previous
    assert list(tmp_path.glob(".backup_tmp_*")) == []


def test_backup_encrypted_rejects_unreadable_directory(tmp_path):
    paths, p_data, profile = _profile_with_secret(tmp_path)
    out_archive = tmp_path / "out.tar.gz"

    with patch("profiledock.backup.os.walk", _unreadable_walk({"secret"})):
        with pytest.raises(BackupError, match="secret"):
            create_backup_archive([profile], paths, out_archive, passphrase="synthetic-passphrase")

    assert not out_archive.exists()
    assert list(tmp_path.glob(".backup_tmp_*")) == []


def test_backup_exclude_cache_skips_unreadable_cache_but_not_other_data(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    (p_data / "Default" / "Cache").mkdir(parents=True)
    (p_data / "Default" / "keep.txt").write_text("keep", encoding="utf-8")
    (p_data / "Default" / "Cache" / "data_0").write_text("cache", encoding="utf-8")
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(p_data), engine="direct")
    out_archive = tmp_path / "out.tar.gz"

    with patch("profiledock.backup.os.walk", _unreadable_walk({"Cache"})):
        report = create_backup_archive([profile], paths, out_archive, exclude_cache=True)
    assert report.total_files == 1

    # The same unreadable cache is required data without --exclude-cache.
    with patch("profiledock.backup.os.walk", _unreadable_walk({"Cache"})):
        with pytest.raises(BackupError, match="Cache"):
            create_backup_archive([profile], paths, tmp_path / "out2.tar.gz")

    # Excluding cache never excuses unreadable non-cache data.
    (p_data / "Default" / "secret").mkdir()
    (p_data / "Default" / "secret" / "hidden.txt").write_text("hidden", encoding="utf-8")
    with patch("profiledock.backup.os.walk", _unreadable_walk({"Cache", "secret"})):
        with pytest.raises(BackupError, match="secret"):
            create_backup_archive([profile], paths, tmp_path / "out3.tar.gz", exclude_cache=True)
    assert not (tmp_path / "out3.tar.gz").exists()


def test_backup_exclude_cache_skips_unreadable_root_cache(tmp_path):
    paths = make_paths(tmp_path)
    p_data = paths.profiles_dir / "p1" / "browser-data"
    (p_data / "Cache").mkdir(parents=True)
    (p_data / "keep.txt").write_text("keep", encoding="utf-8")
    (p_data / "Cache" / "data_0").write_text("cache", encoding="utf-8")
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(p_data), engine="direct")

    with patch("profiledock.backup.os.walk", _unreadable_walk({"Cache"})):
        report = create_backup_archive([profile], paths, tmp_path / "out.tar.gz", exclude_cache=True)
    assert report.total_files == 1


def test_backup_rejects_file_changed_during_backup(tmp_path):
    paths, p_data, profile = _profile_with_secret(tmp_path)
    out_archive = tmp_path / "out.tar.gz"
    real_addfile = tarfile.TarFile.addfile

    def mutating_addfile(self, tarinfo, fileobj=None):
        result = real_addfile(self, tarinfo, fileobj)
        if tarinfo.name.endswith("keep.txt"):
            with (p_data / "keep.txt").open("a", encoding="utf-8") as handle:
                handle.write("-changed")
        return result

    with patch.object(tarfile.TarFile, "addfile", mutating_addfile):
        with pytest.raises(BackupError, match="changed during backup"):
            create_backup_archive([profile], paths, out_archive)

    assert not out_archive.exists()
    assert list(tmp_path.glob(".backup_tmp_*")) == []


def test_backup_rejects_file_deleted_during_backup(tmp_path):
    paths, p_data, profile = _profile_with_secret(tmp_path)
    out_archive = tmp_path / "out.tar.gz"
    if sys.platform == "win32":
        # Windows denies unlink while the source is open. Delete just before open.
        original_open = Path.open

        def deleting_open(path, *args, **kwargs):
            if path == p_data / "keep.txt":
                path.unlink()
            return original_open(path, *args, **kwargs)

        removal = patch.object(Path, "open", deleting_open)
    else:
        real_addfile = tarfile.TarFile.addfile

        def deleting_addfile(self, tarinfo, fileobj=None):
            result = real_addfile(self, tarinfo, fileobj)
            if tarinfo.name.endswith("keep.txt"):
                (p_data / "keep.txt").unlink()
            return result

        removal = patch.object(tarfile.TarFile, "addfile", deleting_addfile)

    with removal:
        with pytest.raises(BackupError, match="changed during backup"):
            create_backup_archive([profile], paths, out_archive)

    assert not out_archive.exists()


def test_backup_rejects_file_shrinking_during_backup(tmp_path):
    paths, p_data, profile = _profile_with_secret(tmp_path)
    (p_data / "keep.txt").write_text("x" * 4096, encoding="utf-8")
    out_archive = tmp_path / "out.tar.gz"
    real_addfile = tarfile.TarFile.addfile

    def truncating_addfile(self, tarinfo, fileobj=None):
        if tarinfo.name.endswith("keep.txt"):
            (p_data / "keep.txt").write_text("x", encoding="utf-8")
        return real_addfile(self, tarinfo, fileobj)

    with patch.object(tarfile.TarFile, "addfile", truncating_addfile):
        with pytest.raises(BackupError, match="changed during backup"):
            create_backup_archive([profile], paths, out_archive)

    assert not out_archive.exists()


def test_cli_backup_rejects_unreadable_directory(tmp_path):
    runner.invoke(app, ["--data-root", str(tmp_path), "create", "Work", "--engine", "direct"])
    paths = DataPaths.from_root(tmp_path)
    profile_dirs = list(paths.profiles_dir.iterdir())
    assert len(profile_dirs) == 1
    p_data = profile_dirs[0] / "browser-data"
    (p_data / "secret").mkdir(parents=True, exist_ok=True)
    (p_data / "secret" / "hidden.txt").write_text("hidden", encoding="utf-8")
    (p_data / "keep.txt").write_text("keep", encoding="utf-8")
    out_archive = tmp_path / "cli_out.tar.gz"

    with patch("profiledock.backup.os.walk", _unreadable_walk({"secret"})):
        result = runner.invoke(
            app,
            ["--data-root", str(tmp_path), "backup", "Work", "--output", str(out_archive)],
        )

    assert result.exit_code != EXIT_SUCCESS
    assert "secret" in result.output
    assert not out_archive.exists()


@pytest.mark.parametrize(
    "change",
    [
        "add",
        "delete",
        "rename",
        "replace",
        "same-size",
        "truncate",
        "extend",
        "mkdir",
        "rmdir",
        "replace-dir",
        "file-to-dir",
        "dir-to-file",
        "root",
    ],
)
def test_late_source_changes_preserve_previous_backup(tmp_path, monkeypatch, change):
    import os

    from profiledock import backup

    paths, root, profile = _profile_with_secret(tmp_path)
    empty = root / "secret" / "empty"
    empty.mkdir()
    src = root / "keep.txt"
    out = tmp_path / "previous.tar.gz"
    unrelated = tmp_path / ".backup_tmp_unrelated.tar.gz"
    unrelated.write_bytes(b"unrelated")
    create_backup_archive([profile], paths, out)
    previous = out.read_bytes()
    verify = backup._verify_archive_structure

    def mutate(path):
        verify(path)
        if change == "add":
            (root / "new").write_bytes(b"new")
        elif change == "delete":
            src.unlink()
        elif change == "rename":
            src.rename(root / "renamed")
        elif change == "replace":
            src.rename(tmp_path / "old")
            src.write_bytes(b"keep")
        elif change == "same-size":
            stamp = src.stat()
            src.write_bytes(b"edit")
            os.utime(src, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        elif change == "truncate":
            src.write_bytes(b"")
        elif change == "extend":
            src.write_bytes(b"extended")
        elif change == "mkdir":
            (empty / "new").mkdir()
        elif change == "rmdir":
            empty.rmdir()
        elif change == "replace-dir":
            empty.rename(tmp_path / "old")
            empty.mkdir()
        elif change == "file-to-dir":
            src.unlink()
            src.mkdir()
        elif change == "dir-to-file":
            empty.rmdir()
            empty.touch()
        else:
            root.rename(tmp_path / "old")
            root.mkdir()
            for item in (tmp_path / "old").iterdir():
                item.rename(root / item.name)

    monkeypatch.setattr(backup, "_verify_archive_structure", mutate)
    with pytest.raises(BackupError):
        create_backup_archive([profile], paths, out, force=True)
    assert out.read_bytes() == previous
    assert list(tmp_path.glob(".backup_tmp_*")) == [unrelated]
    assert unrelated.read_bytes() == b"unrelated"
    backup.verify_backup_archive(out)


@pytest.mark.parametrize("phase", ["before-read", "after-read", "later-profile", "encryption", "active"])
def test_backup_all_rejects_changed_sources(tmp_path, monkeypatch, phase):
    from profiledock import backup, crypto

    paths, root, profile = _profile_with_secret(tmp_path)
    other = paths.profiles_dir / "p2" / "browser-data"
    other.mkdir(parents=True)
    (other / "last").touch()
    second = Profile("p2", "Other", profile.created_at, str(other), engine="manual")
    add = tarfile.TarFile.addfile
    encrypt = crypto.encrypt_payload
    out = tmp_path / "out.tar.gz"

    def intercept(tar, info, *args, **kwargs):
        add(tar, info, *args, **kwargs)
        if phase == "before-read" and info.name.endswith("/keep.txt"):
            (root / "secret" / "hidden.txt").write_bytes(b"updated")
        if (phase == "after-read" and info.name.endswith("/hidden.txt")) or (
            phase == "later-profile" and info.name.endswith("/last")
        ):
            (root / "keep.txt").unlink()

    def late_encrypt(*args, **kwargs):
        encrypted = encrypt(*args, **kwargs)
        if phase == "active":
            monkeypatch.setattr(backup, "is_active_for_mutation", lambda *_: True)
        else:
            (root / "late").touch()
        return encrypted

    monkeypatch.setattr(tarfile.TarFile, "addfile", intercept)
    monkeypatch.setattr(crypto, "encrypt_payload", late_encrypt)
    with pytest.raises(ProfileNotStoppedError if phase == "active" else BackupError):
        create_backup_archive(
            [profile, second],
            paths,
            out,
            passphrase="synthetic" if phase in ("encryption", "active") else None,
        )
    assert not out.exists()
    assert not list(tmp_path.glob(".backup_tmp_*"))


def test_excluded_changes_do_not_invalidate_required_files(tmp_path, monkeypatch):
    from profiledock import backup

    paths, root, profile = _profile_with_secret(tmp_path)
    (root / "Cache").mkdir()
    (root / "running.json").touch()
    (root / "CacheNotes.log").write_text("required")
    nested = root / "secret" / "Code Cache"
    nested.mkdir()
    verify = backup._verify_archive_structure

    def mutate(path):
        verify(path)
        (root / "Cache").rmdir()
        (root / "running.json").unlink()
        (root / "controller.error").touch()
        (nested / "new").touch()
        (root / "secret" / "session.tmp").touch()

    monkeypatch.setattr(backup, "_verify_archive_structure", mutate)
    out = tmp_path / "safe.tar.gz"
    assert create_backup_archive([profile], paths, out, exclude_cache=True).total_files == 3
    backup.verify_backup_archive(out)


@pytest.mark.parametrize("as_json", [False, True])
def test_cli_backup_revalidates_metadata(tmp_path, monkeypatch, as_json):
    from profiledock import backup
    from profiledock.profile_manager import ProfileManager

    paths = make_paths(tmp_path)
    manager = ProfileManager(paths)
    profile = manager.create("Work", engine="manual")
    out = tmp_path / "archive.tar.gz"
    verify = backup._verify_archive_structure

    def rename(path):
        verify(path)
        manager.rename(profile.id, "New")

    monkeypatch.setattr(backup, "_verify_archive_structure", rename)
    args = ["--data-root", str(tmp_path), "backup", "Work", "-o", str(out)]
    result = runner.invoke(app, args + (["--json"] if as_json else []))
    assert result.exit_code != 0 and "changed during backup" in result.output
    assert result.exit_code == 1 and result.stderr.startswith("Error [storage_error]")
    if as_json:
        assert result.stdout == ""
    assert manager.get(profile.id).name == "New" and not out.exists()


def test_backup_preview_only_catches_expected_scan_errors(tmp_path):
    from profiledock import backup
    from profiledock.operation_plans import plan_backup
    from profiledock.profile_manager import ProfileManager

    paths = make_paths(tmp_path)
    profile = ProfileManager(paths).create("Work", engine="direct")
    out = tmp_path / "archive.tar.gz"
    before = paths.profiles_file.read_bytes()
    with patch.object(backup, "_collect_profile_files", side_effect=BackupError("Bearer synthetic-secret")):
        plan = plan_backup(paths, profile.id, False, out)
        assert plan.blockers and "synthetic-secret" not in str(plan.blockers)
    with patch.object(backup, "_collect_profile_files", side_effect=TypeError("defect")):
        with pytest.raises(TypeError, match="defect"):
            plan_backup(paths, profile.id, False, out)
    assert paths.profiles_file.read_bytes() == before and not out.exists()


def test_final_checksum_rejects_changes_with_indistinguishable_stamps(tmp_path, monkeypatch):
    from profiledock import backup

    paths, root, profile = _profile_with_secret(tmp_path)
    verify = backup._verify_archive_structure
    stamp = backup._stat_identity

    def mutate(path):
        verify(path)
        (root / "keep.txt").write_bytes(b"edit")

    monkeypatch.setattr(backup, "_verify_archive_structure", mutate)
    monkeypatch.setattr(backup, "_stat_identity", lambda info: stamp(info)._replace(mtime_ns=0, ctime_ns=0))
    out = tmp_path / "out.tar.gz"
    with pytest.raises(BackupError, match="changed"):
        create_backup_archive([profile], paths, out)
    assert not out.exists()


@pytest.mark.parametrize("target", ["root", "nested", "required"])
def test_backup_rejects_late_permissions_loss(tmp_path, monkeypatch, target):
    from profiledock import backup

    paths, root, profile = _profile_with_secret(tmp_path)
    (root / "parallel").mkdir()
    blocked = {"root": root, "nested": root / "secret", "required": root / "keep.txt"}[target]
    verify = backup._verify_archive_structure
    original = blocked.stat().st_mode

    def deny(path):
        verify(path)
        if backup.os.name == "nt":
            # Windows chmod only controls the read-only bit.
            real_lstat = Path.lstat

            def deny_stat(item):
                if item == blocked:
                    raise PermissionError("inaccessible")
                return real_lstat(item)

            monkeypatch.setattr(Path, "lstat", deny_stat)
        else:
            blocked.chmod(0)

    monkeypatch.setattr(backup, "_verify_archive_structure", deny)
    out = tmp_path / "out.tar.gz"
    try:
        with pytest.raises(BackupError):
            create_backup_archive([profile], paths, out)
    finally:
        blocked.chmod(original)
    assert not out.exists() and not list(tmp_path.glob(".backup_tmp_*"))


def test_archive_write_failure_keeps_destination_and_hides_internal_error(tmp_path, monkeypatch):
    paths, _, profile = _profile_with_secret(tmp_path)
    out = tmp_path / "previous.tar.gz"
    out.write_bytes(b"keep")

    def fail(*args, **kwargs):
        raise OSError("synthetic-private-content")

    monkeypatch.setattr(tarfile.TarFile, "addfile", fail)
    with pytest.raises(BackupError, match="disk space") as caught:
        create_backup_archive([profile], paths, out, force=True)
    assert "synthetic-private-content" not in str(caught.value)
    assert out.read_bytes() == b"keep" and not list(tmp_path.glob(".backup_tmp_*"))


def test_windows_source_handle_has_its_own_timestamp_view(tmp_path, monkeypatch):
    """Simulate differing path/handle timestamps without losing the handle change check."""
    import os
    from types import SimpleNamespace

    from profiledock import backup

    paths, root, profile = _profile_with_secret(tmp_path)
    source = (root / "keep.txt").stat()
    original = os.fstat
    timestamp_delta = 1
    changing = False

    def handle_stat(fd):
        nonlocal timestamp_delta
        info = original(fd)
        if not os.path.samestat(info, source):
            return info
        if changing:
            timestamp_delta += 1
        return SimpleNamespace(
            st_dev=info.st_dev,
            st_ino=info.st_ino,
            st_mode=info.st_mode,
            st_size=info.st_size,
            st_mtime_ns=info.st_mtime_ns,
            st_ctime_ns=source.st_ctime_ns + timestamp_delta,
        )

    monkeypatch.setattr(backup, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(os, "fstat", handle_stat)
    archive = tmp_path / "stable.tar.gz"
    create_backup_archive([profile], paths, archive)
    assert archive.exists()
    changing = True
    with pytest.raises(BackupError, match="changed during backup"):
        create_backup_archive([profile], paths, tmp_path / "changed.tar.gz")
    assert not (tmp_path / "changed.tar.gz").exists()


def test_windows_source_rejects_different_handle_with_identical_contents(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from profiledock import backup

    paths, root, profile = _profile_with_secret(tmp_path)
    source = root / "keep.txt"
    substitute = tmp_path / "substitute"
    substitute.write_bytes(source.read_bytes())
    original_open = Path.open

    def redirect(path, *args, **kwargs):
        return original_open(substitute if path == source else path, *args, **kwargs)

    monkeypatch.setattr(backup, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(Path, "open", redirect)
    output = tmp_path / "out.tar.gz"
    with pytest.raises(BackupError, match="changed during backup"):
        create_backup_archive([profile], paths, output)
    assert not output.exists()
