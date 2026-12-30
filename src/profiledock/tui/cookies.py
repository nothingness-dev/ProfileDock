from __future__ import annotations

import re
from dataclasses import dataclass
from ipaddress import IPv6Address
from pathlib import Path

from ..models import Profile


def _valid_domain(value: str) -> bool:
    host = value.removeprefix(".")
    if ":" in host:
        try:
            IPv6Address(host[1:-1] if host.startswith("[") and host.endswith("]") else host)
        except ValueError:
            return False
        return "%" not in host
    return len(host) <= 253 and all(
        re.fullmatch(r"\w(?:[\w-]{0,61}\w)?", label) for label in host.removesuffix(".").split(".")
    )


@dataclass(frozen=True)
class CookieScope:
    domains: tuple[str, ...]
    clear: bool
    clear_all: bool

    @classmethod
    def parse(cls, values: dict[str, object]) -> CookieScope:
        raw = str(values.get("domain") or "")
        domains = tuple(part.strip() for part in raw.split(",")) if raw else ()
        if any(not _valid_domain(domain) for domain in domains):
            raise ValueError("Enter comma-separated domains without empty items or URLs.")
        matches = bool(values.get("clear"))
        all_cookies = bool(values.get("clear_all"))
        load = str(values.get("load") or "").strip()
        output = str(values.get("output") or "").strip()
        fmt = str(values.get("format") or "").strip().lower() or "json"
        filters = values.get("session_only") or values.get("redact_values")
        if fmt not in {"json", "netscape"}:
            raise ValueError("Choose json or netscape format.")
        if matches and all_cookies:
            raise ValueError("Choose only one deletion mode.")
        if matches and not domains:
            raise ValueError("Delete matches requires a domain.")
        if all_cookies and domains:
            raise ValueError("Delete all requires a blank domain field.")
        if (matches or all_cookies) and (load or output or filters or fmt != "json"):
            raise ValueError("Remove import and export options before deleting.")
        if load and (output or domains or filters):
            raise ValueError("Remove export options and filters before importing.")
        return cls(domains, matches or all_cookies, all_cookies)


@dataclass(frozen=True)
class CookieDeletion:
    root: Path
    profile_id: str
    name: str
    created_at: str
    data_dir: str
    scope: CookieScope
    runtime: str | None = None

    @classmethod
    def for_profile(
        cls, root: Path, profile: Profile, scope: CookieScope, runtime: str | None = None
    ) -> CookieDeletion:
        return cls(root, profile.id, profile.name, profile.created_at, profile.data_dir, scope, runtime)
