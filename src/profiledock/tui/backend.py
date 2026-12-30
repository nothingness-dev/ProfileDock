from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.table import Table
from rich.text import Text

from ..backup import BackupError, create_backup_archive
from ..browser_detection import executable_candidate, system_browser_executable
from ..cli_contract import EXIT_SUCCESS, EXIT_USER_ERROR, error_category
from ..cli_support import format_cpu_percent, redact_proxy
from ..data_root import DataPaths, ensure_within_root
from ..doctor import STATUS_FAILED, STATUS_OK, STATUS_WARNING, DiagnosticCheck, run_diagnostics
from ..engine import allow_headless_start
from ..fsops import write_private_json, write_private_text
from ..launch_service import (
    LaunchPlanError,
    execute_launch,
    launch_warnings,
)
from ..launch_service import identity_preset_kwargs as _identity_preset_kwargs
from ..logger import read_profile_logs
from ..models import Profile, ProfileIdentity
from ..operation_plans import OperationPlan, plan_backup, plan_delete, plan_restore
from ..process.errors import AccessRestricted
from ..process.ipc import CookieSession
from ..process.tabs import (
    CLOSE_SELECTED_TAB,
    READ_SELECTED_TAB,
    SCREENSHOT_SELECTED_TAB,
    SELECTABLE_TABS,
    SELECTED_TAB_COMMANDS,
    TAB_ACTION_FAILED,
    TAB_LIST_FAILED,
    StaleTabError,
    TabCommandError,
    valid_tab_ref,
)
from ..process_manager import (
    BrowserLaunchError,
    ProfileRunningError,
    close_controller,
    get_status,
    send_controller_command,
    start_controller,
    start_direct_chrome,
    state_path,
)
from ..profile_manager import AmbiguousProfileError, ProfileManager, ProfileNotFoundError, resolve_profile
from ..profile_reader import load_profiles_read_only
from ..redaction import display_url, redact_sensitive_data
from ..restore import InvalidArchiveError, RestoreError, restore_backup_archive
from ..storage import ProfileChangedError, StorageError
from ..validation import VALID_ENGINES, ValidationError, validate_url
from . import tag_launch
from .actions import ALL_PROFILES, DEFAULT_TAB, IDENTITY_FIELDS, TAB_PICKER_ACTIONS
from .cookies import CookieDeletion, CookieScope
from .launch import browser_note, form_plan
from .runtime import control_blocker, session_entries, session_report

_HINTS = {
    "not_found": "run 'list' to see existing profiles",
    "ambiguous_profile": "use the full profile ID",
    "profile_active": "close the profile first",
    "browser_launch_failed": "run 'doctor' to check the browser installation",
    "security_violation": "inspect the archive path before retrying",
    "storage_error": "check disk space and data-root permissions",
}


class BackendError(Exception):
    def __init__(self, message: str, category: str | None = None) -> None:
        resolved = category or error_category(message)
        self.message = redact_sensitive_data(message)
        super().__init__(self.message)
        self.category = resolved
        self.hint = redact_sensitive_data(_HINTS.get(resolved, ""))


@dataclass
class ProfileRow:
    profile: Profile
    status: str = "stopped"
    pid: int | None = None
    size_bytes: int | None = None
    session_engine: str | None = None
    cookie_runtime: str | None = None

    @property
    def profile_id(self) -> str:
        return self.profile.id

    @property
    def name(self) -> str:
        return self.profile.name


@dataclass
class BrowserInfo:
    name: str
    path: str
    version: str = ""
    is_default: bool = False
    availability: str = ""

    def label(self) -> str:
        version = f" {self.version}" if self.version else ""
        suffix = "  (Default System Binary)" if self.is_default else ""
        return f"{self.name}{version}{suffix} {self.availability}".strip()


@dataclass(frozen=True)
class TabChoice:
    data_root: Path
    profile_id: str
    index: int
    title: str
    url: str = field(repr=False)
    ref: str = field(repr=False)


@dataclass(frozen=True)
class TabListing:
    choices: tuple[TabChoice, ...] = ()
    message: str = ""


@dataclass
class ActionResult:
    exit_code: int
    body: Text = field(repr=False)
    category: str = ""
    hint: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == EXIT_SUCCESS


@dataclass(frozen=True)
class ProfileSelection:
    root: Path
    identity: ProfileIdentity
    name: str
    launch_revision: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ActionPreview:
    plan: OperationPlan
    archive_revision: tuple[int, int, int, int, int] | None = None
    tag_batch: tag_launch.TagLaunchPlan | None = None


