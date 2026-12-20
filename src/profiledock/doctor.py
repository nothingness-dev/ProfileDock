import importlib.metadata
import json
import logging
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from .browser_detection import executable_candidate
from .data_root import (
    DataPaths,
    DataRootError,
    _is_link,
    ensure_tree_safe,
    ensure_within_root,
    resolve_data_root,
    validate_path_component,
)
from .fsops import rmtree_with_retry
from .models import METADATA_SCHEMA_VERSION, MetadataDocument, Profile, migrate_metadata_value, utc_now
from .process_manager import (
    _system_browser_executable,
    get_status,
    is_active_for_mutation,
    state_file_is_unreadable,
)
from .redaction import redact_sensitive_data
from .storage import (
    MetadataCorruptedError,
    MetadataLockedError,
    StorageError,
    _atomic_write,
    _backup_metadata,
    _is_bare_array,
    _is_versioned_document,
    _load_profiles_from_bare_array,
    _read_json_file,
    load_metadata,
    metadata_lock,
)
from .validation import ValidationError, validate_metadata_document
from .version import __version__

STATUS_OK = "ok"
STATUS_WARNING = "warning"
STATUS_FAILED = "failed"

logger = logging.getLogger(__name__)


@dataclass
class DiagnosticCheck:
    id: str
    status: str
    summary: str
    action: str | None = None

    def __post_init__(self) -> None:
        self.summary = redact_sensitive_data(self.summary)
        if self.action:
            self.action = redact_sensitive_data(self.action)

    def to_dict(self) -> dict[str, Any]:
        data = {
            "id": self.id,
            "status": self.status,
            "summary": self.summary,
        }
        if self.action is not None:
            data["action"] = self.action
        return data


def check_python_version() -> DiagnosticCheck:
    check_id = "python_version"
    ver = sys.version_info
    current_str = f"{ver[0]}.{ver[1]}.{ver[2]}"
    if ver >= (3, 10):
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary=f"Python version is {current_str} (>= 3.10 required).",
        )
    return DiagnosticCheck(
        id=check_id,
        status=STATUS_FAILED,
        summary=f"Python version {current_str} is unsupported (< 3.10).",
        action="Upgrade Python to 3.10 or newer.",
    )


def check_data_root_writable(root: Path) -> DiagnosticCheck:
    check_id = "writable_data_root"
    test_file = root / f".doctor_write_test_{os.getpid()}"
    try:
        root.mkdir(parents=True, exist_ok=True)
        test_file.write_text("ok", encoding="utf-8")
        test_file.unlink()
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary=f"Data root directory is writable: {root}",
        )
    except (OSError, PermissionError) as exc:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_FAILED,
            summary=f"Data root directory is not writable ({root}): {exc}",
            action="Check folder permissions for the ProfileDock data root.",
        )


def check_metadata_schema(root: Path) -> DiagnosticCheck:
    check_id = "metadata_schema"
    paths = DataPaths.from_root(root)
    profiles_file = paths.profiles_file
    if not profiles_file.exists():
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="profiles.json does not exist yet (will be created on first profile creation).",
        )
    try:
        data = _read_json_file(profiles_file)
        if _is_versioned_document(data):
            doc = MetadataDocument.from_dict(migrate_metadata_value(data))
            profiles_dir = paths.profiles_dir
            validate_metadata_document(doc.profiles, profiles_dir)
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_OK,
                summary=f"Valid metadata document (schema_version {doc.schema_version}, {len(doc.profiles)} profile(s)).",
            )
        if _is_bare_array(data):
            profiles = _load_profiles_from_bare_array(data)
            profiles_dir = paths.profiles_dir
            validate_metadata_document(profiles, profiles_dir)
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_WARNING,
                summary="Metadata is in legacy bare-array format.",
                action="Run 'profiledock doctor --repair' to migrate to versioned format.",
            )
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_FAILED,
            summary="Metadata format is unrecognized.",
            action="Restore metadata from profiles.json.bak or recreate profiles.json.",
        )
    except (MetadataCorruptedError, ValidationError, ValueError, StorageError) as exc:
        permission_hint = _elevated_file_hint(profiles_file, exc)
        if permission_hint is not None:
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_FAILED,
                summary=f"Metadata file exists but this account cannot read it: {exc}",
                action=permission_hint,
            )
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_FAILED,
            summary=f"Metadata is invalid or corrupted: {exc}",
            action="Restore metadata from profiles.json.bak or run 'profiledock doctor --repair'.",
        )


