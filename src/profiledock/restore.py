import gzip
import io
import json
import os
import re
import shutil
import tarfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import IO, Any
from uuid import uuid4

from .data_root import (
    DataPaths,
    DataRootError,
    _is_link,
    ensure_tree_safe,
    ensure_within_root,
    validate_path_component,
    verify_owned_path,
)
from .fsops import replace_with_retry as _replace_with_retry
from .fsops import rmtree_with_retry, sha256_file
from .models import (
    METADATA_SCHEMA_VERSION,
    LaunchConfig,
    MetadataDocument,
    Profile,
    ProfileIdentity,
    migrate_launch_config,
)
from .process_manager import is_active_for_mutation
from .storage import (
    _atomic_write,
    _backup_metadata,
    load_metadata,
    metadata_lock,
)
from .validation import (
    ValidationError,
    profile_name_key,
    validate_metadata_document,
    validate_required_fields,
    validate_stored_tags,
)

LEGACY_ARCHIVE_VERSION = 1
TAGGED_ARCHIVE_VERSION = 2
MAX_MEMBER_SIZE_BYTES = 5 * 1024 * 1024 * 1024
MAX_TOTAL_EXTRACT_BYTES = 20 * 1024 * 1024 * 1024
MAX_MANIFEST_SIZE_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 100000

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        "com1",
        "com2",
        "com3",
        "com4",
        "com5",
        "com6",
        "com7",
        "com8",
        "com9",
        "lpt1",
        "lpt2",
        "lpt3",
        "lpt4",
        "lpt5",
        "lpt6",
        "lpt7",
        "lpt8",
        "lpt9",
    }
)


def _is_windows_reserved_path(candidate: Path) -> bool:
    return any(
        part.split(".", 1)[0].rstrip(" ").casefold().translate(str.maketrans("¹²³", "123"))
        in _WINDOWS_RESERVED_NAMES
        for part in candidate.parts
    )


class RestoreError(Exception):
    category = "storage_error"


class InvalidArchiveError(RestoreError):
    def __init__(self, message: str, category: str = "invalid_input") -> None:
        super().__init__(message)
        self.category = category


class DecompressionSecurityError(RestoreError):
    category = "security_violation"


class RestoreConflictError(RestoreError):
    category = "invalid_input"


def _restore_quarantines(quarantined: list[tuple[Path, Path, os.stat_result]]) -> list[str]:

    failures: list[str] = []
    for q_dir, final_dir, original in reversed(quarantined):
        try:
            verify_owned_path(q_dir, final_dir.parent, original)
            if os.path.lexists(final_dir):
                raise FileExistsError
            _replace_with_retry(q_dir, final_dir)
        except (OSError, DataRootError):
            failures.append("could not restore quarantined directory")
    return failures


@dataclass
class ArchiveProfileResult:
    id: str
    name: str
    engine: str | None
    status: str
    file_count: int = 0
    total_bytes: int = 0
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


RestoreProfileResult = ArchiveProfileResult


@dataclass
class RestoreReport:
    archive_path: str
    format_version: int
    profiledock_version: str
    restored: list[RestoreProfileResult]
    skipped: list[RestoreProfileResult]
    total_restored: int
    total_files: int
    total_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "archive_path": self.archive_path,
            "format_version": self.format_version,
            "profiledock_version": self.profiledock_version,
            "total_restored": self.total_restored,
            "total_files": self.total_files,
            "total_bytes": self.total_bytes,
            "restored": [p.to_dict() for p in self.restored],
            "skipped": [p.to_dict() for p in self.skipped],
        }


def _verify_checksum(path: Path, expected_sha256: str) -> bool:
    return sha256_file(path) == expected_sha256


def _validate_safe_member_path(member_name: str) -> Path:
    if (
        not isinstance(member_name, str)
        or not member_name
        or "\x00" in member_name
        or "\\" in member_name
        or any(":" in part for part in member_name.split("/"))
    ):
        raise DecompressionSecurityError("archive member contains an unsafe path")
    if member_name.startswith("/") or member_name.startswith("\\"):
        raise DecompressionSecurityError("archive member contains absolute path")
    candidate = Path(member_name)
    if candidate.is_absolute() or candidate.drive:
        raise DecompressionSecurityError("archive member contains absolute path")
    parts = candidate.parts
    if ".." in parts:
        raise DecompressionSecurityError("archive member contains parent traversal")
    if candidate.as_posix() != member_name:
        raise DecompressionSecurityError("archive member contains an unsafe path alias")
    if _is_windows_reserved_path(candidate):
        raise DecompressionSecurityError("archive member contains a Windows reserved device name")
    return candidate


