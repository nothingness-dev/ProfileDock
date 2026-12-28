import gzip
import io
import json
import os
import stat
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import IO, Any, NamedTuple
from uuid import uuid4

from .data_root import DataPaths, DataRootError, _is_link, ensure_within_root, validate_path_component
from .models import Profile, utc_now
from .process_manager import is_active_for_mutation
from .restore import MAX_MEMBER_SIZE_BYTES, MAX_TOTAL_EXTRACT_BYTES, ArchiveProfileResult
from .version import __version__

BACKUP_ARCHIVE_SCHEMA_VERSION = 1

# Encrypted backups wrap the standard .tar.gz payload in a self-describing
# envelope: a JSON header line (marked by this magic prefix) followed by
# AES-256-GCM ciphertext. Plain archives begin with the gzip magic instead,
# so detection never needs the passphrase.
ENCRYPTED_ARCHIVE_MAGIC = b"PROFILEDOCK-ENC-V1\n"


class BackupError(Exception):
    category = "storage_error"

    def __init__(self, message: str, category: str | None = None) -> None:
        super().__init__(message)
        if category is not None:
            self.category = category


class ProfileNotStoppedError(BackupError):
    category = "profile_active"


class FileLockedError(BackupError):
    category = "storage_error"


class TargetExistsError(BackupError):
    category = "invalid_input"


BackupProfileResult = ArchiveProfileResult


@dataclass
class BackupReport:
    output_path: str
    format_version: int
    profiledock_version: str
    created_at: str
    profiles: list[BackupProfileResult]
    total_profiles: int
    total_files: int
    total_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_path": self.output_path,
            "format_version": self.format_version,
            "profiledock_version": self.profiledock_version,
            "created_at": self.created_at,
            "total_profiles": self.total_profiles,
            "total_files": self.total_files,
            "total_bytes": self.total_bytes,
            "profiles": [p.to_dict() for p in self.profiles],
        }


class _HashingFileReader:
    def __init__(self, handle: IO[bytes]) -> None:
        self._handle = handle
        self._hasher = sha256()
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._handle.read(size)
        if chunk:
            self._hasher.update(chunk)
            self.bytes_read += len(chunk)
        return chunk

    @property
    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


def _is_runtime_or_log_file(rel_path_str: str) -> bool:
    name = Path(rel_path_str).name
    if name in ("running.json", "controller.error", "profiles.lock"):
        return True
    return name.endswith(".tmp")


def is_encrypted_archive(archive_path: Path) -> bool:
    archive = Path(archive_path)
    try:
        with archive.open("rb") as handle:
            return handle.read(len(ENCRYPTED_ARCHIVE_MAGIC)) == ENCRYPTED_ARCHIVE_MAGIC
    except OSError:
        return False


def _is_cache_file(rel_path_str: str) -> bool:

    parts = Path(rel_path_str).parts
    for part in parts:
        lower = part.lower()
        if lower in (
            "cache",
            "code cache",
            "gpucache",
            "shadercache",
            "grshadercache",
            "dawncache",
            "dawnwebgpcache",
            "application cache",
            "serviceworker",
            "cachestorage",
        ):
            return True
        if lower.startswith("cache_data"):
            return True
    return False


class _FileStamp(NamedTuple):
    device: int
    inode: int
    mode: int
    size: int
    mtime_ns: int
    ctime_ns: int


def _stat_identity(info: os.stat_result) -> _FileStamp:
    return _FileStamp(
        info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    )


@dataclass
class _Inventory:
    files: dict[str, _FileStamp] = field(default_factory=dict)
    directories: dict[str, tuple[int, int, int]] = field(default_factory=dict)

    def directory(self, path: Path, relative: str) -> None:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_link(path):
            raise BackupError(f"profile data contains an unsafe directory: {path}")
        # Excluded children can legitimately change a parent's timestamps.
        self.directories[relative] = (info.st_dev, info.st_ino, info.st_mode)

    def file(self, path: Path, relative: str, exclude_cache: bool) -> None:
        if _is_link(path):
            raise BackupError(f"profile data contains an unsafe file: {path}")
        if _is_runtime_or_log_file(relative) or (exclude_cache and _is_cache_file(relative)):
            return
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise BackupError(f"profile data contains an unsafe file: {path}")
        self.files[relative] = _stat_identity(info)

    def merge(self, branch: "_Inventory") -> None:
        self.files.update(branch.files)
        self.directories.update(branch.directories)


