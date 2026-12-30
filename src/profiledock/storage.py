import json
import os
import sys
import time as _time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import IO, Any
from uuid import uuid4

from .data_root import DataRootError, ensure_within_root
from .fsops import cleanup_staging_file, verify_staging_file
from .fsops import replace_with_retry as _replace_with_retry
from .fsops import write_all as _write_all
from .models import (
    METADATA_SCHEMA_VERSION,
    LaunchConfig,
    MetadataDocument,
    Profile,
    ProfileIdentity,
    migrate_metadata_value,
)
from .structured_io import METADATA_LIMIT, parse_document, read_document
from .validation import (
    ValidationError,
    validate_launch_change,
    validate_metadata_document,
    validate_name_changes,
)


class StorageError(Exception):
    pass


class MetadataCorruptedError(StorageError):
    pass


class MetadataUnreadableError(StorageError):
    pass


class MetadataLockedError(StorageError):
    pass


class ProfileChangedError(StorageError):
    pass


class ProfileTagsConflictError(StorageError):
    pass


def _metadata_root(path: Path) -> Path:
    absolute = path.expanduser().absolute()
    return absolute.parent.parent if absolute.parent.name == "metadata" else absolute.parent


def _validate_metadata_paths(
    path: Path,
    profile_root: Path,
    backup_path: str | Path | None = None,
) -> Path:
    root = profile_root.expanduser().absolute().parent
    try:
        ensure_within_root(profile_root, root)
        ensure_within_root(path, root)
        ensure_within_root(path.with_suffix(".lock"), root)
        if backup_path is not None:
            ensure_within_root(Path(backup_path), root)
    except DataRootError as exc:
        raise StorageError(f"unsafe metadata storage path: {exc}") from exc
    return root.resolve(strict=False)


