import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from profiledock.cli import EXIT_SUCCESS, EXIT_USER_ERROR, app
from profiledock.data_root import DataPaths
from profiledock.doctor import (
    STATUS_FAILED,
    STATUS_OK,
    STATUS_WARNING,
    DiagnosticCheck,
    _contained_within,
    check_browser_availability,
    check_data_root_writable,
    check_direct_chrome,
    check_metadata_backup_state,
    check_metadata_schema,
    check_orphan_directories,
    check_playwright_chromium,
    check_playwright_package,
    check_profile_directories,
    check_python_version,
    check_recoverable_profile_data,
    check_stale_running_state,
    repair_environment,
    run_diagnostics,
)
from profiledock.models import METADATA_SCHEMA_VERSION, LaunchConfig, MetadataDocument, Profile
from profiledock.storage import load_metadata, metadata_lock, save_metadata

runner = CliRunner()


def paths(root):
    result = DataPaths.from_root(root)
    result.prepare()
    return result


def test_check_python_version():
    res = check_python_version()
    assert res.id == "python_version"
    assert res.status == STATUS_OK


def test_check_python_version_unsupported():
    with patch("sys.version_info", (3, 8, 0)):
        res = check_python_version()
        assert res.id == "python_version"
        assert res.status == STATUS_FAILED
        assert res.action is not None


def test_check_data_root_writable(tmp_path):
    res = check_data_root_writable(tmp_path)
    assert res.id == "writable_data_root"
    assert res.status == STATUS_OK


def test_check_data_root_unwritable(tmp_path):
    with patch.object(Path, "write_text", side_effect=PermissionError("read-only")):
        res = check_data_root_writable(tmp_path)
        assert res.id == "writable_data_root"
        assert res.status == STATUS_FAILED


def test_check_metadata_schema_missing(tmp_path):
    res = check_metadata_schema(tmp_path)
    assert res.id == "metadata_schema"
    assert res.status == STATUS_OK


