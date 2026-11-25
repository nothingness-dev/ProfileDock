import json
from typing import Any

MAX_REQUEST_BYTES = 10 * 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
REQUEST_TOO_LARGE = "request exceeds maximum size"


def encode_request(value: Any, *, max_bytes: int = MAX_REQUEST_BYTES) -> bytes:
    try:
        encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
            "utf-8"
        )
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("request must contain valid UTF-8 JSON") from exc
    if len(encoded) > max_bytes:
        raise ValueError(REQUEST_TOO_LARGE)
    return encoded


def request_line_body(raw: str | bytes) -> bytes:
    encoded = raw.encode("utf-8") if isinstance(raw, str) else raw
    if encoded.endswith(b"\n"):
        return encoded[:-1].removesuffix(b"\r")
    return encoded
