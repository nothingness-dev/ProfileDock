"""Translate terminal inputs into the same plan used by the other adapters."""

from __future__ import annotations

from pathlib import Path

from ..capabilities import missing_playwright_dependency, preview_launch
from ..launch_service import (
    LaunchPlan,
    LaunchPlanError,
    build_launch_plan,
    direct_launch_options,
    preview_tabs,
)
from ..models import Profile
from .actions import ENGINE_INHERIT, IDENTITY_FIELDS


def form_plan(profile: Profile, values: dict[str, object]) -> tuple[LaunchPlan, list[str]]:
    engine = str(values.get("engine") or "").strip()
    raw = str(values["tabs"] if values.get("tabs") is not None else "").strip()
    try:
        tabs = int(raw) if raw else None
    except ValueError:
        raise LaunchPlanError("Tabs must be a positive integer.") from None
    urls = [u for u in str(values.get("urls") or "").split(",") if u.strip()]
    identity: dict[str, str | None] = {}
    for key in IDENTITY_FIELDS:
        value = str(values.get(key) or "").strip()
        identity[key] = "" if value == "-" else value or None
    plan = build_launch_plan(
        profile,
        engine=None if engine == ENGINE_INHERIT else engine or None,
        tabs=preview_tabs(profile, tabs),
        urls=urls or None,
        browser=str(values.get("browser") or "").strip() or None,
        proxy=identity["proxy"],
        user_agent=identity["user_agent"],
        locale=identity["locale"],
        timezone=identity["timezone"],
    )
    flags = values.get("flags") or []
    if not isinstance(flags, list) or (flags and plan.engine != "direct"):
        raise LaunchPlanError("Custom flags require Direct.")
    if values.get("headless") and plan.engine != "playwright":
        raise LaunchPlanError("Headless requires Playwright.")
    extra = [str(f) for f in flags]
    if plan.engine == "direct":
        direct_launch_options(plan, extra)
    return plan, extra


def browser_note(plan: LaunchPlan, headless: bool = False) -> tuple[bool | None, str]:
    if plan.engine == "playwright" and (missing := missing_playwright_dependency()):
        raise LaunchPlanError(
            f"Missing dependency {missing}. Install the Playwright extra before launch.",
            setting="dependency",
        )
    candidate = preview_launch(plan, headless=headless)["browser_found"]
    if candidate is False:
        if plan.browser and Path(plan.browser).is_absolute():
            raise LaunchPlanError(
                "Invalid browser executable. Check path and permissions.", setting="browser"
            )
        return False, "Browser binary unavailable. Check installation with Doctor."
    return (
        candidate,
        "Executable candidate only" if candidate else "Unverified launcher or unknown availability",
    )