def test_check_metadata_schema_elevated_acl_hint(tmp_path, monkeypatch):
    layout = paths(tmp_path)
    profiles_file = layout.profiles_file
    profiles_file.write_text("{}", encoding="utf-8")

    from profiledock import storage

    real_read_text = storage.read_document

    def denying_read(self, *args, **kwargs):
        if self == profiles_file:
            raise PermissionError(13, "Permission denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(storage, "read_document", denying_read)
    res = check_metadata_schema(tmp_path)
    assert res.status == STATUS_FAILED
    assert "cannot read it" in res.summary
    assert "icacls" in (res.action or "")
    assert "/reset /T /C" in (res.action or "")


def test_check_metadata_schema_valid(tmp_path):
    layout = paths(tmp_path)
    profiles_file = layout.profiles_file
    profiles_dir = layout.profiles_dir
    data_dir = profiles_dir / "p1" / "browser-data"
    doc = MetadataDocument(
        schema_version=METADATA_SCHEMA_VERSION,
        profiles=[Profile("p1", "Name", "2026-01-01T00:00:00+00:00", str(data_dir))],
    )
    save_metadata(doc, profiles_file, profiles_dir)
    res = check_metadata_schema(tmp_path)
    assert res.status == STATUS_OK
    assert "Valid metadata document" in res.summary


def test_check_metadata_schema_legacy_bare_array(tmp_path):
    layout = paths(tmp_path)
    profiles_file = layout.profiles_file
    profiles_dir = layout.profiles_dir
    data_dir = profiles_dir / "p1" / "browser-data"
    profiles_file.write_text(
        json.dumps(
            [
                {
                    "id": "p1",
                    "name": "Name",
                    "created_at": "2026-01-01T00:00:00+00:00",
                    "data_dir": str(data_dir),
                }
            ]
        ),
        encoding="utf-8",
    )
    res = check_metadata_schema(tmp_path)
    assert res.status == STATUS_WARNING
    assert "legacy bare-array format" in res.summary


def test_check_metadata_schema_corrupted(tmp_path):
    profiles_file = paths(tmp_path).profiles_file
    profiles_file.write_text("invalid json", encoding="utf-8")
    res = check_metadata_schema(tmp_path)
    assert res.status == STATUS_FAILED


def test_check_metadata_backup_state_empty(tmp_path):
    res = check_metadata_backup_state(tmp_path)
    assert res.status == STATUS_OK


def test_check_metadata_backup_state_valid(tmp_path):
    bak = paths(tmp_path).backup_file
    bak.write_text(json.dumps({"schema_version": 1, "profiles": []}), encoding="utf-8")
    res = check_metadata_backup_state(tmp_path)
    assert res.status == STATUS_OK


def test_check_metadata_backup_state_corrupted(tmp_path):
    bak = paths(tmp_path).backup_file
    bak.write_text("invalid json", encoding="utf-8")
    res = check_metadata_backup_state(tmp_path)
    assert res.status == STATUS_WARNING


def test_check_metadata_backup_state_rejects_unsafe_profile(tmp_path):
    layout = paths(tmp_path)
    layout.backup_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profiles": [
                    {
                        "id": "unsafe",
                        "name": "Unsafe",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "data_dir": str(tmp_path / "outside" / "browser-data"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    res = check_metadata_backup_state(tmp_path)
    assert res.status == STATUS_WARNING


def test_check_profile_directories(tmp_path):
    layout = paths(tmp_path)
    profiles_file = layout.profiles_file
    profiles_dir = layout.profiles_dir
    data_dir = profiles_dir / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    doc = MetadataDocument(
        schema_version=METADATA_SCHEMA_VERSION,
        profiles=[Profile("p1", "Name", "2026-01-01T00:00:00+00:00", str(data_dir))],
    )
    save_metadata(doc, profiles_file, profiles_dir)

    exist_chk, path_chk = check_profile_directories(tmp_path)
    assert exist_chk.status == STATUS_OK
    assert path_chk.status == STATUS_OK


def test_check_profile_directories_missing(tmp_path):
    layout = paths(tmp_path)
    profiles_file = layout.profiles_file
    profiles_dir = layout.profiles_dir
    data_dir = profiles_dir / "p1" / "browser-data"
    doc = MetadataDocument(
        schema_version=METADATA_SCHEMA_VERSION,
        profiles=[Profile("p1", "Name", "2026-01-01T00:00:00+00:00", str(data_dir))],
    )
    save_metadata(doc, profiles_file, profiles_dir)

    exist_chk, path_chk = check_profile_directories(tmp_path)
    assert exist_chk.status == STATUS_WARNING
    assert "Missing data directories" in exist_chk.summary


def test_check_playwright_chromium_action_guidance():
    with patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}):
        chk = check_playwright_chromium()
    assert chk.id == "playwright_chromium"
    assert chk.status == STATUS_WARNING
    assert chk.action == "Run 'playwright install chromium'."


def _store_profile_with_data_dir(layout, data_dir: str) -> None:
    doc = MetadataDocument(
        schema_version=METADATA_SCHEMA_VERSION,
        profiles=[Profile("p1", "Name", "2026-01-01T00:00:00+00:00", data_dir)],
    )
    save_metadata(doc, layout.profiles_file, layout.profiles_dir)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows treats path casing as equivalent")
def test_check_profile_directories_tolerates_windows_casing(tmp_path):
    layout = paths(tmp_path)
    canonical = layout.profiles_dir / "p1" / "browser-data"
    altered = str(canonical)[0].swapcase() + str(canonical)[1:]
    assert altered != str(canonical)
    _store_profile_with_data_dir(layout, altered)

    exist_chk, path_chk = check_profile_directories(tmp_path)

    assert exist_chk.status == STATUS_WARNING
    assert path_chk.status == STATUS_OK


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX comparison stays case-sensitive")
def test_check_profile_directories_linux_flags_casing_mismatch(tmp_path):
    layout = paths(tmp_path)
    canonical = layout.profiles_dir / "p1" / "browser-data"
    altered = str(canonical).replace("/p1/", "/P1/")
    assert altered != str(canonical)
    # Simulate an existing inconsistent file. The normal writer rejects it.
    _store_profile_with_data_dir(layout, str(canonical))
    raw = json.loads(layout.profiles_file.read_text(encoding="utf-8"))
    raw["profiles"][0]["data_dir"] = altered
    layout.profiles_file.write_text(json.dumps(raw), encoding="utf-8")
    before = layout.profiles_file.read_bytes()

    _, path_chk = check_profile_directories(tmp_path)

    assert path_chk.id == "profile_paths_under_data_root"
    assert path_chk.status == STATUS_FAILED
    assert "profile data directory must match" in path_chk.summary
    assert layout.profiles_file.read_bytes() == before


@pytest.mark.parametrize(
    ("platform", "case_insensitive"), [("linux", False), ("darwin", True), ("win32", True)]
)
def test_doctor_path_comparison(platform, case_insensitive):
    from pathlib import PurePosixPath

    parent = PurePosixPath("/profiles")
    with patch("profiledock.doctor.sys") as system:
        system.platform = platform
        assert _contained_within(parent / "p1", parent)
        assert _contained_within(PurePosixPath("/Profiles/p1"), parent) is case_insensitive
        assert not _contained_within(PurePosixPath("/profiles-other/p1"), parent)


def test_check_direct_chrome():
    with patch("profiledock.doctor._system_browser_executable", return_value=Path(sys.executable)):
        chk = check_direct_chrome()
        assert chk.id == "system_chrome_executable"
        assert chk.status == STATUS_OK

    with patch("profiledock.doctor._system_browser_executable", return_value=None):
        chk = check_direct_chrome()
        assert chk.id == "system_chrome_executable"
        assert chk.status == STATUS_WARNING
        assert chk.action is not None


def test_check_browser_availability():
    pw_ok = DiagnosticCheck("playwright_chromium", STATUS_OK, "ok")
    sys_warn = DiagnosticCheck("system_chrome", STATUS_WARNING, "warn")
    avail = check_browser_availability(pw_ok, sys_warn)
    assert avail.status == STATUS_OK

    pw_warn = DiagnosticCheck("playwright_chromium", STATUS_WARNING, "warn")
    sys_ok = DiagnosticCheck("system_chrome", STATUS_OK, "ok")
    avail = check_browser_availability(pw_warn, sys_ok)
    assert avail.status == STATUS_OK

    direct_ok = DiagnosticCheck("system_chrome_executable", STATUS_OK, "ok")
    avail_direct = check_browser_availability(pw_warn, sys_warn, direct_ok)
    assert avail_direct.status == STATUS_OK

    avail_failed = check_browser_availability(pw_warn, sys_warn)
    assert avail_failed.status == STATUS_FAILED


def test_check_stale_running_state_direct(tmp_path):
    layout = paths(tmp_path)
    p1_dir = layout.runtime_dir / "p1"
    p1_dir.mkdir(parents=True)
    running_json = p1_dir / "running.json"
    running_json.write_text(
        json.dumps({"pid": 999999, "engine": "direct", "tabs": 1, "channel": "chrome"}),
        encoding="utf-8",
    )

    with patch("profiledock.process_manager._alive", return_value=False):
        chk, stale_files = check_stale_running_state(tmp_path)
        assert chk.status == STATUS_WARNING
        assert "ambiguous" in chk.summary
        assert stale_files == []


def test_check_stale_running_state(tmp_path):
    layout = paths(tmp_path)
    p1_dir = layout.runtime_dir / "p1"
    p1_dir.mkdir(parents=True)
    running_json = p1_dir / "running.json"
    running_json.write_text(json.dumps({"pid": 999999, "port": 0}), encoding="utf-8")

    chk, stale_files = check_stale_running_state(tmp_path)
    assert chk.status == STATUS_WARNING
    assert "ambiguous" in chk.summary
    assert stale_files == []


def test_check_stale_running_state_unreadable_file_requires_review(tmp_path):
    layout = paths(tmp_path)
    p1_dir = layout.runtime_dir / "p1"
    p1_dir.mkdir(parents=True)
    running_json = p1_dir / "running.json"
    running_json.write_text("{broken json", encoding="utf-8")

    chk, stale_files = check_stale_running_state(tmp_path)
    assert chk.status == STATUS_WARNING
    assert "ambiguous" in chk.summary
    assert stale_files == []
    repairs = repair_environment(tmp_path)
    assert not any(r.id == "repair_stale_running_state" and r.status == STATUS_OK for r in repairs)
    assert running_json.read_bytes() == b"{broken json"


def test_check_stale_running_state_future_version_file_stays_ambiguous(tmp_path):
    layout = paths(tmp_path)
    p1_dir = layout.runtime_dir / "p1"
    p1_dir.mkdir(parents=True)
    running_json = p1_dir / "running.json"
    running_json.write_text(
        json.dumps({"protocol_version": 999999, "engine": "direct", "profile_id": "p1"}),
        encoding="utf-8",
    )

    chk, stale_files = check_stale_running_state(tmp_path)
    assert chk.status == STATUS_WARNING
    assert "ambiguous" in chk.summary
    assert stale_files == []
    assert running_json.exists()


def test_check_orphan_directories(tmp_path):
    layout = paths(tmp_path)
    profiles_dir = layout.profiles_dir
    (profiles_dir / "orphan1").mkdir(parents=True)
    profiles_file = layout.profiles_file
    profiles_file.write_text(json.dumps({"schema_version": 1, "profiles": []}), encoding="utf-8")

    res = check_orphan_directories(tmp_path)
    assert res.status == STATUS_WARNING
    assert "orphan1" in res.summary


def test_check_orphan_directories_does_not_guess_when_metadata_is_corrupt(tmp_path):
    layout = paths(tmp_path)
    (layout.profiles_dir / "profile1").mkdir()
    layout.profiles_file.write_text("corrupted", encoding="utf-8")
    res = check_orphan_directories(tmp_path)
    assert res.status == STATUS_WARNING
    assert "Cannot determine orphan directories" in res.summary
    assert "profile1" not in res.summary


def test_repair_environment_stale_files(tmp_path):
    layout = paths(tmp_path)
    p1_dir = layout.runtime_dir / "p1"
    p1_dir.mkdir(parents=True)
    running_json = p1_dir / "running.json"
    running_json.write_text(json.dumps({"pid": 999999, "port": 0}), encoding="utf-8")

    repairs = repair_environment(tmp_path)
    assert repairs == []
    assert running_json.exists()


def test_repair_environment_stale_direct_files(tmp_path):
    layout = paths(tmp_path)
    p1_dir = layout.runtime_dir / "p1"
    p1_dir.mkdir(parents=True)
    running_json = p1_dir / "running.json"
    running_json.write_text(
        json.dumps({"pid": 999999, "engine": "direct", "tabs": 1, "channel": "chrome"}),
        encoding="utf-8",
    )

    with patch("profiledock.process_manager._alive", return_value=False):
        repairs = repair_environment(tmp_path)
        assert repairs == []
        assert running_json.exists()


def test_repair_environment_metadata_recovery(tmp_path):
    layout = paths(tmp_path)
    profiles_file = layout.profiles_file
    backup_file = layout.backup_file
    profiles_dir = layout.profiles_dir
    data_dir = profiles_dir / "p1" / "browser-data"

    profiles_file.write_text("corrupt json", encoding="utf-8")
    backup_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profiles": [
                    {
                        "id": "p1",
                        "name": "Name",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "data_dir": str(data_dir),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    repairs = repair_environment(tmp_path)
    assert len(repairs) >= 1
    assert "Recovered valid metadata" in repairs[0].summary
    assert "schema_version" in profiles_file.read_text(encoding="utf-8")


def test_repair_environment_recovers_when_versioned_primary_is_unsafe(tmp_path):
    layout = paths(tmp_path)
    layout.profiles_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profiles": [
                    {
                        "id": "unsafe",
                        "name": "Unsafe",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "data_dir": str(tmp_path / "outside" / "browser-data"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    layout.backup_file.write_text(
        json.dumps({"schema_version": 1, "profiles": []}),
        encoding="utf-8",
    )
    repairs = repair_environment(tmp_path)
    assert any(repair.id == "repair_metadata_recovery" for repair in repairs)
    assert json.loads(layout.profiles_file.read_text(encoding="utf-8"))["profiles"] == []


def test_repair_refuses_metadata_recovery_for_active_profile(tmp_path):
    layout = paths(tmp_path)
    layout.profiles_file.write_text("corrupt", encoding="utf-8")
    data_dir = layout.profiles_dir / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    layout.backup_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profiles": [
                    {
                        "id": "p1",
                        "name": "Active",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "data_dir": str(data_dir),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with patch("profiledock.doctor.is_active_for_mutation", return_value=True):
        repairs = repair_environment(tmp_path)
    assert repairs == []
    assert layout.profiles_file.read_text(encoding="utf-8") == "corrupt"


def test_repair_recreation_rolls_back_when_later_profile_is_active(tmp_path):
    layout = paths(tmp_path)
    first_data = layout.profiles_dir / "p1" / "browser-data"
    second_data = layout.profiles_dir / "p2" / "browser-data"
    layout.profiles_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profiles": [
                    {
                        "id": "p1",
                        "name": "First",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "data_dir": str(first_data),
                    },
                    {
                        "id": "p2",
                        "name": "Second",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "data_dir": str(second_data),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    def active_state(data_dir, runtime_dir):
        return Path(data_dir) == second_data

    with patch("profiledock.doctor.is_active_for_mutation", side_effect=active_state):
        repairs = repair_environment(tmp_path, recreate_missing_directories=True)

    assert not first_data.exists()
    assert not second_data.exists()
    assert any(r.status == STATUS_FAILED for r in repairs)


def test_doctor_cli_healthy():
    with patch("profiledock.cli.run_diagnostics") as mock_diag:
        mock_diag.return_value = [
            DiagnosticCheck("python_version", STATUS_OK, "Python version ok"),
            DiagnosticCheck("writable_data_root", STATUS_OK, "Data root writable"),
        ]
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == EXIT_SUCCESS
    assert "python_version" in result.output
    assert "OK" in result.output


def test_doctor_cli_warning_exits_zero():
    with patch("profiledock.cli.run_diagnostics") as mock_diag:
        mock_diag.return_value = [
            DiagnosticCheck(
                "orphan_profile_directories", STATUS_WARNING, "Found orphan dir", action="Review manually"
            ),
        ]
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == EXIT_SUCCESS
    assert "WARNING" in result.output
    assert "Suggested Actions:" in result.output


def test_doctor_cli_failed_exits_one():
    with patch("profiledock.cli.run_diagnostics") as mock_diag:
        mock_diag.return_value = [
            DiagnosticCheck("metadata_schema", STATUS_FAILED, "Metadata corrupted", action="Restore backup"),
        ]
        result = runner.invoke(app, ["doctor"])
    assert result.exit_code == EXIT_USER_ERROR
    assert "FAILED" in result.output
    assert "Suggested Actions:" in result.output


def test_doctor_cli_json():
    with patch("profiledock.cli.run_diagnostics") as mock_diag:
        mock_diag.return_value = [
            DiagnosticCheck("python_version", STATUS_OK, "Python version ok"),
            DiagnosticCheck(
                "orphan_profile_directories", STATUS_WARNING, "Found orphan dir", action="Review manually"
            ),
        ]
        result = runner.invoke(app, ["doctor", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    data = json.loads(result.output)
    assert data["output_version"] == 1
    data = data["data"]
    assert "checks" in data
    assert "repairs" in data
    assert "healthy" in data
    assert data["healthy"] is True
    assert len(data["checks"]) == 2
    assert data["checks"][0]["id"] == "python_version"
    assert data["checks"][0]["status"] == "ok"
    assert data["checks"][1]["action"] == "Review manually"


def test_doctor_cli_repair():
    with (
        patch("profiledock.cli.repair_environment") as mock_repair,
        patch("profiledock.cli.run_diagnostics") as mock_diag,
    ):
        mock_repair.return_value = [
            DiagnosticCheck(
                "repair_stale_running_state", STATUS_OK, "Cleaned up 1 stale running.json file(s)."
            ),
        ]
        mock_diag.return_value = [
            DiagnosticCheck("stale_running_state", STATUS_OK, "No stale running-state files detected."),
        ]
        result = runner.invoke(app, ["doctor", "--repair"])
    assert result.exit_code == EXIT_SUCCESS
    assert "Repairs performed:" in result.output
    assert "Cleaned up 1 stale running.json file(s)." in result.output


def test_doctor_repair_json_requires_yes():
    with patch("profiledock.cli.repair_environment") as mock_repair:
        result = runner.invoke(app, ["doctor", "--repair", "--recreate-missing", "--json"])
    assert result.exit_code == EXIT_USER_ERROR
    assert mock_repair.called is False
    stderr = result.stderr if result.stderr else ""
    data = json.loads(stderr)
    assert data["command"] == "doctor"
    assert data["data"]["healthy"] is False
    assert data["data"]["repairs"] == []
    check = data["data"]["checks"][0]
    assert check["id"] == "confirmation_required"
    assert check["status"] == "failed"
    assert "--recreate-missing requires --yes" in check["summary"]


def test_doctor_reattach_json_requires_yes():
    with patch("profiledock.cli.repair_environment") as mock_repair:
        result = runner.invoke(app, ["doctor", "--repair", "--reattach-orphans", "--json"])
    assert result.exit_code == EXIT_USER_ERROR
    assert mock_repair.called is False
    data = json.loads(result.stderr)
    assert data["data"]["healthy"] is False
    assert "--reattach-orphans requires --yes" in data["data"]["checks"][0]["summary"]


def test_doctor_destructive_json_with_yes_runs_repairs():
    with (
        patch("profiledock.cli.repair_environment") as mock_repair,
        patch("profiledock.cli.run_diagnostics") as mock_diag,
    ):
        mock_repair.return_value = []
        mock_diag.return_value = [DiagnosticCheck("python_version", STATUS_OK, "ok")]
        result = runner.invoke(app, ["doctor", "--repair", "--recreate-missing", "--json", "--yes"])
    assert result.exit_code == EXIT_SUCCESS
    assert mock_repair.called is True


def test_doctor_destructive_declined_aborts():
    with patch("profiledock.cli.repair_environment") as mock_repair:
        result = runner.invoke(app, ["doctor", "--repair", "--recreate-missing"], input="n\n")
    assert result.exit_code == EXIT_USER_ERROR
    assert mock_repair.called is False
    assert "Recreate missing" in result.output


def test_repair_reattach_orphans(tmp_path):
    layout = paths(tmp_path)
    orphan_dir = layout.profiles_dir / "orphan123"
    orphan_data = orphan_dir / "browser-data"
    orphan_data.mkdir(parents=True)
    (orphan_data / "cookies.txt").write_text("data", encoding="utf-8")

    layout.profiles_file.write_text(
        json.dumps({"schema_version": 1, "profiles": []}),
        encoding="utf-8",
    )

    repairs = repair_environment(tmp_path, reattach_orphans=True)
    assert any(r.id == "repair_reattach_orphans" for r in repairs)

    doc = load_metadata(layout.profiles_file)
    assert len(doc.profiles) == 1
    assert doc.profiles[0].id == "orphan123"
    assert doc.profiles[0].name.startswith("Recovered-orphan123")


@pytest.mark.parametrize("name", [".m-abc123", ".temp_restore_abc123", ".temp_migrating_p1_abc123"])
def test_repair_incomplete_operations_cleanup(tmp_path, name):
    layout = paths(tmp_path)
    stale_temp = layout.profiles_dir / name
    stale_temp.mkdir(parents=True)
    (stale_temp / "partial.txt").write_text("data", encoding="utf-8")

    repairs = repair_environment(tmp_path)
    assert any(r.id == "repair_incomplete_operations" for r in repairs)
    assert (stale_temp / "partial.txt").read_bytes() == b"data"
    assert any(r.id == "repair_incomplete_operations" and r.status == STATUS_WARNING for r in repairs)


@pytest.mark.parametrize("prefix", [".quarantine_p1_", ".deleting-p1-"])
@pytest.mark.parametrize("metadata_state", ["valid", "empty", "missing", "corrupt", "future"])
def test_repair_preserves_original_data_regardless_of_metadata(tmp_path, prefix, metadata_state):
    layout = paths(tmp_path)
    preserved = layout.profiles_dir / f"{prefix}deadbeef"
    browser_data = preserved / "browser-data"
    browser_data.mkdir(parents=True)
    payload = b"only remaining session copy\x00\xff"
    session = browser_data / "session.bin"
    session.write_bytes(payload)
    if metadata_state == "valid":
        profile = Profile(
            "p1", "Work", "2026-01-01T00:00:00+00:00", str(layout.profiles_dir / "p1" / "browser-data")
        )
        value = {"schema_version": METADATA_SCHEMA_VERSION, "profiles": [profile.to_dict()]}
        layout.profiles_file.write_text(json.dumps(value), encoding="utf-8")
    elif metadata_state != "missing":
        value = {
            "schema_version": 999 if metadata_state == "future" else METADATA_SCHEMA_VERSION,
            "profiles": [],
        }
        layout.profiles_file.write_text(
            "broken json" if metadata_state == "corrupt" else json.dumps(value), encoding="utf-8"
        )

    for _ in range(2):
        repairs = repair_environment(tmp_path)
        assert session.read_bytes() == payload
        warning = next(r for r in repairs if r.id == "repair_preserved_profile_data")
        assert warning.status == STATUS_WARNING
        assert preserved.name in warning.summary
        assert "independently backed up" in warning.action


def test_repair_preserves_all_originals_even_with_replacement_data(tmp_path):
    layout = paths(tmp_path)
    final = layout.profiles_dir / "p1" / "browser-data"
    final.mkdir(parents=True)
    (final / "session.txt").write_text("replacement", encoding="utf-8")
    preserved = []
    for name in (".quarantine_p1_first", ".quarantine_p1_second", ".deleting-p1-third"):
        directory = layout.profiles_dir / name / "browser-data"
        directory.mkdir(parents=True)
        session = directory / "session.txt"
        session.write_text(name, encoding="utf-8")
        preserved.append(session)

    repair_environment(tmp_path)

    assert (final / "session.txt").read_text(encoding="utf-8") == "replacement"
    for session in preserved:
        assert session.read_text(encoding="utf-8") == session.parent.parent.name


@pytest.mark.parametrize("prefix", [".quarantine_p1_", ".deleting-p1-"])
def test_recreate_missing_refuses_to_shadow_preserved_data(tmp_path, prefix):
    layout = paths(tmp_path)
    final = layout.profiles_dir / "p1" / "browser-data"
    profile = Profile("p1", "Work", "2026-01-01T00:00:00+00:00", str(final))
    save_metadata(
        MetadataDocument(METADATA_SCHEMA_VERSION, [profile]), layout.profiles_file, layout.profiles_dir
    )
    original = layout.profiles_dir / f"{prefix}deadbeef" / "browser-data"
    original.mkdir(parents=True)
    (original / "session.txt").write_text("original", encoding="utf-8")

    repairs = repair_environment(tmp_path, recreate_missing_directories=True, reattach_orphans=True)

    assert not final.exists()
    assert (original / "session.txt").read_text(encoding="utf-8") == "original"
    assert any(r.status == STATUS_FAILED and "manual recovery review" in r.summary for r in repairs)
    assert [p.id for p in load_metadata(layout.profiles_file).profiles] == ["p1"]


def test_repair_does_not_inspect_preserved_directory_trees(tmp_path):
    layout = paths(tmp_path)
    preserved = layout.profiles_dir / ".quarantine_p1_deadbeef"
    preserved.mkdir()
    scratch = layout.profiles_dir / ".temp_restore_abc123"
    scratch.mkdir()
    from profiledock.doctor import ensure_tree_safe

    def guard(target, root):
        assert target != preserved
        return ensure_tree_safe(target, root)

    with patch("profiledock.doctor.ensure_tree_safe", side_effect=guard):
        repair_environment(tmp_path)

    assert preserved.is_dir()
    assert scratch.is_dir()


def test_repair_preserves_interrupted_restore_before_finalization(tmp_path):
    from profiledock.backup import create_backup_archive
    from profiledock.profile_manager import ProfileManager
    from profiledock.restore import _replace_with_retry, restore_backup_archive

    layout = paths(tmp_path)
    manager = ProfileManager(layout)
    profile = manager.create("Work")
    session = Path(profile.data_dir) / "session.txt"
    session.write_text("archive", encoding="utf-8")
    archive = tmp_path / "backup.tar.gz"
    create_backup_archive([profile], layout, archive)
    session.write_text("original", encoding="utf-8")

    def interrupt_finalization(source, target):
        if source.parent.name.startswith(".temp_restore_"):
            raise KeyboardInterrupt("interrupted before finalization")
        return _replace_with_retry(source, target)

    with patch("profiledock.restore._replace_with_retry", side_effect=interrupt_finalization):
        with pytest.raises(KeyboardInterrupt):
            restore_backup_archive(archive, layout, overwrite=True)
    assert not session.exists()
    original = next(layout.profiles_dir.glob(f".quarantine_{profile.id}_*")) / "browser-data" / "session.txt"

    repair_environment(tmp_path)

    assert original.read_text(encoding="utf-8") == "original"
    assert not session.exists()
    assert manager.get(profile.id).name == "Work"


def test_repair_preserves_interrupted_deletion_before_metadata_commit(tmp_path):
    from profiledock.profile_manager import ProfileManager

    layout = paths(tmp_path)
    manager = ProfileManager(layout)
    profile = manager.create("Work")
    session = Path(profile.data_dir) / "session.txt"
    session.write_text("original", encoding="utf-8")
    with patch("profiledock.storage._atomic_write", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            manager.delete(profile.id)
    original = next(layout.profiles_dir.glob(f".deleting-{profile.id}-*")) / "browser-data" / "session.txt"

    repair_environment(tmp_path)

    assert original.read_text(encoding="utf-8") == "original"
    assert not session.exists()
    assert manager.get(profile.id).name == "Work"


def test_recoverable_data_check_reports_preserved_entries_only(tmp_path):
    layout = paths(tmp_path)
    assert check_recoverable_profile_data(tmp_path).status == STATUS_OK
    for name in (".quarantine_p1_deadbeef", ".deleting-p1-deadbeef", ".temp_restore_abc123"):
        (layout.profiles_dir / name).mkdir()

    check = check_recoverable_profile_data(tmp_path)

    assert check.status == STATUS_WARNING
    assert ".quarantine_p1_deadbeef" in check.summary
    assert ".deleting-p1-deadbeef" in check.summary
    assert ".temp_restore_abc123" not in check.summary


def test_recoverable_data_check_reports_inspection_failure(tmp_path):
    layout = paths(tmp_path)
    real_iterdir = Path.iterdir

    def unreadable(directory):
        if directory == layout.profiles_dir:
            raise PermissionError("profiles are unreadable")
        return real_iterdir(directory)

    with patch.object(Path, "iterdir", unreadable):
        check = check_recoverable_profile_data(tmp_path)

    assert check.status == STATUS_FAILED
    assert "Cannot inspect preserved profile data" in check.summary


@pytest.mark.parametrize("strict", [False, True])
def test_doctor_json_reports_preservation_and_obeys_strict_mode(tmp_path, strict):
    layout = paths(tmp_path)
    session = layout.profiles_dir / ".quarantine_p1_deadbeef" / "browser-data" / "session.bin"
    session.parent.mkdir(parents=True)
    session.write_bytes(b"original session")
    argv = ["--data-root", str(tmp_path), "doctor", "--repair", "--yes", "--json"]
    if strict:
        argv.append("--strict")
    with patch(
        "profiledock.cli.run_diagnostics", side_effect=lambda root: [check_recoverable_profile_data(root)]
    ):
        result = runner.invoke(app, argv)

    assert result.exit_code == (EXIT_USER_ERROR if strict else EXIT_SUCCESS), result.output
    assert result.stderr == ""
    envelope = json.loads(result.stdout)
    assert set(envelope) == {"output_version", "command", "data"}
    data = envelope["data"]
    assert set(data) == {"checks", "repairs", "healthy", "strict_healthy"}
    assert data["healthy"] is True
    assert data["strict_healthy"] is False
    assert data["checks"][0]["id"] == "recoverable_profile_data"
    assert data["checks"][0]["status"] == STATUS_WARNING
    assert any(r["id"] == "repair_preserved_profile_data" for r in data["repairs"])
    assert not any(r["id"] == "repair_incomplete_operations" for r in data["repairs"])
    assert session.read_bytes() == b"original session"


def test_repair_preserves_original_data_when_metadata_cleanup_is_locked(tmp_path):
    from profiledock.storage import MetadataLockedError

    layout = paths(tmp_path)
    session = layout.profiles_dir / ".deleting-p1-deadbeef" / "browser-data" / "session.bin"
    session.parent.mkdir(parents=True)
    session.write_bytes(b"original session")
    with patch("profiledock.doctor.metadata_lock", side_effect=MetadataLockedError("busy")):
        repairs = repair_environment(tmp_path)

    assert session.read_bytes() == b"original session"
    assert any(r.id == "repair_preserved_profile_data" and r.status == STATUS_WARNING for r in repairs)
    assert any(r.id == "repair_incomplete_operations" and r.status == STATUS_WARNING for r in repairs)


def test_repair_recreate_missing_directories(tmp_path):
    layout = paths(tmp_path)
    missing_data_dir = layout.profiles_dir / "p1" / "browser-data"
    profile = Profile("p1", "Name", "2026-01-01T00:00:00+00:00", str(missing_data_dir))
    layout.profiles_file.write_text(
        json.dumps({"schema_version": 1, "profiles": [profile.to_dict()]}),
        encoding="utf-8",
    )

    repairs = repair_environment(tmp_path, recreate_missing_directories=True)
    assert any(r.id == "repair_recreate_missing_directories" for r in repairs)
    assert missing_data_dir.exists()


def test_doctor_repair_refuses_future_schema(tmp_path):
    layout = paths(tmp_path)
    layout.profiles_file.write_text(
        json.dumps({"schema_version": 999, "profiles": []}),
        encoding="utf-8",
    )
    repairs = repair_environment(tmp_path)
    assert not any(r.id == "repair_metadata_recovery" for r in repairs)
    assert json.loads(layout.profiles_file.read_text(encoding="utf-8"))["schema_version"] == 999


def test_doctor_without_playwright_reports_warning(tmp_path):
    with patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}):
        chk = check_playwright_package()
        assert chk.id == "playwright_package"
        assert chk.status in (STATUS_WARNING, STATUS_FAILED)


def test_doctor_playwright_hint_points_at_playwright_extra():
    with patch.dict(sys.modules, {"playwright": None, "playwright.sync_api": None}):
        chk = check_playwright_package()
        assert chk.action is not None
        assert ".[playwright]" in chk.action
        assert "requirements.txt" not in chk.action


def test_check_disk_space_reports_low_space(tmp_path):

    from profiledock.doctor import check_disk_space

    chk = check_disk_space(tmp_path)
    assert chk.id == "disk_space"

    assert chk.status in (STATUS_OK, STATUS_WARNING)


def test_check_disk_space_flags_critical_free_space(tmp_path):
    from profiledock.doctor import check_disk_space

    with patch("profiledock.doctor.shutil.disk_usage") as usage:
        usage.return_value = type(
            "Usage", (), {"total": 100 * 2**30, "used": 99 * 2**30, "free": 50 * 2**20}
        )()
        chk = check_disk_space(tmp_path)
    assert chk.status == STATUS_FAILED
    assert "MB" in chk.summary or "MiB" in chk.summary
    assert chk.action is not None

    with patch("profiledock.doctor.shutil.disk_usage") as usage:
        usage.return_value = type(
            "Usage", (), {"total": 100 * 2**30, "used": 98 * 2**30, "free": 500 * 2**20}
        )()
        warn = check_disk_space(tmp_path)
    assert warn.status == STATUS_WARNING

    with patch("profiledock.doctor.shutil.disk_usage") as usage:
        usage.return_value = type(
            "Usage", (), {"total": 100 * 2**30, "used": 10 * 2**30, "free": 90 * 2**30}
        )()
        ok = check_disk_space(tmp_path)
    assert ok.status == STATUS_OK


def test_check_disk_space_survives_disk_usage_failure(tmp_path):
    from profiledock.doctor import check_disk_space

    with patch("profiledock.doctor.shutil.disk_usage", side_effect=OSError("no stat")):
        chk = check_disk_space(tmp_path)
    assert chk.status == STATUS_WARNING
    assert chk.summary


def test_run_diagnostics_includes_new_checks(tmp_path):

    layout = paths(tmp_path)
    checks = run_diagnostics(layout.root)
    ids = [c.id for c in checks]
    assert "disk_space" in ids
    assert "metadata_lock_state" in ids
    assert "recoverable_profile_data" in ids


def test_check_metadata_lock_state_reports_stuck_lock(tmp_path):

    import threading

    from profiledock.doctor import check_metadata_lock_state

    layout = paths(tmp_path)

    release = threading.Event()
    acquired = threading.Event()

    def hold_lock():
        with metadata_lock(layout.profiles_file, timeout=5.0):
            acquired.set()
            release.wait(timeout=5.0)

    holder = threading.Thread(target=hold_lock, daemon=True)
    holder.start()
    assert acquired.wait(timeout=5.0)

    chk = check_metadata_lock_state(layout.profiles_file, probe_timeout=0.3)
    release.set()
    holder.join(timeout=5.0)

    assert chk.id == "metadata_lock_state"
    assert chk.status == STATUS_FAILED
    assert "lock" in chk.summary.lower()


def test_check_metadata_lock_state_ok_when_free(tmp_path):
    from profiledock.doctor import check_metadata_lock_state

    layout = paths(tmp_path)
    chk = check_metadata_lock_state(layout.profiles_file, probe_timeout=1.0)
    assert chk.status == STATUS_OK


def test_doctor_strict_flag_fails_on_warnings():

    with patch("profiledock.cli.run_diagnostics") as mock_diag:
        mock_diag.return_value = [
            DiagnosticCheck(
                "orphan_profile_directories", STATUS_WARNING, "Found orphan dir", action="Review"
            ),
        ]
        result = runner.invoke(app, ["doctor", "--strict"])
    assert result.exit_code == EXIT_USER_ERROR
    assert "WARNING" in result.output

    with patch("profiledock.cli.run_diagnostics") as mock_diag:
        mock_diag.return_value = [
            DiagnosticCheck("orphan_profile_directories", STATUS_WARNING, "warn"),
        ]
        result = runner.invoke(app, ["doctor", "--strict", "--json"])
    assert result.exit_code == EXIT_USER_ERROR
    data = json.loads(result.output)["data"]
    assert data["healthy"] is True
    assert data["strict_healthy"] is False


def test_doctor_strict_json_ok_when_healthy():
    with patch("profiledock.cli.run_diagnostics") as mock_diag:
        mock_diag.return_value = [DiagnosticCheck("python_version", STATUS_OK, "ok")]
        result = runner.invoke(app, ["doctor", "--strict", "--json"])
    assert result.exit_code == EXIT_SUCCESS
    data = json.loads(result.output)["data"]
    assert data["strict_healthy"] is True


def test_proxy_timezone_consistency_flags_unset_timezone(tmp_path):

    from profiledock.doctor import check_proxy_timezone_consistency

    layout = paths(tmp_path)
    data_dir = layout.profiles_dir / "p1" / "browser-data"
    data_dir.mkdir(parents=True)
    profile = Profile(
        "p1",
        "ProxyNoTz",
        "2026-01-01T00:00:00+00:00",
        str(data_dir),
        launch_config=LaunchConfig(proxy="socks5://127.0.0.1:9050", timezone=None),
    )
    layout.profiles_file.write_text(
        json.dumps({"schema_version": 1, "profiles": [profile.to_dict()]}),
        encoding="utf-8",
    )

    chk = check_proxy_timezone_consistency(tmp_path)
    assert chk.id == "proxy_timezone_consistency"
    assert chk.status == STATUS_WARNING
    assert "ProxyNoTz" in chk.summary
    assert chk.action is not None


def test_proxy_timezone_consistency_ok_when_timezone_matches_or_absent(tmp_path):
    from profiledock.doctor import check_proxy_timezone_consistency

    layout = paths(tmp_path)
    data_dir = layout.profiles_dir / "p1" / "browser-data"
    data_dir.mkdir(parents=True)

    with_proxy_tz = Profile(
        "p1",
        "ProxyWithTz",
        "2026-01-01T00:00:00+00:00",
        str(data_dir),
        launch_config=LaunchConfig(proxy="socks5://127.0.0.1:9050", timezone="America/Los_Angeles"),
    )

    without_proxy = Profile(
        "p2",
        "NoProxy",
        "2026-01-01T00:00:00+00:00",
        str(layout.profiles_dir / "p2" / "browser-data"),
    )
    layout.profiles_file.write_text(
        json.dumps({"schema_version": 1, "profiles": [with_proxy_tz.to_dict(), without_proxy.to_dict()]}),
        encoding="utf-8",
    )

    chk = check_proxy_timezone_consistency(tmp_path)
    assert chk.status == STATUS_OK


def test_launch_config_rejects_invalid_timezone_at_load():

    from profiledock.models import LaunchConfig
    from profiledock.validation import ValidationError

    with pytest.raises(ValidationError) as exc:
        LaunchConfig.from_dict(
            {
                "schema_version": 2,
                "default_tabs": None,
                "start_urls": [],
                "engine": None,
                "browser": None,
                "window_width": None,
                "window_height": None,
                "proxy": "socks5://127.0.0.1:9050",
                "user_agent": None,
                "locale": None,
                "timezone": "Mars/Olympus_Mons",
            }
        )
    assert "not a valid IANA timezone" in str(exc.value)


def test_recovery_preserves_corrupt_primary_for_inspection(tmp_path):

    layout = paths(tmp_path)
    corrupt_content = "corrupt json {"
    layout.profiles_file.write_text(corrupt_content, encoding="utf-8")
    layout.backup_file.write_text(
        json.dumps({"schema_version": 1, "profiles": []}),
        encoding="utf-8",
    )

    repairs = repair_environment(tmp_path)
    assert any(r.id == "repair_metadata_recovery" for r in repairs)

    preserved = list(layout.metadata_dir.glob("*profiles.json*")) + list(layout.root.glob("*profiles.json*"))
    preserved_contents = {p.name: p.read_text(encoding="utf-8") for p in preserved}
    assert any(content == corrupt_content for content in preserved_contents.values()), (
        f"corrupt primary was destroyed without preservation; found: {sorted(preserved_contents)}"
    )


def test_orphan_check_ignores_transient_operation_directories(tmp_path):

    layout = paths(tmp_path)
    layout.profiles_file.write_text(
        json.dumps({"schema_version": 1, "profiles": []}),
        encoding="utf-8",
    )
    (layout.profiles_dir / ".deleting-abc123-deadbeef").mkdir()
    (layout.profiles_dir / ".quarantine_abc123").mkdir()
    (layout.profiles_dir / ".temp_restore_abc123").mkdir()

    res = check_orphan_directories(tmp_path)
    assert res.status == STATUS_OK, res.summary
    assert "deleting" not in res.summary


def test_owned_restore_cleanup_retries_through_transient_file_locks(tmp_path, manager, monkeypatch):
    import shutil

    from profiledock.backup import create_backup_archive
    from profiledock.restore import restore_backup_archive

    profile = manager.create("transient")
    archive = tmp_path / "test.tar.gz"
    create_backup_archive([profile], manager.paths, archive)
    attempts = []
    real_rmtree = shutil.rmtree

    def flaky(path, *args, **kwargs):
        if path.name.startswith(".temp_restore_"):
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError(5, "transient lock")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", flaky)
    report = restore_backup_archive(archive, manager.paths, overwrite=True)
    assert report.restored[0].message == "successfully restored"
    assert len(attempts) == 2 and not attempts[0].exists()


def test_repair_failure_is_reported_not_swallowed(tmp_path):

    layout = paths(tmp_path)
    missing_data_dir = layout.profiles_dir / "p1" / "browser-data"
    layout.profiles_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "profiles": [
                    {
                        "id": "p1",
                        "name": "Name",
                        "created_at": "2026-01-01T00:00:00+00:00",
                        "data_dir": str(missing_data_dir),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with patch("profiledock.doctor.is_active_for_mutation", return_value=True):
        repairs = repair_environment(tmp_path, recreate_missing_directories=True)
    assert not missing_data_dir.exists()

    assert repairs, "repair failure was swallowed silently"
    assert any(r.status != STATUS_OK for r in repairs), (
        f"failure was reported as a successful repair: {[r.summary for r in repairs]}"
    )
    assert any("p1" in r.summary or "recreate" in r.summary.lower() for r in repairs)


def test_repair_warning_renders_as_warning_not_repaired(tmp_path):

    from profiledock.cli import app as _app  # noqa: F401 — imported for runner context

    with (
        patch("profiledock.cli.repair_environment") as mock_repair,
        patch("profiledock.cli.run_diagnostics") as mock_diag,
    ):
        mock_repair.return_value = [
            DiagnosticCheck(
                "repair_incomplete_operations",
                STATUS_WARNING,
                "Skipped temporary-directory cleanup because another metadata operation is active.",
            ),
            DiagnosticCheck(
                "repair_stale_running_state", STATUS_OK, "Cleaned up 1 stale running.json file(s)."
            ),
        ]
        mock_diag.return_value = [DiagnosticCheck("python_version", STATUS_OK, "ok")]
        result = runner.invoke(app, ["doctor", "--repair"])
    assert result.exit_code == EXIT_SUCCESS
    assert "[warning] Skipped temporary-directory cleanup" in result.output
    assert "[repaired] Skipped" not in result.output
    assert "[repaired] Cleaned up 1 stale" in result.output


def test_engine_check_warns_about_unsupported_timezone(manager):
    from profiledock.doctor import check_profile_engines

    profile = manager.create("Personal", engine="direct")
    manager.update_launch_config(profile, timezone="Asia/Tehran")
    check = check_profile_engines(manager.paths)[0]
    assert check.status == STATUS_WARNING
    assert "system timezone" in check.summary
