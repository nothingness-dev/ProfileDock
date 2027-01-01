import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import typer

from ..cli_support import (
    _non_interactive,
    emit_json,
    fail,
    fail_exception,
    format_cpu_percent,
    format_size_bytes,
    redact_proxy,
    resolve_engine,
    selected_paths,
)
from ..launch_service import (
    LaunchPlan,
    build_launch_plan,
    execute_launch,
    launch_batch_profile,
    launch_warnings,
)
from ..logger import generate_correlation_id, write_log_entry
from ..process_manager import (
    BrowserLaunchError,
    ProfileRunningError,
)
from ..profile_manager import AmbiguousProfileError, ProfileManager, ProfileNotFoundError
from ..redaction import terminal_text
from ..storage import StorageError
from ..terminal import is_stdout_tty
from ..validation import VALID_ENGINES, ValidationError

if TYPE_CHECKING:
    from ..models import Profile


def _get_manager() -> ProfileManager:
    from ..cli import manager

    return manager()


@dataclass
class _LaunchOptions:
    profile: "Profile"
    plan: "LaunchPlan"
    engine: str
    tabs: int
    urls: list[str]
    browser: str | None
    width: int | None
    height: int | None


def _resolve_launch_options(
    profile_id: str,
    tabs: int | None,
    engine: str | None,
    browser: str | None,
    url: list[str] | None,
    proxy: str | None = None,
    user_agent: str | None = None,
    locale: str | None = None,
    timezone: str | None = None,
    *,
    selected: "Profile | None" = None,
    json_output: bool = False,
) -> _LaunchOptions:
    from ..launch_service import resolve_launch_tabs

    manager = _get_manager()
    profile = manager.resolve(profile_id) if selected is None else manager.get(profile_id)
    if selected is not None and selected.identity != profile.identity:
        raise ProfileNotFoundError("Selected profile changed. Review the batch again.")
    target_tabs = tabs
    if target_tabs is None:
        target_tabs = resolve_launch_tabs(profile, None)
    if target_tabs is None:
        if json_output or _non_interactive.get():
            raise ValidationError("tab count is required in non-interactive mode; use --tabs")
        target_tabs = typer.prompt("How many tabs do you want to open?", type=int)
    try:
        plan = build_launch_plan(
            profile,
            engine=engine,
            tabs=target_tabs,
            urls=list(url) if url else None,
            browser=browser,
            proxy=proxy,
            user_agent=user_agent,
            locale=locale,
            timezone=timezone,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    return _LaunchOptions(
        profile=profile,
        plan=plan,
        engine=plan.engine,
        tabs=plan.tabs,
        urls=list(plan.urls),
        browser=plan.browser,
        width=plan.window_width,
        height=plan.window_height,
    )


def set_engine_command(
    profile_id: str = typer.Argument(..., help="Profile ID, unique ID prefix, or exact name."),
    engine: str = typer.Argument(..., help="Engine to use: 'direct', 'playwright' or 'manual'"),
) -> None:
    """Set the profile-level default engine.

    A stored launch-config engine (config set) still overrides this value.
    """
    clean_engine = engine.strip().lower()
    if clean_engine not in VALID_ENGINES:
        fail("engine must be 'direct', 'playwright' or 'manual'")
    try:
        manager = _get_manager()
        selected = manager.resolve(profile_id)
        old_engine = selected.engine
        profile = manager.set_engine(selected, clean_engine)
    except (ProfileNotFoundError, AmbiguousProfileError, StorageError, ValidationError, ValueError) as exc:
        fail_exception(exc)
    typer.echo(f"Set engine to '{clean_engine}' for profile '{terminal_text(profile.name)}' ({profile.id})")
    if old_engine != clean_engine:
        typer.echo(f"  {old_engine or '(unset)'} -> {clean_engine}")


def tags_command(
    profile_id: str = typer.Argument(..., help="Profile ID, unique ID prefix, or exact name."),
    tags: list[str] | None = typer.Argument(
        None, help="Tags replacing the profile's current list. Use --clear to remove all."
    ),
    clear: bool = typer.Option(
        False,
        "--clear",
        help="Clear all tags from the profile.",
    ),
) -> None:
    """Set a profile's fleet tags."""
    if clear and tags:
        fail("--clear cannot be combined with tags")
    if not clear and not tags:
        fail("provide at least one tag or use --clear")
    cleaned: list[str] = [] if clear else list(tags or [])
    try:
        profile = _get_manager().set_tags(profile_id, cleaned)
    except (ProfileNotFoundError, AmbiguousProfileError, StorageError, ValidationError, ValueError) as exc:
        fail_exception(exc)
    if profile.tags:
        typer.echo(f"Tags for '{terminal_text(profile.name)}': {terminal_text(', '.join(profile.tags))}")
    else:
        typer.echo(f"Tags for '{terminal_text(profile.name)}' cleared.")


def proxy_test_command(
    profile_id: str | None = typer.Argument(
        None, help="Profile ID, prefix, or name to read the stored proxy from."
    ),
    proxy: str | None = typer.Option(
        None, "--proxy", help="Proxy URL to test (overrides the stored preset)."
    ),
    timeout: float = typer.Option(15.0, "--timeout", help="Seconds to wait for the geo response."),
    write: bool = typer.Option(
        False,
        "--write",
        help="Apply the suggested timezone (and locale when known) to the profile preset.",
    ),
) -> None:
    """Test HTTP(S) proxy egress and optionally save its timezone preset."""
    from ..proxy_test import ProxyTestError, proxy_test

    manager = _get_manager()
    effective_proxy = proxy
    profile = None
    if profile_id is not None:
        try:
            profile = manager.resolve(profile_id)
            if effective_proxy is None:
                effective_proxy = profile.launch_config.proxy if profile.launch_config else None
        except (
            ProfileNotFoundError,
            AmbiguousProfileError,
            StorageError,
            ValidationError,
            ValueError,
        ) as exc:
            fail_exception(exc)

    if effective_proxy is None:
        fail("proxy URL is required; pass --proxy or configure a profile preset")
    if write and profile is None:
        fail("--write requires a profile")
        return
    try:
        result = proxy_test(effective_proxy, timeout=timeout)
    except (ProxyTestError, ValidationError, ValueError) as exc:
        fail_exception(exc)
    if not result["ok"]:
        fail(result["error"] or "proxy test failed")
    typer.echo(f"proxy: {redact_proxy(effective_proxy)}")
    typer.echo(f"exit IP: {result['exit_ip']}")
    typer.echo(f"latency: {result['latency_ms']} ms")
    suggested = result["timezone"]
    typer.echo(f"egress timezone: {suggested or '(unknown)'}")
    if result.get("locale"):
        typer.echo(f"egress locale: {result['locale']}")
    if write:
        profile_to_write = profile
        if profile_to_write is None:
            fail("--write requires a profile")
            return
        updates: dict[str, Any] = {}
        if suggested:
            updates["timezone"] = suggested
        if result.get("locale"):
            updates["locale"] = result["locale"]
        if not updates:
            fail("no timezone/locale suggestion available to write")
        try:
            manager.apply_egress_suggestion(profile_to_write, **updates)
        except (ProfileNotFoundError, StorageError, ValidationError, ValueError) as exc:
            fail_exception(exc)
        written = ", ".join(f"{k}={v}" for k, v in updates.items())
        typer.echo(f"updated preset for '{terminal_text(profile_to_write.name)}': {written}")


def status_command(
    profile_id: str | None = typer.Argument(None, help="Profile ID, prefix, or name."),
    watch: bool = typer.Option(False, "--watch", "-w", help="Continuously poll and display live status."),
    interval: float = typer.Option(
        1.0, "--interval", "-i", help="Poll interval in seconds when using --watch."
    ),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
    metrics: bool = typer.Option(
        False,
        "--metrics",
        "-m",
        help="Include resource metrics: process-tree CPU %, resident memory, and disk footprint.",
    ),
) -> None:
    """Report runtime status of one profile or all profiles.

    Status values: stopped, starting, running, closing, crashed, stale, error.
    With --metrics, appends resource columns (CPU %, RSS, disk); with --watch,
    refreshes continuously until Ctrl+C.
    """
    from ..cli import _render_table, get_status, runtime_path

    if watch and (not math.isfinite(interval) or interval <= 0):
        fail("interval must be greater than 0")
    if watch and json_output:
        fail(
            "--watch cannot be combined with --json; poll 'profiledock status --json' from the caller instead"
        )

    def _metrics_dict(prof: Any, status_value: str) -> dict[str, Any]:
        from ..metrics import get_profile_metrics

        return get_profile_metrics(
            prof,
            runtime_dir=runtime_path(prof),
            status=status_value,
            cpu_sample_interval=0.2,
        ).to_dict()

    def _status_engine(prof: Any, status: str) -> str:
        from ..engine import session_engine

        if status in {"running", "starting", "closing"}:
            return session_engine(prof, runtime_path(prof))
        return resolve_engine(None, prof)

    def _render_once() -> None:
        if profile_id is not None:
            profile = _get_manager().resolve(profile_id)
            profiles = [profile]
            single = True
        else:
            profiles = _get_manager().list_profiles()
            single = False

        if json_output:
            items = []
            for prof in profiles:
                st = get_status(
                    prof.data_dir, effective=True, clean_stale=False, runtime_dir=runtime_path(prof)
                )
                item: dict[str, Any] = {
                    "id": prof.id,
                    "name": prof.name,
                    "engine": _status_engine(prof, st),
                    "status": st,
                }
                if metrics:
                    item["metrics"] = _metrics_dict(prof, st)
                items.append(item)
            emit_json("status", items)
            return

        if not profiles:
            typer.echo("No profiles found.")
            return

        if single:
            prof = profiles[0]
            st = get_status(prof.data_dir, effective=True, clean_stale=False, runtime_dir=runtime_path(prof))
            eng = _status_engine(prof, st)
            line = f"{prof.id}\t{terminal_text(prof.name)}\t{eng}\t{st}"
            if metrics:
                m = _metrics_dict(prof, st)
                live = m["live"]
                cpu = format_cpu_percent(live["total_cpu_percent"]) if live else "-"
                rss = format_size_bytes(int(live["total_memory_rss_bytes"])) if live else "-"
                disk = format_size_bytes(m["storage"]["total_bytes"])
                line += f"\t{cpu}\t{rss}\t{disk}"
            typer.echo(line)
        else:
            table = [["ID", "NAME", "ENGINE", "STATUS"]]
            if metrics:
                table = [["ID", "NAME", "ENGINE", "STATUS", "CPU%", "RSS", "PROCS", "TABS", "DISK"]]
            for prof in profiles:
                st = get_status(
                    prof.data_dir, effective=True, clean_stale=False, runtime_dir=runtime_path(prof)
                )
                eng = _status_engine(prof, st)
                if metrics:
                    m = _metrics_dict(prof, st)
                    live = m["live"]
                    table.append(
                        [
                            prof.id,
                            prof.name,
                            eng,
                            st,
                            format_cpu_percent(live["total_cpu_percent"]) if live else "-",
                            format_size_bytes(int(live["total_memory_rss_bytes"])) if live else "-",
                            str(live["process_count"]) if live else "-",
                            str(live["tab_count"]) if live and live["tab_count"] is not None else "-",
                            format_size_bytes(m["storage"]["total_bytes"]),
                        ]
                    )
                else:
                    table.append([prof.id, prof.name, eng, st])
            typer.echo(_render_table(table))

    try:
        if not watch:
            _render_once()
        else:
            import time

            interactive = is_stdout_tty()
            first_frame = True
            while True:
                if not json_output:
                    if interactive:
                        typer.echo("\033[2J\033[H", nl=False)
                    elif not first_frame:
                        typer.echo()
                first_frame = False
                try:
                    _render_once()
                except StorageError as exc:
                    typer.echo(f"status refresh skipped: {exc}", err=True)
                time.sleep(interval)
    except KeyboardInterrupt:
        pass
    except (ProfileNotFoundError, AmbiguousProfileError, StorageError) as exc:
        fail_exception(exc)


def launch_command(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview one launch without modifying the profile."
    ),
    profile_id: str | None = typer.Argument(
        None, help="Profile ID, unique ID prefix, or exact name. Omit with --tag or --all."
    ),
    tabs: int | None = typer.Option(
        None, "--tabs", "-t", help="Number of tabs to open (at least 1). Prompts if no preset exists."
    ),
    tag: str | None = typer.Option(
        None,
        "--tag",
        help="Launch every profile carrying this tag, one after another.",
    ),
    all_profiles: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="Launch every profile, one after another.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit per-profile batch outcomes as JSON.",
    ),
    engine: str | None = typer.Option(
        None,
        "--engine",
        "-e",
        help="One-launch engine override: 'direct', 'playwright' or 'manual'",
    ),
    browser: str | None = typer.Option(
        None,
        "--browser",
        "-b",
        help="Browser name (chrome, chromium) or executable path for this launch.",
    ),
    url: list[str] | None = typer.Option(
        None,
        "--url",
        "-u",
        help="Start URL for one tab; repeat for multiple pages. Overrides stored start URLs.",
    ),
    headless: bool = typer.Option(
        False,
        "--headless",
        help="Run the browser in the background without a visible window. "
        "By default the launch opens a visible Chromium window.",
    ),
    wait_timeout: float = typer.Option(
        30.0,
        "--wait-timeout",
        help="Seconds to wait for the browser and controller to become fully ready.",
    ),
    proxy: str | None = typer.Option(
        None,
        "--proxy",
        help="Proxy for this launch, e.g. http://host:8080 or socks5://user:pass@host:1080. "
        "Overrides the stored preset. Credentials are never written to logs.",
    ),
    user_agent: str | None = typer.Option(
        None, "--user-agent", help="Custom user agent for this launch; overrides the stored preset."
    ),
    locale: str | None = typer.Option(
        None, "--locale", help="Browser locale for this launch, e.g. en-GB; overrides the stored preset."
    ),
    timezone: str | None = typer.Option(
        None,
        "--timezone",
        help="IANA timezone for this launch, e.g. Europe/Berlin; overrides the stored preset.",
    ),
) -> None:
    """Launch a profile's browser with its persistent data.

    Playwright launches open a visible Chromium window by default; pass
    --headless for a background launch. Login is always manual. Relaunching the
    same profile reuses its saved cookies, sessions, and history. A duplicate
    launch is refused while the profile is starting or already running.

    With ``--tag`` or ``--all``, every matching profile launches in turn; a
    per-profile failure is reported and never aborts the rest of the batch.
    """
    from ..cli import runtime_path, start_controller, start_direct_chrome

    if not math.isfinite(wait_timeout) or wait_timeout <= 0:
        fail("wait timeout must be greater than 0")
    if dry_run:
        from ..capabilities import preview_launch
        from ..launch_service import preview_tabs
        from .diagnostics import read_profile

        if not profile_id or tag is not None or all_profiles:
            fail("--dry-run requires a single profile")
        try:
            target = read_profile(profile_id)
            planned = build_launch_plan(
                target,
                engine=engine,
                tabs=preview_tabs(target, tabs),
                browser=browser,
                urls=url or None,
                proxy=proxy,
                user_agent=user_agent,
                locale=locale,
                timezone=timezone,
            )
            preview = preview_launch(planned, headless=headless)
        except (ValueError, OSError, ProfileNotFoundError, AmbiguousProfileError, StorageError) as exc:
            fail_exception(exc)
        if json_output:
            emit_json("launch", preview)
        else:
            for field, value in preview.items():
                typer.echo(f"{field}: {value}")
        return
    batch_profiles: list[Profile] | None = None
    if tag is not None or all_profiles:
        if profile_id is not None:
            fail("cannot specify both a profile identifier and --tag/--all")
        if tag is not None and all_profiles:
            fail("cannot specify both --tag and --all")
        manager = _get_manager()
        try:
            profiles = manager.list_by_tag(tag) if tag is not None else manager.list_profiles()
        except (
            StorageError,
            ProfileNotFoundError,
            AmbiguousProfileError,
            ValidationError,
            ValueError,
        ) as exc:
            fail_exception(exc)
        if not profiles:
            scope = f"tag '{tag}'" if tag is not None else "any profile"
            if json_output:
                emit_json(
                    "launch",
                    {"scope": scope, "started": 0, "failed": 0, "outcomes": []},
                )
            else:
                typer.echo(f"No profiles found for {terminal_text(scope)}.")
            return
        batch_profiles = profiles
    if profile_id is None and batch_profiles is None:
        fail("must specify a profile identifier or use --tag/--all")
    if json_output and batch_profiles is None:
        fail("--json requires --tag or --all")
    corr_id = generate_correlation_id()
    paths = selected_paths()
    if batch_profiles is not None:
        _launch_batch(
            batch_profiles,
            tabs=tabs,
            engine=engine,
            browser=browser,
            url=list(url) if url else None,
            headless=headless,
            wait_timeout=wait_timeout,
            proxy=proxy,
            user_agent=user_agent,
            locale=locale,
            timezone=timezone,
            json_output=json_output,
            log_dir=paths.logs_dir,
            correlation_id=corr_id,
        )
        return
    try:
        assert profile_id is not None
        opts = _resolve_launch_options(
            profile_id, tabs, engine, browser, url, proxy, user_agent, locale, timezone
        )
        plan = opts.plan
        profile = opts.profile
        active_engine = opts.engine
        target_tabs = opts.tabs
        target_browser = opts.browser
        width = opts.width
        height = opts.height
        if headless and active_engine != "playwright":
            fail("--headless requires the Playwright engine")
        if plan.proxy and active_engine == "direct" and "@" in plan.proxy:
            fail(
                "direct engine does not support proxy credentials; use the playwright engine",
                hint="re-run with --engine playwright, or store a credentialess proxy",
            )

        write_log_entry(
            log_dir=paths.logs_dir,
            level="INFO",
            event="browser_launch_requested",
            profile_id=profile.id,
            correlation_id=corr_id,
            engine=active_engine,
            command="launch",
            browser_path=target_browser,
            details={
                "tabs": target_tabs,
                "url_count": len(plan.urls),
                "window_width": width,
                "window_height": height,
                "proxy": redact_proxy(plan.proxy),
                "locale": plan.locale,
                "timezone": plan.timezone if active_engine == "playwright" else None,
            },
        )

        state = execute_launch(
            profile,
            plan,
            runtime_path(profile),
            start_direct=start_direct_chrome,
            start_playwright=start_controller,
            headless=headless,
            wait_timeout=wait_timeout,
        )
        write_log_entry(
            log_dir=paths.logs_dir,
            level="INFO",
            event="controller_spawned" if active_engine == "playwright" else "browser_process_spawned",
            profile_id=profile.id,
            correlation_id=corr_id,
            engine=active_engine,
            pid=state.get("controller_pid") or state.get("pid"),
            result="success",
            details={"headless": headless},
        )
        for warning in launch_warnings(plan):
            typer.echo(f"Warning: {warning}", err=True)
    except (
        ProfileNotFoundError,
        AmbiguousProfileError,
        StorageError,
        ProfileRunningError,
        BrowserLaunchError,
        ValueError,
        ValidationError,
    ) as exc:
        write_log_entry(
            log_dir=paths.logs_dir,
            level="ERROR",
            event="browser_launch_failed",
            correlation_id=corr_id,
            result="failed",
            error_category=getattr(exc, "category", type(exc).__name__),
            details={"error": str(exc)},
        )
        fail_exception(exc)

    try:
        _get_manager().mark_launched(profile.id, exact=True, expected=profile.identity)
    except (ProfileNotFoundError, AmbiguousProfileError, StorageError, ValueError) as exc:
        typer.echo(f"Warning: browser launched but launch timestamp was not saved: {exc}", err=True)
    label = terminal_text(profile.name)
    if active_engine == "playwright":
        mode = "headless" if headless else "visible"
        typer.echo(f"Launched '{label}' (engine: {active_engine}, {mode}) with {target_tabs} tab(s).")
        return
    typer.echo(f"Launched '{label}' (engine: {active_engine}) with {target_tabs} tab(s).")


