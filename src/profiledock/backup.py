import gzip
import io
import json
import os
import stat
import sys
import tarfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import IO, Any, NamedTuple
from uuid import uuid4

from . import restore
from .data_root import DataPaths, DataRootError, _is_link, ensure_within_root, validate_path_component
from .models import Profile, utc_now
from .process_manager import is_active_for_mutation
from .restore import MAX_MEMBER_SIZE_BYTES, MAX_TOTAL_EXTRACT_BYTES, ArchiveProfileResult
from .version import __version__

_PUBLISH_WITH_RENAME = os.name == "nt"
BACKUP_ARCHIVE_SCHEMA_VERSION = restore.LEGACY_ARCHIVE_VERSION  # Default for untagged selections.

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


def _source_handle_stamp(handle: IO[bytes], path: Path, expected: _FileStamp, message: str) -> _FileStamp:
    opened = _stat_identity(os.fstat(handle.fileno()))
    if sys.platform == "win32":
        # Windows path and handle APIs can report different mode/time metadata.
        # Bind them by file ID, then compare each full stamp against its own view.
        if (
            not expected.inode
            or not stat.S_ISREG(opened.mode)
            or (opened.device, opened.inode, opened.size) != (expected.device, expected.inode, expected.size)
            or _stat_identity(path.lstat()) != expected
            or _is_link(path)
        ):
            raise BackupError(message)
    elif opened != expected:
        raise BackupError(message)
    return opened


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


def _check_inventory(inventory: _Inventory, count: int, total: int) -> tuple[int, int]:
    count += len(inventory.files)
    if count + 1 > restore.MAX_ARCHIVE_MEMBERS:
        raise BackupError("backup exceeds the restore member count limit including the manifest")
    for relative, stamp in inventory.files.items():
        try:
            restore._validate_safe_member_path(relative)
        except restore.DecompressionSecurityError as exc:
            raise BackupError(
                "A profile filename is incompatible with restore. Review filenames before retrying."
            ) from exc
        if stamp.size > min(MAX_MEMBER_SIZE_BYTES, restore.MAX_MEMBER_SIZE_BYTES):
            raise BackupError("backup exceeds the per-file restore limit")
        total += stamp.size
    if total >= min(MAX_TOTAL_EXTRACT_BYTES, restore.MAX_TOTAL_EXTRACT_BYTES):
        raise BackupError("backup exceeds the total restore limit including the manifest")
    return count, total


def _manifest_profile(
    profile: Profile, files_manifest: dict[str, tuple[int, str]], p_bytes: int
) -> dict[str, Any]:
    return {
        "id": profile.id,
        "name": profile.name,
        "created_at": profile.created_at,
        "last_launched_at": profile.last_launched_at,
        "engine": profile.engine,
        "tags": list(profile.tags),
        "launch_config": profile.launch_config.to_dict() if profile.launch_config else None,
        "file_count": len(files_manifest),
        "total_bytes": p_bytes,
        "files": {
            rel_path: {"size": size, "sha256": checksum}
            for rel_path, (size, checksum) in files_manifest.items()
        },
    }


def _manifest_bytes(
    manifest_profiles: list[dict[str, Any]],
    created_timestamp: str,
    grand_total_files: int,
    grand_total_bytes: int,
) -> tuple[int, bytes]:
    version = BACKUP_ARCHIVE_SCHEMA_VERSION
    if any(item["tags"] for item in manifest_profiles):
        version = restore.TAGGED_ARCHIVE_VERSION
    else:
        # Keep v1 strict without mutating the source verification records.
        manifest_profiles = [{k: v for k, v in item.items() if k != "tags"} for item in manifest_profiles]
    manifest_document = {
        "format_version": version,
        "profiledock_version": __version__,
        "created_at": created_timestamp,
        "total_profiles": len(manifest_profiles),
        "total_files": grand_total_files,
        "total_bytes": grand_total_bytes,
        "profiles": manifest_profiles,
    }

    return version, _serialize_manifest(manifest_document, grand_total_bytes)


def _check_preview_manifest(entries: list[tuple[Profile, _Inventory]], count: int, total: int) -> None:
    # SHA-256 hex has fixed width. Use the shortest utc_now() representation
    # so optional fractional seconds cannot cause a false preview rejection.
    profiles = []
    for profile, inventory in entries:
        files = {name: (stamp.size, "0" * 64) for name, stamp in inventory.files.items()}
        profiles.append(
            _manifest_profile(profile, files, sum(stamp.size for stamp in inventory.files.values()))
        )
    _manifest_bytes(profiles, "2000-01-01T00:00:00+00:00", count, total)


