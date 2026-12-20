from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .engine import resolve_engine_strict
from .validation import (
    CHROMIUM_FLAGS,
    ValidationError,
    normalize_browser_choice,
    validate_browser,
    validate_locale,
    validate_manual_settings,
    validate_proxy,
    validate_time_zone,
    validate_url,
    validate_user_agent,
)

if TYPE_CHECKING:
    from .models import Profile
    from .profile_manager import ProfileManager


class LaunchPlanError(ValueError):
    category = "invalid_input"

    def __init__(self, message: str, *, setting: str = "") -> None:
        super().__init__(message)
        self.setting = setting


@dataclass(frozen=True)
class LaunchPlan:
    engine: str
    tabs: int
    urls: tuple[str, ...] = field(repr=False)
    browser: str | None
    window_width: int | None
    window_height: int | None
    proxy: str | None = field(default=None, repr=False)
    user_agent: str | None = field(default=None, repr=False)
    locale: str | None = None
    timezone: str | None = None


def resolve_launch_engine(engine: str | None, profile: Any) -> str:

    try:
        return resolve_engine_strict(engine, profile)
    except ValueError as exc:
        raise LaunchPlanError(str(exc)) from exc


def preview_tabs(profile: Profile, tabs: int | None = None) -> int:
    count = resolve_launch_tabs(profile, tabs)
    return 1 if count is None else count


def resolve_launch_tabs(profile: Any, tabs: int | None) -> int | None:

    if tabs is not None:
        return tabs
    cfg = getattr(profile, "launch_config", None)
    if cfg is not None and cfg.default_tabs is not None:
        default_tabs = cfg.default_tabs
        if isinstance(default_tabs, int) and default_tabs >= 1:
            return default_tabs
    return None


def _resolve_identity_field(flag_value: str | None, preset_value: str | None) -> str | None:

    if flag_value == "":
        return None
    if flag_value is not None and flag_value.strip():
        return flag_value.strip()
    return preset_value


def build_launch_plan(
    profile: Any,
    *,
    engine: str | None = None,
    tabs: int | None = None,
    urls: list[str] | None = None,
    browser: str | None = None,
    proxy: str | None = None,
    user_agent: str | None = None,
    locale: str | None = None,
    timezone: str | None = None,
) -> LaunchPlan:

    cfg = getattr(profile, "launch_config", None)
    active_engine = resolve_launch_engine(engine, profile)

    if tabs is None:
        raise LaunchPlanError(
            "tab count is required; use --tabs or set default-tabs in the launch preset", setting="tabs"
        )
    if tabs < 1:
        raise LaunchPlanError("tab count must be at least 1", setting="tabs")

    target_urls = list(urls) if urls else list(cfg.start_urls if cfg and cfg.start_urls else [])
    target_urls = [item.strip() for item in target_urls]
    try:
        for target_url in target_urls:
            validate_url(target_url)
        if len(target_urls) > tabs:
            raise LaunchPlanError(
                "number of start URLs cannot exceed the requested tab count", setting="start_urls"
            )
    except ValidationError as exc:
        raise LaunchPlanError(str(exc)) from exc

    target_browser = browser if browser is not None else (cfg.browser if cfg else None)
    if target_browser is not None:
        target_browser = normalize_browser_choice(target_browser)
        try:
            validate_browser(target_browser, active_engine, require_executable=True)
        except ValidationError as exc:
            raise LaunchPlanError(str(exc), setting="browser") from exc

    target_proxy = _resolve_identity_field(proxy, cfg.proxy if cfg else None)
    target_user_agent = _resolve_identity_field(user_agent, cfg.user_agent if cfg else None)
    target_locale = _resolve_identity_field(locale, cfg.locale if cfg else None)
    target_timezone = _resolve_identity_field(timezone, cfg.timezone if cfg else None)
    try:
        validate_proxy(target_proxy)
        validate_user_agent(target_user_agent)
        validate_locale(target_locale)
        validate_time_zone(target_timezone)
    except ValidationError as exc:
        raise LaunchPlanError(str(exc)) from exc

    if not Path(profile.data_dir).is_dir():
        raise LaunchPlanError("profile data directory is missing")

    try:
        validate_manual_settings(
            active_engine, target_proxy, target_user_agent, target_locale, target_timezone
        )
    except ValidationError as exc:
        raise LaunchPlanError(str(exc), setting="manual") from exc
    return LaunchPlan(
        engine=active_engine,
        tabs=tabs,
        urls=tuple(target_urls),
        browser=target_browser,
        window_width=cfg.window_width if cfg else None,
        window_height=cfg.window_height if cfg else None,
        proxy=target_proxy,
        user_agent=target_user_agent,
        locale=target_locale,
        timezone=target_timezone,
    )


