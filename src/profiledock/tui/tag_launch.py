from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from ..data_root import DataPaths
from ..launch_service import (
    LaunchPlan,
    LaunchPlanError,
    build_launch_plan,
    launch_batch_profile,
    resolve_launch_engine,
    resolve_launch_tabs,
)
from ..logger import generate_correlation_id, write_log_entry
from ..models import Profile
from ..process_manager import (
    BrowserLaunchError,
    ProfileRunningError,
    get_status,
    is_active_for_mutation,
    start_controller,
    start_direct_chrome,
)
from ..profile_manager import ProfileManager
from ..profile_reader import load_profiles_read_only
from ..storage import StorageError
from ..validation import ValidationError, validate_tags
from .launch import browser_note

TAG_LAUNCH_NOTICE = "TUI only. The launch uses the profiles approved in this preview."


@dataclass(frozen=True)
class BatchProgress:
    update: Callable[[int, int], None]
    cancelled: Callable[[], bool]

    def __call__(self, index: int, total: int) -> bool:
        if self.cancelled():
            return False
        self.update(index, total)
        return True


class TagLaunchInputError(ValueError):
    pass


@dataclass(frozen=True)
class TagLaunchTarget:
    profile_id: str
    name: str
    created_at: str
    data_dir: str
    status: str
    engine: str
    browser: str | None
    tabs: int | None
    options: LaunchPlan | None = field(repr=False)
    blocker: str = ""
    availability: str = ""

    @property
    def eligible(self) -> bool:
        return self.options is not None and not self.blocker


@dataclass(frozen=True)
class TagLaunchPlan:
    data_root: Path
    tag: str
    tabs: int | None
    targets: tuple[TagLaunchTarget, ...]


@dataclass(frozen=True)
class TagLaunchOutcome:
    target: TagLaunchTarget
    status: Literal["started", "skipped", "failed", "cancelled"]
    message: str = ""


def list_tags(paths: DataPaths) -> tuple[tuple[str, ...], str]:
    try:
        tags = {tag for profile in load_profiles_read_only(paths) for tag in profile.tags}
    except (OSError, StorageError, ValueError):
        return (), "Could not read tags. Check the data root and reopen this form."
    return tuple(sorted(tags, key=lambda tag: (tag.casefold(), tag))), ""


def _inspect_target(
    manager: ProfileManager,
    profile: Profile,
    tabs_override: int | None,
    checked: dict[tuple[str, str | None], tuple[bool | None, str]],
) -> TagLaunchTarget:
    status, engine = "unknown", "unresolved"
    tabs = resolve_launch_tabs(profile, tabs_override)
    browser = profile.launch_config.browser if profile.launch_config else None
    options = None
    blocker = ""
    availability = ""
    try:
        runtime = manager.runtime_path(profile.id)
        status = get_status(profile.data_dir, clean_stale=False, effective=True, runtime_dir=runtime)
        if status in {"starting", "running", "closing"}:
            blocker = "Profile is active. Close it before launching."
        elif is_active_for_mutation(profile.data_dir, runtime, read_only=True):
            blocker = "Profile runtime state is ambiguous. Check Doctor before launching."
        elif status == "error":
            blocker = "Profile has a recorded launch error. Check Doctor before launching."
        engine = resolve_launch_engine(None, profile)
        options = build_launch_plan(profile, engine=engine, tabs=tabs)
        browser = options.browser
        if not blocker and options.engine == "direct" and options.proxy and "@" in options.proxy:
            blocker = "The saved proxy credentials require Playwright."
        if not blocker:
            key = (engine, options.browser)
            if key not in checked or (options.browser and Path(options.browser).is_absolute()):
                checked[key] = browser_note(options)
            candidate, availability = checked[key]
            if candidate is False:
                blocker = availability
    except LaunchPlanError as exc:
        blocker = blocker or {
            "manual": "Manual uses native settings. Clear saved identity overrides in Launch Preset.",
            "dependency": str(exc),
            "tabs": "Set Tabs or save a default tab count for this profile.",
            "browser": "Check the saved browser alias or executable path.",
            "start_urls": "Check saved startup URLs and increase Tabs if needed.",
        }.get(exc.setting, "Check the profile's saved launch settings and data directory.")
    except (OSError, ValueError):
        blocker = "Could not inspect the profile runtime. Check the data root."
    return TagLaunchTarget(
        profile.id,
        profile.name,
        profile.created_at,
        profile.data_dir,
        status,
        engine,
        browser,
        tabs,
        options,
        blocker,
        availability,
    )