def _profile_context(profile_label: str) -> str:
    return f" in profile {profile_label}" if profile_label else ""


def _scan_directory_branch(sub_dir: Path, data_dir: Path, exclude_cache: bool) -> _Inventory:
    def fail(error: OSError) -> None:
        raise error

    branch = _Inventory()
    for root, directories, files in os.walk(sub_dir, followlinks=False, onerror=fail):
        parent = Path(root)
        kept = []
        for name in directories:
            child = parent / name
            relative = child.relative_to(data_dir).as_posix()
            if exclude_cache and _is_cache_file(relative):
                continue
            branch.directory(child, relative)
            kept.append(name)
        directories[:] = kept
        for name in files:
            path = parent / name
            branch.file(path, path.relative_to(data_dir).as_posix(), exclude_cache)
    return branch


def _collect_profile_files(
    data_dir: Path, exclude_cache: bool = False, profile_label: str = ""
) -> _Inventory:
    inventory = _Inventory()
    branches = []
    try:
        inventory.directory(data_dir, ".")
        with os.scandir(data_dir) as entries:
            for entry in entries:
                path = Path(entry.path)
                if exclude_cache and _is_cache_file(entry.name):
                    if _is_link(path):
                        raise BackupError(f"profile data contains an unsafe file: {path}")
                    continue
                if entry.is_dir(follow_symlinks=False):
                    inventory.directory(path, entry.name)
                    branches.append(path)
                else:
                    inventory.file(path, entry.name, exclude_cache)

        if len(branches) <= 1:
            for branch in branches:
                inventory.merge(_scan_directory_branch(branch, data_dir, exclude_cache))
        else:
            with ThreadPoolExecutor(max_workers=min(8, len(branches))) as executor:
                futures = [
                    executor.submit(_scan_directory_branch, branch, data_dir, exclude_cache)
                    for branch in branches
                ]
                for future in as_completed(futures):
                    inventory.merge(future.result())
    except OSError as exc:
        raise BackupError(
            f"could not read profile data directory '{exc.filename or data_dir}'"
            f"{_profile_context(profile_label)}. Check permissions and close applications using the profile."
        ) from exc
    return inventory


def _recheck_contents(profile: Profile, inventory: _Inventory, manifest: dict[str, Any]) -> None:
    """Stream the sources once more, including on filesystems with coarse timestamps."""
    root = Path(profile.data_dir)
    message = (
        f"Profile {profile.id} data changed or became unreadable during backup. "
        "Close the browser, check permissions and retry."
    )
    try:
        resolved = root.resolve(strict=True)
        for relative, expected in inventory.files.items():
            path = root / relative
            if (
                _stat_identity(path.lstat()) != expected
                or _is_link(path)
                or not path.resolve(strict=True).is_relative_to(resolved)
            ):
                raise BackupError(message)
            with path.open("rb") as handle:
                if _stat_identity(os.fstat(handle.fileno())) != expected:
                    raise BackupError(message)
                reader = _HashingFileReader(handle)
                while reader.bytes_read < expected.size:
                    if not reader.read(min(1024 * 1024, expected.size - reader.bytes_read)):
                        raise BackupError(message)
                if (
                    _stat_identity(os.fstat(handle.fileno())) != expected
                    or reader.hexdigest != manifest["files"][relative]["sha256"]
                ):
                    raise BackupError(message)
    except OSError as exc:
        raise BackupError(message) from exc


