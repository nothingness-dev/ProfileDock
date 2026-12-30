import typer

from ..cli_support import (
    compute_profile_size,
    confirm,
    emit_json,
    fail,
    fail_exception,
    format_cpu_percent,
    format_size_bytes,
    resolve_engine,
    safe_profile_dict,
    selected_paths,
)
from ..logger import generate_correlation_id, write_log_entry
from ..process_manager import ProfileRunningError
from ..profile_manager import AmbiguousProfileError, ProfileManager, ProfileNotFoundError
from ..redaction import terminal_text
from ..storage import StorageError
from ..validation import VALID_ENGINES, ValidationError


def _get_manager() -> ProfileManager:
    from ..cli import manager

    return manager()


def create_command(
    name: str = typer.Argument(..., help="Display name for the new profile."),
    engine: str | None = typer.Option(
        None,
        "--engine",
        "-e",
        help="Default engine for profile: 'direct' (default), 'manual' or 'playwright'",
    ),
) -> None:
    """Create a new isolated browser profile.

    Each profile gets its own persistent Chromium user-data directory, so
    cookies, sessions, and login state never leak between profiles.
    """
    if engine is not None:
        clean_engine = engine.strip().lower()
        if clean_engine not in VALID_ENGINES:
            fail("engine must be 'direct', 'playwright' or 'manual'")
        engine = clean_engine
    try:
        profile = _get_manager().create(name, engine=engine)
    except (StorageError, ValidationError, ValueError) as exc:
        fail_exception(exc)
    typer.echo(f"Created profile '{terminal_text(profile.name)}' ({profile.id})")


def list_command(
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """List all profiles with ID, name, engine, and runtime status."""
    from ..cli import _render_table, get_status, runtime_path

    try:
        profiles = _get_manager().list_profiles()
    except StorageError as exc:
        fail_exception(exc)
    if json_output:
        items = []
        for profile in profiles:
            status = get_status(
                profile.data_dir, effective=True, clean_stale=False, runtime_dir=runtime_path(profile)
            )
            items.append(safe_profile_dict(profile, status=status))
        emit_json("list", items)
        return
    if not profiles:
        typer.echo("No profiles found.")
        return
    table = [["ID", "NAME", "ENGINE", "STATUS"]]
    for profile in profiles:
        status = get_status(
            profile.data_dir, effective=True, clean_stale=False, runtime_dir=runtime_path(profile)
        )
        eng = resolve_engine(None, profile)
        table.append([profile.id, profile.name, eng, status])
    typer.echo(_render_table(table))


def show_command(
    profile_id: str = typer.Argument(..., help="Profile ID, unique ID prefix, or exact name."),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format."),
) -> None:
    """Show detailed information about one profile.

    Includes identity, effective engine, status, timestamps, data directory,
    disk usage, and the stored launch configuration when present.
    """
    from ..cli import _render_table, get_status, runtime_path

    try:
        profile = _get_manager().resolve(profile_id)
    except (ProfileNotFoundError, AmbiguousProfileError, StorageError) as exc:
        fail_exception(exc)
    status = get_status(
        profile.data_dir, effective=True, clean_stale=False, runtime_dir=runtime_path(profile)
    )
    data = safe_profile_dict(profile, status=status)
    from ..metrics import get_profile_metrics

    metrics = get_profile_metrics(
        profile, runtime_dir=runtime_path(profile), status=status, cpu_sample_interval=0.15
    )
    data["metrics"] = metrics.to_dict()
    if json_output:
        emit_json("show", data)
        return
    rows = [
        ["ID:", profile.id],
        ["Name:", profile.name],
        ["Engine:", resolve_engine(None, profile)],
        ["Status:", status],
        ["Created at:", profile.created_at],
        ["Data directory:", profile.data_dir],
        ["Disk usage:", format_size_bytes(compute_profile_size(profile.data_dir))],
        ["Last launched at:", profile.last_launched_at or "Never"],
    ]
    typer.echo(_render_table(rows))
    live = metrics.live
    storage = metrics.storage
    typer.echo()
    typer.echo("Resource usage:")
    resource_rows: list[list[str]] = [
        ["  CPU:", format_cpu_percent(live.total_cpu_percent) if live else "-"],
        ["  Memory (RSS):", format_size_bytes(int(live.total_memory_rss_bytes)) if live else "-"],
        ["  Processes:", str(live.process_count) if live else "-"],
        ["  Disk total:", format_size_bytes(storage.total_bytes)],
        ["    Browser data:", format_size_bytes(storage.browser_data_bytes)],
        ["    Cache:", format_size_bytes(storage.cache_bytes)],
        ["    Cookies:", format_size_bytes(storage.cookies_storage_bytes)],
        ["    Logs:", format_size_bytes(storage.logs_bytes)],
    ]
    typer.echo(_render_table(resource_rows))


def rename_command(
    profile_id: str = typer.Argument(..., help="Profile ID, unique ID prefix, or exact name."),
    new_name: str = typer.Argument(..., help="New display name for the profile."),
) -> None:
    """Rename a profile without touching its data.

    The profile ID, browser-data directory, and running session are unchanged.
    """
    clean_name = new_name.strip()
    if not clean_name:
        fail("profile name cannot be empty")
    try:
        manager = _get_manager()
        selected = manager.resolve(profile_id)
        old_name = selected.name
        profile = manager.rename(selected, clean_name)
    except (ProfileNotFoundError, AmbiguousProfileError, StorageError, ValidationError, ValueError) as exc:
        fail_exception(exc)
    typer.echo(f"Renamed profile to '{terminal_text(profile.name)}' ({profile.id})")
    if old_name != profile.name:
        typer.echo(f"  {terminal_text(old_name)} -> {terminal_text(profile.name)}")


def delete_command(
    profile_id: str = typer.Argument(..., help="Profile ID, unique ID prefix, or exact name."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview deletion without changing files or runtime state."
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Output the dry-run plan as JSON; requires --dry-run."
    ),
) -> None:
    """Delete a profile and permanently remove its browser data.

    Running profiles must be closed first. Deletion is permanent unless an
    independent backup archive exists.
    """
    if dry_run:
        from ..operation_plans import plan_delete
        from .previews import preview_operation

        preview_operation("delete", json_output, lambda paths: plan_delete(paths, profile_id))
        return
    if json_output:
        fail("--json requires --dry-run for delete")
    from ..cli import is_running, runtime_path

    corr_id = generate_correlation_id()
    paths = selected_paths()
    try:
        manager = _get_manager()
        profile = manager.resolve(profile_id)
        if is_running(profile.data_dir, runtime_path(profile)):
            fail("profile is running; close it first")
        if not yes and not confirm(f"Delete profile '{terminal_text(profile.name)}' and all browser data?"):
            raise typer.Abort()
        manager.delete(profile)
    except (
        ProfileRunningError,
        ProfileNotFoundError,
        AmbiguousProfileError,
        StorageError,
        OSError,
        ValidationError,
        ValueError,
    ) as exc:
        write_log_entry(
            log_dir=paths.logs_dir,
            level="ERROR",
            event="profile_delete_failed",
            correlation_id=corr_id,
            result="failed",
            error_category=getattr(exc, "category", type(exc).__name__),
            details={"error": str(exc)},
        )
        fail_exception(exc)
    write_log_entry(
        log_dir=paths.logs_dir,
        level="INFO",
        event="profile_deleted",
        profile_id=profile.id,
        correlation_id=corr_id,
        result="success",
        details={"name": profile.name},
    )
    typer.echo(f"Deleted '{terminal_text(profile.name)}'.")
