"""Engine capabilities and redacted, non-mutating session diagnostics."""

from __future__ import annotations

import socket
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from .browser_detection import executable_candidate, system_browser_executable
from .engine import resolve_engine_strict, session_engine
from .launch_service import LaunchPlan, direct_launch_options, launch_warnings
from .models import Profile
from .process.direct import _cdp_port_from_active_port_file
from .process.ipc import _controller_available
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
    if engine not in VALID_ENGINES:
        raise ValueError("Invalid browser engine")
    return {
        "lifecycle_management": True,
        "persistent_storage": True,
        "resource_monitoring": True,
        "headless_execution": engine == "playwright",
        **dict.fromkeys(PAGE_FEATURES, engine != "manual"),
    }


def _playwright_candidate(browser: str | None, headless: bool) -> bool | None:
    if find_spec("playwright") is None:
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


def _control_ready(engine: str, data_dir: str, state: dict[str, Any]) -> bool:
    if engine == "manual" or state.get("engine") != engine or state.get("closing"):
        return False
    if engine == "playwright":
        return _controller_available(state)
    port = state.get("cdp_port")
    if type(port) is not int or not 1 <= port <= 65535 or find_spec("playwright") is None:
        return False
    if _cdp_port_from_active_port_file(data_dir) != port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def runtime_report(profile: Profile, runtime: Path) -> dict[str, Any]:
    path = state_path(profile.data_dir, runtime)
    state = _read_state(path) or {}
    status = get_status(profile.data_dir, clean_stale=False, runtime_dir=runtime)
    configured = resolve_engine_strict(None, profile)
    engine = session_engine(profile, runtime) if status in {"running", "closing", "starting"} else configured
    live = status == "running" and state == _read_state(path)
    ready = live and _control_ready(engine, profile.data_dir, state)
    features = supported_features(engine)
    return {
        "profile_id": profile.id,
        "engine": engine,
        "configured_engine": configured,
        "state": status,
        "browser_available": live,
        "automation_available": ready,
        "automation_state": "disabled"
        if engine == "manual"
        else ("ready" if ready else "unavailable" if live else "not_initialized"),
        "supported": features,
        "capabilities": {**features, **dict.fromkeys(PAGE_FEATURES, ready)},
    }