def _elevated_file_hint(path: Path, exc: Exception) -> str | None:

    message = str(exc).lower()
    if "permission" not in message and "denied" not in message and "errno 13" not in message:
        return None
    try:
        probe = path.parent / f".pd-write-probe-{os.getpid()}.tmp"
        probe.write_text("", encoding="utf-8")
    except OSError:
        return None
    try:
        probe.unlink(missing_ok=True)
    except OSError:
        pass
    return (
        "This file was likely created by an elevated (administrator) process, so its ACL "
        "excludes your normal account. From an ADMINISTRATOR PowerShell run: "
        "icacls <data-root> /reset /T /C — then never run profiledock elevated again."
    )


def check_metadata_backup_state(root: Path) -> DiagnosticCheck:
    check_id = "metadata_backup_state"
    paths = DataPaths.from_root(root)
    profiles_file = paths.profiles_file
    backup_file = paths.backup_file
    if not profiles_file.exists() and not backup_file.exists():
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="No metadata or backup files exist yet.",
        )
    if not backup_file.exists():
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="No backup file found (a backup is created on metadata modifications).",
        )
    try:
        data = _read_json_file(backup_file)
        if _is_versioned_document(data):
            doc = MetadataDocument.from_dict(migrate_metadata_value(data))
            validate_metadata_document(doc.profiles, paths.profiles_dir)
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_OK,
                summary="Metadata backup is valid and intact.",
            )
        if _is_bare_array(data):
            profiles = _load_profiles_from_bare_array(data)
            validate_metadata_document(profiles, paths.profiles_dir)
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_OK,
                summary="Metadata backup is valid legacy array format.",
            )
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_WARNING,
            summary="Metadata backup file contains unrecognized format.",
            action="Backup may not be usable for automated recovery.",
        )
    except Exception as exc:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_WARNING,
            summary=f"Metadata backup file is corrupted or unreadable: {exc}",
            action="Remove or recreate profiles.json.bak after verifying profiles.json.",
        )


def _contained_within(child: PurePath, parent: PurePath) -> bool:
    if child.is_relative_to(parent):
        return True
    if sys.platform == "win32":
        return PureWindowsPath(str(child)).is_relative_to(PureWindowsPath(str(parent)))
    if sys.platform == "darwin":
        return PurePosixPath(str(child).lower()).is_relative_to(PurePosixPath(str(parent).lower()))
    return False


def check_profile_directories(root: Path) -> tuple[DiagnosticCheck, DiagnosticCheck]:
    existence_id = "profile_directories_exist"
    paths_id = "profile_paths_under_data_root"
    paths = DataPaths.from_root(root)
    profiles_file = paths.profiles_file
    if not profiles_file.exists():
        return (
            DiagnosticCheck(
                id=existence_id,
                status=STATUS_OK,
                summary="No profiles configured yet.",
            ),
            DiagnosticCheck(
                id=paths_id,
                status=STATUS_OK,
                summary="No profiles configured yet.",
            ),
        )
    try:
        doc = load_metadata(profiles_file)
    except Exception as exc:
        return (
            DiagnosticCheck(
                id=existence_id,
                status=STATUS_FAILED,
                summary=f"Cannot check profile directories (metadata unreadable): {exc}",
            ),
            DiagnosticCheck(
                id=paths_id,
                status=STATUS_FAILED,
                summary=f"Cannot check profile paths (metadata unreadable): {exc}",
            ),
        )

    missing_dirs: list[str] = []
    invalid_paths: list[str] = []
    profiles_root = paths.profiles_dir.resolve()

    for p in doc.profiles:
        data_path = Path(p.data_dir)
        if not data_path.is_dir():
            missing_dirs.append(f"{p.id} ({p.data_dir})")
        try:
            resolved = data_path.resolve()
            if not _contained_within(resolved, profiles_root):
                invalid_paths.append(f"{p.id} ({p.data_dir})")
        except (ValueError, OSError):
            invalid_paths.append(f"{p.id} ({p.data_dir})")

    if not missing_dirs:
        chk_exist = DiagnosticCheck(
            id=existence_id,
            status=STATUS_OK,
            summary=f"All {len(doc.profiles)} profile data directories exist.",
        )
    else:
        chk_exist = DiagnosticCheck(
            id=existence_id,
            status=STATUS_WARNING,
            summary=f"Missing data directories for profiles: {', '.join(missing_dirs)}",
            action="Recreate missing directories or delete the corresponding profiles.",
        )

    if not invalid_paths:
        chk_paths = DiagnosticCheck(
            id=paths_id,
            status=STATUS_OK,
            summary=f"All {len(doc.profiles)} profile data paths are safely inside profile root.",
        )
    else:
        chk_paths = DiagnosticCheck(
            id=paths_id,
            status=STATUS_FAILED,
            summary=f"Profile paths outside profile root: {', '.join(invalid_paths)}",
            action="Correct data_dir paths in profiles.json to reside under the profile root.",
        )

    return chk_exist, chk_paths