def _archive_profile(
    tar: tarfile.TarFile,
    profile: Profile,
    inventory: _Inventory,
    committed_bytes: int,
) -> tuple[dict[str, Any], BackupProfileResult]:
    p_data_dir = Path(profile.data_dir)
    resolved_data_dir = p_data_dir.resolve()
    profile_label = f"'{profile.name}' ({profile.id})"
    files_manifest: dict[str, tuple[int, str]] = {}
    p_bytes = 0

    for rel_path in sorted(inventory.files):
        fpath = p_data_dir / rel_path
        if _is_link(fpath) or not fpath.is_file():
            raise BackupError(f"profile data changed to an unsafe file during backup: {fpath}")
        try:
            fpath.resolve().relative_to(resolved_data_dir)
        except ValueError as exc:
            raise BackupError(f"profile data escaped during backup: {fpath}") from exc
        arcname = f"profiles/{profile.id}/browser-data/{rel_path}"
        try:
            before = fpath.stat()
            tarinfo = tar.gettarinfo(str(fpath), arcname=arcname)
        except OSError as exc:
            raise BackupError(
                f"could not read profile data file '{fpath}' in profile {profile_label}. "
                "Backup stopped so that no incomplete archive is published; "
                "fix the permissions or close applications using the profile, then retry."
            ) from exc
        if not tarinfo.isreg():
            raise BackupError(f"profile data contains an unsafe file: {fpath}")
        if tarinfo.size > MAX_MEMBER_SIZE_BYTES:
            raise BackupError(
                f"file '{rel_path}' in profile '{profile.name}' ({profile.id}) is {tarinfo.size} bytes, "
                f"exceeding the per-file restore limit of {MAX_MEMBER_SIZE_BYTES} bytes; "
                "such an archive could never be restored. Exclude transient data with "
                "--exclude-cache or remove the file before backing up."
            )

        changed_message = (
            f"profile data file '{rel_path}' in profile {profile_label} "
            f"changed during backup ({fpath}); close the browser and any "
            "application using the profile, then retry the backup."
        )

        try:
            if _stat_identity(before) != inventory.files[rel_path]:
                raise BackupError(changed_message)
            with fpath.open("rb") as handle:
                if _stat_identity(os.fstat(handle.fileno())) != _stat_identity(before):
                    raise BackupError(changed_message)
                reader = _HashingFileReader(handle)
                tar.addfile(tarinfo, reader)
                checksum = reader.hexdigest
                size = reader.bytes_read
                try:
                    after = fpath.stat()
                except OSError as exc:
                    raise BackupError(changed_message) from exc
                if (
                    size != tarinfo.size
                    or _stat_identity(os.fstat(handle.fileno())) != _stat_identity(before)
                    or _stat_identity(after) != _stat_identity(before)
                ):
                    raise BackupError(changed_message)
                # The manifest entry is recorded only after a complete,
                # stable read of the file.
                files_manifest[rel_path] = (size, checksum)
                p_bytes += size
        except BackupError:
            raise
        except PermissionError as exc:
            raise FileLockedError(
                f"cannot read locked file '{fpath}'. "
                "A background browser process or application may still be holding the file open. "
                "Please ensure all browser processes and background apps are completely closed."
            ) from exc
        except OSError as exc:
            try:
                unchanged = _stat_identity(fpath.stat()) == _stat_identity(before)
            except OSError:
                unchanged = False
            if not unchanged:
                raise BackupError(changed_message) from exc
            raise BackupError(
                f"cannot read profile data file '{fpath}'. Check permissions and disk space, then retry."
            ) from exc

        if committed_bytes + p_bytes > MAX_TOTAL_EXTRACT_BYTES:
            raise BackupError(
                f"backup exceeds the total restore limit of {MAX_TOTAL_EXTRACT_BYTES} bytes; "
                "an archive this large could never be restored. Exclude transient data with "
                "--exclude-cache or split profiles across multiple backups."
            )

    profile_info = {
        "id": profile.id,
        "name": profile.name,
        "created_at": profile.created_at,
        "last_launched_at": profile.last_launched_at,
        "engine": profile.engine,
        "launch_config": profile.launch_config.to_dict() if profile.launch_config else None,
        "file_count": len(files_manifest),
        "total_bytes": p_bytes,
        "files": {
            rel_path: {"size": size, "sha256": checksum}
            for rel_path, (size, checksum) in files_manifest.items()
        },
    }
    result = BackupProfileResult(
        id=profile.id,
        name=profile.name,
        engine=profile.engine,
        status="backed_up",
        file_count=len(files_manifest),
        total_bytes=p_bytes,
        message="successfully backed up",
    )
    return profile_info, result