def direct_launch_options(plan: LaunchPlan, extra_args: list[str] | None = None) -> dict[str, Any]:

    options: dict[str, Any] = {}
    identity_args: list[str] = []
    if plan.browser is not None:
        browser_path = Path(plan.browser).expanduser()
        if browser_path.is_absolute():
            options["executable_path"] = browser_path
        else:
            options["browser"] = plan.browser
    if plan.urls:
        options["start_urls"] = list(plan.urls)
    if plan.window_width is not None and plan.window_height is not None:
        options["window_width"] = plan.window_width
        options["window_height"] = plan.window_height
    if plan.engine == "manual":
        if extra_args or any((plan.proxy, plan.user_agent, plan.locale, plan.timezone)):
            raise LaunchPlanError("Manual does not accept custom flags or identity overrides")
        options["manual"] = True
        return options
    if extra_args:
        if len(set(extra_args)) != len(extra_args) or not set(extra_args).issubset(CHROMIUM_FLAGS):
            raise LaunchPlanError("Unsupported or duplicate Chromium flag. Use the supported TUI choices.")
        if plan.window_width and "--start-maximized" in extra_args:
            raise LaunchPlanError("Maximized conflicts with preset window dimensions")
    if plan.proxy is not None:
        if "@" in plan.proxy:
            raise LaunchPlanError(
                "direct engine does not support proxy credentials; use the playwright engine"
            )
        options["proxy_server"] = plan.proxy
        identity_args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
    if plan.user_agent is not None:
        identity_args.append(f"--user-agent={plan.user_agent}")
    if plan.locale is not None:
        identity_args.append(f"--lang={plan.locale}")
        identity_args.append(f"--accept-lang={plan.locale}")
    if identity_args:
        options["extra_args"] = identity_args + list(extra_args or [])
    elif extra_args:
        options["extra_args"] = list(extra_args)
    return options


def controller_launch_options(plan: LaunchPlan) -> dict[str, Any]:

    options: dict[str, Any] = {}
    if plan.browser is not None:
        options["browser_channel"] = plan.browser
    if plan.urls:
        options["start_urls"] = list(plan.urls)
    if plan.window_width is not None and plan.window_height is not None:
        options["window_width"] = plan.window_width
        options["window_height"] = plan.window_height
    if plan.proxy is not None:
        options["proxy"] = plan.proxy
    if plan.user_agent is not None:
        options["user_agent"] = plan.user_agent
    if plan.locale is not None:
        options["locale"] = plan.locale
    if plan.timezone is not None:
        options["timezone"] = plan.timezone
    return options


def launch_warnings(plan: LaunchPlan) -> list[str]:
    if plan.engine == "direct" and plan.timezone:
        return ["Direct uses the system timezone. The timezone preset is not applied."]
    return []


def execute_launch(
    profile: Profile,
    plan: LaunchPlan,
    runtime: Path,
    *,
    start_direct: Callable[..., Any],
    start_playwright: Callable[..., Any],
    headless: bool = False,
    wait_timeout: float | None = None,
    flags: list[str] | None = None,
) -> Any:
    """Single dispatch point for CLI, TUI, batches and MCP."""
    if headless and plan.engine != "playwright":
        raise LaunchPlanError("--headless requires the Playwright engine")
    if plan.browser and Path(plan.browser).is_absolute():
        from .browser_detection import executable_candidate

        if executable_candidate(Path(plan.browser)) is False:
            raise LaunchPlanError("Configured browser is not an executable file", setting="browser")
    if plan.engine in ("direct", "manual"):
        return start_direct(
            profile.data_dir, plan.tabs, runtime_dir=runtime, **direct_launch_options(plan, flags)
        )
    if plan.engine != "playwright":
        raise LaunchPlanError("Unsupported engine")
    options = controller_launch_options(plan)
    if wait_timeout is not None:
        options["startup_timeout"] = wait_timeout
    if headless or wait_timeout is not None:
        options["headless"] = headless
    return start_playwright(profile.data_dir, plan.tabs, runtime_dir=runtime, **options)


def launch_batch_profile(
    manager: ProfileManager,
    profile: Profile,
    plan: LaunchPlan,
    *,
    runtime_dir: Callable[[Profile], Path],
    start_direct: Callable[..., Any],
    start_playwright: Callable[..., Any],
    headless: bool = False,
    wait_timeout: float = 30.0,
) -> bool:
    from .profile_manager import AmbiguousProfileError, ProfileNotFoundError
    from .storage import StorageError

    execute_launch(
        profile,
        plan,
        runtime_dir(profile),
        start_direct=start_direct,
        start_playwright=start_playwright,
        headless=headless,
        wait_timeout=wait_timeout,
    )
    try:
        manager.mark_launched(profile.id, exact=True, expected=profile.identity)
    except (ProfileNotFoundError, AmbiguousProfileError, StorageError, OSError, ValueError):
        return False
    return True


def identity_preset_kwargs(profile: Profile) -> dict[str, Any]:

    cfg = getattr(profile, "launch_config", None)
    kwargs: dict[str, Any] = {}
    if resolve_engine_strict(None, profile) == "playwright":
        kwargs["launch_profile"] = profile
    if cfg is not None:
        if cfg.proxy:
            kwargs["proxy"] = cfg.proxy
        if cfg.user_agent:
            kwargs["user_agent"] = cfg.user_agent
        if cfg.locale:
            kwargs["locale"] = cfg.locale
        if cfg.timezone:
            kwargs["timezone"] = cfg.timezone
    return kwargs