def _serialize_manifest(document: dict[str, Any], file_bytes: int) -> bytes:
    limit = min(
        restore.MAX_MANIFEST_SIZE_BYTES,
        restore.MAX_MEMBER_SIZE_BYTES,
        restore.MAX_TOTAL_EXTRACT_BYTES - file_bytes,
    )
    output = io.BytesIO()
    for part in json.JSONEncoder(indent=2).iterencode(document):
        chunk = part.encode("utf-8")
        if output.tell() + len(chunk) > limit:
            raise BackupError("Backup manifest exceeds the restore size budget. Split the backup and retry.")
        output.write(chunk)
    return output.getvalue()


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
                opened = _source_handle_stamp(handle, path, expected, message)
                reader = _HashingFileReader(handle)
                while reader.bytes_read < expected.size:
                    if not reader.read(min(1024 * 1024, expected.size - reader.bytes_read)):
                        raise BackupError(message)
                if (
                    _stat_identity(os.fstat(handle.fileno())) != opened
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
                opened = _source_handle_stamp(handle, fpath, inventory.files[rel_path], changed_message)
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
                    or _stat_identity(os.fstat(handle.fileno())) != opened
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

    profile_info = _manifest_profile(profile, files_manifest, p_bytes)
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


def _verify_archive_structure(archive: IO[bytes]) -> None:
    archive.flush()
    archive.seek(0)
    try:
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            restore._read_restore_profiles(tar)
    except restore.RestoreError as exc:
        raise BackupError(f"backup archive verification failed: {exc}") from exc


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
            manifest, profiles_data, members = restore._read_restore_profiles(tar)
            for profile in profiles_data:
                for relative_path, metadata in profile["files"].items():
                    member_name = f"profiles/{profile['id']}/browser-data/{relative_path}"
                    member = members[member_name]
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
    except restore.RestoreError as exc:
        raise BackupError(f"backup archive verification failed: {exc}") from exc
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


class _EncryptionBuffer(io.BytesIO):
    """Bound the compressed input to the existing one-shot encryption API."""

    def write(self, data: Any, /) -> int:
        from .crypto import MAX_ENCRYPTED_PAYLOAD_BYTES

        if self.tell() + memoryview(data).nbytes > MAX_ENCRYPTED_PAYLOAD_BYTES:
            raise BackupError("Encrypted backup exceeds the payload limit. Exclude cache or split profiles.")
        return super().write(data)


@dataclass
class _BackupStage:
    path: Path
    handle: IO[bytes]
    identity: os.stat_result
    sealed: _FileStamp | None = None
    published: bool = False

    def owns_path(self) -> bool:
        return os.path.samestat(self.identity, self.path.lstat()) and not _is_link(self.path)

    def seal(self) -> None:
        self.handle.flush()
        os.fsync(self.handle.fileno())
        info = os.fstat(self.handle.fileno())
        if info.st_nlink != 1 or (os.name == "posix" and info.st_mode & 0o077):
            raise BackupError("Backup file permissions or links changed during creation.")
        if os.name == "nt":
            # Windows requires close before rename and can defer timestamp updates.
            self.handle.close()
            closed = self.path.lstat()
            if not self.owns_path() or closed.st_size != info.st_size:
                raise BackupError("Backup staging file changed during close.")
            info = closed
        self.sealed = _stat_identity(info)

    def publish(self, output: Path, force: bool) -> None:
        current = self.path.lstat()
        if not self.owns_path() or current.st_nlink != 1 or self.sealed != _stat_identity(current):
            raise BackupError("Backup staging file changed. Check the destination and retry.")
        self.handle.close()
        try:
            if force:
                self.path.replace(output)
            elif _PUBLISH_WITH_RENAME:
                self.path.rename(output)
            else:
                os.link(self.path, output)
        except FileExistsError as exc:
            raise TargetExistsError(
                f"output backup archive already exists: {output} (use --force to overwrite)"
            ) from exc
        except OSError as exc:
            raise BackupError("could not publish backup archive. Check destination permissions.") from exc

        self.published = True
        if not force and not _PUBLISH_WITH_RENAME:
            try:
                if not self.owns_path():
                    raise OSError("staging identity changed")
                self.path.unlink()
            except OSError as exc:
                raise BackupError(
                    f"backup archive was published at '{output}', but staging cleanup failed. "
                    "Check the destination before retrying."
                ) from exc


@contextmanager
def _private_stage(output: Path) -> Iterator[_BackupStage]:
    missing = []
    for parent in output.parents:
        if parent.exists():
            break
        missing.append(parent)
    for parent in reversed(missing):
        parent.mkdir(mode=0o700, exist_ok=True)
    if output.parent.resolve(strict=True) != output.parent:
        raise BackupError("Backup destination changed. Check the directory and retry.")
    path = output.with_name(f".backup_tmp_{uuid4().hex}.tar.gz")
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    identity = None
    stage = None
    try:
        identity = os.fstat(fd)
        if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1 or not identity.st_ino:
            raise BackupError("Cannot verify ownership of the backup staging file.")
        if os.name == "posix" and (identity.st_uid != os.geteuid() or identity.st_mode & 0o077):
            raise BackupError("Cannot create a private backup file on this filesystem.")
        handle = os.fdopen(fd, "w+b")
        fd = -1
        stage = _BackupStage(path, handle, identity)
        yield stage
    finally:
        # Never unlink a colliding or substituted name, or mask an earlier failure.
        def cleanup() -> None:
            if identity is not None and identity.st_ino and not (stage and stage.published):
                with suppress(OSError):
                    if os.path.samestat(identity, path.lstat()) and not _is_link(path):
                        path.unlink()

        # Keep the inode pinned through cleanup wherever open files can be removed.
        if os.name != "nt":
            cleanup()
        with suppress(OSError):
            if fd >= 0:
                os.close(fd)
            elif stage is not None:
                stage.handle.close()
        if os.name == "nt":
            cleanup()


@contextmanager
def _archive_stream(stage: _BackupStage, passphrase: str | None) -> Iterator[IO[bytes]]:
    if passphrase is None:
        yield stage.handle
        _verify_archive_structure(stage.handle)
    else:
        from .crypto import encrypt_payload

        with _EncryptionBuffer() as plaintext:
            yield plaintext
            _verify_archive_structure(plaintext)
            encrypted = encrypt_payload(plaintext.getvalue(), passphrase)
        if stage.handle.write(encrypted) != len(encrypted):
            raise BackupError("Incomplete encrypted archive write. Check disk space.")
    stage.seal()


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
    from .validation import profile_name_key

    if len({profile_name_key(p.name) for p in profiles}) != len(profiles):
        raise BackupError("Duplicate profile names. Rename by full ID before backing up together.")

    if passphrase is None and use_env_passphrase:
        passphrase = os.environ.get("PROFILEDOCK_BACKUP_PASSPHRASE")
    if passphrase == "":
        raise BackupError("passphrase must not be empty; omit --passphrase for an unencrypted archive")
    if passphrase is not None:
        from .crypto import _require_cryptography

        _require_cryptography()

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

    inventories = []
    count = total = 0
    for profile in profiles:
        inventory = inventory_for(profile)
        count, total = _check_inventory(inventory, count, total)
        inventories.append(inventory)

    created_timestamp = utc_now()
    profile_results: list[BackupProfileResult] = []
    manifest_profiles: list[dict[str, Any]] = []

    grand_total_files = 0
    grand_total_bytes = 0

    try:
        with _private_stage(out_path) as stage:
            with (
                _archive_stream(stage, passphrase) as stream,
                tarfile.open(fileobj=stream, mode="w:gz") as tar,
            ):
                for p, inventory in zip(profiles, inventories, strict=True):
                    profile_info, result = _archive_profile(tar, p, inventory, grand_total_bytes)
                    manifest_profiles.append(profile_info)
                    grand_total_files += result.file_count
                    grand_total_bytes += result.total_bytes
                    profile_results.append(result)

                format_version, manifest_bytes = _manifest_bytes(
                    manifest_profiles, created_timestamp, grand_total_files, grand_total_bytes
                )
                tar_info = tarfile.TarInfo(name="backup_manifest.json")
                tar_info.size = len(manifest_bytes)
                tar_info.mtime = int(time.time())
                tar.addfile(tar_info, io.BytesIO(manifest_bytes))

            # Finish expensive reads for every profile before the last metadata sweep.
            for p, inventory, manifest in zip(profiles, inventories, manifest_profiles, strict=True):
                _recheck_contents(p, inventory, manifest)
            for p, inventory in zip(profiles, inventories, strict=True):
                if inventory_for(p) != inventory:
                    raise BackupError(
                        f"Profile {p.id} data changed during backup. Close the browser and retry."
                    )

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
                    stage.publish(out_path, force)
            else:
                stage.publish(out_path, force)

    except (OSError, tarfile.TarError, EOFError) as exc:
        raise BackupError("Could not write or verify the backup. Check permissions and disk space.") from exc

    return BackupReport(
        output_path=str(out_path),
        format_version=format_version,
        profiledock_version=__version__,
        created_at=created_timestamp,
        profiles=profile_results,
        total_profiles=len(profiles),
        total_files=grand_total_files,
        total_bytes=grand_total_bytes,
    )