def _launch_batch(
    profiles: list["Profile"],
    *,
    tabs: int | None,
    engine: str | None,
    browser: str | None,
    url: list[str] | None,
    headless: bool,
    wait_timeout: float,
    proxy: str | None,
    user_agent: str | None,
    locale: str | None,
    timezone: str | None,
    json_output: bool,
    log_dir: Any,
    correlation_id: str,
) -> None:
    from ..cli import runtime_path, start_controller, start_direct_chrome

    outcomes: list[dict[str, Any]] = []
    for selected in profiles:
        profile_id = selected.id
        try:
            opts = _resolve_launch_options(
                profile_id,
                tabs,
                engine,
                browser,
                url,
                proxy,
                user_agent,
                locale,
                timezone,
                selected=selected,
                json_output=json_output,
            )
        except (
            ProfileNotFoundError,
            AmbiguousProfileError,
            StorageError,
            ValueError,
            ValidationError,
        ) as exc:
            outcomes.append({"profile": profile_id, "status": "failed", "error": redact_proxy(str(exc))})
            continue
        profile = opts.profile
        try:
            warnings = launch_warnings(opts.plan)
            recorded = launch_batch_profile(
                _get_manager(),
                profile,
                opts.plan,
                runtime_dir=runtime_path,
                start_direct=start_direct_chrome,
                start_playwright=start_controller,
                headless=headless,
                wait_timeout=wait_timeout,
            )
        except (
            ProfileNotFoundError,
            AmbiguousProfileError,
            StorageError,
            ProfileRunningError,
            BrowserLaunchError,
            ValueError,
            ValidationError,
        ) as exc:
            write_log_entry(
                log_dir=log_dir,
                level="ERROR",
                event="browser_launch_failed",
                profile_id=profile.id,
                correlation_id=correlation_id,
                result="failed",
                error_category=getattr(exc, "category", type(exc).__name__),
                details={"error": redact_proxy(str(exc)), "mode": "launch_batch"},
            )
            outcomes.append(
                {
                    "profile": profile.id,
                    "name": profile.name,
                    "status": "failed",
                    "error": redact_proxy(str(exc)),
                }
            )
            continue
        if not recorded:
            warnings.append("Launch timestamp could not be saved.")
        outcome: dict[str, Any] = {"profile": profile.id, "name": profile.name, "status": "started"}
        if warnings:
            outcome["warnings"] = warnings
        outcomes.append(outcome)
    started = sum(1 for item in outcomes if item["status"] == "started")
    failed = len(outcomes) - started
    if json_output:
        emit_json("launch", {"started": started, "failed": failed, "outcomes": outcomes})
        return
    for item in outcomes:
        for warning in item.get("warnings", []):
            typer.echo(f"Warning: {item['profile']}: {warning}", err=True)
        label = terminal_text(item.get("name", item["profile"]))
        if item["status"] == "started":
            typer.echo(f"Launched '{label}'.")
        else:
            typer.echo(
                f"Failed '{label}': {terminal_text(item['error'])}",
                err=True,
            )
    typer.echo(f"{started} started, {failed} failed.")