def _verify_archive_structure(archive: Path) -> None:

    with tarfile.open(archive, "r:gz") as verify_tar:
        names = verify_tar.getnames()
        if len(names) != len(set(names)):
            raise BackupError("backup archive verification failed: duplicate member names")
        if "backup_manifest.json" not in names:
            raise BackupError("backup archive verification failed: missing manifest")
        manifest_file = verify_tar.extractfile("backup_manifest.json")
        if manifest_file is None:
            raise BackupError("backup archive verification failed: unreadable manifest")
        loaded_manifest = json.loads(manifest_file.read().decode("utf-8"))
        if loaded_manifest.get("format_version") != BACKUP_ARCHIVE_SCHEMA_VERSION:
            raise BackupError("backup archive verification failed: invalid format version")
        members = {member.name: member for member in verify_tar.getmembers()}
        for profile_info in loaded_manifest.get("profiles", []):
            for rel_path, file_meta in profile_info.get("files", {}).items():
                member_name = f"profiles/{profile_info['id']}/browser-data/{rel_path}"
                member = members.get(member_name)
                if member is None or not member.isfile():
                    raise BackupError(f"backup archive verification failed: unsafe member {member_name}")
                if member.size != file_meta["size"]:
                    raise BackupError(f"backup archive verification failed: size mismatch for {member_name}")


@dataclass
class VerifyReport:
    archive_path: str
    format_version: int
    profiledock_version: str
    created_at: str
    total_profiles: int
    total_files: int
    total_bytes: int
    checksum_failures: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "archive_path": self.archive_path,
            "format_version": self.format_version,
            "profiledock_version": self.profiledock_version,
            "created_at": self.created_at,
            "total_profiles": self.total_profiles,
            "total_files": self.total_files,
            "total_bytes": self.total_bytes,
            "checksum_failures": list(self.checksum_failures),
            "valid": not self.checksum_failures,
        }


