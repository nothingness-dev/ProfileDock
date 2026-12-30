import os
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from .browser_detection import DIRECT_BROWSER_ALIASES, executable_candidate
from .data_root import DataRootError, _is_link, validate_path_component
from .models import LaunchConfig, Profile


class ValidationError(ValueError):
    """Invalid user input with a stable CLI category set at the raise site."""

    category = "invalid_input"


_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "about"})
_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks5"})
_ALLOWED_PLAYWRIGHT_CHANNELS = frozenset({"chromium", "chrome"})
_ALLOWED_DIRECT_BROWSERS = DIRECT_BROWSER_ALIASES
_LOCALE_RE = re.compile(r"^[a-zA-Z]{2,3}(-[a-zA-Z0-9]{2,8})*$")
MAX_START_URLS = 64


def validate_manual_settings(
    engine: str, proxy: str | None, user_agent: str | None, locale: str | None, timezone: str | None
) -> None:
    if engine != "manual":
        return
    conflicts = [
        key
        for key, value in (
            ("proxy", proxy),
            ("user-agent", user_agent),
            ("locale", locale),
            ("timezone", timezone),
        )
        if value
    ]
    if conflicts:
        raise ValidationError(
            "Manual uses native browser settings. Explicitly clear "
            + ", ".join(conflicts)
            + " before switching or use a compatible engine."
        )


def validate_launch_change(previous: Profile, target: Profile) -> Profile:
    """Check under the metadata lock. Allow incremental removal of legacy conflicts."""
    from .engine import resolve_engine_strict

    cfg = target.launch_config
    if cfg and resolve_engine_strict(None, target) == "manual":
        old = previous.launch_config
        fields = ("proxy", "user_agent", "locale", "timezone")
        if old and resolve_engine_strict(None, previous) == "manual":
            before = {(key, getattr(old, key)) for key in fields if getattr(old, key)}
            after = {(key, getattr(cfg, key)) for key in fields if getattr(cfg, key)}
            if after < before:
                return target
        validate_manual_settings("manual", cfg.proxy, cfg.user_agent, cfg.locale, cfg.timezone)
    return target


def normalize_browser_choice(value: str) -> str:
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        raise ValidationError("invalid browser path")
    clean = value.strip()
    if clean.lower() in _ALLOWED_DIRECT_BROWSERS | _ALLOWED_PLAYWRIGHT_CHANNELS:
        return clean.lower()
    try:
        candidate = Path(clean).expanduser()
        return str(candidate.resolve()) if candidate.is_file() else clean
    except (OSError, RuntimeError, ValueError):
        raise ValidationError("invalid browser path") from None


def _parse_url(url: str, *, stored: bool = False) -> None:
    if not isinstance(url, str) or not url.strip():
        raise ValidationError("URL must be a non-empty string")
    clean = url.strip()
    if len(clean) > 8192 or any(ord(c) < 32 or ord(c) == 127 for c in (clean if stored else url)):
        raise ValidationError("URL contains invalid characters or is too long")
    if clean.lower().startswith("about:"):
        return
    try:
        parsed = urlparse(clean)
    except ValueError:
        raise ValidationError("invalid URL format") from None
    if parsed.scheme not in _ALLOWED_URL_SCHEMES:
        raise ValidationError(f"invalid URL scheme '{parsed.scheme}' (allowed: http, https, about)")
    if not parsed.netloc:
        raise ValidationError("invalid URL format")
    # Keep older presets inspectable for explicit repair. Launch always checks the authority.
    if stored:
        return
    authority = parsed.netloc
    host_port = authority.rsplit("@", 1)[-1]
    try:
        host = parsed.hostname
        _ = parsed.port  # Access validates the numeric syntax and range.
        if not host or host_port.endswith(":") or "\\" in authority or any(c.isspace() for c in authority):
            raise ValueError
        if authority.count("@") > 1 or re.search(r"%(?![0-9A-Fa-f]{2})", authority):
            raise ValueError
        if "[" in authority or "]" in authority:
            if not re.fullmatch(r"\[[^\[\]]+\](?::[0-9]+)?", host_port) or ":" not in host:
                raise ValueError
        else:
            ascii_host = host.encode("idna").decode("ascii")
            if re.search(r"[^a-zA-Z0-9._-]", ascii_host) or len(ascii_host.rstrip(".")) > 253:
                raise ValueError
    except ValueError:
        raise ValidationError("invalid URL host or port") from None