def _validated_archive_profile(value: Any, version: int) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidArchiveError("manifest profile entries must be JSON objects")
    expected_fields = {
        "id",
        "name",
        "created_at",
        "last_launched_at",
        "engine",
        "launch_config",
        "file_count",
        "total_bytes",
        "files",
    }
    if version == TAGGED_ARCHIVE_VERSION:
        expected_fields.add("tags")
    if set(value) != expected_fields:
        raise InvalidArchiveError(f"manifest profile fields do not match backup format version {version}")
    if version == TAGGED_ARCHIVE_VERSION:
        try:
            validate_stored_tags(value["tags"])
        except ValidationError:
            raise InvalidArchiveError("invalid profile tags in manifest") from None
    launch_config = value.get("launch_config")
    if launch_config is not None:
        try:
            launch_config = migrate_launch_config(launch_config)
        except ValueError as exc:
            raise InvalidArchiveError(f"invalid launch config in manifest: {exc}") from exc
    profile_value = {
        "id": value.get("id"),
        "name": value.get("name"),
        "created_at": value.get("created_at"),
        "data_dir": "archive-placeholder",
        "tags": value.get("tags", []),
        "last_launched_at": value.get("last_launched_at"),
        "engine": value.get("engine"),
        "launch_config": launch_config,
    }
    try:
        profile = Profile.from_dict(profile_value)
        validate_required_fields(profile)
    except (TypeError, ValueError, ValidationError) as exc:
        raise InvalidArchiveError(f"invalid profile metadata in manifest: {exc}") from exc
    files = value.get("files")
    if not isinstance(files, dict):
        raise InvalidArchiveError(f"manifest files for profile '{profile.id}' must be an object")
    if type(value["file_count"]) is not int or value["file_count"] != len(files):
        raise InvalidArchiveError(f"manifest file count for profile '{profile.id}' is invalid")
    if type(value["total_bytes"]) is not int or value["total_bytes"] < 0:
        raise InvalidArchiveError(f"manifest byte total for profile '{profile.id}' is invalid")
    calculated_bytes = 0
    for relative_path, metadata in files.items():
        if not isinstance(relative_path, str) or not relative_path or relative_path in (".", ".."):
            raise InvalidArchiveError(f"invalid file path in manifest for profile '{profile.id}'")
        _validate_safe_member_path(relative_path)
        if not isinstance(metadata, dict):
            raise InvalidArchiveError(f"invalid file metadata for '{relative_path}'")
        size = metadata.get("size")
        checksum = metadata.get("sha256")
        if type(size) is not int or size < 0 or size > MAX_MEMBER_SIZE_BYTES:
            raise InvalidArchiveError(f"invalid file size for '{relative_path}'")
        calculated_bytes += size
        if not isinstance(checksum, str) or re.fullmatch(r"[0-9a-f]{64}", checksum) is None:
            raise InvalidArchiveError(f"invalid SHA-256 checksum for '{relative_path}'")
    if calculated_bytes != value["total_bytes"]:
        raise InvalidArchiveError(f"manifest byte total for profile '{profile.id}' does not match files")
    normalized = dict(value)
    if "tags" in value:
        normalized["tags"] = list(profile.tags)
    normalized["id"] = profile.id
    normalized["name"] = profile.name
    normalized["created_at"] = profile.created_at
    normalized["last_launched_at"] = profile.last_launched_at
    normalized["engine"] = profile.engine
    normalized["launch_config"] = (
        profile.launch_config.to_dict() if profile.launch_config is not None else None
    )
    return normalized


def _restore_name_index(profiles: list[Profile]) -> dict[str, set[str]]:
    by_name: dict[str, set[str]] = {}
    for profile in profiles:
        by_name.setdefault(profile_name_key(profile.name), set()).add(profile.id)
    return by_name


def _restore_name_conflict(by_name: dict[str, set[str]], name: str, profile_id: str) -> str | None:
    conflicts = by_name.get(profile_name_key(name), set()) - {profile_id}
    return min(conflicts) if conflicts else None