def check_playwright_package() -> DiagnosticCheck:
    check_id = "playwright_package"
    try:
        import playwright

        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary=f"Playwright package is installed (version {getattr(playwright, '__version__', 'unknown')}).",
        )
    except ImportError:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_FAILED,
            summary="Playwright package is not installed.",
            action="Install playwright with 'pip install -e \".[playwright]\"'.",
        )


def check_playwright_chromium() -> DiagnosticCheck:
    check_id = "playwright_chromium"
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            exec_path = p.chromium.executable_path
            if exec_path and executable_candidate(Path(exec_path)):
                return DiagnosticCheck(
                    id=check_id,
                    status=STATUS_OK,
                    summary=f"Playwright Chromium is installed at {exec_path}.",
                )
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_WARNING,
                summary="Playwright Chromium executable is not found.",
                action="Run 'playwright install chromium' to install Playwright browser.",
            )
    except Exception as exc:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_WARNING,
            summary=f"Playwright Chromium is not available: {exc}",
            action="Run 'playwright install chromium'.",
        )


def check_direct_chrome() -> DiagnosticCheck:
    check_id = "system_chrome_executable"
    executable = _system_browser_executable()
    if executable_candidate(executable):
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary=f"Direct browser candidate found at {executable}.",
        )
    return DiagnosticCheck(
        id=check_id,
        status=STATUS_WARNING,
        summary="No verified Chrome or Chromium executable found for direct mode.",
        action="Install Google Chrome or Chromium for direct engine support.",
    )


def check_system_chrome() -> DiagnosticCheck:
    check_id = "system_chrome"
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                browser = p.chromium.launch(channel="chrome", headless=True)
                browser.close()
                return DiagnosticCheck(
                    id=check_id,
                    status=STATUS_OK,
                    summary="System Google Chrome is installed and functional.",
                )
            except Exception as exc:
                logger.debug("System Google Chrome channel probe failed.", exc_info=exc)
    except Exception as exc:
        logger.debug("Playwright was unavailable for the system Chrome check.", exc_info=exc)

    executable = _system_browser_executable()
    if executable is not None and executable_candidate(executable) is not False:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                browser = p.chromium.launch(executable_path=str(executable), headless=True)
                browser.close()
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_OK,
                summary=f"System browser is installed and functional at {executable}.",
            )
        except Exception as exc:
            logger.debug("Executable-path Playwright probe failed.", exc_info=exc)

    return DiagnosticCheck(
        id=check_id,
        status=STATUS_WARNING,
        summary="System Google Chrome not detected.",
        action="Install Google Chrome or install Playwright Chromium.",
    )


def check_browser_availability(
    pw_check: DiagnosticCheck,
    chrome_check: DiagnosticCheck,
    direct_check: DiagnosticCheck | None = None,
) -> DiagnosticCheck:
    check_id = "browser_availability"
    if direct_check is not None and direct_check.status == STATUS_OK:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="Direct browser engine detected (Chrome or Chromium).",
        )
    if pw_check.status == STATUS_OK:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="Browser engine available (Playwright Chromium).",
        )
    if chrome_check.status == STATUS_OK:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="Browser engine available (System Google Chrome).",
        )
    return DiagnosticCheck(
        id=check_id,
        status=STATUS_FAILED,
        summary="No browser engine available.",
        action="Install Playwright Chromium, Google Chrome, or Chromium.",
    )


def check_runtime_permissions(root: Path) -> DiagnosticCheck:
    check_id = "runtime_permissions"
    runtime_dir = DataPaths.from_root(root).runtime_dir
    if not runtime_dir.exists():
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="Runtime directory does not exist yet.",
        )
    try:
        test_file = runtime_dir / f".perm_test_{os.getpid()}"
        test_file.write_text("test", encoding="utf-8")
        test_file.unlink()
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="Runtime directory has full read/write permissions.",
        )
    except (OSError, PermissionError) as exc:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_FAILED,
            summary=f"Runtime directory has permission issues: {exc}",
            action="Ensure the user has read and write permissions to the runtime/ directory.",
        )