def verify_backup_archive(archive_path: Path, passphrase: str | None = None) -> VerifyReport:

    from .restore import (
        MAX_MEMBER_SIZE_BYTES,
        MAX_TOTAL_EXTRACT_BYTES,
        _validated_archive_profile,
    )

    archive = Path(archive_path).resolve()
    if not archive.exists() or not archive.is_file():
        raise BackupError(
            f"backup archive file does not exist: {archive}",
            category="not_found",
        )

    fileobj: IO[bytes] | None = None
    if is_encrypted_archive(archive):
        from .crypto import MAX_ENCRYPTED_PAYLOAD_BYTES, decrypt_payload

        if not passphrase:
            raise BackupError(
                "archive is encrypted; supply the passphrase to verify it "
                "(--passphrase or PROFILEDOCK_BACKUP_PASSPHRASE)"
            )
        archive_size = archive.stat().st_size
        if archive_size > MAX_ENCRYPTED_PAYLOAD_BYTES:
            raise BackupError(
                f"encrypted archive is {archive_size} bytes, exceeding the "
                f"{MAX_ENCRYPTED_PAYLOAD_BYTES}-byte encrypted-backup limit"
            )
        try:
            payload = decrypt_payload(archive.read_bytes(), passphrase)
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError(f"could not decrypt archive: {exc}") from exc
        fileobj = io.BytesIO(payload)

    try:
        tar = tarfile.open(fileobj=fileobj, name=str(archive), mode="r:gz")  # noqa: SIM115 - closed by the `with tar` below
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise BackupError(f"corrupted backup archive: {exc}") from exc
    except Exception as exc:
        raise BackupError(f"could not open backup archive: {exc}") from exc

    checksum_failures: list[str] = []
    manifest: dict[str, Any] = {}
    try:
        with tar:
            try:
                manifest_member = tar.getmember("backup_manifest.json")
            except KeyError as exc:
                raise BackupError("backup archive verification failed: missing manifest") from exc
            if not manifest_member.isfile() or manifest_member.size > 16 * 1024 * 1024:
                raise BackupError("backup archive verification failed: manifest is not a safe regular file")
            manifest_file = tar.extractfile(manifest_member)
            if manifest_file is None:
                raise BackupError("backup archive verification failed: unreadable manifest")
            try:
                manifest = json.loads(manifest_file.read().decode("utf-8"))
            except Exception as exc:
                raise BackupError(f"corrupted manifest in archive: {exc}") from exc
            if not isinstance(manifest, dict):
                raise BackupError("backup manifest must be a JSON object")
            if manifest.get("format_version") != BACKUP_ARCHIVE_SCHEMA_VERSION:
                raise BackupError(
                    f"unsupported backup archive format version: {manifest.get('format_version')}"
                )
            profiles_data = manifest.get("profiles", [])
            if not isinstance(profiles_data, list):
                raise BackupError("manifest profiles must be a list")
            try:
                profiles_data = [_validated_archive_profile(p) for p in profiles_data]
            except Exception as exc:
                raise BackupError(f"backup archive verification failed: {exc}") from exc

            for field, actual in (
                ("total_profiles", len(profiles_data)),
                ("total_files", sum(p["file_count"] for p in profiles_data)),
                ("total_bytes", sum(p["total_bytes"] for p in profiles_data)),
            ):
                if manifest.get(field) != actual:
                    raise BackupError(f"manifest {field} does not match profile entries")

            members = tar.getmembers()
            if len(members) > 100000:
                raise BackupError("backup archive verification failed: too many members")
            total_bytes = 0
            expected_members: set[str] = set()
            for profile in profiles_data:
                for relative_path, metadata in profile["files"].items():
                    member_name = f"profiles/{profile['id']}/browser-data/{relative_path}"
                    expected_members.add(member_name)
                    try:
                        member = tar.getmember(member_name)
                    except KeyError as exc:
                        raise BackupError(f"archive missing member for file '{member_name}'") from exc
                    if not member.isfile() or member.size != metadata["size"]:
                        raise BackupError(f"archive member size does not match manifest: {member_name}")
                    if member.size > MAX_MEMBER_SIZE_BYTES:
                        raise BackupError(f"archive member exceeds maximum allowed size: {member_name}")
                    total_bytes += member.size
            if total_bytes > MAX_TOTAL_EXTRACT_BYTES:
                raise BackupError("total archive uncompressed size exceeds maximum allowed threshold")
            unexpected = {m.name for m in members if m.isfile()} - expected_members - {"backup_manifest.json"}
            if unexpected:
                raise BackupError(f"archive contains unlisted file: {sorted(unexpected)[0]}")

            for profile in profiles_data:
                for relative_path, metadata in profile["files"].items():
                    member_name = f"profiles/{profile['id']}/browser-data/{relative_path}"
                    member = tar.getmember(member_name)
                    source = tar.extractfile(member)
                    if source is None:
                        checksum_failures.append(f"{member_name}: unreadable member")
                        continue
                    with source:
                        hasher = sha256()
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            hasher.update(chunk)
                    if hasher.hexdigest() != metadata["sha256"]:
                        checksum_failures.append(member_name)
    except gzip.BadGzipFile as exc:
        raise BackupError(f"corrupted backup archive: {exc}") from exc
    except (BackupError, OSError):
        raise
    except (tarfile.TarError, EOFError) as exc:
        raise BackupError(f"corrupted backup archive: {exc}") from exc

    return VerifyReport(
        archive_path=str(archive),
        format_version=manifest.get("format_version", BACKUP_ARCHIVE_SCHEMA_VERSION),
        profiledock_version=str(manifest.get("profiledock_version", "unknown")),
        created_at=str(manifest.get("created_at", "unknown")),
        total_profiles=len(manifest.get("profiles", [])),
        total_files=sum(int(p["file_count"]) for p in manifest.get("profiles", [])),
        total_bytes=sum(int(p["total_bytes"]) for p in manifest.get("profiles", [])),
        checksum_failures=checksum_failures,
    )