def _restore_tags(item: dict[str, Any], existing: Profile | None) -> list[str]:
    # Only a legacy manifest can omit tags. An explicit empty list clears them.
    if "tags" in item:
        return list(item["tags"])
    if existing is None or not existing.tags:
        return []
    if existing.id != item["id"] or existing.created_at != item["created_at"]:
        raise RestoreConflictError("Cannot preserve local tags across different profile identities.")
    return list(existing.tags)


def _existing_profile_matches_archive(profile: Profile, archive_profile: dict[str, Any]) -> bool:
    launch_config = profile.launch_config.to_dict() if profile.launch_config is not None else None
    if (
        profile.name != archive_profile["name"]
        or profile.created_at != archive_profile["created_at"]
        or profile.last_launched_at != archive_profile.get("last_launched_at")
        or ("tags" in archive_profile and profile.tags != archive_profile["tags"])
        or profile.engine != archive_profile.get("engine")
        or launch_config != archive_profile.get("launch_config")
    ):
        return False
    data_dir = Path(profile.data_dir)
    if not data_dir.is_dir() or _is_link(data_dir):
        return False
    expected_files = archive_profile["files"]
    from .backup import _is_cache_file

    expected_paths = set(expected_files)
    actual_paths: set[str] = set()
    for root, directories, files in os.walk(data_dir, followlinks=False):
        root_path = Path(root)
        if any(_is_link(root_path / directory) for directory in directories):
            return False
        for filename in files:
            file_path = root_path / filename
            if _is_link(file_path) or not file_path.is_file():
                return False
            relative_path = file_path.relative_to(data_dir).as_posix()
            if relative_path not in expected_paths and _is_cache_file(relative_path):
                continue
            actual_paths.add(relative_path)
            metadata = expected_files.get(relative_path)
            if metadata is None or file_path.stat().st_size != metadata["size"]:
                return False
            if not _verify_checksum(file_path, metadata["sha256"]):
                return False
    return actual_paths == expected_paths


@contextmanager
def _open_restore_archive(
    archive_path: Path,
    passphrase: str | None = None,
) -> Generator[tarfile.TarFile, None, None]:
    archive = Path(archive_path).resolve()
    if not archive.exists() or not archive.is_file():
        raise InvalidArchiveError(f"backup archive file does not exist: {archive}", category="not_found")

    from .backup import BackupError, is_encrypted_archive

    fileobj: IO[bytes] | None = None
    if is_encrypted_archive(archive):
        from .crypto import MAX_ENCRYPTED_PAYLOAD_BYTES, decrypt_payload

        if not passphrase:
            raise InvalidArchiveError(
                "archive is encrypted; supply the passphrase to restore it "
                "(--passphrase or PROFILEDOCK_BACKUP_PASSPHRASE)"
            )
        archive_size = archive.stat().st_size
        if archive_size > MAX_ENCRYPTED_PAYLOAD_BYTES:
            raise InvalidArchiveError(
                f"encrypted archive is {archive_size} bytes, exceeding the "
                f"{MAX_ENCRYPTED_PAYLOAD_BYTES}-byte encrypted-backup limit"
            )
        try:
            payload = decrypt_payload(archive.read_bytes(), passphrase)
        except BackupError as exc:
            raise InvalidArchiveError(str(exc), category="invalid_input") from exc
        except Exception as exc:
            raise InvalidArchiveError(f"could not decrypt archive: {exc}") from exc
        fileobj = io.BytesIO(payload)

    try:
        tar = tarfile.open(fileobj=fileobj, name=str(archive), mode="r:gz")  # noqa: SIM115 - closed by the `with tar` below
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise InvalidArchiveError(f"corrupted backup archive: {exc}") from exc
    except Exception as exc:
        raise InvalidArchiveError(f"could not open backup archive: {exc}") from exc

    try:
        with tar:
            yield tar
    except (tarfile.TarError, EOFError, gzip.BadGzipFile) as exc:
        raise InvalidArchiveError(f"corrupted backup archive: {exc}") from exc