def check_stale_running_state(root: Path) -> tuple[DiagnosticCheck, list[Path]]:
    check_id = "stale_running_state"
    paths = DataPaths.from_root(root)
    runtime_dir = paths.runtime_dir
    if not runtime_dir.exists():
        return (
            DiagnosticCheck(
                id=check_id,
                status=STATUS_OK,
                summary="No running-state files found.",
            ),
            [],
        )

    stale_files: list[Path] = []
    ambiguous_files: list[Path] = []
    for running_json in runtime_dir.glob("*/running.json"):
        data_dir = paths.profiles_dir / running_json.parent.name / "browser-data"
        if state_file_is_unreadable(running_json):
            stale_files.append(running_json)
            continue
        status = get_status(str(data_dir), clean_stale=False, runtime_dir=running_json.parent)
        if status == "error":
            ambiguous_files.append(running_json)
        elif status == "stale":
            if is_active_for_mutation(str(data_dir), runtime_dir=running_json.parent):
                ambiguous_files.append(running_json)
            else:
                stale_files.append(running_json)

    if ambiguous_files:
        return (
            DiagnosticCheck(
                id=check_id,
                status=STATUS_WARNING,
                summary=f"Found {len(ambiguous_files)} ambiguous running.json file(s) that cannot be verified safely.",
                action="Review the runtime state manually and confirm no browser process is active before removing it.",
            ),
            stale_files,
        )

    if not stale_files:
        return (
            DiagnosticCheck(
                id=check_id,
                status=STATUS_OK,
                summary="No stale running-state files detected.",
            ),
            [],
        )

    return (
        DiagnosticCheck(
            id=check_id,
            status=STATUS_WARNING,
            summary=f"Found {len(stale_files)} stale running.json file(s).",
            action="Run 'profiledock doctor --repair' to clean stale running-state files.",
        ),
        stale_files,
    )


def check_orphan_directories(root: Path) -> DiagnosticCheck:
    check_id = "orphan_profile_directories"
    paths = DataPaths.from_root(root)
    profiles_dir = paths.profiles_dir
    profiles_file = paths.profiles_file
    if not profiles_dir.exists():
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="No orphan profile directories found.",
        )

    known_ids: set[str] = set()
    if profiles_file.exists():
        try:
            doc = load_metadata(profiles_file)
            known_ids = {p.id for p in doc.profiles}
        except Exception as exc:
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_WARNING,
                summary=f"Cannot determine orphan directories because metadata is unreadable: {exc}",
                action="Repair or restore profiles.json before reviewing orphan directories.",
            )

    orphans: list[str] = []
    for item in profiles_dir.iterdir():
        if item.is_dir() and not item.name.startswith(".") and item.name not in known_ids:
            orphans.append(item.name)

    if not orphans:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="No orphan profile directories detected.",
        )

    return DiagnosticCheck(
        id=check_id,
        status=STATUS_WARNING,
        summary=f"Found {len(orphans)} orphan profile directory(ies) not in metadata: {', '.join(orphans)}",
        action="Orphan directories were not deleted automatically (requires user review/manual removal).",
    )


def _preserved_profile_entries(root: Path) -> list[Path]:
    profiles_dir = DataPaths.from_root(root).profiles_dir
    if not profiles_dir.exists():
        return []
    return sorted(
        entry for entry in profiles_dir.iterdir() if entry.name.startswith((".quarantine_", ".deleting-"))
    )


def check_recoverable_profile_data(root: Path) -> DiagnosticCheck:
    check_id = "recoverable_profile_data"
    try:
        entries = _preserved_profile_entries(root)
    except OSError as exc:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_FAILED,
            summary=f"Cannot inspect preserved profile data: {exc}",
            action="Check permissions on the profiles directory before attempting recovery.",
        )
    if not entries:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="No preserved restore or deletion data requires review.",
        )
    return DiagnosticCheck(
        id=check_id,
        status=STATUS_WARNING,
        summary="Preserved profile data requires manual recovery review: "
        + ", ".join(entry.name for entry in entries),
        action="Keep these entries until their browser data is recovered or independently backed up. "
        "Close all profiles before manual recovery; doctor does not restore or delete these entries.",
    )