def _archive_revision(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def preview_action(paths: DataPaths, action_id: str, values: dict[str, object]) -> ActionPreview:
    if action_id == "launch":
        return _preview_launch(paths, values)
    if action_id == "launch-tag":
        return _preview_tag_launch(paths, values)
    try:
        selection = values.get("_selection")
        if isinstance(selection, ProfileSelection) and selection.root != paths.root:
            raise ValueError("Data root changed. Reopen this form.")
        after = None
        if action_id == "delete":
            plan = plan_delete(paths, str(values.get("profile") or ""), exact=True)
        elif action_id == "backup":
            target, archive, force, exclude_cache = _backup_inputs(values)
            before = _archive_revision(archive)
            plan = plan_backup(paths, target, target is None, archive, force, exclude_cache, exact=True)
        elif action_id == "restore":
            archive, force = _restore_inputs(values)
            before = _archive_revision(archive)
            plan = plan_restore(paths, archive, force)
        else:
            raise ValueError("preview is unavailable for this action")
        if action_id != "delete":
            after = _archive_revision(archive)
            if after != before:
                plan.blockers.append("The archive path changed during the preview. Preview it again.")
        if isinstance(selection, ProfileSelection):
            target_info = plan.targets.get(selection.identity.profile_id)
            if target_info is None or target_info[0] != selection.identity:
                raise ValueError("Selected profile changed. Reopen this form.")
        return ActionPreview(plan, after)
    except (
        BackendError,
        BackupError,
        RestoreError,
        StorageError,
        ProfileNotFoundError,
        AmbiguousProfileError,
        OSError,
        ValueError,
    ) as exc:
        message = redact_proxy(str(exc)) or "Could not prepare the preview."
        if isinstance(exc, InvalidArchiveError) and message.startswith("archive is encrypted;"):
            message = "This archive requires a passphrase. Restore it with the ProfileDock CLI."
    except Exception:
        message = "Could not prepare the preview. Check the data root and selected paths, then try again."
    return ActionPreview(OperationPlan(action_id, blockers=[message]))


def _preview_tag_launch(paths: DataPaths, values: dict[str, object]) -> ActionPreview:
    plan = OperationPlan("launch-tag")
    try:
        batch = tag_launch.plan_tag_launch(paths, str(values.get("tag") or ""), str(values.get("tabs") or ""))
    except tag_launch.TagLaunchInputError as exc:
        plan.blockers.append(str(exc))
        return ActionPreview(plan)
    except Exception:
        plan.blockers.append("Could not read the profiles. Check the active data root and try again.")
        return ActionPreview(plan)
    if not batch.targets:
        plan.blockers.append("No profiles currently have this tag.")
    elif not any(target.eligible for target in batch.targets):
        plan.blockers.append("No profiles in this group are ready to launch.")
    return ActionPreview(plan, tag_batch=batch)


def render_action_preview(preview: ActionPreview, *, revised: bool = False) -> Text:
    batch = preview.tag_batch
    if batch is None:
        return render_operation_plan(preview.plan, revised=revised)
    ready = sum(target.eligible for target in batch.targets)
    body = Text("Launch by Tag preview\n", style="bold")
    body.append(f"Tag {batch.tag}\n", style="not bold")
    if revised:
        body.append("The launch preview changed. Review it again before launching.\n", style="yellow")
    body.append(f"{ready} of {len(batch.targets)} profiles will be attempted.\n", style="not bold")
    for blocker in preview.plan.blockers:
        body.append(f"{blocker}\n", style="red")
    for target in batch.targets:
        browser = target.browser or ("Chromium" if target.engine == "playwright" else "Auto-detect")
        tabs = str(target.tabs) if target.tabs is not None else "unset"
        body.append(f"\n{target.name} ({target.profile_id})\n", style="bold")
        body.append(f"  {target.status} · {target.engine} · {browser} · Tabs {tabs}\n", style="not bold")
        if target.availability and target.availability != target.blocker:
            body.append(f"  {target.availability}\n")
        if target.blocker:
            body.append(f"  Skip · {target.blocker}\n", style="yellow")
    body.append(f"\n{tag_launch.TAG_LAUNCH_NOTICE}", style="dim")
    return body


def run_tag_launch(
    paths: DataPaths, batch: tag_launch.TagLaunchPlan, progress: Callable[[int, int], bool | None]
) -> ActionResult:
    outcomes = tag_launch.run_tag_launch(paths, batch, progress)
    started = sum(outcome.status == "started" for outcome in outcomes)
    skipped = sum(outcome.status == "skipped" for outcome in outcomes)
    failed = sum(outcome.status == "failed" for outcome in outcomes)
    body = Text(f"{started} started, {skipped} skipped, {failed} failed.\n", style="bold")
    cancelled = sum(outcome.status == "cancelled" for outcome in outcomes)
    if cancelled:
        body.append(f"{cancelled} cancelled.\n", style="yellow")
    colors = {"cancelled": "yellow", "started": "green", "skipped": "yellow", "failed": "red"}
    for outcome in outcomes:
        target = outcome.target
        body.append(f"\n{outcome.status.capitalize()} ", style=colors[outcome.status])
        body.append(f"{target.name} ({target.profile_id})", style="not bold")
        if outcome.message:
            body.append(f" · {outcome.message}", style="not bold")
    if failed or cancelled or not started:
        return ActionResult(EXIT_USER_ERROR, body, "batch_launch")
    return ActionResult(EXIT_SUCCESS, body)


def render_operation_plan(plan: OperationPlan, *, revised: bool = False) -> Text:
    body = Text()
    title = "Launch by Tag" if plan.command == "launch-tag" else plan.command.title()
    body.append(f"{title} preview\n", style="bold")
    body.append("Blocked\n" if plan.blockers else "Ready\n", style="red" if plan.blockers else "green")
    if revised:
        body.append("The plan changed. Review the current effects before continuing.\n", style="yellow")
    for action in plan.actions:
        operation = action["operation"]
        label = "Create" if operation == "restore" else operation.capitalize()
        body.append(f"\n{label} {action['name']} ({action['profile_id']})\n", style="bold")
        if operation == "delete":
            profile_dir, runtime_dir = action["paths"]
            body.append(f"  Profile data  {profile_dir}\n  Runtime data  {runtime_dir}\n")
            body.append(f"  Remove profile entry from  {action['metadata_file']}\n")
            continue
        body.append(f"  Source  {action['source']}\n  Destination  {action['target']}\n")
        size = format_size(action["bytes"])
        body.append(f"  {action['files']} files · {size}\n")
        if operation == "archive":
            cache = "excluded" if action["exclude_cache"] else "included"
            encryption = "encrypted" if action["encrypted"] else "unencrypted"
            body.append(f"  Cache {cache} · {encryption.title()} archive\n")
            if action["replace_output"]:
                body.append("  Overwrite existing archive\n", style="yellow")
        elif operation != "skip":
            body.append(f"  Update profile metadata in  {action['metadata_file']}\n")
    if plan.blockers:
        body.append("\nBlockers\n", style="bold red")
        for blocker in plan.blockers:
            body.append(f"  {blocker}\n", style="red")
    if plan.notes:
        body.append("\nNotes\n", style="bold")
        for note in plan.notes:
            body.append(f"  {note}\n", style="dim")
    return body


def compute_size(path_str: str) -> int | None:

    from ..metrics import storage_usage

    if not Path(path_str).is_dir():
        return None
    return storage_usage(path_str).total_bytes


def format_size(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "unknown"
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def _status_text(status: str, pid: int | None = None) -> Text:
    color = {
        "running": "green",
        "starting": "yellow",
        "closing": "yellow",
        "stale": "red",
        "error": "red",
    }.get(status, "cyan")
    label = status.upper()
    if status == "running" and pid:
        label = f"RUNNING PID {pid}"
    return Text(label, style=color)


def _kv_table(title: str) -> Table:
    table = Table(show_header=False, box=None, padding=(0, 2, 0, 0), title=title, title_justify="left")
    table.add_column("key", style="bold", no_wrap=True)
    table.add_column("value")
    return table


def _manager(paths: DataPaths) -> ProfileManager:
    return ProfileManager(paths)


def read_runtime_state(paths: DataPaths, profile: Profile) -> dict[str, Any] | None:
    try:
        state_file = state_path(profile.data_dir, paths.runtime_dir / profile.id)
    except ValueError:
        return None
    from ..process.state import _read_state

    return _read_state(state_file)


def _row_for(paths: DataPaths, profile: Profile) -> ProfileRow:
    status = get_status(
        profile.data_dir, clean_stale=False, effective=True, runtime_dir=paths.runtime_dir / profile.id
    )
    pid: int | None = None
    active = None
    state = None
    if status in ("running", "starting", "closing"):
        state = read_runtime_state(paths, profile)
        if state and isinstance(state.get("engine"), str) and state["engine"] in VALID_ENGINES:
            active = state["engine"]
        raw_pid = state.get("pid") or state.get("controller_pid") if state else None
        if isinstance(raw_pid, int) and raw_pid > 0:
            pid = raw_pid
    return ProfileRow(
        profile=profile,
        status=status,
        pid=pid,
        session_engine=active,
        cookie_runtime=CookieSession.identity(state),
    )


def list_profile_rows(paths: DataPaths, with_sizes: bool = False) -> list[ProfileRow]:
    rows = [_row_for(paths, profile) for profile in load_profiles_read_only(paths)]
    if with_sizes:
        for row in rows:
            row.size_bytes = compute_size(row.profile.data_dir)
    return rows


def effective_engine(profile: Profile) -> str:

    from ..engine import resolve_engine_strict

    try:
        return resolve_engine_strict(None, profile)
    except ValueError:
        return "unresolved"


def profile_card(paths: DataPaths, row: ProfileRow) -> list[tuple[str, Text]]:

    profile = row.profile
    config = getattr(profile, "launch_config", None)
    report = session_report(paths, profile)
    card: list[tuple[str, Text]] = [
        ("ID", Text(profile.id, style="cyan")),
        ("Status", _status_text(report["state"], row.pid if report["browser_available"] else None)),
        *session_entries(profile, report),
        ("Created", Text(profile.created_at or "-")),
        ("Last launch", Text(profile.last_launched_at or "never", style="italic")),
        ("Data dir", Text(profile.data_dir)),
        ("Disk usage", Text(format_size(row.size_bytes or compute_size(profile.data_dir)))),
    ]
    if config is not None:
        card.append(("Default tabs", Text(str(config.default_tabs) if config.default_tabs else "-")))
        card.append(("Browser", Text(config.browser or "auto-detect")))
        card.append(
            ("Window", Text(f"{config.window_width}x{config.window_height}" if config.window_width else "-"))
        )
        card.append(("Start URLs", Text(str(len(config.start_urls)) if config.start_urls else "0")))
    card.extend(_resource_entries(paths, profile, row))
    return card


def _resource_entries(paths: DataPaths, profile: Any, row: ProfileRow) -> list[tuple[str, Text]]:

    from ..metrics import get_profile_metrics

    try:
        metrics = get_profile_metrics(
            profile,
            runtime_dir=paths.runtime_dir / profile.id,
            status=row.status,
            cpu_sample_interval=0.1,
        )
    except Exception:
        return []
    storage = metrics.storage
    live = metrics.live
    entries: list[tuple[str, Text]] = []
    if live is not None:
        entries.append(("CPU", Text(format_cpu_percent(live.total_cpu_percent), style="bold")))
        entries.append(("Memory (RSS)", Text(format_size(int(live.total_memory_rss_bytes)))))
        entries.append(("Processes", Text(str(live.process_count))))
    entries.append(("Disk total", Text(format_size(storage.total_bytes))))
    entries.append(
        (
            "Cache / Cookies / Logs",
            Text(
                f"{format_size(storage.cache_bytes)} / "
                f"{format_size(storage.cookies_storage_bytes)} / "
                f"{format_size(storage.logs_bytes)}"
            ),
        )
    )
    return entries


def doctor_checks(paths: DataPaths) -> list[DiagnosticCheck]:
    return run_diagnostics(paths.root)


def recent_logs(paths: DataPaths, profile_id: str | None, last_n: int) -> list[dict[str, Any]]:
    return read_profile_logs(paths.logs_dir, profile_id=profile_id, last_n=last_n)


_browser_version_cache: dict[str, tuple[tuple[int, int, int], str]] = {}


def _windows_file_version(executable: str) -> str:
    if sys.platform != "win32":
        return ""

    import ctypes

    version_api = ctypes.windll.version
    size = version_api.GetFileVersionInfoSizeW(executable, None)
    if not size:
        return ""
    data = ctypes.create_string_buffer(size)
    if not version_api.GetFileVersionInfoW(executable, 0, size, data):
        return ""
    pointer = ctypes.c_void_p()
    length = ctypes.c_uint()
    if not version_api.VerQueryValueW(data, "\\", ctypes.byref(pointer), ctypes.byref(length)):
        return ""
    if length.value < 16:
        return ""
    fields = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_uint * (length.value // 4))).contents
    signature = fields[0]
    major_pair, minor_pair = fields[2], fields[3]
    if signature != 0xFEEF04BD:
        return ""
    return f"{major_pair >> 16}.{major_pair & 0xFFFF}.{minor_pair >> 16}.{minor_pair & 0xFFFF}"


def _probe_version(executable: str) -> str:
    try:
        stat = Path(executable).stat()
    except OSError:
        _browser_version_cache.pop(executable, None)
        return ""
    signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    cached = _browser_version_cache.get(executable)
    if cached and cached[0] == signature:
        return cached[1]
    if sys.platform == "win32":
        version = _windows_file_version(executable)
        _browser_version_cache[executable] = signature, version
        return version
    return ""


def detect_browsers() -> list[BrowserInfo]:

    found: list[BrowserInfo] = []
    for alias, name in (("chrome", "Google Chrome"), ("chromium", "Chromium")):
        path = system_browser_executable(alias)
        if path:
            candidate = executable_candidate(path)
            if candidate is False:
                continue
            found.append(
                BrowserInfo(
                    name=name,
                    path=str(path),
                    version=_probe_version(str(path)),
                    is_default=not found,
                    availability="candidate" if candidate else "unverified",
                )
            )
    return found


def _require_profile(manager: ProfileManager, identifier: str, values: dict[str, object]) -> Profile:
    try:
        profile = manager.get(identifier)
    except ProfileNotFoundError:
        raise BackendError("Selected profile no longer exists. Reopen the form.", "not_found") from None
    return _check_selection(manager.root, profile, values)


def _check_selection(root: Path, profile: Profile, values: dict[str, object]) -> Profile:
    selected = values.get("_selection")
    if isinstance(selected, ProfileSelection):
        if selected.root != root or profile.identity != selected.identity:
            raise BackendError("Selected profile changed. Reopen the form.", "conflict")
        if selected.launch_revision is not None:
            from .presets import preset_revision

            if preset_revision(profile) != selected.launch_revision:
                raise BackendError("Launch settings changed. Review the profile again.", "conflict")
    return profile


def _preview_launch(paths: DataPaths, values: dict[str, object]) -> ActionPreview:
    from ..process_manager import is_active_for_mutation
    from .presets import preset_revision

    plan = OperationPlan("launch")
    try:
        profile = resolve_profile(
            load_profiles_read_only(paths), str(values.get("profile") or ""), exact=True
        )
        _check_selection(paths.root, profile, values)
        plan.targets[profile.id] = (profile.identity, preset_revision(profile))
        options, flags = form_plan(profile, values)
        headless = bool(values.get("headless"))
        candidate, availability = browser_note(options, headless)
        window = f"{options.window_width}x{options.window_height}" if options.window_width else "default"
        plan.notes.extend(
            [
                f"{profile.name} · {options.engine} · {'headless' if headless else 'visible'}",
                f"Browser: {options.browser or 'automatic'} · {availability}",
                f"{options.tabs} tab(s) · {len(options.urls)} startup URL(s) · Window {window}",
                "Flags: " + (", ".join(flags) or "none"),
            ]
        )
        for key in IDENTITY_FIELDS:
            source = (
                "clear"
                if values.get(key) == "-"
                else "override"
                if values.get(key)
                else "saved"
                if getattr(options, key)
                else "default"
            )
            plan.notes.append(f"{key}: {source}")
        plan.notes.extend(launch_warnings(options))
        runtime = paths.runtime_dir / profile.id
        if is_active_for_mutation(profile.data_dir, runtime, read_only=True):
            plan.blockers.append("Active or ambiguous session. Check Status or Doctor.")
        if candidate is False:
            plan.blockers.append(availability)
    except (BackendError, LaunchPlanError) as exc:
        plan.blockers.append(redact_sensitive_data(str(exc)))
    except (ProfileNotFoundError, StorageError, ValueError, OSError, RuntimeError):
        plan.blockers.append("Check profile, browser and data root before launching.")
    return ActionPreview(plan)


def _launch(paths: DataPaths, values: dict[str, object]) -> Text:
    manager = _manager(paths)
    profile = _resolve_profile(manager, values)
    try:
        plan, extra_flags = form_plan(profile, values)
    except LaunchPlanError as exc:
        raise BackendError(str(exc), exc.category) from exc
    runtime_dir = paths.runtime_dir / profile.id
    state = execute_launch(
        profile,
        plan,
        runtime_dir,
        start_direct=start_direct_chrome,
        start_playwright=start_controller,
        flags=extra_flags,
        headless=bool(values.get("headless")),
    )
    pid = state.get("controller_pid") or state.get("pid")
    launch_warning = "".join("\nWarning: " + warning for warning in launch_warnings(plan))
    try:
        manager.mark_launched(profile.id, exact=True, expected=profile.identity)
    except Exception:
        launch_warning += "\nWarning: browser launched but the launch timestamp was not saved."

    body = Text()
    body.append("Launched ", style="green")
    body.append(f"'{profile.name}'", style="bold")
    body.append(f" (engine: {plan.engine}) with {plan.tabs} tab(s).")
    if values.get("headless"):
        body.append(" Headless.")
    if plan.proxy:
        body.append("\nProxy configured.", style="dim")
    if plan.engine == "playwright" and plan.urls:
        body.append("\nStartup pages pending verification. Check profile details.", style="dim")
    if pid:
        body.append(f"\nPID: {pid}", style="dim")
    if launch_warning:
        body.append(launch_warning, style="yellow")
    return body


def run_action(paths: DataPaths, action_id: str, values: dict[str, object]) -> ActionResult:
    try:
        body = _dispatch(paths, action_id, values)
        return ActionResult(exit_code=EXIT_SUCCESS, body=body)
    except (ProfileChangedError, ProfileNotFoundError):
        return ActionResult(
            exit_code=EXIT_USER_ERROR,
            body=Text("Selected profile changed. Review it again."),
            category="conflict",
        )
    except BackendError as exc:
        body = Text()
        body.append(f"Error [{exc.category}]: ", style="bold red")
        body.append(exc.message)
        if exc.hint:
            body.append(f"\nNext steps: {exc.hint}", style="dim")
        return ActionResult(exit_code=EXIT_USER_ERROR, body=body, category=exc.category, hint=exc.hint)
    except AccessRestricted as exc:
        return ActionResult(EXIT_USER_ERROR, Text(str(exc)), exc.category)
    except (ProfileRunningError, BrowserLaunchError) as exc:
        category = "profile_active" if isinstance(exc, ProfileRunningError) else "browser_launch_failed"
        if isinstance(exc, TabCommandError):
            category = exc.category
        body = Text()
        body.append(f"Error [{category}]: ", style="bold red")
        body.append(redact_sensitive_data(str(exc)))
        return ActionResult(exit_code=EXIT_USER_ERROR, body=body, category=category)
    except (OSError, ValueError) as exc:
        category = error_category(str(exc))
        body = Text()
        body.append(f"Error [{category}]: ", style="bold red")
        body.append(redact_sensitive_data(str(exc)))
        return ActionResult(exit_code=EXIT_USER_ERROR, body=body, category=category)


def _dispatch(paths: DataPaths, action_id: str, values: dict[str, object]) -> Text:
    manager = _manager(paths)
    if action_id == "list":
        return _render_list(list_profile_rows(paths, with_sizes=True))
    if action_id == "status":
        return _render_list(list_profile_rows(paths))
    if action_id == "doctor":
        return _render_doctor(doctor_checks(paths))
    if action_id == "logs":
        return _render_logs(paths, values)
    if action_id == "create":
        return _create(manager, values)
    if action_id == "show":
        return _show(paths, manager, values)
    if action_id == "launch":
        return _launch(paths, values)
    if action_id == "close":
        return _close(manager, values)
    if action_id == "rename":
        return _rename(manager, values)
    if action_id == "set-engine":
        return _set_engine(manager, values)
    if action_id == "delete":
        return _delete(manager, values)
    if action_id == "backup":
        return _backup(paths, manager, values)
    if action_id == "restore":
        return _restore(paths, values)
    if action_id == "tabs":
        return _tabs(paths, manager, values)
    if action_id == "open-tab":
        return _open_tab(paths, manager, values)
    if action_id in TAB_PICKER_ACTIONS:
        try:
            profile = _resolve_profile(manager, values)
        except BackendError:
            if isinstance(values.get("tab"), TabChoice):
                raise StaleTabError from None
            raise
        if action_id == "read":
            return _read_page(paths, profile, values)
        if action_id == "shot":
            return _screenshot(paths, profile, values)
        res = _send_tab_action(paths, profile, values, CLOSE_SELECTED_TAB, {}, timeout=30.0)
        return Text(f"Tab closed. {res['remaining_tabs']} tab(s) remain.", style="green")
    if action_id == "cookies":
        return _cookies(paths, manager, values)
    raise BackendError(f"unknown action '{action_id}'", "invalid_input")


def _resolve_profile(manager: ProfileManager, values: dict[str, object]) -> Profile:
    identifier = str(values.get("profile") or "").strip()
    if not identifier:
        raise BackendError("a profile identifier is required", "invalid_input")
    return _require_profile(manager, identifier, values)


def _literal_tab_label(value: str) -> str:
    return "".join(char if char.isprintable() else " " for char in value).strip()


def _tab_label_url(url: str) -> str:
    return _literal_tab_label(display_url(url))


def _tab_runtime_dir(paths: DataPaths, profile: Profile) -> Path:
    try:
        runtime = state_path(profile.data_dir, paths.runtime_dir / profile.id)
        return ensure_within_root(runtime, paths.root).parent
    except (OSError, ValueError):
        raise TabCommandError("The profile runtime path is unsafe. Check the profile with doctor.") from None


def _require_control(paths: DataPaths, profile: Profile, action: str) -> bool:
    """Only a stopped session can opt into automatic startup."""
    report = session_report(paths, profile)
    blocker = control_blocker(report, action)
    if blocker:
        raise BackendError(blocker, "automation_unavailable")
    return report["state"] == "stopped" and allow_headless_start(profile, paths.runtime_dir / profile.id)


def list_tab_choices(
    paths: DataPaths, profile_id: str, expected: ProfileIdentity | None = None
) -> TabListing:
    try:
        profile = resolve_profile(load_profiles_read_only(paths), profile_id, exact=True)
        if expected is not None and expected != profile.identity:
            raise ProfileNotFoundError
        blocker = control_blocker(session_report(paths, profile), "close-tab")
        if blocker:
            return TabListing(message=blocker)
        reply = send_controller_command(
            profile.data_dir,
            SELECTABLE_TABS,
            runtime_dir=_tab_runtime_dir(paths, profile),
            auto_start_headless=False,
            timeout=8.0,
        )
        tabs = reply.get("tabs")
        if not isinstance(tabs, list):
            return TabListing(message=TAB_LIST_FAILED)
        choices = []
        for index, info in enumerate(tabs):
            if (
                not isinstance(info, dict)
                or type(info.get("index")) is not int
                or info["index"] != index
                or not valid_tab_ref(info.get("tab_ref"))
                or not isinstance(info.get("title"), str)
                or not isinstance(info.get("url"), str)
            ):
                return TabListing(message=TAB_LIST_FAILED)
            choices.append(
                TabChoice(
                    paths.root,
                    profile.id,
                    index,
                    _literal_tab_label(redact_sensitive_data(info["title"])),
                    _tab_label_url(info["url"]),
                    info["tab_ref"],
                )
            )
        if len({choice.ref for choice in choices}) != len(choices):
            return TabListing(message=TAB_LIST_FAILED)
        return TabListing(tuple(choices), "Choose a tab." if choices else "No open tabs.")
    except (ProfileNotFoundError, AmbiguousProfileError):
        return TabListing(message="Profile unavailable. Reopen this form and reselect the profile.")
    except ProfileRunningError as exc:
        message = "Session stopped. Launch the profile and refresh." if exc.stopped else TAB_LIST_FAILED
        return TabListing(message=message)
    except TabCommandError as exc:
        return TabListing(message=str(exc))
    except Exception:
        return TabListing(message=TAB_LIST_FAILED)


def _send_tab_action(
    paths: DataPaths,
    profile: Profile,
    values: dict[str, object],
    selected_command: str,
    args: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any]:
    action = {READ_SELECTED_TAB: "read", SCREENSHOT_SELECTED_TAB: "shot", CLOSE_SELECTED_TAB: "close-tab"}[
        selected_command
    ]
    auto_start = _require_control(paths, profile, action)
    choice = values.get("tab", DEFAULT_TAB)
    if isinstance(choice, TabChoice):
        if choice.profile_id != profile.id or choice.data_root != paths.root:
            raise StaleTabError
        try:
            return send_controller_command(
                profile.data_dir,
                selected_command,
                args={**args, "tab": choice.index, "tab_ref": choice.ref},
                runtime_dir=_tab_runtime_dir(paths, profile),
                auto_start_headless=False,
                timeout=timeout,
            )
        except (TabCommandError, AccessRestricted):
            raise
        except Exception:
            raise TabCommandError(TAB_ACTION_FAILED) from None
    if selected_command == CLOSE_SELECTED_TAB or choice != DEFAULT_TAB:
        raise BackendError("Choose a browser tab first.", "invalid_input")
    try:
        return send_controller_command(
            profile.data_dir,
            cmd=SELECTED_TAB_COMMANDS[selected_command],
            args={**args, "tab": 0},
            runtime_dir=paths.runtime_dir / profile.id,
            auto_start_headless=auto_start,
            **_identity_preset_kwargs(profile),
            timeout=timeout,
        )
    except AccessRestricted:
        raise
    except Exception as exc:
        category = getattr(exc, "category", None) or error_category(str(exc))
        raise BackendError(
            "Could not verify the browser operation. Check the session before retrying.", category
        ) from None


def _tabs(paths: DataPaths, manager: ProfileManager, values: dict[str, object]) -> Text:
    profile = _resolve_profile(manager, values)
    _require_control(paths, profile, "tabs")
    try:
        res = send_controller_command(
            profile.data_dir,
            cmd="tabs",
            runtime_dir=paths.runtime_dir / profile.id,
            auto_start_headless=False,
        )
    except AccessRestricted:
        raise
    except Exception as exc:
        category = getattr(exc, "category", None) or error_category(str(exc))
        raise BackendError(
            "Could not verify the browser operation. Check the session before retrying.", category
        ) from None

    tabs_data = res.get("tabs", [])
    if not tabs_data:
        return Text("No open tabs.", style="dim")

    table = Table(show_header=True, box=None, padding=(0, 2, 0, 0))
    table.add_column("INDEX", style="cyan")
    table.add_column("TITLE", style="bold")
    table.add_column("URL")
    for item in tabs_data:
        table.add_row(
            str(item.get("index", 0)),
            Text(redact_sensitive_data(item.get("title", "") or "(untitled)")),
            Text(display_url(item.get("url", ""))),
        )
    return _table_text(table)


def _open_tab(paths: DataPaths, manager: ProfileManager, values: dict[str, object]) -> Text:
    profile = _resolve_profile(manager, values)
    auto_start = _require_control(paths, profile, "open-tab")
    url = str(values.get("url") or "about:blank").strip()
    if url != "about:blank":
        try:
            validate_url(url)
        except ValidationError as exc:
            raise BackendError(str(exc), "invalid_input") from exc
    try:
        res = send_controller_command(
            profile.data_dir,
            cmd="open_tab",
            args={"url": url},
            runtime_dir=paths.runtime_dir / profile.id,
            auto_start_headless=auto_start,
            **_identity_preset_kwargs(profile),
        )
    except AccessRestricted:
        raise
    except Exception as exc:
        category = getattr(exc, "category", None) or error_category(str(exc))
        raise BackendError(
            "Could not verify the browser operation. Check the session before retrying.", category
        ) from None

    tab_info = res.get("tab", {})
    body = Text("Opened tab ", style="green")
    body.append(f"[{tab_info.get('index', 0)}]", style="bold cyan")
    body.append(f": {display_url(tab_info.get('url', url))}")
    return body


def _read_page(paths: DataPaths, profile: Profile, values: dict[str, object]) -> Text:
    url_raw = str(values.get("url") or "").strip()
    url = url_raw if url_raw else None
    if url:
        try:
            validate_url(url)
        except ValidationError as exc:
            raise BackendError(str(exc), "invalid_input") from exc
    res = _send_tab_action(paths, profile, values, READ_SELECTED_TAB, {"url": url}, timeout=40.0)

    title = res.get("title", "")
    content = res.get("content", "")
    page_url = res.get("url", "")
    body = Text()
    if title:
        body.append(f"# {title}\n", style="bold cyan")
        body.append(f"{display_url(page_url)}\n\n", style="dim")
    body.append(content or "(empty content)")
    return body


def _screenshot(paths: DataPaths, profile: Profile, values: dict[str, object]) -> Text:
    url_raw = str(values.get("url") or "").strip()
    url = url_raw if url_raw else None
    if url:
        try:
            validate_url(url)
        except ValidationError as exc:
            raise BackendError(str(exc), "invalid_input") from exc
    output_raw = str(values.get("output") or "").strip()
    full_page = bool(values.get("full_page"))
    if output_raw:
        out_path = Path(output_raw).expanduser()
        if out_path.suffix.lower() != ".png":
            raise BackendError("screenshot output must be a .png file", "invalid_input")
        if out_path.exists() and out_path.is_dir():
            raise BackendError(f"output path is a directory: {out_path}", "invalid_input")
        if not (out_path.parent if str(out_path.parent) else Path(".")).exists():
            raise BackendError(f"output directory does not exist: {out_path.parent}", "invalid_input")
    else:
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        from ..validation import capture_stem

        out_path = Path.cwd() / f"{capture_stem(profile)}-{timestamp}.png"
    resolved_output = out_path.resolve()
    if resolved_output.is_relative_to(Path(profile.data_dir).resolve()):
        raise BackendError("Save the screenshot outside the profile's browser-data folder.", "invalid_input")
    res = _send_tab_action(
        paths,
        profile,
        values,
        SCREENSHOT_SELECTED_TAB,
        {"url": url, "output": str(resolved_output), "full_page": full_page},
        timeout=60.0,
    )

    body = Text()
    body.append("Screenshot saved: ", style="green")
    body.append(str(res.get("output", out_path)), style="bold")
    if res.get("title"):
        body.append(f"\nPage: {res['title']}", style="dim")
    if res.get("bytes"):
        body.append(f"\nSize: {res['bytes']} bytes", style="dim")
    return body


def _read_cookies(
    paths: DataPaths, profile: Profile, session: CookieSession | None = None
) -> list[dict[str, Any]]:
    auto_start = _require_control(paths, profile, "cookies")
    options: dict[str, Any] = {"cookie_session": session} if session is not None else {}
    try:
        res = send_controller_command(
            profile.data_dir,
            cmd="cookies",
            **options,
            args={},
            runtime_dir=paths.runtime_dir / profile.id,
            auto_start_headless=auto_start,
            **_identity_preset_kwargs(profile),
        )
        cookies = res["cookies"]
        if not isinstance(cookies, list) or not all(isinstance(item, dict) for item in cookies):
            raise ValueError
        return cookies
    except Exception:
        raise BackendError(
            "Could not read cookies. Check the browser session.", "browser_launch_failed"
        ) from None


def _cookies(paths: DataPaths, manager: ProfileManager, values: dict[str, object]) -> Text:
    from ..commands.automation import (
        _apply_cookie_filters,
        _cookie_domain_summary,
        _cookies_to_netscape,
        _parse_cookie_file,
    )

    try:
        scope = CookieScope.parse(values)
    except ValueError as exc:
        raise BackendError(str(exc), "invalid_input") from exc
    profile = _resolve_profile(manager, values)
    if scope.clear:
        approval = values.get("_approval")
        runtime = CookieSession.identity(read_runtime_state(paths, profile))
        if approval != CookieDeletion.for_profile(paths.root, profile, scope, runtime):
            raise BackendError("Review and confirm cookie deletion again.", "invalid_input")
        return _cookies_clear(paths, manager, profile, scope, runtime)
    output_raw = str(values.get("output") or "").strip()
    load_raw = str(values.get("load") or "").strip()
    format_name = str(values.get("format") or "json").strip().lower()
    use_netscape = format_name == "netscape"

    if load_raw:
        source = Path(load_raw).expanduser()
        if not source.is_file():
            raise BackendError(
                f"cannot read cookie file: '{source}' does not exist or is not a file", "invalid_input"
            )
        try:
            set_cookies = _parse_cookie_file(source.read_text(encoding="utf-8"), source)
        except (ValueError, OSError):
            raise BackendError("Could not read cookie file. Check its format.", "invalid_input") from None
        auto_start = _require_control(paths, profile, "cookies")
        try:
            res = send_controller_command(
                profile.data_dir,
                cmd="set_cookies",
                args={"set_cookies": set_cookies},
                runtime_dir=paths.runtime_dir / profile.id,
                auto_start_headless=auto_start,
                **_identity_preset_kwargs(profile),
            )
            added = int(res.get("added", len(set_cookies)))
            total = int(res.get("total_cookies", added))
        except Exception:
            raise BackendError(
                "Cookie import failed. Check the browser session.", "browser_launch_failed"
            ) from None
        return (
            Text("Imported ", style="green")
            .append(f"{added}", style="bold")
            .append(f" cookie(s) into '{profile.name}' (jar now holds {total}).")
        )

    cookies_list = _apply_cookie_filters(
        _read_cookies(paths, profile),
        domains=list(scope.domains),
        session_only=bool(values.get("session_only")),
    )
    if bool(values.get("redact_values")):
        cookies_list = [{**c, "value": ""} for c in cookies_list]

    if output_raw:
        out_path = Path(output_raw).expanduser()
        try:
            if use_netscape:
                write_private_text(out_path, "\n".join(_cookies_to_netscape(cookies_list)) + "\n")
            else:
                write_private_json(out_path, cookies_list)
            body = Text("Exported ", style="green")
            body.append(f"{len(cookies_list)}", style="bold")
            body.append(f" cookie(s) to '{out_path}' ({'netscape' if use_netscape else 'json'}).")
            return body
        except OSError as exc:
            raise BackendError(f"could not write cookies to '{out_path}': {exc}", "storage_error") from exc

    if use_netscape:
        return Text("\n".join(_cookies_to_netscape(cookies_list)))
    body = Text(json.dumps(cookies_list, indent=2))
    summary = _cookie_domain_summary(cookies_list)
    if summary:
        body.append(f"\nDomains: {summary}", style="dim")
    return body


def _cookies_clear(
    paths: DataPaths, manager: ProfileManager, profile: Profile, scope: CookieScope, runtime: str | None
) -> Text:
    from ..commands.automation import _apply_cookie_filters

    session = CookieSession(runtime, check_initial=True)
    matches = _apply_cookie_filters(
        _read_cookies(paths, profile, session), domains=list(scope.domains), session_only=False
    )
    if any(cookie.get("partitionKey") for cookie in matches):
        raise BackendError("partitioned cookie deletion is not supported", "invalid_input")
    keys = ("name", "domain", "path")
    if any(not isinstance(c.get(k), str) or not c[k] for c in matches for k in keys):
        raise BackendError("Incomplete cookie identity. No cookies deleted.", "invalid_input")
    entries = [{key: c[key] for key in keys} for c in matches]
    if not entries:
        return Text("No matching cookies to delete.", style="dim")
    try:
        current = manager.get(profile.id)
    except ProfileNotFoundError:
        raise BackendError("Selected profile no longer exists.", "not_found") from None
    if current != profile:
        raise BackendError("Profile changed. Review cookie deletion again.", "invalid_input")
    _require_control(paths, current, "cookies")
    try:
        deleted = send_controller_command(
            profile.data_dir,
            cmd="delete_cookies",
            cookie_session=session,
            args={"delete_cookies": entries},
            runtime_dir=paths.runtime_dir / profile.id,
            auto_start_headless=False,
            **_identity_preset_kwargs(profile),
        )
        removed = int(deleted["deleted"])
        total = int(deleted["total_cookies"])
    except Exception:
        raise BackendError(
            "Cookie deletion could not be verified. Check the browser before retrying.",
            "cookie_delete_failed",
        ) from None
    return (
        Text("Deleted ", style="green")
        .append(f"{removed}", style="bold")
        .append(f" cookie(s) from '{profile.name}' (jar now holds {total}).")
    )


def _render_list(rows: list[ProfileRow]) -> Text:
    if not rows:
        return Text("No profiles found.", style="dim")
    table = Table(show_header=True, box=None, padding=(0, 2, 0, 0))
    table.add_column("ID", style="cyan")
    table.add_column("NAME", style="bold")
    table.add_column("ENGINE")
    table.add_column("STATUS")
    table.add_column("SIZE", justify="right")
    for row in rows:
        table.add_row(
            row.profile.id,
            row.profile.name,
            row.session_engine or effective_engine(row.profile),
            _status_text(row.status, row.pid),
            format_size(row.size_bytes),
        )
    return _table_text(table)


def _table_text(table: Table) -> Text:
    from rich.console import Console

    console = Console(width=200, legacy_windows=False)
    with console.capture() as capture:
        console.print(table)
    return Text.from_ansi(capture.get().rstrip())


def _render_doctor(checks: list[DiagnosticCheck]) -> Text:
    body = Text()
    marks = {STATUS_OK: ("✓", "green"), STATUS_WARNING: ("!", "yellow"), STATUS_FAILED: ("✗", "red")}
    for check in checks:
        mark, color = marks.get(check.status, (" ", "dim"))
        body.append(f" {mark} ", style=color)
        body.append(f"{check.id:<24}", style="bold")
        body.append(f"{check.status.upper():<8}", style=color)
        body.append(check.summary)
        body.append("\n")
    actionable = [check for check in checks if check.action]
    if actionable:
        body.append("\nSuggested Actions:\n", style="bold")
        for check in actionable:
            body.append(f"  - {check.id}: {check.action}\n", style="dim")
    failed = any(check.status == STATUS_FAILED for check in checks)
    if failed:
        body.append("\nResult: UNHEALTHY", style="bold red")
    else:
        body.append("\nResult: healthy", style="bold green")
    return body


def _render_logs(paths: DataPaths, values: dict[str, object]) -> Text:
    raw_target = str(values.get("profile") or "").strip()
    profile_id: str | None = None
    if not raw_target:
        raise BackendError("Choose a profile or All Profiles.", "invalid_input")
    if raw_target != ALL_PROFILES:
        manager = _manager(paths)
        profile_id = _require_profile(manager, raw_target, values).id
    raw_last = str(values.get("last") or "").strip()
    last_n = int(raw_last) if raw_last.isdigit() and int(raw_last) > 0 else 25
    entries = recent_logs(paths, profile_id, last_n)
    if not entries:
        return Text("No log entries found.", style="dim")
    body = Text()
    for entry in entries:
        body.append(f"[{entry.get('timestamp', '')}] ", style="dim")
        level = str(entry.get("level", "INFO"))
        level_style = "yellow" if level in ("WARNING", "ERROR") else "cyan"
        body.append(f"[{level}] ", style=level_style)
        body.append(f"[{entry.get('event', '')}] ", style="bold")
        body.append(f"(profile: {entry.get('profile_id', '-')}, engine: {entry.get('engine', '-')})\n")
        details = entry.get("details")
        if isinstance(details, dict):
            for key, value in details.items():
                body.append(f"    {key}: {value}\n", style="dim")
    return body


def _create(manager: ProfileManager, values: dict[str, object]) -> Text:
    name = str(values.get("name") or "").strip()
    engine = str(values.get("engine") or "").strip().lower() or None
    try:
        profile = manager.create(name, engine=engine)
    except ValueError as exc:
        raise BackendError(str(exc), "invalid_input") from exc
    except Exception as exc:
        raise BackendError(str(exc), "storage_error") from exc
    return Text(f"Created profile '{profile.name}' ({profile.id})", style="green")


def _show(paths: DataPaths, manager: ProfileManager, values: dict[str, object]) -> Text:
    row = _row_for(paths, _resolve_profile(manager, values))
    table = _kv_table(f"Profile: {row.name}")
    for label, value in profile_card(paths, row):
        table.add_row(label + ":", value)
    return _table_text(table)


def _close(manager: ProfileManager, values: dict[str, object]) -> Text:
    profile = _resolve_profile(manager, values)
    try:
        close_controller(profile.data_dir, runtime_dir=manager.runtime_path(profile.id))
    except ProfileRunningError as exc:
        if getattr(exc, "stopped", False):
            return Text(f"'{profile.name}' is not running.", style="yellow")
        raise
    return Text(f"Closed '{profile.name}'.", style="green")


def _rename(manager: ProfileManager, values: dict[str, object]) -> Text:
    profile = _resolve_profile(manager, values)
    old_name = profile.name
    new_name = str(values.get("new_name") or "").strip()
    try:
        renamed = manager.rename(profile, new_name)
    except ValueError as exc:
        raise BackendError(str(exc), "invalid_input") from exc
    body = Text(f"Renamed profile to '{renamed.name}' ({renamed.id})", style="green")
    if old_name != renamed.name:
        body.append(f"\n  {old_name} -> {renamed.name}", style="dim")
    return body


def _set_engine(manager: ProfileManager, values: dict[str, object]) -> Text:
    profile = _resolve_profile(manager, values)
    engine = str(values.get("engine") or "").strip().lower()
    if engine not in VALID_ENGINES:
        raise BackendError("engine must be 'direct', 'playwright' or 'manual'", "invalid_input")
    old_engine = profile.engine or "(unset)"
    try:
        updated = manager.set_engine(profile, engine)
    except ValueError as exc:
        raise BackendError(str(exc), "invalid_input") from exc
    body = Text(f"Set engine to '{engine}' for profile '{updated.name}' ({updated.id})", style="green")
    if old_engine != engine:
        body.append(f"\n  {old_engine} -> {engine}", style="dim")
    return body


def _delete(manager: ProfileManager, values: dict[str, object]) -> Text:
    profile = _resolve_profile(manager, values)
    try:
        selected = values.get("_selection")
        plan = values.get("_plan")
        if isinstance(plan, OperationPlan) and plan.targets.get(profile.id) != (
            profile.identity,
            profile.name,
        ):
            raise BackendError("Profile changed. Preview deletion again.", "conflict")
        if plan is None and isinstance(selected, ProfileSelection) and selected.name != profile.name:
            raise BackendError("Profile renamed. Confirm deletion again.", "conflict")
        manager.delete(profile)
    except (BackendError, ProfileChangedError):
        raise
    except ProfileRunningError as exc:
        raise BackendError(str(exc), "profile_active") from exc
    except Exception as exc:
        raise BackendError(str(exc), "storage_error") from exc
    return Text(f"Deleted '{profile.name}'.", style="green")


def _selected_profiles(
    manager: ProfileManager, target: str | None, values: dict[str, object]
) -> list[Profile]:
    if target is None:
        profiles = manager.list_profiles()
        if not profiles:
            raise BackendError("no profiles found to backup", "not_found")
        return profiles
    return [_require_profile(manager, target, values)]


def _backup_inputs(values: dict[str, object]) -> tuple[str | None, Path, bool, bool]:
    target = str(values.get("target") or "").strip()
    output_raw = str(values.get("output") or "").strip()
    if not target:
        raise BackendError("Choose a profile or All Profiles.", "invalid_input")
    if not output_raw:
        raise BackendError("an output archive path is required", "invalid_input")
    return (
        None if target == ALL_PROFILES else target,
        Path(output_raw).expanduser(),
        bool(values.get("force")),
        bool(values.get("exclude_cache", True)),
    )


def _backup(paths: DataPaths, manager: ProfileManager, values: dict[str, object]) -> Text:
    target, output, force, exclude_cache = _backup_inputs(values)
    profiles = _selected_profiles(manager, target, values)
    plan = values.get("_plan")
    if isinstance(plan, OperationPlan) and (
        plan.targets != {p.id: (p.identity, p.name) for p in profiles}
        or plan.target_tags != {p.id: tuple(p.tags) for p in profiles}
    ):
        raise BackendError("Backup selection changed. Preview the backup again.", "conflict")
    try:
        report = create_backup_archive(
            profiles=profiles,
            data_paths=paths,
            output_file=output,
            force=force,
            exclude_cache=exclude_cache,
            verify_selection=True,
        )
    except Exception as exc:
        raise BackendError(str(exc), getattr(exc, "category", None) or error_category(str(exc))) from exc
    body = Text("Backup created successfully: ", style="green")
    body.append(str(report.output_path), style="bold")
    body.append(
        f"\nProfiles: {report.total_profiles} | Files: {report.total_files}"
        f" | Size: {format_size(report.total_bytes)}",
        style="dim",
    )
    for item in report.profiles:
        body.append(f"\n  + {item.name} ({item.id})", style="green")
        body.append(f" - {item.file_count} files ({format_size(item.total_bytes)})", style="dim")
    return body


def _restore_inputs(values: dict[str, object]) -> tuple[Path, bool]:
    archive_raw = str(values.get("archive") or "").strip()
    if not archive_raw:
        raise BackendError("an archive path is required", "invalid_input")
    return Path(archive_raw).expanduser(), bool(values.get("force"))


def _restore(paths: DataPaths, values: dict[str, object]) -> Text:
    archive, force = _restore_inputs(values)
    plan = values.get("_plan")
    try:
        report = restore_backup_archive(
            archive_path=archive,
            data_paths=paths,
            overwrite=force,
            expected_targets=plan.targets if isinstance(plan, OperationPlan) else None,
            expected_digest=plan.archive_digest if isinstance(plan, OperationPlan) else None,
            expected_tags=plan.target_tags if isinstance(plan, OperationPlan) else None,
        )
    except Exception as exc:
        category = getattr(exc, "category", None) or error_category(str(exc))
        raise BackendError(str(exc), category) from exc
    body = Text("Restore completed from archive: ", style="green")
    body.append(str(report.archive_path), style="bold")
    body.append(
        f"\nRestored: {report.total_restored} | Files: {report.total_files}"
        f" | Size: {format_size(report.total_bytes)}",
        style="dim",
    )
    for item in report.restored:
        if item.message != "successfully restored":
            body.append(f"\n{item.message}", style="yellow")
        body.append(f"\n  + {item.name} ({item.id})", style="green")
    for item in report.skipped:
        body.append(f"\n  = {item.name} ({item.id})", style="yellow")
        body.append(f" - {item.message}", style="dim")
    return body


def storage_summary(rows: list[ProfileRow]) -> tuple[int, str]:
    running = sum(1 for row in rows if row.status in ("running", "starting"))
    total_bytes = sum(row.size_bytes or 0 for row in rows)
    return running, format_size(total_bytes)