def _lock_file(fd: IO[bytes]) -> None:
    if sys.platform == "win32":
        import msvcrt

        fd.seek(0)
        msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fd: IO[bytes]) -> None:
    if sys.platform == "win32":
        import msvcrt

        try:
            fd.seek(0)
            msvcrt.locking(fd.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


@contextmanager
def metadata_lock(metadata_path: str | Path, timeout: float = 5.0) -> Generator[None, None, None]:
    metadata_path = Path(metadata_path)
    root = _metadata_root(metadata_path)
    try:
        ensure_within_root(metadata_path, root)
        lock_path = ensure_within_root(metadata_path.with_suffix(".lock"), root)
    except DataRootError as exc:
        raise MetadataLockedError(f"unsafe metadata lock path: {exc}") from exc
    lock_fd = None
    raw_fd = None
    try:
        raw_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        lock_fd = os.fdopen(raw_fd, "a+b")
        raw_fd = None
        os.chmod(lock_path, 0o600)
        deadline = _time.monotonic() + timeout
        poll_interval = 0.005
        while True:
            try:
                _lock_file(lock_fd)
                break
            except OSError:
                if _time.monotonic() >= deadline:
                    raise MetadataLockedError(f"could not acquire metadata lock within {timeout}s") from None
                _time.sleep(poll_interval)
                poll_interval = min(poll_interval * 1.5, 0.05)
        yield
    finally:
        if raw_fd is not None:
            try:
                os.close(raw_fd)
            except OSError:
                pass
        if lock_fd is not None:
            try:
                _unlock_file(lock_fd)
                lock_fd.close()
            except OSError:
                pass


def _read_json_file(path: Path) -> Any:
    try:
        return parse_document(read_document(path))
    except OSError as exc:
        raise MetadataUnreadableError(f"could not read {path}: {exc}") from exc
    except UnicodeDecodeError:
        raise MetadataCorruptedError("metadata contains invalid UTF-8") from None
    except (ValueError, RecursionError):
        raise MetadataCorruptedError("could not parse metadata JSON") from None


def _is_bare_array(data: object) -> bool:
    return isinstance(data, list)


def _is_versioned_document(data: object) -> bool:
    return isinstance(data, dict) and "schema_version" in data and "profiles" in data


def _profile_root_for_metadata(path: Path) -> Path:
    if path.parent.name == "metadata":
        return path.parent.parent / "profiles"
    return path.parent / "profiles"


def _atomic_write(path: Path, content: str | bytes, root: Path | None = None) -> None:
    payload = content if isinstance(content, bytes) else content.encode("utf-8")
    if len(payload) > METADATA_LIMIT:
        raise StorageError("metadata exceeds size limit")
    if root is None:
        root = _metadata_root(path)
    try:
        path = ensure_within_root(path, root)
    except DataRootError as exc:
        raise StorageError(f"unsafe metadata write path: {exc}") from exc
    dir_path = path.parent
    dir_path.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    identity = None
    fd = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        fd = os.open(str(tmp_path), flags, 0o600)
        identity = os.fstat(fd)
        _write_all(fd, payload)
        os.fsync(fd)
        os.close(fd)
        fd = None
        verify_staging_file(tmp_path, identity)
        _replace_with_retry(tmp_path, path)
        identity = None
        if sys.platform != "win32":
            try:
                directory_fd = os.open(str(dir_path), os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
    except OSError as exc:
        if fd is not None:
            os.close(fd)
            fd = None
        raise StorageError(f"could not write {path}: {exc}") from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            cleanup_staging_file(tmp_path, identity)
        except OSError as exc:
            raise StorageError(str(exc)) from None


def _backup_metadata(
    path: Path,
    backup_path: str | Path | None = None,
    root: Path | None = None,
) -> None:
    backup_path = Path(backup_path) if backup_path is not None else path.with_suffix(".json.bak")
    root = root or _metadata_root(path)
    try:
        ensure_within_root(path, root)
        backup_path = ensure_within_root(backup_path, root)
    except DataRootError as exc:
        raise StorageError(f"unsafe metadata backup path: {exc}") from exc
    if path.exists():
        try:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(backup_path, read_document(path), root)
        except (OSError, StorageError) as exc:
            raise StorageError(f"could not backup {path}: {exc}") from exc


def _load_profiles_from_bare_array(data: list[dict[str, Any]]) -> list[Profile]:
    return MetadataDocument.from_dict(migrate_metadata_value(data)).profiles


def load_metadata(path: str | Path = "profiles.json") -> MetadataDocument:
    path = Path(path)
    if not os.path.lexists(path):
        return MetadataDocument(schema_version=METADATA_SCHEMA_VERSION, profiles=[])
    data = _read_json_file(path)
    try:
        doc = MetadataDocument.from_dict(migrate_metadata_value(data))
        validate_metadata_document(doc.profiles, _profile_root_for_metadata(path))
        return doc
    except (ValidationError, ValueError) as exc:
        raise MetadataCorruptedError(f"metadata is corrupted: {exc}") from exc


def _migrate_metadata_unlocked(
    path: str | Path,
    profile_root: str | Path,
    backup: bool = True,
    backup_path: str | Path | None = None,
) -> MetadataDocument:
    path = Path(path)
    profile_root = Path(profile_root)
    root = _validate_metadata_paths(path, profile_root, backup_path)
    if not os.path.lexists(path):
        return MetadataDocument(schema_version=METADATA_SCHEMA_VERSION, profiles=[])
    data = _read_json_file(path)
    try:
        migrated = migrate_metadata_value(data)
        doc = MetadataDocument.from_dict(migrated)
    except ValueError as exc:
        raise MetadataCorruptedError(f"metadata is corrupted: {exc}") from exc

    validate_metadata_document(doc.profiles, profile_root)
    if migrated != data:
        if backup:
            _backup_metadata(path, backup_path, root)
        _atomic_write(path, json.dumps(migrated, indent=2) + "\n", root)
    return doc


def migrate_metadata(
    path: str | Path,
    profile_root: str | Path,
    backup: bool = True,
    backup_path: str | Path | None = None,
) -> MetadataDocument:
    path = Path(path)
    with metadata_lock(path):
        return _migrate_metadata_unlocked(path, profile_root, backup, backup_path)


def load_metadata_with_recovery(
    path: str | Path,
    backup_path: str | Path | None = None,
) -> MetadataDocument:
    path = Path(path)
    try:
        return load_metadata(path)
    except MetadataCorruptedError:
        recovery_path = Path(backup_path) if backup_path is not None else path.with_suffix(".json.bak")
        if recovery_path.exists():
            try:
                data = _read_json_file(recovery_path)
                doc = MetadataDocument.from_dict(migrate_metadata_value(data))
                validate_metadata_document(doc.profiles, _profile_root_for_metadata(path))
                return doc
            except (MetadataCorruptedError, ValidationError, ValueError):
                pass
        raise


def save_metadata(
    doc: MetadataDocument,
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
) -> None:
    if doc.schema_version != METADATA_SCHEMA_VERSION:
        raise StorageError(f"refusing to write non-current metadata schema version: {doc.schema_version}")
    path = Path(path)
    profile_root = Path(profile_root)
    root = _validate_metadata_paths(path, profile_root, backup_path)
    with metadata_lock(path):
        validate_metadata_document(doc.profiles, profile_root)
        validate_name_changes({p.id: p.name for p in load_metadata(path).profiles}, doc.profiles)
        _backup_metadata(path, backup_path, root)
        content = json.dumps(doc.to_dict(), indent=2) + "\n"
        _atomic_write(path, content, root)


def load_profiles(path: str | Path = "profiles.json") -> list[Profile]:
    doc = load_metadata(path)
    return doc.profiles


def save_profiles(
    profiles: list[Profile],
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
) -> None:
    doc = MetadataDocument(schema_version=METADATA_SCHEMA_VERSION, profiles=profiles)
    save_metadata(doc, path, profile_root, backup_path)


def atomic_update_metadata(
    path: str | Path,
    profile_root: str | Path,
    updater: Callable[[MetadataDocument], MetadataDocument],
    backup_path: str | Path | None = None,
) -> MetadataDocument:
    path = Path(path)
    profile_root = Path(profile_root)
    root = _validate_metadata_paths(path, profile_root, backup_path)
    with metadata_lock(path):
        doc = load_metadata(path)
        original_dict = json.dumps(doc.to_dict(), sort_keys=True)
        original_names = {p.id: p.name for p in doc.profiles}
        new_doc = updater(doc)
        new_dict = json.dumps(new_doc.to_dict(), sort_keys=True)
        if original_dict == new_dict:
            return new_doc
        validate_metadata_document(new_doc.profiles, profile_root)
        validate_name_changes(original_names, new_doc.profiles)
        _backup_metadata(path, backup_path, root)
        _atomic_write(path, json.dumps(new_doc.to_dict(), indent=2) + "\n", root)
        return new_doc


def add_profile_atomic(
    profile: Profile,
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
) -> MetadataDocument:
    def _add(doc: MetadataDocument) -> MetadataDocument:
        new_profiles = list(doc.profiles)
        new_profiles.append(profile)
        return MetadataDocument(schema_version=doc.schema_version, profiles=new_profiles)

    return atomic_update_metadata(path, profile_root, _add, backup_path)


def remove_profile_atomic(
    profile_id: str,
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
    *,
    before_remove: Callable[[Profile], None] | None = None,
) -> MetadataDocument:
    def _remove(doc: MetadataDocument) -> MetadataDocument:
        if before_remove is not None:
            current = next((p for p in doc.profiles if p.id == profile_id), None)
            if current is None:
                raise ProfileChangedError("Selected profile no longer exists.")
            before_remove(current)
        new_profiles = [p for p in doc.profiles if p.id != profile_id]
        return MetadataDocument(schema_version=doc.schema_version, profiles=new_profiles)

    return atomic_update_metadata(path, profile_root, _remove, backup_path)


def _mutate_profile_atomic(
    profile_id: str,
    mutate: Callable[[Profile], Profile],
    path: str | Path,
    profile_root: str | Path,
    backup_path: str | Path | None = None,
    *,
    expected: ProfileIdentity | None = None,
) -> MetadataDocument:
    def _apply(doc: MetadataDocument) -> MetadataDocument:
        if expected is not None and not any(
            p.id == profile_id and p.identity == expected for p in doc.profiles
        ):
            raise ProfileChangedError("Selected profile changed or was removed. Select it again.")
        new_profiles = [mutate(p) if p.id == profile_id else p for p in doc.profiles]
        return MetadataDocument(schema_version=doc.schema_version, profiles=new_profiles)

    return atomic_update_metadata(path, profile_root, _apply, backup_path)


def rename_profile_atomic(
    profile_id: str,
    new_name: str,
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
    *,
    expected: ProfileIdentity | None = None,
) -> MetadataDocument:
    return _mutate_profile_atomic(
        profile_id, lambda p: replace(p, name=new_name), path, profile_root, backup_path, expected=expected
    )


def mark_launched_atomic(
    profile_id: str,
    launched_at: str,
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
    *,
    expected: ProfileIdentity | None = None,
) -> MetadataDocument:
    return _mutate_profile_atomic(
        profile_id,
        lambda p: replace(p, last_launched_at=launched_at),
        path,
        profile_root,
        backup_path,
        expected=expected,
    )


def set_engine_atomic(
    profile_id: str,
    engine: str | None,
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
    *,
    expected: ProfileIdentity | None = None,
) -> MetadataDocument:
    return _mutate_profile_atomic(
        profile_id,
        lambda p: validate_launch_change(p, replace(p, engine=engine)),
        path,
        profile_root,
        backup_path,
        expected=expected,
    )


def set_tags_atomic(
    profile_id: str,
    tags: list[str],
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
    *,
    expected: ProfileIdentity | None = None,
    expected_tags: tuple[str, ...] | None = None,
) -> MetadataDocument:
    def update(profile: Profile) -> Profile:
        if expected_tags is not None and tuple(profile.tags) != expected_tags:
            raise ProfileTagsConflictError("Profile tags changed since they were loaded.")
        return replace(profile, tags=tags)

    return _mutate_profile_atomic(profile_id, update, path, profile_root, backup_path, expected=expected)


def set_launch_config_atomic(
    profile_id: str,
    launch_config: LaunchConfig | None,
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
) -> MetadataDocument:
    return update_launch_config_atomic(profile_id, lambda _: launch_config, path, profile_root, backup_path)


def update_launch_config_atomic(
    profile_id: str,
    update: Callable[[Profile], LaunchConfig | None],
    path: str | Path = "profiles.json",
    profile_root: str | Path = "profiles",
    backup_path: str | Path | None = None,
) -> MetadataDocument:
    return _mutate_profile_atomic(
        profile_id,
        lambda profile: validate_launch_change(profile, replace(profile, launch_config=update(profile))),
        path,
        profile_root,
        backup_path,
    )
