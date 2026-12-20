"""Read-only CLI entry points. Never prepare, migrate, or lock the data root."""

from typing import Any

import typer

from ..browser_detection import system_browser_executable
from ..capabilities import runtime_report
from ..cli_support import emit_json, fail_exception, selected_paths
from ..models import Profile
from ..profile_manager import AmbiguousProfileError, ProfileNotFoundError, resolve_profile
from ..profile_reader import load_profiles_read_only
from ..storage import StorageError


def read_profile(identifier: str) -> Profile:
    paths = selected_paths(prepare=False)
    return resolve_profile(load_profiles_read_only(paths), identifier)


def capabilities_command(
    profile_id: str = typer.Argument(...), json_output: bool = typer.Option(False, "--json")
) -> None:
    """Check capabilities without attaching to browser pages."""
    try:
        profile = read_profile(profile_id)
        report = runtime_report(profile, selected_paths(prepare=False).runtime_dir / profile.id)
    except (ValueError, OSError, ProfileNotFoundError, AmbiguousProfileError, StorageError) as exc:
        fail_exception(exc)
    if json_output:
        emit_json("capabilities", report)
    else:
        typer.echo(f"{profile.name} · {report['engine']} · {report['state']}")
        typer.echo(f"Automation: {report['automation_state']}")
        if report.get("recovery"):
            typer.echo(report["recovery"])
        for failure in report.get("startup_failures", []):
            typer.echo(f"Startup URL {failure['index'] + 1}: {failure['category']}")
        for key, enabled in report["capabilities"].items():
            typer.echo(f"{key}: {'yes' if enabled else 'no'}")


def browsers_command(json_output: bool = typer.Option(False, "--json")) -> None:
    """List installed browser aliases and paths without running them."""
    rows: list[dict[str, Any]] = []
    for alias in ("chrome", "chromium"):
        path = system_browser_executable(alias)
        rows.append({"alias": alias, "path": str(path) if path else None})
    if json_output:
        emit_json("browsers", rows)
    else:
        for row in rows:
            typer.echo(f"{row['alias']}: {row['path'] or 'not found'}")