def validate_backup_output(data_paths: DataPaths, output_file: Path, force: bool = False) -> Path:
    requested_output = Path(output_file).expanduser()
    if _is_link(requested_output):
        raise BackupError(f"backup output cannot be a link or reparse point: {requested_output}")
    out_path = requested_output.resolve()
    if out_path.is_dir():
        raise BackupError("backup output must be a file, not a directory")
    for protected in (
        data_paths.metadata_dir,
        data_paths.profiles_dir,
        data_paths.runtime_dir,
        data_paths.logs_dir,
    ):
        protected = protected.expanduser().resolve()
        if out_path == protected or protected in out_path.parents:
            raise BackupError(
                "backup output cannot be inside managed profile, metadata, runtime, or log directories"
            )
    if out_path == data_paths.backup_file.expanduser().resolve():
        raise BackupError("backup output cannot replace the metadata backup")
    if out_path.exists() and not force:
        raise TargetExistsError(
            f"output backup archive already exists: {out_path} (use --force to overwrite)"
        )
    if any(parent.exists() and not parent.is_dir() for parent in out_path.parents):
        raise BackupError("backup output parent must be a directory")
    return out_path


def _publish_backup_archive(temporary: Path, output: Path, force: bool) -> None:
    try:
        if force:
            temporary.replace(output)
        elif sys.platform == "win32":
            temporary.rename(output)
        else:
            os.link(temporary, output)
    except FileExistsError as exc:
        raise TargetExistsError(
            f"output backup archive already exists: {output} (use --force to overwrite)"
        ) from exc
    except OSError as exc:
        raise BackupError(f"could not publish backup archive '{output}': {exc}") from exc
    if not force and sys.platform != "win32":
        try:
            temporary.unlink()
        except OSError as exc:
            raise BackupError(
                f"backup archive was published at '{output}', but staging file '{temporary}' "
                f"could not be removed: {exc}"
            ) from exc


