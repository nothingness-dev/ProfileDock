"""Management-only MCP tools. No page attachment or automatic browser startup."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..validation import ENGINE_OPTIONS

if TYPE_CHECKING:
    from ..profile_manager import ProfileManager

_PROFILE = {"profile_id": {"type": "string"}}


def _tool(name: str, description: str, properties: dict[str, Any], required: str) -> dict[str, Any]:
    return {
        "name": name,
        "description": description,
        "inputSchema": {"type": "object", "properties": properties, "required": [required]},
    }


MANAGEMENT_TOOLS = [
    _tool(
        "profile_create",
        "Create a persistent profile. Defaults to manual.",
        {"name": {"type": "string"}, "engine": {"type": "string", "enum": list(ENGINE_OPTIONS)}},
        "name",
    ),
    _tool(
        "profile_capabilities",
        "Report supported features and local control readiness.",
        _PROFILE,
        "profile_id",
    ),
    _tool(
        "profile_launch_preview",
        "Validate a saved launch without starting a browser.",
        {**_PROFILE, "tabs": {"type": "integer"}, "headless": {"type": "boolean"}},
        "profile_id",
    ),
    _tool("profile_metrics", "Sample local process and storage usage.", _PROFILE, "profile_id"),
    _tool(
        "profile_backup",
        "Back up a stopped profile locally. Returns only an archive ID and size.",
        _PROFILE,
        "profile_id",
    ),
    _tool(
        "profile_restore",
        "Restore a local ProfileDock backup without overwriting existing profiles.",
        {"archive_id": {"type": "string"}},
        "archive_id",
    ),
]
MANAGEMENT_NAMES = frozenset(tool["name"] for tool in MANAGEMENT_TOOLS)


def launch_preview(args: dict[str, Any]) -> dict[str, Any]:
    from ..capabilities import preview_launch
    from ..launch_service import build_launch_plan, preview_tabs
    from .diagnostics import read_profile

    profile = read_profile(args["profile_id"])
    tabs = preview_tabs(profile, args.get("tabs"))
    return preview_launch(build_launch_plan(profile, tabs=tabs), headless=args.get("headless", False))


def manage(manager: ProfileManager, name: str, args: dict[str, Any]) -> dict[str, Any]:
    from ..data_root import _is_link, ensure_within_root

    if name == "profile_create":
        profile = manager.create(args["name"], engine=args.get("engine", "manual"))
        return {"profile_id": profile.id, "engine": profile.engine}
    if name == "profile_restore":
        from ..restore import restore_backup_archive

        key = args["archive_id"]
        if not re.fullmatch("[0-9a-f]{32}", key):
            raise ValueError("Invalid archive ID")
        archive = manager.paths.backups_dir / f"{key}.tar.gz"
        ensure_within_root(archive, manager.paths.root)
        if _is_link(archive) or not archive.is_file():
            raise ValueError("Local archive unavailable")
        restored = restore_backup_archive(archive, manager.paths, overwrite=False)
        return {"restored": restored.total_restored, "skipped": len(restored.skipped)}
    profile = manager.resolve(args["profile_id"])
    runtime = manager.runtime_path(profile.id)
    if name == "profile_capabilities":
        from ..capabilities import runtime_report

        return runtime_report(profile, runtime)
    if name == "profile_metrics":
        from ..metrics import get_profile_metrics

        data = get_profile_metrics(profile, runtime).to_dict()
        data.pop("name", None)
        return data
    if name == "profile_backup":
        from ..backup import create_backup_archive

        key = uuid4().hex
        output = manager.paths.backups_dir / f"{key}.tar.gz"
        ensure_within_root(output, manager.paths.root)
        report = create_backup_archive([profile], manager.paths, output, verify_selection=True)
        return {"archive_id": key, "bytes": report.total_bytes}
    raise KeyError(name)
