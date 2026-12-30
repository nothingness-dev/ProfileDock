"""Presentation-only filters. Never apply these to stored profiles or explicit exports."""

import re
import unicodedata
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote_plus, urlsplit

_MASK = "[redacted]"
_FIELD = re.compile(
    r"(?:^|[_-])(?:token|secret|password|passwd|passphrase|auth|authorization|cookies?|cookie[_-]value|"
    r"key|apikey|session[_-]?id|credentials?|signature)$",
    re.I,
)
_USERINFO = re.compile(r"//([^/?#@:\s]*)(:[^/?#\r\n]*)?@")
_URL = re.compile(r"""(?:(?:https?|socks[45]h?|ftp):)?//[^\s"]+""", re.I)
_HEADER = re.compile(r"\b((?:proxy-)?authorization|(?:set-)?cookie)\s*[:=]\s*[^\r\n]+", re.I)
_ASSIGNMENT = re.compile(r"""(?<![\w-])([\w-]+)["']?\s*[:=]\s*|--(passphrase|token|password)\s+""", re.I)
_VALUE = re.compile(r""""(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|[^&\s,}]+""")
_ARGV_SECRET = re.compile(
    r"""(["']--(?:passphrase|token|password)["']\s*,\s*)""" + "(?:" + _VALUE.pattern + ")", re.I
)
_ARGV_EQUALS = re.compile(
    r"""(?:"--(?:passphrase|token|password)=(?:[^"\\]|\\.)*"|'--(?:passphrase|token|password)=(?:[^'\\]|\\.)*')""",
    re.I,
)
_CLI_SECRET = re.compile(
    r"""(?<!\S)(--(?:passphrase|token|password)(?:=|\s+))(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\S+)""",
    re.I,
)
_BEARER = re.compile(r"\bBearer\s+[^\s,'\"}]+", re.I)


def terminal_text(value: str) -> str:
    """Escape terminal controls without normalizing identifiers or Persian joiners."""
    return "".join(
        f"\\u{ord(c):04x}"
        if unicodedata.category(c) in {"Cc", "Zl", "Zp"}
        or c in "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
        else c
        for c in value
    )


def _sensitive(name: str) -> bool:
    return bool(_FIELD.search(re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name)))


def display_url(url: str) -> str:
    """Preserve ordinary preset query strings exactly, including their encoding."""
    if not isinstance(url, str):
        return "[url]"
    if url.lstrip().lower().startswith(("data:", "javascript:")):
        return "[url]"
    base, fragment, _ = url.partition("#")
    base, sep, query = base.partition("?")
    try:
        authority = urlsplit(base).netloc
    except ValueError:
        return "[url]"
    if "@" in authority:
        base = base.replace(authority, authority.rsplit("@", 1)[1], 1)
    for part in re.split("[&;]", query):
        name = unquote_plus(part.partition("=")[0]).strip()
        if _sensitive(name) or name.lower() in {"code", "sig"}:
            query = _MASK
            break
    return base + sep + query + (fragment + _MASK if fragment else "")


def sanitize_url(url: str) -> str:
    if not isinstance(url, str) or not url.strip():
        return ""
    clean = url.strip().split("?", 1)[0].split("#", 1)[0]
    try:
        parsed = urlsplit(clean)
        if not parsed.netloc:
            return clean if not parsed.scheme or clean == "about:blank" else "[url]"
        host = parsed.hostname
        if not host:
            return "[url]"
        if ":" in host:
            host = f"[{host}]"
        result = f"{parsed.scheme}://{host}" if parsed.scheme else f"//{host}"
        if parsed.port:
            result += f":{parsed.port}"
        first, more, _ = parsed.path.strip("/").partition("/")
        if first:
            result += "/" + first.partition(";")[0] + ("/..." if more else "")
        return result
    except ValueError:
        return "[url]"


def redact_sensitive_data(message: str, secrets: list[str] | None = None) -> str:
    text = str(message)
    for secret in sorted(filter(None, secrets or []), key=len, reverse=True):
        text = text.replace(secret, _MASK)
    # CalledProcessError renders argv as a Python list, including quoted values.
    text = _ARGV_EQUALS.sub(lambda m: m[0].partition("=")[0] + "=" + _MASK + m[0][0], text)
    text = _ARGV_SECRET.sub(lambda m: m[1] + _MASK, text)
    text = _CLI_SECRET.sub(lambda m: m[1] + _MASK, text)
    text = _HEADER.sub(r"\1: [redacted]", text)
    text = _USERINFO.sub(lambda m: "//" + (m[1] + ":" if m[2] else "") + "***@", text)
    text = _URL.sub(lambda m: m[0].partition("?")[0].partition("#")[0], text)
    text = _BEARER.sub("Bearer [redacted]", text)

    # Match the value only after identifying a sensitive key. A label such as
    # "error:" must not consume the next assignment or a quoted JSON field.
    parts: list[str] = []
    offset = 0
    for match in _ASSIGNMENT.finditer(text):
        if match.start() < offset or not _sensitive(match[1] or match[2]):
            continue
        value = _VALUE.match(text, match.end())
        if value:
            parts.extend((text[offset : value.start()], _MASK))
            offset = value.end()
    return "".join([*parts, text[offset:]])


def redact_record(record: dict[str, Any], secrets: list[str] | None = None) -> dict[str, Any]:
    """Copy JSON-like diagnostics with a depth and work bound, including cyclic inputs."""
    remaining = 4096

    def clean(value: object, key: str, depth: int) -> Any:
        nonlocal remaining
        remaining -= 1
        if depth > 16 or _sensitive(key):
            return _MASK
        if isinstance(value, str):
            if key.lower().endswith(("url", "urls")):
                value = sanitize_url(value)
            return redact_sensitive_data(value, secrets)
        if isinstance(value, Mapping):
            result = {}
            for name, child in value.items():
                if remaining <= 0:
                    break
                if isinstance(name, str):
                    result[redact_sensitive_data(name, secrets)] = clean(child, name, depth + 1)
            return result
        if isinstance(value, (list, tuple)):
            items = []
            for item in value:
                if remaining <= 0:
                    break
                items.append(clean(item, key, depth + 1))
            return items
        if value is None or isinstance(value, (bool, float, int)):
            return value
        return _MASK

    output: dict[str, Any] = {}
    for key, value in record.items():
        if remaining <= 0:
            break
        output[key] = clean(value, key, 0)
    return output