def check_version_consistency() -> DiagnosticCheck:
    check_id = "version_consistency"
    runtime_ver = __version__
    try:
        pkg_ver = importlib.metadata.version("profiledock")
        if pkg_ver == runtime_ver:
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_OK,
                summary=f"Runtime version ({runtime_ver}) matches installed package version ({pkg_ver}).",
            )
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_WARNING,
            summary=f"Runtime version ({runtime_ver}) differs from installed package version ({pkg_ver}).",
            action="Reinstall package with 'pip install -e .' or rerun 'python scripts/setup_project.py'.",
        )
    except importlib.metadata.PackageNotFoundError:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary=f"Runtime version is {runtime_ver} (package metadata not found, running from source).",
        )


def check_disk_space(root: Path) -> DiagnosticCheck:
    check_id = "disk_space"
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_WARNING,
            action="Check the data root exists and is accessible.",
            summary="Disk space could not be determined (probe skipped).",
        )
    free_mb = usage.free / (1024 * 1024)
    if free_mb < 100:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_FAILED,
            summary=f"Disk holding the data root is critically low on space ({free_mb:.0f} MB free).",
            action="Free disk space; browser profiles and backups need room to grow.",
        )
    if free_mb < 1024:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_WARNING,
            summary=f"Disk holding the data root is low on space ({free_mb:.0f} MB free).",
            action="Consider freeing disk space; Chromium profiles can grow to several GB.",
        )
    return DiagnosticCheck(
        id=check_id,
        status=STATUS_OK,
        summary=f"Disk space is adequate ({free_mb / 1024:.1f} GB free).",
    )


def check_metadata_lock_state(
    metadata_path: Path | None = None, probe_timeout: float = 0.5
) -> DiagnosticCheck:
    check_id = "metadata_lock_state"
    if metadata_path is None:
        try:
            metadata_path = resolve_data_root(prepare=False).profiles_file
        except (DataRootError, OSError):
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_WARNING,
                summary="Metadata lock probe skipped (data root cannot be resolved).",
            )
    lock_path = metadata_path.with_suffix(".lock")
    try:
        with metadata_lock(metadata_path, timeout=probe_timeout):
            return DiagnosticCheck(
                id=check_id,
                status=STATUS_OK,
                summary="Metadata lock is free.",
            )
    except MetadataLockedError:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_FAILED,
            summary=f"Metadata lock is held by another process ({lock_path}).",
            action=(
                "Close other running ProfileDock commands; if none are active and the lock "
                "persists across reboots, remove the stale profiles.lock file."
            ),
        )


def check_proxy_timezone_consistency(root: Path) -> DiagnosticCheck:
    check_id = "proxy_timezone_consistency"
    paths = DataPaths.from_root(root)
    profiles_file = paths.profiles_file
    if not profiles_file.exists():
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="No profiles configured yet.",
        )
    try:
        doc = load_metadata(profiles_file)
    except Exception:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_WARNING,
            summary="Skipped (metadata unreadable; reported by the metadata check).",
        )

    mismatches: list[str] = []
    for profile in doc.profiles:
        config = profile.launch_config
        if config is None or not config.proxy:
            continue
        if not config.timezone:
            mismatches.append(f"{profile.name} ({profile.id}): proxy set, timezone unset")
            continue
        try:
            ZoneInfo(config.timezone.strip())
        except Exception:
            mismatches.append(f"{profile.name} ({profile.id}): invalid IANA timezone '{config.timezone}'")

    if not mismatches:
        return DiagnosticCheck(
            id=check_id,
            status=STATUS_OK,
            summary="No invalid or missing proxy timezone presets found. Network and effective timezone unchecked.",
        )
    return DiagnosticCheck(
        id=check_id,
        status=STATUS_WARNING,
        summary=f"Proxy/timezone mismatch risk: {'; '.join(mismatches)}",
        action=(
            "Check the preset with 'profiledock launch <profile> --tabs 1 --dry-run'. "
            "Only Playwright applies timezone overrides."
        ),
    )