def validate_url(url: str) -> None:
    _parse_url(url)


def retains_only_saved_urls(urls: list[str], saved: list[str]) -> bool:
    """Allow deletion without duplicating, changing or reordering surviving legacy entries."""
    remaining = iter(saved)
    return all(url in remaining for url in urls)


def validate_start_urls(urls: list[str], tabs: int | None = None, *, stored: bool = False) -> None:
    if not isinstance(urls, list):
        raise ValidationError("start_urls must be a list of strings")
    if len(urls) > MAX_START_URLS:
        raise ValidationError(f"start_urls cannot contain more than {MAX_START_URLS} URLs")
    if tabs is not None and len(urls) > tabs:
        raise ValidationError("number of start URLs cannot exceed the requested tab count")
    for url in urls:
        _parse_url(url, stored=stored)


def validate_cookie_url_filter(url: str) -> None:

    validate_url(url)


def validate_proxy(proxy: str | None) -> None:

    if proxy is None:
        return
    if not isinstance(proxy, str) or not proxy.strip():
        raise ValidationError("proxy must be a non-empty string or null")
    clean = proxy.strip()
    if len(clean) > 512 or any(ord(character) < 32 for character in clean):
        raise ValidationError("proxy contains invalid characters or is too long")
    parsed = urlparse(clean)
    scheme = parsed.scheme.lower()
    if not scheme:
        raise ValidationError("proxy must include a scheme (http, https, or socks5)")
    if scheme not in _ALLOWED_PROXY_SCHEMES:
        raise ValidationError(f"unsupported proxy scheme '{scheme}' (allowed: http, https, socks5)")
    if scheme == "socks5" and (parsed.username or parsed.password):
        raise ValidationError(
            "socks5 proxy credentials are not supported by Chromium; "
            "use a credentialess socks5 URL or an http/https proxy"
        )

    try:
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ValidationError("proxy has an invalid host or port") from exc
    if hostname is None or not hostname.strip():
        raise ValidationError("proxy is missing a host")
    if any(character.isspace() for character in hostname):
        raise ValidationError("proxy host contains whitespace")
    if any(character in hostname for character in ("/", "?", "#", "@")):
        raise ValidationError("proxy host contains invalid characters")
    if port is not None and not (1 <= port <= 65535):
        raise ValidationError("proxy port out of range")


def validate_user_agent(user_agent: str | None) -> None:
    if user_agent is None:
        return
    if not isinstance(user_agent, str) or not user_agent.strip():
        raise ValidationError("user agent must be a non-empty string or null")
    if len(user_agent) > 512 or any(ord(character) < 32 for character in user_agent):
        raise ValidationError("user agent contains invalid characters or is too long")


def validate_locale(locale: str | None) -> None:
    if locale is None:
        return
    if not isinstance(locale, str) or not locale.strip():
        raise ValidationError("locale must be a non-empty string or null")
    clean = locale.strip()
    if len(clean) > 35 or not _LOCALE_RE.match(clean):
        raise ValidationError(f"invalid locale '{clean}' (expected forms like 'en' or 'en-GB')")


def validate_time_zone(time_zone: str | None) -> None:
    if time_zone is None:
        return
    if not isinstance(time_zone, str) or not time_zone.strip():
        raise ValidationError("timezone must be a non-empty string or null")
    clean = time_zone.strip()
    if len(clean) > 64 or any(ord(character) < 32 for character in clean):
        raise ValidationError("timezone contains invalid characters or is too long")
    if clean.lower() == "host":
        raise ValidationError("timezone 'host' is not a valid IANA timezone")
    try:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        ZoneInfo(clean)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValidationError(f"timezone '{clean}' is not a valid IANA timezone") from None