def close_command(
    profile_id: str | None = typer.Argument(None, help="Profile ID, unique ID prefix, or exact name."),
    all_profiles: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="Close every profile. Conflicts with a profile identifier.",
    ),
    timeout: float = typer.Option(
        15.0,
        "--timeout",
        help="Seconds to wait for the browser and controller to terminate and flush data.",
    ),
) -> None:
    """Close a running profile's browser cleanly.

    Requests graceful shutdown, waits for the browser and controller processes
    to terminate and persistent data to flush, then removes runtime state.
    Recovers crashed runtime state and terminates only identity-verified
    orphan browser processes. Use --all to close every profile at once.
    """
    from ..cli import close_controller, runtime_path

    if not math.isfinite(timeout) or timeout <= 0:
        fail("timeout must be greater than 0")
    if all_profiles and profile_id is not None:
        fail("cannot specify both a profile identifier and --all")
    if not all_profiles and profile_id is None:
        fail("must specify a profile identifier or use --all to close all profiles")

    if all_profiles:
        manager = _get_manager()
        paths = selected_paths()
        corr_id = generate_correlation_id()
        try:
            profiles = manager.list_profiles()
        except (StorageError, ProfileNotFoundError, AmbiguousProfileError) as exc:
            fail_exception(exc)
        if not profiles:
            typer.echo("No profiles found.")
            return
        already_stopped = 0
        for profile in profiles:
            try:
                close_controller(profile.data_dir, timeout=timeout, runtime_dir=runtime_path(profile))
            except ProfileRunningError as exc:
                if not exc.stopped:
                    fail_exception(exc)
                already_stopped += 1
                write_log_entry(
                    log_dir=paths.logs_dir,
                    level="INFO",
                    event="browser_close_skipped",
                    profile_id=profile.id,
                    correlation_id=corr_id,
                    result="already_stopped",
                    details={"mode": "close_all"},
                )
                continue
            except (StorageError, BrowserLaunchError) as exc:
                write_log_entry(
                    log_dir=paths.logs_dir,
                    level="ERROR",
                    event="browser_close_failed",
                    profile_id=profile.id,
                    correlation_id=corr_id,
                    result="failed",
                    error_category=getattr(exc, "category", type(exc).__name__),
                    details={"error": str(exc), "mode": "close_all"},
                )
                fail_exception(exc)
            write_log_entry(
                log_dir=paths.logs_dir,
                level="INFO",
                event="browser_closed",
                profile_id=profile.id,
                correlation_id=corr_id,
                result="success",
                details={"mode": "close_all"},
            )
            typer.echo(f"Closed '{terminal_text(profile.name)}'.")
        if already_stopped:
            typer.echo(f"{already_stopped} profile(s) already stopped.")
        return

    corr_id = generate_correlation_id()
    paths = selected_paths()
    if profile_id is None:
        fail("must specify a profile identifier or use --all to close all profiles")
    try:
        profile = _get_manager().resolve(profile_id)
        close_controller(profile.data_dir, timeout=timeout, runtime_dir=runtime_path(profile))
    except ProfileRunningError as exc:
        if exc.stopped:
            fail(
                str(exc),
                category="profile_active",
                hint="the profile is already stopped; use 'profiledock status' to confirm",
            )
        fail_exception(exc)
    except (
        ProfileNotFoundError,
        AmbiguousProfileError,
        StorageError,
        BrowserLaunchError,
    ) as exc:
        write_log_entry(
            log_dir=paths.logs_dir,
            level="ERROR",
            event="browser_close_failed",
            correlation_id=corr_id,
            result="failed",
            error_category=getattr(exc, "category", type(exc).__name__),
            details={"error": str(exc)},
        )
        fail_exception(exc)
    write_log_entry(
        log_dir=paths.logs_dir,
        level="INFO",
        event="browser_closed",
        profile_id=profile.id,
        correlation_id=corr_id,
        engine=None,
        result="success",
    )
    typer.echo(f"Closed '{terminal_text(profile.name)}'.")