def check_profile_engines(paths: DataPaths) -> list[DiagnosticCheck]:
    """Inspect saved plans and live control endpoints without starting browsers."""
    from .capabilities import preview_launch, runtime_report
    from .launch_service import build_launch_plan, preview_tabs

    if not paths.profiles_file.exists():
        return []
    try:
        profiles = load_metadata(paths.profiles_file).profiles
    except Exception:
        return [DiagnosticCheck("engine_configuration", STATUS_WARNING, "Unknown. Metadata unreadable.")]
    checks = []
    for profile in profiles:
        check_id = f"engine_configuration.{profile.id}"
        try:
            plan = build_launch_plan(profile, tabs=preview_tabs(profile, None))
            preview = preview_launch(plan)
            notes = list(preview["warnings"])
            if preview["browser_found"] is False:
                notes.append("Browser executable unavailable.")
            elif preview["browser_found"] is None:
                notes.append("Browser executable could not be verified.")
            report = runtime_report(profile, paths.runtime_dir / profile.id)
            if report.get("recovery"):
                notes.append(report["recovery"])
            if report.get("startup_failures"):
                notes.append("Startup navigation failed. Check profile capabilities.")
            if report["browser_available"] and report["automation_state"] == "unavailable":
                notes.append("Browser running but control endpoint unavailable.")
        except (ValueError, OSError):
            checks.append(
                DiagnosticCheck(
                    check_id,
                    STATUS_WARNING,
                    "Cannot validate saved launch.",
                    f"Run 'profiledock launch {profile.id} --tabs 1 --dry-run' and review settings.",
                )
            )
            continue
        checks.append(
            DiagnosticCheck(
                check_id,
                STATUS_WARNING if notes else STATUS_OK,
                f"Saved plan {plan.engine}. Current control state {report['automation_state']}. "
                + " ".join(notes),
                f"Review 'profiledock capabilities {profile.id}' and the browser selection."
                if notes
                else None,
            )
        )
    return checks


def run_diagnostics(root: Path) -> list[DiagnosticCheck]:
    checks: list[DiagnosticCheck] = []
    paths = DataPaths.from_root(root)

    checks.append(check_python_version())
    checks.append(check_data_root_writable(root))
    checks.append(check_metadata_schema(root))
    checks.append(check_metadata_backup_state(root))
    chk_exist, chk_paths = check_profile_directories(root)
    checks.append(chk_exist)
    checks.append(chk_paths)
    pw_pkg_chk = check_playwright_package()
    checks.append(pw_pkg_chk)
    pw_chrom_chk = check_playwright_chromium()
    checks.append(pw_chrom_chk)
    sys_chrome_chk = check_system_chrome()
    checks.append(sys_chrome_chk)
    direct_chk = check_direct_chrome()
    checks.append(direct_chk)
    browser_chk = check_browser_availability(pw_chrom_chk, sys_chrome_chk, direct_chk)
    checks.append(browser_chk)

    checks.append(check_runtime_permissions(root))
    stale_chk, _ = check_stale_running_state(root)
    checks.append(stale_chk)
    checks.append(check_orphan_directories(root))
    checks.append(check_recoverable_profile_data(root))
    checks.append(check_version_consistency())
    checks.append(check_disk_space(root))
    checks.append(check_metadata_lock_state(paths.profiles_file))
    checks.append(check_proxy_timezone_consistency(root))
    checks.extend(check_profile_engines(paths))

    return checks