def create_backup_archive(
    profiles: list[Profile],
    data_paths: DataPaths,
    output_file: Path,
    force: bool = False,
    exclude_cache: bool = False,
    passphrase: str | None = None,
    use_env_passphrase: bool = False,
    *,
    verify_selection: bool = False,
) -> BackupReport:
    out_path = validate_backup_output(data_paths, output_file, force)

    for p in profiles:
        try:
            validate_path_component(p.id, "profile id")
            profile_data = ensure_within_root(Path(p.data_dir), data_paths.root)
            expected_data = ensure_within_root(
                data_paths.profiles_dir / p.id / "browser-data", data_paths.root
            )
        except DataRootError as exc:
            raise BackupError(f"unsafe profile path for '{p.id}': {exc}") from exc
        if profile_data != expected_data:
            raise BackupError(f"profile data directory is outside its managed location: {p.id}")
        try:
            out_path.relative_to(profile_data)
        except ValueError:
            pass
        else:
            raise BackupError("backup output cannot be inside a profile browser-data directory")
        if is_active_for_mutation(p.data_dir, data_paths.runtime_dir / p.id):
            raise ProfileNotStoppedError(
                f"cannot backup profile '{p.name}' ({p.id}) because it is active. "
                "All profiles must be stopped before creating a backup."
            )

    def inventory_for(profile: Profile) -> _Inventory:
        return _collect_profile_files(
            Path(profile.data_dir), exclude_cache, f"'{profile.name}' ({profile.id})"
        )

    inventories = [inventory_for(profile) for profile in profiles]
    temp_archive = out_path.with_name(f".backup_tmp_{uuid4().hex[:12]}.tar.gz")

    created_timestamp = utc_now()
    profile_results: list[BackupProfileResult] = []
    manifest_profiles: list[dict[str, Any]] = []

    grand_total_files = 0
    grand_total_bytes = 0

    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(temp_archive, "w:gz") as tar:
            for p, inventory in zip(profiles, inventories, strict=True):
                profile_info, result = _archive_profile(tar, p, inventory, grand_total_bytes)
                manifest_profiles.append(profile_info)
                grand_total_files += result.file_count
                grand_total_bytes += result.total_bytes
                profile_results.append(result)

            manifest_document = {
                "format_version": BACKUP_ARCHIVE_SCHEMA_VERSION,
                "profiledock_version": __version__,
                "created_at": created_timestamp,
                "total_profiles": len(profiles),
                "total_files": grand_total_files,
                "total_bytes": grand_total_bytes,
                "profiles": manifest_profiles,
            }

            manifest_bytes = json.dumps(manifest_document, indent=2).encode("utf-8")
            tar_info = tarfile.TarInfo(name="backup_manifest.json")
            tar_info.size = len(manifest_bytes)
            tar_info.mtime = int(time.time())
            tar.addfile(tar_info, io.BytesIO(manifest_bytes))

        _verify_archive_structure(temp_archive)

        resolved_passphrase = passphrase
        if resolved_passphrase is None and use_env_passphrase:
            resolved_passphrase = os.environ.get("PROFILEDOCK_BACKUP_PASSPHRASE")
        if resolved_passphrase == "":
            raise BackupError("passphrase must not be empty; omit --passphrase for an unencrypted archive")
        if resolved_passphrase is not None:
            from .crypto import MAX_ENCRYPTED_PAYLOAD_BYTES, encrypt_payload

            payload_size = temp_archive.stat().st_size
            if payload_size > MAX_ENCRYPTED_PAYLOAD_BYTES:
                raise BackupError(
                    f"archive is {payload_size} bytes, exceeding the encrypted-backup limit of "
                    f"{MAX_ENCRYPTED_PAYLOAD_BYTES} bytes; use --exclude-cache or split profiles "
                    "across multiple backups."
                )
            encrypted = encrypt_payload(temp_archive.read_bytes(), resolved_passphrase)
            temp_archive.write_bytes(encrypted)
            del encrypted

        # Finish expensive reads for every profile before the last metadata sweep.
        for p, inventory, manifest in zip(profiles, inventories, manifest_profiles, strict=True):
            _recheck_contents(p, inventory, manifest)
        for p, inventory in zip(profiles, inventories, strict=True):
            if inventory_for(p) != inventory:
                raise BackupError(f"Profile {p.id} data changed during backup. Close the browser and retry.")

        for p in profiles:
            if is_active_for_mutation(p.data_dir, data_paths.runtime_dir / p.id):
                raise ProfileNotStoppedError(
                    f"cannot finalize backup because profile '{p.name}' ({p.id}) became active"
                )

        if validate_backup_output(data_paths, out_path, force) != out_path:
            raise BackupError("backup output path changed during archive creation")
        if verify_selection:
            from .storage import load_metadata, metadata_lock

            with metadata_lock(data_paths.profiles_file):
                current = {p.id: p for p in load_metadata(data_paths.profiles_file).profiles}
                if any(current.get(p.id) != p for p in profiles):
                    raise BackupError(
                        "Profile changed during backup. Review the selection again.", "conflict"
                    )
                _publish_backup_archive(temp_archive, out_path, force)
        else:
            _publish_backup_archive(temp_archive, out_path, force)

    except Exception as exc:
        try:
            temp_archive.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, (OSError, tarfile.TarError, EOFError)):
            raise BackupError(
                "Could not write or verify the backup. Check permissions and disk space."
            ) from exc
        raise

    return BackupReport(
        output_path=str(out_path),
        format_version=BACKUP_ARCHIVE_SCHEMA_VERSION,
        profiledock_version=__version__,
        created_at=created_timestamp,
        profiles=profile_results,
        total_profiles=len(profiles),
        total_files=grand_total_files,
        total_bytes=grand_total_bytes,
    )
