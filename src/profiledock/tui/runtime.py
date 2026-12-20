"""Presentation of shared session checks. Called only from background jobs."""

from __future__ import annotations

from importlib.util import find_spec
from typing import Any

from rich.text import Text

from .. import capabilities
from ..data_root import DataPaths, ensure_within_root
from ..models import Profile
from ..process.state import state_path

CONTROL_ACTIONS = {
    "tabs": "tab_management",
    "open-tab": "navigation",
    "close-tab": "tab_management",
    "read": "page_reading",
    "shot": "screenshots",
    "cookies": "live_cookie_management",
}
DIALOG_RECOVERY = "Unresolved dialog. Close and reopen the session."


def session_report(paths: DataPaths, profile: Profile) -> dict[str, Any]:
    state = state_path(profile.data_dir, paths.runtime_dir / profile.id)
    runtime = ensure_within_root(state, paths.root).parent
    return capabilities.runtime_report(profile, runtime)


def control_blocker(report: dict[str, Any], action: str) -> str:
    feature = CONTROL_ACTIONS[action]
    if not report["supported"][feature]:
        return "Manual disables page control. Use native browser controls."
    state = report["state"]
    if state == "stopped":
        # IPC enforces running-only commands and auto-start policy at dispatch.
        if report["engine"] == "playwright" and find_spec("playwright") is None:
            return "Playwright is missing. Install the optional dependency."
        return ""
    if state != "running" or not report["browser_available"]:
        return f"Session {state}. Check Status or Doctor before continuing."
    if report["automation_state"] == "blocked":
        return "" if action == "tabs" else DIALOG_RECOVERY
    if not report["capabilities"][feature]:
        return f"Control {report['automation_state']}. Check Doctor or reopen the session."
    return ""


def session_entries(profile: Profile, report: dict[str, Any]) -> list[tuple[str, Text]]:
    active = report["engine"] if report["state"] in {"running", "starting", "closing"} else "none"
    health = report["automation_state"]
    entries = [
        ("Profile engine", Text(profile.engine or "inherit")),
        ("Next launch", Text(report["configured_engine"])),
        ("Session", Text(active)),
        ("Automation", Text(health)),
    ]
    if health == "blocked":
        entries.append(("Recovery", Text(report.get("recovery", DIALOG_RECOVERY), style="yellow")))
    elif health == "disabled":
        entries.append(("Control", Text("Native browser only")))
    elif health == "unavailable":
        entries.append(("Recovery", Text("Check Doctor or reopen the session.")))
    if report.get("startup_failures"):
        failures = [
            f"Tab index {failure['index']}: {failure['category']}" for failure in report["startup_failures"]
        ]
        entries.append(
            ("Startup", Text("\n".join([*failures, "Check the affected tabs manually."]), style="yellow"))
        )
    return entries
