import json
import os
import shutil
import time
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from .data_root import _is_link, ensure_tree_safe, verify_owned_path


def sha256_file(path: Path) -> str:

    digest = sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def replace_with_retry(
    source: Path, target: Path, timeout: float = 2.0, *, before_replace: Callable[[], None] | None = None
) -> None:
    deadline = time.monotonic() + timeout
    poll_interval = 0.005
    while True:
        if before_replace is not None:
            before_replace()
        try:
            source.replace(target)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(poll_interval)
            poll_interval = min(poll_interval * 1.5, 0.05)


def rmtree_with_retry(directory: Path, timeout: float = 5.0) -> None:
    try:
        original = directory.lstat()
    except FileNotFoundError:
        return
    deadline = time.monotonic() + timeout
    poll_interval = 0.02
    while True:
        try:
            if poll_interval > 0.02:
                ensure_tree_safe(directory, directory.parent)
            verify_owned_path(directory, directory.parent, original)
            shutil.rmtree(directory, ignore_errors=False)
            return
        except FileNotFoundError:
            return
        except (PermissionError, OSError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(poll_interval)
            poll_interval = min(poll_interval * 1.5, 0.2)


def write_all(fd: int, payload: bytes) -> None:
    offset = 0
    while offset < len(payload):
        written = os.write(fd, payload[offset:])
        if written < 1:
            raise OSError("write returned no data")
        offset += written


def verify_staging_file(path: Path, identity: os.stat_result) -> None:
    current = path.lstat()
    if (
        not identity.st_ino
        or not os.path.samestat(identity, current)
        or _is_link(path)
        or current.st_nlink != 1
    ):
        raise OSError("private staging file changed")


def cleanup_staging_file(path: Path, identity: os.stat_result | None) -> None:
    if identity is None:
        return
    try:
        verify_staging_file(path, identity)
        path.unlink()
    except FileNotFoundError:
        return
    except OSError:
        raise OSError("Write aborted. Private staging file may remain. Inspect before cleanup.") from None


def write_private_json(path: Path, value: Any) -> None:
    write_private_text(path, json.dumps(value, indent=2) + "\n", kind="JSON")


def _output_snapshot(target: Path) -> tuple[int, int, int, int] | None:
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def write_private_text(path: Path, text: str, *, kind: str = "text") -> None:
    target = path.expanduser().absolute()
    original = _output_snapshot(target)
    if _is_link(target) or (target.exists() and not target.is_file()):
        raise OSError(f"unsafe {kind} output target: {target}")
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    payload = text.encode("utf-8")
    identity = None
    fd: int | None = None
    try:
        fd = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        identity = os.fstat(fd)
        write_all(fd, payload)
        os.fsync(fd)
        os.close(fd)
        fd = None
        verify_staging_file(temporary, identity)
        if _is_link(target) or _output_snapshot(target) != original:
            raise OSError("output target changed while writing")
        replace_with_retry(temporary, target)
        identity = None
    except OSError as exc:
        raise OSError(f"cannot write '{target}': {exc.strerror or exc}") from exc
    finally:
        if fd is not None:
            os.close(fd)
        cleanup_staging_file(temporary, identity)