def repair_environment(
    root: Path,
    reattach_orphans: bool = False,
    recreate_missing_directories: bool = False,
) -> list[DiagnosticCheck]:
    repairs: list[DiagnosticCheck] = []

    paths = DataPaths.from_root(root)
    profiles_dir = paths.profiles_dir
    runtime_dir = paths.runtime_dir

    def profiles_are_stopped(profiles: list[Profile]) -> bool:
        return all(
            not is_active_for_mutation(profile.data_dir, paths.runtime_dir / profile.id)
            for profile in profiles
        )

    recovery_check = check_recoverable_profile_data(root)
    if recovery_check.status != STATUS_OK:
        repairs.append(
            DiagnosticCheck(
                id="repair_preserved_profile_data",
                status=recovery_check.status,
                summary=recovery_check.summary,
                action=recovery_check.action,
            )
        )

    if runtime_dir.exists():
        _, stale_files = check_stale_running_state(root)
        cleaned = 0
        for path in stale_files:
            try:
                ensure_within_root(path, paths.root)
                path.unlink(missing_ok=True)
                cleaned += 1
            except OSError:
                pass
        if cleaned > 0:
            repairs.append(
                DiagnosticCheck(
                    id="repair_stale_running_state",
                    status=STATUS_OK,
                    summary=f"Cleaned up {cleaned} stale running.json file(s).",
                )
            )

    if profiles_dir.exists():
        try:
            with metadata_lock(paths.profiles_file):
                stale_temp_dirs: list[Path] = []
                for pattern in (
                    ".m-*",
                    ".temp_restore_*",
                    ".temp_migrating_*",
                ):
                    stale_temp_dirs.extend(profiles_dir.glob(pattern))
                cleaned_temps = 0
                for temp_path in stale_temp_dirs:
                    if temp_path.is_dir() and not _is_link(temp_path):
                        try:
                            ensure_tree_safe(temp_path, paths.root)
                            rmtree_with_retry(temp_path)
                            cleaned_temps += 1
                        except OSError:
                            pass
                if cleaned_temps > 0:
                    repairs.append(
                        DiagnosticCheck(
                            id="repair_incomplete_operations",
                            status=STATUS_OK,
                            summary=f"Cleaned up {cleaned_temps} incomplete operation directory(ies).",
                        )
                    )
        except MetadataLockedError:
            repairs.append(
                DiagnosticCheck(
                    id="repair_incomplete_operations",
                    status=STATUS_WARNING,
                    summary="Skipped temporary-directory cleanup because another metadata operation is active.",
                )
            )

    profiles_file = paths.profiles_file
    backup_file = paths.backup_file
    primary_bad = False
    if profiles_file.exists():
        try:
            data = _read_json_file(profiles_file)
            if _is_bare_array(data):
                profiles = _load_profiles_from_bare_array(data)
                validate_metadata_document(profiles, profiles_dir)
                if not profiles_are_stopped(profiles):
                    raise StorageError("cannot repair metadata while a profile is active")
                with metadata_lock(profiles_file):
                    _backup_metadata(profiles_file, backup_file, paths.root)
                    doc = MetadataDocument(schema_version=METADATA_SCHEMA_VERSION, profiles=profiles)
                    _atomic_write(
                        profiles_file,
                        json.dumps(doc.to_dict(), indent=2) + "\n",
                        paths.root,
                    )
                repairs.append(
                    DiagnosticCheck(
                        id="repair_metadata_migration",
                        status=STATUS_OK,
                        summary=f"Migrated legacy bare-array metadata to schema_version {METADATA_SCHEMA_VERSION}.",
                    )
                )
            elif _is_versioned_document(data):
                doc = MetadataDocument.from_dict(migrate_metadata_value(data))
                validate_metadata_document(doc.profiles, profiles_dir)
            else:
                primary_bad = True
        except Exception:
            primary_bad = True
    elif backup_file.exists():
        primary_bad = True

    if primary_bad and backup_file.exists():
        try:
            data = _read_json_file(backup_file)
            if _is_versioned_document(data):
                doc = MetadataDocument.from_dict(migrate_metadata_value(data))
                validate_metadata_document(doc.profiles, profiles_dir)
                if not profiles_are_stopped(doc.profiles):
                    raise StorageError("cannot repair metadata while a profile is active")
                with metadata_lock(profiles_file):
                    corrupt_primary = profiles_file.with_name(f".{profiles_file.name}.corrupt-{uuid4().hex}")
                    try:
                        _atomic_write(corrupt_primary, profiles_file.read_text(encoding="utf-8"), paths.root)
                    except OSError:
                        pass
                    _atomic_write(
                        profiles_file,
                        json.dumps(doc.to_dict(), indent=2) + "\n",
                        paths.root,
                    )
                repairs.append(
                    DiagnosticCheck(
                        id="repair_metadata_recovery",
                        status=STATUS_OK,
                        summary="Recovered valid metadata from profiles.json.bak backup.",
                    )
                )
            elif _is_bare_array(data):
                profiles = _load_profiles_from_bare_array(data)
                validate_metadata_document(profiles, profiles_dir)
                if not profiles_are_stopped(profiles):
                    raise StorageError("cannot repair metadata while a profile is active")
                with metadata_lock(profiles_file):
                    corrupt_primary = profiles_file.with_name(f".{profiles_file.name}.corrupt-{uuid4().hex}")
                    try:
                        _atomic_write(corrupt_primary, profiles_file.read_text(encoding="utf-8"), paths.root)
                    except OSError:
                        pass
                    doc = MetadataDocument(schema_version=METADATA_SCHEMA_VERSION, profiles=profiles)
                    _atomic_write(
                        profiles_file,
                        json.dumps(doc.to_dict(), indent=2) + "\n",
                        paths.root,
                    )
                repairs.append(
                    DiagnosticCheck(
                        id="repair_metadata_recovery",
                        status=STATUS_OK,
                        summary="Recovered and migrated valid metadata from profiles.json.bak backup.",
                    )
                )
        except Exception:
            pass

    if profiles_file.exists():
        validated_doc: MetadataDocument | None = None
        try:
            validated_doc = load_metadata(profiles_file)
            validate_metadata_document(validated_doc.profiles, profiles_dir)
        except Exception:
            validated_doc = None
        if validated_doc is not None and (recreate_missing_directories or reattach_orphans):
            try:
                _repair_recreate_and_reattach(
                    validated_doc,
                    paths,
                    profiles_file,
                    backup_file,
                    recreate_missing_directories=recreate_missing_directories,
                    reattach_orphans=reattach_orphans,
                    repairs=repairs,
                )
            except Exception as exc:
                repairs.append(
                    DiagnosticCheck(
                        id="repair_recreate_or_reattach_failed",
                        status=STATUS_FAILED,
                        summary=f"Requested repair could not complete: {exc}",
                        action="Resolve the reported issue (e.g. close running profiles) and re-run 'profiledock doctor --repair'.",
                    )
                )

    return repairs