def restore_backup_archive(
    archive_path: Path,
    data_paths: DataPaths,
    overwrite: bool = False,
    passphrase: str | None = None,
    *,
    expected_targets: dict[str, tuple[ProfileIdentity, str] | None] | None = None,
    expected_digest: str | None = None,
    expected_tags: dict[str, tuple[str, ...]] | None = None,
) -> RestoreReport:
    with _open_restore_archive(archive_path, passphrase) as tar:
        return _restore_stream(
            tar,
            Path(archive_path).resolve(),
            data_paths,
            overwrite,
            expected_targets,
            expected_digest,
            expected_tags,
        )


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise InvalidArchiveError("duplicate JSON field in backup manifest")
        fields[key] = value
    return fields


def _index_members(tar: tarfile.TarFile) -> dict[str, tarfile.TarInfo]:
    # getmember/getmembers would load even the tail of an over-budget archive.
    index: dict[str, tarfile.TarInfo] = {}
    total = 0
    for member in tar:
        if len(index) >= MAX_ARCHIVE_MEMBERS:
            raise DecompressionSecurityError("archive contains more members than the allowed maximum")
        if member.name in index:
            raise InvalidArchiveError("archive contains duplicate member names")
        if member.islnk() or member.issym():
            raise DecompressionSecurityError("archive member is an unsafe link")
        if not member.isfile() and not member.isdir():
            raise DecompressionSecurityError("archive member has an unsafe type")
        if not 0 <= member.size <= MAX_MEMBER_SIZE_BYTES:
            raise DecompressionSecurityError("archive member exceeds maximum allowed size")
        total += member.size
        if total > MAX_TOTAL_EXTRACT_BYTES:
            raise DecompressionSecurityError(
                "total archive uncompressed size exceeds maximum allowed threshold"
            )
        if member.name == "backup_manifest.json" and member.size > MAX_MANIFEST_SIZE_BYTES:
            raise InvalidArchiveError("backup manifest exceeds the maximum allowed size")
        _validate_safe_member_path(member.name)
        index[member.name] = member
    return index


def _read_restore_profiles(
    tar: tarfile.TarFile,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, tarfile.TarInfo]]:
    members = _index_members(tar)
    manifest_member = members.get("backup_manifest.json")
    if manifest_member is None:
        raise InvalidArchiveError("archive missing required 'backup_manifest.json'")

    if not manifest_member.isfile() or manifest_member.size > MAX_MANIFEST_SIZE_BYTES:
        raise InvalidArchiveError("backup manifest is not a safe regular file")

    manifest_file = tar.extractfile(manifest_member)
    if manifest_file is None:
        raise InvalidArchiveError("backup manifest is unreadable")
    with manifest_file:
        manifest_bytes = manifest_file.read(manifest_member.size)
    if len(manifest_bytes) != manifest_member.size:
        raise InvalidArchiveError("backup manifest is truncated")
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as exc:
        raise InvalidArchiveError("corrupted manifest in archive") from exc

    if not isinstance(manifest, dict):
        raise InvalidArchiveError("backup manifest must be a JSON object")
    expected_manifest_fields = {
        "format_version",
        "profiledock_version",
        "created_at",
        "total_profiles",
        "total_files",
        "total_bytes",
        "profiles",
    }
    if set(manifest) != expected_manifest_fields:
        raise InvalidArchiveError("manifest fields do not match backup format")
    format_version = manifest.get("format_version")
    if type(format_version) is not int or format_version not in (
        LEGACY_ARCHIVE_VERSION,
        TAGGED_ARCHIVE_VERSION,
    ):
        raise InvalidArchiveError("unsupported backup archive format version")
    if not isinstance(manifest["profiledock_version"], str) or not isinstance(manifest["created_at"], str):
        raise InvalidArchiveError("manifest version and creation time must be strings")
    for field in ("total_profiles", "total_files", "total_bytes"):
        if type(manifest[field]) is not int or manifest[field] < 0:
            raise InvalidArchiveError(f"manifest {field} must be a non-negative integer")
    profiles_data = manifest.get("profiles", [])
    if not isinstance(profiles_data, list):
        raise InvalidArchiveError("manifest profiles must be a list")
    profiles_data = [_validated_archive_profile(profile, format_version) for profile in profiles_data]
    if manifest["total_profiles"] != len(profiles_data):
        raise InvalidArchiveError("manifest profile total does not match profile entries")
    if manifest["total_files"] != sum(profile["file_count"] for profile in profiles_data):
        raise InvalidArchiveError("manifest file total does not match profile entries")
    if manifest["total_bytes"] != sum(profile["total_bytes"] for profile in profiles_data):
        raise InvalidArchiveError("manifest byte total does not match profile entries")

    archive_profile_ids: set[str] = set()
    archive_profile_names: set[str] = set()

    for prof in profiles_data:
        pid = prof["id"]
        pname = prof["name"]
        if pid.casefold() in archive_profile_ids:
            raise InvalidArchiveError("duplicate profile id in manifest")
        archive_profile_ids.add(pid.casefold())
        if profile_name_key(pname) in archive_profile_names:
            raise InvalidArchiveError("duplicate profile name in manifest")
        archive_profile_names.add(profile_name_key(pname))

    regular_members = {name for name, entry in members.items() if entry.isfile()}
    for name in members:
        if "/" in name and any(parent.as_posix() in regular_members for parent in Path(name).parents):
            raise InvalidArchiveError("archive file conflicts with a parent directory")
    expected_members = {"backup_manifest.json"}
    for profile in profiles_data:
        for relative_path, metadata in profile["files"].items():
            member_name = f"profiles/{profile['id']}/browser-data/{relative_path}"
            expected_members.add(member_name)
            try:
                member = members[member_name]
            except KeyError as exc:
                raise InvalidArchiveError("archive missing a declared file") from exc
            if not member.isfile() or member.size != metadata["size"]:
                raise InvalidArchiveError("archive member size does not match manifest")
    unexpected_members = regular_members - expected_members
    if unexpected_members:
        raise InvalidArchiveError("archive contains an unlisted file")

    return manifest, profiles_data, members


