from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

METADATA_SCHEMA_VERSION = 2
SUPPORTED_METADATA_SCHEMA_VERSIONS = frozenset({1, 2})
LAUNCH_CONFIG_SCHEMA_VERSION = 2


_LAUNCH_CONFIG_FIELDS = frozenset(
    {
        "schema_version",
        "default_tabs",
        "start_urls",
        "engine",
        "browser",
        "window_width",
        "window_height",
        "proxy",
        "user_agent",
        "locale",
        "timezone",
    }
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def migrate_launch_config(value: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("launch config must be a JSON object")
    migrated = dict(value)
    if "schema_version" not in migrated:
        migrated = {
            "schema_version": LAUNCH_CONFIG_SCHEMA_VERSION,
            "default_tabs": migrated.get("default_tabs"),
            "start_urls": migrated.get("start_urls", []),
            "engine": migrated.get("engine"),
            "browser": migrated.get("browser"),
            "window_width": migrated.get("window_width"),
            "window_height": migrated.get("window_height"),
            "proxy": None,
            "user_agent": None,
            "locale": None,
            "timezone": None,
        }
    version = migrated.get("schema_version")
    if type(version) is not int or version < 1 or version > LAUNCH_CONFIG_SCHEMA_VERSION:
        raise ValueError(f"unsupported launch config schema version: {version}")
    if version < LAUNCH_CONFIG_SCHEMA_VERSION:
        for field_name in ("proxy", "user_agent", "locale", "timezone"):
            migrated.setdefault(field_name, None)
        migrated["schema_version"] = LAUNCH_CONFIG_SCHEMA_VERSION
    LaunchConfig.from_dict(migrated)
    return migrated


def migrate_metadata_value(value: Any) -> dict[str, Any]:
    if isinstance(value, list):
        value = {"schema_version": 1, "profiles": value}
    if not isinstance(value, dict):
        raise ValueError("metadata must be a JSON object or legacy profile list")
    version = value.get("schema_version")
    if type(version) is not int or version not in SUPPORTED_METADATA_SCHEMA_VERSIONS:
        raise ValueError(f"unsupported metadata schema version: {version}")
    if set(value) != {"schema_version", "profiles"} or not isinstance(value["profiles"], list):
        raise ValueError("metadata fields must be exactly schema_version and profiles")
    profiles = []
    for raw in value["profiles"]:
        if not isinstance(raw, dict):
            raise ValueError("profile metadata must be a JSON object")
        profile = dict(raw)
        profile.setdefault("last_launched_at", None)
        profile.setdefault("engine", None)
        profile.setdefault("launch_config", None)
        if version == 1:
            profile.setdefault("tags", [])
        elif "tags" not in profile:
            raise ValueError("profile metadata is missing a required field: tags")
        if profile["launch_config"] is not None:
            profile["launch_config"] = migrate_launch_config(profile["launch_config"])
        profiles.append(profile)
    migrated = {"schema_version": METADATA_SCHEMA_VERSION, "profiles": profiles}
    return migrated


@dataclass
class LaunchConfig:
    default_tabs: int | None = None
    start_urls: list[str] = field(default_factory=list, repr=False)
    engine: str | None = None
    browser: str | None = None
    window_width: int | None = None
    window_height: int | None = None
    proxy: str | None = field(default=None, repr=False)
    user_agent: str | None = field(default=None, repr=False)
    locale: str | None = None
    timezone: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": LAUNCH_CONFIG_SCHEMA_VERSION,
            "default_tabs": self.default_tabs,
            "start_urls": list(self.start_urls),
            "engine": self.engine,
            "browser": self.browser,
            "window_width": self.window_width,
            "window_height": self.window_height,
            "proxy": self.proxy,
            "user_agent": self.user_agent,
            "locale": self.locale,
            "timezone": self.timezone,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "LaunchConfig":
        if not isinstance(value, dict):
            raise ValueError("launch config must be a JSON object")
        unknown = set(value) - _LAUNCH_CONFIG_FIELDS
        missing = _LAUNCH_CONFIG_FIELDS - set(value)
        if unknown:
            raise ValueError(f"launch config has unknown fields: {', '.join(sorted(unknown))}")
        if missing:
            raise ValueError(f"launch config is missing fields: {', '.join(sorted(missing))}")
        version = value["schema_version"]
        if type(version) is not int or version != LAUNCH_CONFIG_SCHEMA_VERSION:
            raise ValueError(f"unsupported launch config schema version: {version}")
        default_tabs = value.get("default_tabs")
        if default_tabs is not None and (type(default_tabs) is not int or default_tabs < 1):
            raise ValueError("default_tabs must be a positive integer or null")
        start_urls_raw = value.get("start_urls", [])
        if not isinstance(start_urls_raw, list):
            raise ValueError("start_urls must be a list of strings")
        start_urls = []
        for item in start_urls_raw:
            if not isinstance(item, str):
                raise ValueError("start_urls items must be strings")
            start_urls.append(item.strip())
        engine = value.get("engine")
        if engine is not None and not isinstance(engine, str):
            raise ValueError("engine must be a string or null")
        if engine is not None:
            engine = engine.strip().lower()
        browser = value.get("browser")
        if browser is not None and not isinstance(browser, str):
            raise ValueError("browser must be a string or null")
        if browser is not None:
            browser = browser.strip()
        window_width = value.get("window_width")
        if window_width is not None and (type(window_width) is not int or window_width < 100):
            raise ValueError("window_width must be an integer >= 100 or null")
        window_height = value.get("window_height")
        if window_height is not None and (type(window_height) is not int or window_height < 100):
            raise ValueError("window_height must be an integer >= 100 or null")

        from .validation import validate_locale, validate_proxy, validate_time_zone, validate_user_agent

        proxy = value.get("proxy")
        if proxy is not None:
            if not isinstance(proxy, str):
                raise ValueError("proxy must be a string or null")
            validate_proxy(proxy.strip() or None)
        user_agent = value.get("user_agent")
        if user_agent is not None:
            if not isinstance(user_agent, str):
                raise ValueError("user_agent must be a string or null")
            validate_user_agent(user_agent)
        locale = value.get("locale")
        if locale is not None:
            if not isinstance(locale, str):
                raise ValueError("locale must be a string or null")
            validate_locale(locale)
        timezone_field = value.get("timezone")
        if timezone_field is not None:
            if not isinstance(timezone_field, str):
                raise ValueError("timezone must be a string or null")
            validate_time_zone(timezone_field)
        return cls(
            default_tabs=default_tabs,
            start_urls=start_urls,
            engine=engine,
            browser=browser,
            window_width=window_width,
            window_height=window_height,
            proxy=proxy.strip() if isinstance(proxy, str) else None,
            user_agent=user_agent,
            locale=locale,
            timezone=timezone_field,
        )


@dataclass(frozen=True)
class ProfileIdentity:
    profile_id: str
    created_at: str
    data_dir: str


@dataclass
class Profile:
    id: str
    name: str
    created_at: str
    data_dir: str
    last_launched_at: str | None = None
    engine: str | None = None
    launch_config: LaunchConfig | None = None
    tags: list[str] = field(default_factory=list)

    @property
    def identity(self) -> ProfileIdentity:
        return ProfileIdentity(self.id, self.created_at, self.data_dir)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["tags"] = list(self.tags)
        if self.launch_config is not None:
            data["launch_config"] = self.launch_config.to_dict()
        return data

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "Profile":
        if not isinstance(value, dict):
            raise ValueError("profile metadata must be a JSON object")
        fields = frozenset(
            {
                "id",
                "name",
                "created_at",
                "data_dir",
                "last_launched_at",
                "engine",
                "launch_config",
                "tags",
            }
        )
        unknown = set(value) - fields
        if unknown:
            raise ValueError(f"profile metadata has unknown fields: {', '.join(sorted(unknown))}")
        required = ("id", "name", "created_at", "data_dir", "engine")
        missing = [key for key in required if key not in value]
        if missing:
            raise ValueError(f"profile metadata is missing a required field: {', '.join(missing)}")
        for key in ("id", "name", "created_at", "data_dir"):
            if not isinstance(value[key], str):
                raise ValueError(f"profile field {key} must be a string")
        last_launched_at = value.get("last_launched_at")
        if last_launched_at is not None and not isinstance(last_launched_at, str):
            raise ValueError("profile field last_launched_at must be a string or null")
        engine = value.get("engine")
        if engine is not None and not isinstance(engine, str):
            raise ValueError("profile field engine must be a string or null")
        tags_raw = value.get("tags", [])
        if not isinstance(tags_raw, list) or any(not isinstance(t, str) for t in tags_raw):
            raise ValueError("profile field tags must be a list of strings")
        launch_config = None
        if "launch_config" in value and value["launch_config"] is not None:
            launch_config = LaunchConfig.from_dict(value["launch_config"])
        return cls(
            id=value["id"],
            name=value["name"],
            created_at=value["created_at"],
            data_dir=value["data_dir"],
            last_launched_at=last_launched_at,
            engine=engine,
            launch_config=launch_config,
            tags=list(tags_raw),
        )


@dataclass
class MetadataDocument:
    schema_version: int
    profiles: list[Profile] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "profiles": [p.to_dict() for p in self.profiles],
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "MetadataDocument":
        if not isinstance(value, dict):
            raise ValueError("metadata must be a JSON object")
        if set(value) != {"schema_version", "profiles"}:
            raise ValueError("metadata fields must be exactly schema_version and profiles")
        schema_version = value.get("schema_version")
        if type(schema_version) is not int or schema_version not in SUPPORTED_METADATA_SCHEMA_VERSIONS:
            raise ValueError(f"unsupported metadata schema version: {schema_version}")
        if "profiles" not in value:
            raise ValueError("metadata is missing required field: profiles")
        profiles_list = value["profiles"]
        if not isinstance(profiles_list, list):
            raise ValueError("profiles must be a list")
        if schema_version == METADATA_SCHEMA_VERSION and any(
            not isinstance(item, dict) or "tags" not in item for item in profiles_list
        ):
            raise ValueError("profile metadata is missing a required field: tags")
        profiles = [Profile.from_dict(item) for item in profiles_list]
        return cls(schema_version=int(schema_version), profiles=profiles)