def _repair_recreate_and_reattach(
    doc: MetadataDocument,
    paths: DataPaths,
    profiles_file: Path,
    backup_file: Path,
    recreate_missing_directories: bool,
    reattach_orphans: bool,
    repairs: list[DiagnosticCheck],
) -> None:

    profiles_dir = paths.profiles_dir
    if recreate_missing_directories:
        recreated_count = 0
        recreated_paths: list[Path] = []
        preserved_entries = _preserved_profile_entries(paths.root)
        try:
            for p in doc.profiles:
                p_data_path = Path(p.data_dir)
                if not p_data_path.exists():
                    if any(
                        entry.name.startswith((f".quarantine_{p.id}_", f".deleting-{p.id}-"))
                        for entry in preserved_entries
                    ):
                        raise StorageError(
                            f"cannot recreate data for profile '{p.id}' while preserved restore or deletion "
                            "data requires manual recovery review"
                        )
                    if is_active_for_mutation(p.data_dir, paths.runtime_dir / p.id):
                        raise StorageError("cannot recreate data for an active profile")
                    ensure_within_root(p_data_path, paths.root)
                    rollback_path = p_data_path.parent if not p_data_path.parent.exists() else p_data_path
                    p_data_path.mkdir(parents=True, mode=0o700, exist_ok=False)
                    recreated_paths.append(rollback_path)
                    recreated_count += 1
        except Exception:
            for recreated in reversed(recreated_paths):
                if recreated.exists():
                    ensure_tree_safe(recreated, paths.root)
                    shutil.rmtree(recreated, ignore_errors=True)
            raise
        if recreated_count > 0:
            repairs.append(
                DiagnosticCheck(
                    id="repair_recreate_missing_directories",
                    status=STATUS_OK,
                    summary=f"Recreated {recreated_count} missing profile browser-data directory(ies).",
                )
            )

    if reattach_orphans and profiles_dir.exists():
        known_ids = {p.id for p in doc.profiles}
        known_names = {p.name for p in doc.profiles}
        reattached_profiles: list[Profile] = []
        for entry in sorted(profiles_dir.iterdir()):
            if (
                entry.is_dir()
                and not _is_link(entry)
                and not entry.name.startswith(".")
                and entry.name not in known_ids
            ):
                validate_path_component(entry.name, "profile id")
                ensure_within_root(entry, paths.root)
                data_dir_path = entry / "browser-data"
                if data_dir_path.is_dir():
                    ensure_tree_safe(data_dir_path, paths.root)
                    if is_active_for_mutation(str(data_dir_path), paths.runtime_dir / entry.name):
                        raise StorageError("cannot reattach an active profile")
                    base_name = f"Recovered-{entry.name}"
                    candidate_name = base_name
                    counter = 1
                    while candidate_name in known_names:
                        candidate_name = f"{base_name}-{counter}"
                        counter += 1
                    known_names.add(candidate_name)

                    reattached_profiles.append(
                        Profile(
                            id=entry.name,
                            name=candidate_name,
                            created_at=utc_now(),
                            data_dir=str(data_dir_path.resolve()),
                            engine=None,
                        )
                    )

        if reattached_profiles:
            new_profiles = list(doc.profiles) + reattached_profiles
            new_doc = MetadataDocument(
                schema_version=METADATA_SCHEMA_VERSION,
                profiles=new_profiles,
            )
            validate_metadata_document(new_doc.profiles, profiles_dir)
            with metadata_lock(profiles_file):
                _backup_metadata(profiles_file, backup_file, paths.root)
                _atomic_write(
                    profiles_file,
                    json.dumps(new_doc.to_dict(), indent=2) + "\n",
                    paths.root,
                )
            repairs.append(
                DiagnosticCheck(
                    id="repair_reattach_orphans",
                    status=STATUS_OK,
                    summary=f"Reattached {len(reattached_profiles)} orphan profile directory(ies) to metadata.",
                )
            )