def inspect_restore_archive(archive_path: Path, passphrase: str | None = None) -> list[dict[str, Any]]:
    with _open_restore_archive(archive_path, passphrase) as tar:
        _, profiles, members = _read_restore_profiles(tar)
        for profile in profiles:
            for relative, metadata in profile["files"].items():
                member = f"profiles/{profile['id']}/browser-data/{relative}"
                source = tar.extractfile(members[member])
                if source is None:
                    raise InvalidArchiveError(f"archive member is unreadable: {member}")
                hasher = sha256()
                with source:
                    while chunk := source.read(1024 * 1024):
                        hasher.update(chunk)
                if hasher.hexdigest() != metadata["sha256"]:
                    raise InvalidArchiveError(f"checksum verification failed for restored file '{member}'")
        return profiles


def _restore_stream(
    tar: tarfile.TarFile,
    archive: Path,
    data_paths: DataPaths,
    overwrite: bool,
    expected_targets: dict[str, tuple[ProfileIdentity, str] | None] | None = None,
    expected_digest: str | None = None,
    expected_tags: dict[str, tuple[str, ...]] | None = None,
) -> RestoreReport:
    manifest, profiles_data, members = _read_restore_profiles(tar)
    if (
        expected_digest is not None
        and sha256(json.dumps(profiles_data, sort_keys=True).encode("utf-8")).hexdigest() != expected_digest
    ):
        raise RestoreConflictError("Archive changed. Preview the restore again.")
    dst_metadata = data_paths.profiles_file
    dst_profiles_dir = data_paths.profiles_dir
    dst_backup = data_paths.backup_file

    with metadata_lock(dst_metadata):
        current_doc = load_metadata(dst_metadata)
        current_id_map = {p.id: p for p in current_doc.profiles}
        current_name_map = _restore_name_index(current_doc.profiles)
        if expected_targets is not None:
            targets = {}
            for item in profiles_data:
                current = current_id_map.get(item["id"])
                targets[item["id"]] = (current.identity, current.name) if current else None
            if targets != expected_targets:
                raise RestoreConflictError("Destination profiles changed. Preview the restore again.")

        if expected_tags is not None and expected_tags != {
            item["id"]: tuple(current_id_map[item["id"]].tags)
            for item in profiles_data
            if item["id"] in current_id_map
        }:
            raise RestoreConflictError("Destination tags changed. Preview the restore again.")

        to_restore: list[dict[str, Any]] = []
        skipped: list[RestoreProfileResult] = []

        portable_ids = {key.casefold() for key in current_id_map}
        for prof in profiles_data:
            pid = prof["id"]
            if pid not in current_id_map and pid.casefold() in portable_ids:
                raise RestoreConflictError("destination profile ID differs only by case")
            pname = prof["name"]
            pengine = prof.get("engine")
            try:
                validate_path_component(pid, "profile id")
                expected_profile_dir = ensure_within_root(dst_profiles_dir / pid, data_paths.root)
                expected_runtime_dir = ensure_within_root(data_paths.runtime_dir / pid, data_paths.root)
            except DataRootError as exc:
                raise InvalidArchiveError(f"unsafe profile destination for '{pid}': {exc}") from exc
            if pid not in current_id_map and is_active_for_mutation(
                str(expected_profile_dir / "browser-data"), expected_runtime_dir
            ):
                raise RestoreConflictError(f"cannot restore active profile state for '{pname}' ({pid})")
            if pid not in current_id_map and expected_profile_dir.exists() and not overwrite:
                raise RestoreConflictError(
                    f"destination directory for '{pid}' exists without metadata; use --force to replace it"
                )

            if pid in current_id_map:
                existing = current_id_map[pid]
                if not overwrite:
                    if _existing_profile_matches_archive(existing, prof):
                        skipped.append(
                            RestoreProfileResult(
                                id=pid,
                                name=pname,
                                engine=pengine,
                                status="skipped",
                                message="identical profile already exists in destination (use --force to overwrite)",
                            )
                        )
                        continue
                    raise RestoreConflictError(
                        f"conflict: profile ID '{pid}' already exists with different attributes in destination"
                    )
                if is_active_for_mutation(
                    existing.data_dir,
                    runtime_dir=data_paths.runtime_dir / existing.id,
                ):
                    raise RestoreConflictError(
                        f"cannot overwrite running profile '{existing.name}' ({existing.id})"
                    )

            conflicting_id = _restore_name_conflict(current_name_map, pname, pid)
            if conflicting_id is not None:
                raise RestoreConflictError(
                    f"conflict: profile name '{pname}' is already used by profile ID '{conflicting_id}' in destination"
                )

            to_restore.append({**prof, "tags": _restore_tags(prof, current_id_map.get(pid))})

        temp_restore_root = ensure_within_root(
            dst_profiles_dir / f".temp_restore_{uuid4().hex[:12]}", data_paths.root
        )
        temp_restore_root.mkdir(parents=True, mode=0o700)

        staging_identity = temp_restore_root.lstat()
        cleanup_failed = False
        published: dict[Path, os.stat_result] = {}
        restored_results: list[RestoreProfileResult] = []
        finalized_dirs: list[tuple[Path, Path]] = []

        try:
            for prof in to_restore:
                pid = prof["id"]
                pname = prof["name"]
                pcreated = prof["created_at"]
                plaunched = prof.get("last_launched_at")
                pengine = prof.get("engine")
                files_dict = prof.get("files", {})

                temp_prof_dir = temp_restore_root / pid
                temp_browser_data = temp_prof_dir / "browser-data"
                temp_browser_data.mkdir(parents=True, mode=0o700)

                for rel_file_path, file_meta in files_dict.items():
                    expected_sha = file_meta.get("sha256")
                    member_path = f"profiles/{pid}/browser-data/{rel_file_path}"
                    member = members[member_path]

                    target_file_path = temp_browser_data / rel_file_path
                    target_file_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

                    source_file = tar.extractfile(member)
                    if source_file is None:
                        raise InvalidArchiveError(f"archive member is unreadable: {member_path}")
                    with source_file, target_file_path.open("xb") as dst_f:
                        shutil.copyfileobj(source_file, dst_f)

                    if not _verify_checksum(target_file_path, expected_sha):
                        raise InvalidArchiveError(
                            f"checksum verification failed for restored file '{member_path}'"
                        )

                target_final_prof_dir = dst_profiles_dir / pid
                ensure_within_root(target_final_prof_dir, data_paths.root)
                finalized_dirs.append((temp_prof_dir, target_final_prof_dir))

            quarantined_existing: list[tuple[Path, Path, os.stat_result]] = []
            try:
                for _, final_dir in finalized_dirs:
                    if final_dir.exists():
                        ensure_tree_safe(final_dir, data_paths.root)
                        q_dir = ensure_within_root(
                            dst_profiles_dir / f".quarantine_{final_dir.name}_{uuid4().hex[:8]}",
                            data_paths.root,
                        )
                        original = final_dir.lstat()
                        _replace_with_retry(final_dir, q_dir)
                        quarantined_existing.append((q_dir, final_dir, original))
            except Exception as exc:
                rollback_failures = _restore_quarantines(quarantined_existing)
                if rollback_failures:
                    raise RestoreError(
                        f"restore aborted while quarantining existing profiles ({exc}); "
                        "some original data remains under hidden quarantine directories: "
                        + "; ".join(rollback_failures)
                    ) from exc
                raise

            try:
                for temp_dir, final_dir in finalized_dirs:
                    staged = temp_dir.lstat()
                    if os.path.lexists(final_dir):
                        raise RestoreError("destination changed during restore")
                    _replace_with_retry(temp_dir, final_dir)
                    published[final_dir] = staged

                new_profiles_map = {p.id: p for p in current_doc.profiles}
                for prof in to_restore:
                    pid = prof["id"]
                    pname = prof["name"]
                    pcreated = prof["created_at"]
                    plaunched = prof.get("last_launched_at")
                    pengine = prof.get("engine")
                    files_dict = prof.get("files", {})

                    prof_bytes = sum(f["size"] for f in files_dict.values())
                    data_dir_str = str((dst_profiles_dir / pid / "browser-data").resolve())

                    launch_cfg = None
                    if "launch_config" in prof and prof["launch_config"] is not None:
                        launch_cfg = LaunchConfig.from_dict(prof["launch_config"])

                    new_p = Profile(
                        id=pid,
                        name=pname,
                        created_at=pcreated,
                        data_dir=data_dir_str,
                        last_launched_at=plaunched,
                        engine=pengine,
                        launch_config=launch_cfg,
                        tags=prof["tags"],
                    )

                    new_profiles_map[pid] = new_p

                    restored_results.append(
                        RestoreProfileResult(
                            id=pid,
                            name=pname,
                            engine=pengine,
                            status="restored",
                            file_count=len(files_dict),
                            total_bytes=prof_bytes,
                            message="successfully restored",
                        )
                    )

                if to_restore:
                    new_doc = MetadataDocument(
                        schema_version=METADATA_SCHEMA_VERSION,
                        profiles=list(new_profiles_map.values()),
                    )
                    validate_metadata_document(new_doc.profiles, dst_profiles_dir)
                    _backup_metadata(dst_metadata, dst_backup, data_paths.root)
                    _atomic_write(
                        dst_metadata,
                        json.dumps(new_doc.to_dict(), indent=2) + "\n",
                        data_paths.root,
                    )

                for q_dir, _, original in quarantined_existing:
                    try:
                        ensure_tree_safe(q_dir, data_paths.root)
                        verify_owned_path(q_dir, data_paths.root, original)
                        rmtree_with_retry(q_dir)
                    except (DataRootError, OSError):
                        cleanup_failed = True

            except Exception as exc:
                cleanup_failures: list[str] = []
                for final_dir, staged in published.items():
                    if final_dir.exists():
                        try:
                            ensure_tree_safe(final_dir, data_paths.root)
                            verify_owned_path(final_dir, data_paths.root, staged)
                            rmtree_with_retry(final_dir)
                        except (DataRootError, OSError) as rmtree_exc:
                            cleanup_failures.append(
                                f"could not remove partially restored '{final_dir.name}': {rmtree_exc}"
                            )
                rollback_failures = _restore_quarantines(quarantined_existing)
                if cleanup_failures or rollback_failures:
                    raise RestoreError(
                        f"restore failed ({exc}); rollback issues: "
                        + "; ".join(cleanup_failures + rollback_failures)
                    ) from exc
                raise

        finally:
            if os.path.lexists(temp_restore_root):
                try:
                    ensure_tree_safe(temp_restore_root, data_paths.root)
                    verify_owned_path(temp_restore_root, data_paths.root, staging_identity)
                    rmtree_with_retry(temp_restore_root)
                except (DataRootError, OSError):
                    cleanup_failed = True

        if cleanup_failed:
            for result_item in restored_results:
                result_item.message = "Restored, cleanup incomplete. Do not repeat restore. Inspect sensitive staging data with Doctor."

        return RestoreReport(
            archive_path=str(archive),
            format_version=manifest["format_version"],
            profiledock_version=manifest.get("profiledock_version", "unknown"),
            restored=restored_results,
            skipped=skipped,
            total_restored=len(restored_results),
            total_files=sum(p.file_count for p in restored_results),
            total_bytes=sum(p.total_bytes for p in restored_results),
        )