def validate_browser(
    browser: str, engine: str, require_executable: bool = False, *, require_file: bool = False
) -> None:
    if not isinstance(browser, str) or any(ord(c) < 32 for c in browser):
        raise ValidationError("invalid browser path")
    clean_browser = browser.strip()
    if not clean_browser:
        raise ValidationError("browser must be a non-empty channel, alias, or executable path")
    normalized = clean_browser.lower()
    try:
        candidate = Path(clean_browser).expanduser()
    except RuntimeError:
        raise ValidationError("invalid browser path") from None
    if candidate.is_absolute():
        if (require_file or require_executable) and not candidate.is_file():
            raise ValidationError("browser executable does not exist or is not a file")
        if require_executable and executable_candidate(candidate) is False:
            raise ValidationError("invalid browser executable; check format and permissions")
        return
    if engine in ("direct", "manual") and normalized not in _ALLOWED_DIRECT_BROWSERS:
        raise ValidationError("unsupported direct browser alias")
    if engine == "playwright" and normalized not in _ALLOWED_PLAYWRIGHT_CHANNELS:
        raise ValidationError("unsupported Playwright browser channel")


ENGINE_OPTIONS = ("direct", "playwright", "manual")
VALID_ENGINES = frozenset(ENGINE_OPTIONS)
CHROMIUM_FLAGS = ("--incognito", "--disable-gpu", "--start-maximized", "--mute-audio", "--disable-extensions")


def validate_engine(engine: str | None) -> str | None:
    if engine is not None and engine not in VALID_ENGINES:
        raise ValueError(f"invalid engine '{engine}', must be 'direct', 'playwright' or 'manual'")
    return engine


def validate_tags(tags: list[str]) -> list[str]:
    if not isinstance(tags, list):
        raise ValidationError("tags must be a list")
    cleaned: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        if not isinstance(tag, str):
            raise ValidationError("tags must be strings")
        normalized = tag.strip()
        if not normalized or re.search(r"\s", normalized):
            raise ValidationError(f"unsafe tag: {tag!r} (tags must be non-empty, no spaces)")
        if normalized in seen:
            continue
        seen.add(normalized)
        cleaned.append(normalized)
    return cleaned


def validate_stored_tags(tags: list[str]) -> None:
    """Reject lossy imports without including tag values in diagnostics."""
    try:
        cleaned = validate_tags(tags)
        for tag in cleaned:
            tag.encode("utf-8")
    except (ValidationError, UnicodeEncodeError):
        raise ValidationError("invalid profile tags") from None
    if cleaned != tags:
        raise ValidationError("noncanonical profile tags")


def validate_launch_config(
    config: LaunchConfig,
    profile_engine: str | None = None,
    require_browser_executable: bool = False,
    *,
    stored: bool = False,
    previous: LaunchConfig | None = None,
) -> None:
    effective_engine = config.engine or profile_engine or "direct"

    if config.engine is not None and config.engine not in VALID_ENGINES:
        raise ValidationError(f"invalid engine '{config.engine}', must be 'direct', 'playwright' or 'manual'")

    if config.default_tabs is not None and config.default_tabs < 1:
        raise ValidationError("default_tabs must be at least 1")

    retained = previous is not None and retains_only_saved_urls(config.start_urls, previous.start_urls)
    validate_start_urls(config.start_urls, stored=stored or retained)

    if config.browser is not None:
        validate_browser(config.browser, effective_engine, require_browser_executable)

    if config.window_width is not None and config.window_width < 100:
        raise ValidationError("window_width must be at least 100")

    if config.window_height is not None and config.window_height < 100:
        raise ValidationError("window_height must be at least 100")

    if (config.window_width is None) != (config.window_height is None):
        raise ValidationError("both window_width and window_height must be specified together")


def validate_timestamp(timestamp_str: str, field_name: str) -> None:
    try:
        value = datetime.fromisoformat(timestamp_str)
    except (ValueError, TypeError) as exc:
        raise ValidationError(f"{field_name} must be a valid ISO-8601 timestamp: {exc}") from exc
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(f"{field_name} must include a timezone offset")


def capture_stem(profile: Profile) -> str:
    """Keep portable display names, using the validated ID for unsafe filenames."""
    from .redaction import terminal_text

    name = profile.name
    if (
        name in {".", ".."}
        or name.startswith(("-", "~"))
        or any(c in '<>:"/\\|?*' for c in name)
        or terminal_text(name) != name
        or len(name.encode("utf-8", "replace")) > 220
        or re.fullmatch(r"con|prn|aux|nul|(?:com|lpt)[1-9]", name.split(".")[0].rstrip(), re.I)
    ):
        return validate_path_component(profile.id)
    return name


