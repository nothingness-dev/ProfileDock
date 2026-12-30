"""Bound the actual bytes read, including when a file grows after opening."""

import json
import os
import stat
from pathlib import Path
from typing import Any

from .data_root import _is_link

METADATA_LIMIT = 64 * 1024 * 1024
STATE_LIMIT = 16 * 1024 * 1024


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate structured field")
    return fields


def parse_document(raw: bytes) -> Any:
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)


def read_document(path: Path, limit: int = METADATA_LIMIT) -> bytes:
    if _is_link(path):
        raise OSError("unsafe structured file link")
    flags = (
        os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise OSError("expected a regular file")
        if before.st_size > limit:
            raise OSError("structured file exceeds size limit")
        data = stream.read(before.st_size + 1)
        if len(data) > limit:
            raise OSError("structured file exceeds size limit")
        after = path.lstat()
        if (
            not os.path.samestat(before, after)
            or before.st_mtime_ns != after.st_mtime_ns
            or len(data) != before.st_size
        ):
            raise OSError("structured file changed during read")
        return data