def plan_tag_launch(paths: DataPaths, tag: str, tabs: str) -> TagLaunchPlan:
    try:
        normalized_tag = validate_tags([tag])[0]
    except ValidationError:
        raise TagLaunchInputError("Choose a saved tag.") from None
    try:
        tabs_override = int(tabs) if tabs else None
    except ValueError:
        raise TagLaunchInputError("Tabs must be a positive integer.") from None
    if tabs_override is not None and tabs_override < 1:
        raise TagLaunchInputError("Tabs must be a positive integer.")
    manager = ProfileManager(paths)
    checked: dict[tuple[str, str | None], tuple[bool | None, str]] = {}
    targets = tuple(
        _inspect_target(manager, profile, tabs_override, checked)
        for profile in load_profiles_read_only(paths)
        if normalized_tag in profile.tags
    )
    return TagLaunchPlan(paths.root, normalized_tag, tabs_override, targets)


def _failure_message(error: Exception) -> str:
    if isinstance(error, ProfileRunningError):
        return "Profile became active or its runtime state is ambiguous. Check Status or Doctor."
    if isinstance(error, BrowserLaunchError):
        if error.category == "browser_not_found":
            return "Browser executable was unavailable. Check the saved browser or run Doctor."
        return "Browser startup failed. Check the installation and run Doctor."
    if isinstance(error, (OSError, StorageError)):
        return "Could not access profile data. Check the data-root permissions."
    return "Could not launch this profile. Check its saved settings and run Doctor."


def run_tag_launch(
    paths: DataPaths, plan: TagLaunchPlan, progress: Callable[[int, int], bool | None]
) -> list[TagLaunchOutcome]:
    if plan.data_root != paths.root:
        raise ValueError("The data root changed. Preview the tag again.")
    manager = ProfileManager(paths)
    correlation_id = generate_correlation_id()
    outcomes: list[TagLaunchOutcome] = []
    total = sum(target.eligible for target in plan.targets)
    checked = 0
    cancelled = False
    for target in plan.targets:
        if not target.eligible or target.options is None:
            outcomes.append(TagLaunchOutcome(target, "skipped", target.blocker))
            continue
        checked += 1
        if cancelled or progress(checked, total) is False:
            cancelled = True
            outcomes.append(TagLaunchOutcome(target, "cancelled", "Not started."))
            continue
        try:
            profile = next(
                (profile for profile in load_profiles_read_only(paths) if profile.id == target.profile_id),
                None,
            )
            if profile is None or plan.tag not in profile.tags:
                message = "Profile was removed or no longer has the approved tag."
                outcomes.append(TagLaunchOutcome(target, "skipped", message))
                continue
            current = _inspect_target(manager, profile, plan.tabs, {})
            if current != target:
                message = current.blocker or "Launch settings changed. Preview the tag again."
                outcomes.append(TagLaunchOutcome(target, "skipped", message))
                continue
            if isinstance(progress, BatchProgress) and progress.cancelled():
                cancelled = True
                outcomes.append(TagLaunchOutcome(target, "cancelled", "Not started."))
                continue
            timestamp_saved = launch_batch_profile(
                manager,
                profile,
                target.options,
                runtime_dir=lambda profile: manager.runtime_path(profile.id),
                start_direct=start_direct_chrome,
                start_playwright=start_controller,
            )
        except Exception as exc:
            message = _failure_message(exc)
            write_log_entry(
                log_dir=paths.logs_dir,
                level="ERROR",
                event="browser_launch_failed",
                profile_id=target.profile_id,
                correlation_id=correlation_id,
                result="failed",
                details={"mode": "launch_batch", "error": message},
            )
            outcomes.append(TagLaunchOutcome(target, "failed", message))
            continue
        message = "" if timestamp_saved else "The launch timestamp could not be saved."
        outcomes.append(TagLaunchOutcome(target, "started", message))
    return outcomes