def profile_name_key(name: str) -> str:
    """Portable uniqueness key. Selectors still use the original display name."""
    return unicodedata.normalize("NFC", name.strip().casefold())


def validate_name_changes(old: dict[str, str], profiles: list[Profile]) -> None:
    changed = {p.id for p in profiles if old.get(p.id) != p.name}
    if not changed:
        return
    seen: dict[str, str] = {}
    for p in profiles:
        if p.id in changed and any(unicodedata.category(c) == "Cc" for c in p.name):
            raise ValidationError("profile name contains control characters")
        key = profile_name_key(p.name)
        if key in seen and (p.id in changed or seen[key] in changed):
            raise ValidationError("duplicate profile name; choose another name or rename by exact ID")
        seen[key] = p.id


def validate_required_fields(profile: Profile) -> None:
    if not profile.id or not profile.id.strip():
        raise ValidationError("profile id must not be empty")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", profile.id) is None:
        raise ValidationError("profile id contains unsafe characters")
    try:
        validate_path_component(profile.id, "profile id")
    except DataRootError:
        raise ValidationError("profile id contains unsafe characters or a reserved device name") from None
    if not profile.name or not profile.name.strip():
        raise ValidationError("profile name must not be empty")
    if not profile.created_at or not profile.created_at.strip():
        raise ValidationError("profile created_at must not be empty")
    if not profile.data_dir or not profile.data_dir.strip():
        raise ValidationError("profile data_dir must not be empty")
    validate_timestamp(profile.created_at, "created_at")
    if profile.last_launched_at:
        validate_timestamp(profile.last_launched_at, "last_launched_at")
    if profile.engine is not None and profile.engine not in VALID_ENGINES:
        raise ValidationError(
            f"invalid engine '{profile.engine}', must be 'direct', 'playwright' or 'manual'"
        )
    validate_tags(profile.tags)
    if profile.launch_config is not None:
        validate_launch_config(profile.launch_config, profile.engine, stored=True)


def validate_duplicate_ids(profiles: list[Profile]) -> None:
    seen_ids: set[str] = set()
    for profile in profiles:
        if profile.id.casefold() in seen_ids:
            raise ValidationError(f"duplicate profile id: {profile.id}")
        seen_ids.add(profile.id.casefold())


def validate_duplicate_directories(profiles: list[Profile]) -> None:
    seen_dirs: set[str] = set()
    for profile in profiles:
        normalized = os.path.normcase(str(Path(profile.data_dir).resolve()))
        if normalized in seen_dirs:
            raise ValidationError(f"duplicate data directory: {profile.data_dir}")
        seen_dirs.add(normalized)


def validate_path_safety(data_dir: str, profile_root: Path) -> None:
    data_path = Path(data_dir)
    try:
        resolved = data_path.resolve()
    except (OSError, ValueError) as exc:
        raise ValidationError(f"cannot resolve data directory path: {data_dir}: {exc}") from exc
    try:
        resolved.relative_to(profile_root.resolve())
    except ValueError as exc:
        raise ValidationError(
            f"data directory must be under profile root ({profile_root}): {data_dir}"
        ) from exc
    root_absolute = profile_root.absolute()
    path_absolute = data_path.absolute()
    try:
        relative = path_absolute.relative_to(root_absolute)
    except ValueError as exc:
        raise ValidationError(
            f"data directory must be under profile root ({profile_root}): {data_dir}"
        ) from exc
    current = root_absolute
    for part in relative.parts:
        current = current / part
        if _is_link(current):
            raise ValidationError(f"path contains symlink at {current}: {data_dir}")


def validate_metadata_document(profiles: list[Profile], profile_root: Path) -> None:
    for profile in profiles:
        validate_required_fields(profile)
    validate_duplicate_ids(profiles)
    validate_duplicate_directories(profiles)
    for profile in profiles:
        validate_path_safety(profile.data_dir, profile_root)
        expected = (profile_root / profile.id / "browser-data").resolve()
        if Path(profile.data_dir).resolve() != expected:
            raise ValidationError(
                f"profile data directory must match profiles/<id>/browser-data: {profile.data_dir}"
            )
