from collections.abc import Callable

import typer

from ..backup import BackupError
from ..cli_contract import EXIT_USER_ERROR
from ..cli_support import emit_json, redact_proxy, selected_paths
from ..data_root import DataPaths
from ..migration import MigrationError
from ..operation_plans import OperationPlan
from ..profile_manager import AmbiguousProfileError, ProfileNotFoundError
from ..restore import RestoreError
from ..storage import StorageError


def preview_operation(command: str, json_output: bool, build: Callable[[DataPaths], OperationPlan]) -> None:
    try:
        plan = build(selected_paths(prepare=False))
    except (
        BackupError,
        RestoreError,
        MigrationError,
        StorageError,
        ProfileNotFoundError,
        AmbiguousProfileError,
        OSError,
        ValueError,
    ) as exc:
        plan = OperationPlan(command, blockers=[redact_proxy(str(exc)) or "preview failed"])
    plan.notes.append("Preview only; no changes made. Execution rechecks current state.")
    if json_output:
        emit_json(command, plan.to_dict())
    else:
        typer.echo(f"Dry run: {command} ({'blocked' if plan.blockers else 'ready'})")
        for action in plan.actions:
            typer.echo(
                f"  {action['operation']}: {action.get('name', '')} {action.get('profile_id', '')}".rstrip()
            )
            for key, value in action.items():
                if key not in {"operation", "name", "profile_id"}:
                    typer.echo(f"    {key}: {value}")
        for blocker in plan.blockers:
            typer.echo(f"  Blocked: {blocker}")
        for note in plan.notes:
            typer.echo(f"  {note}")
    if plan.blockers:
        raise typer.Exit(EXIT_USER_ERROR)
