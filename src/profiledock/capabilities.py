"""Engine capabilities and redacted, non-mutating session diagnostics."""

from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path
from typing import Any

from .browser_detection import executable_candidate, system_browser_executable
from .engine import resolve_engine_strict
from .launch_service import LaunchPlan, direct_launch_options, launch_warnings
from .models import Profile
from .process.health import control_health
from .process.manager import get_status
from .process.state import _read_state, state_path
from .validation import VALID_ENGINES

PAGE_FEATURES = (
    "browser_control",
    "page_reading",
    "tab_management",
    "navigation",
    "screenshots",
    "pdf_export",
    "javascript_execution",
    "live_cookie_management",
    "frame_interaction",
)


def supported_features(engine: str) -> dict[str, bool]:
    if not isinstance(engine, str) or engine not in VALID_ENGINES:
        raise ValueError("Invalid browser engine")
    return {
        "lifecycle_management": True,
        "persistent_storage": True,
        "resource_monitoring": True,
        "headless_execution": engine == "playwright",
        **dict.fromkeys(PAGE_FEATURES, engine != "manual"),
    }


def missing_playwright_dependency() -> str | None:
    return next((name for name in ("playwright", "cryptography") if find_spec(name) is None), None)


def _playwright_candidate(browser: str | None, headless: bool) -> bool | None:
    if missing_playwright_dependency():
        return False
    if browser == "chrome":
        return executable_candidate(system_browser_executable("chrome"))
    if browser and Path(browser).is_absolute():
        return executable_candidate(Path(browser))
    if headless and browser is None:
        # The default headless shell can be installed independently of Chromium.
        return None
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as driver:
            return executable_candidate(Path(driver.chromium.executable_path))
    except Exception:
        return None


def preview_launch(plan: LaunchPlan, *, headless: bool = False) -> dict[str, Any]:
    if headless and plan.engine != "playwright":
        raise ValueError("--headless requires the Playwright engine")
    if plan.engine == "playwright":
        installed = _playwright_candidate(plan.browser, headless)
    else:
        options = direct_launch_options(plan)
        path = options.get("executable_path") or system_browser_executable(plan.browser)
        installed = executable_candidate(path)
    return {
        "engine": plan.engine,
        "tabs": plan.tabs,
        "startup_url_count": len(plan.urls),
        "headless": headless,
        "browser_found": installed,
        "browser_selection": "configured" if plan.browser else "automatic",
        "proxy_configured": bool(plan.proxy),
        "user_agent_configured": bool(plan.user_agent),
        "locale_configured": bool(plan.locale),
        "timezone_source": "preset" if plan.timezone and plan.engine == "playwright" else "system",
        "warnings": launch_warnings(plan),
        "supported": supported_features(plan.engine),
    }


def runtime_report(profile: Profile, runtime: Path) -> dict[str, Any]:
    path = state_path(profile.data_dir, runtime)
    state = _read_state(path) or {}
    status = get_status(profile.data_dir, clean_stale=False, effective=True, runtime_dir=runtime)
    configured = resolve_engine_strict(None, profile)
    engine = state.get("engine") if status in {"running", "closing", "starting"} else configured
    if not isinstance(engine, str) or engine not in VALID_ENGINES:
        engine = configured
    live = status == "running" and state == _read_state(path) and not state.get("closing")
    health = "not_initialized"
    failures: list[dict[str, Any]] = []
    if engine == "manual":
        health = "disabled"
    elif live:
        health, failures = control_health(profile.data_dir, path, state)
        if health == "ready" and engine == "direct" and find_spec("playwright") is None:
            health = "unavailable"
        if (
            state != _read_state(path)
            or get_status(profile.data_dir, clean_stale=False, effective=True, runtime_dir=runtime)
            != "running"
        ):
            live = False
            health, failures = "unavailable", []
    ready = health == "ready"
    features = supported_features(engine)
    usable = {**features, **dict.fromkeys(PAGE_FEATURES, ready)}
    usable["headless_execution"] = ready and bool(state.get("headless"))
    usable["pdf_export"] = usable["headless_execution"]
    report: dict[str, Any] = {
        "profile_id": profile.id,
        "engine": engine,
        "configured_engine": configured,
        "state": status,
        "browser_available": live,
        "automation_available": ready,
        "automation_state": health,
        "supported": features,
        "capabilities": usable,
    }
    if health == "blocked":
        report["recovery"] = "Unresolved dialog. Close and reopen the session."
    if failures:
        report["startup_failures"] = failures
    return report
