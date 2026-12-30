from __future__ import annotations

import json
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any

from .data_root import (
    DataPaths,
    DataRootError,
    _is_link,
    ensure_tree_safe,
    ensure_within_root,
    validate_path_component,
)
from .models import Profile, ProfileIdentity
from .process_manager import is_active_for_mutation
from .profile_manager import resolve_profile
from .profile_reader import load_profiles_read_only
from .structured_io import read_document
from .validation import profile_name_key


@dataclass
class OperationPlan:
    command: str
    actions: list[dict[str, Any]] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    archive_digest: str = field(default="", repr=False)
    target_tags: dict[str, tuple[str, ...]] = field(default_factory=dict, repr=False, kw_only=True)
    targets: dict[str, tuple[ProfileIdentity, str] | None] = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": True,
            "ready": not self.blockers,
            "actions": self.actions,
            "blockers": self.blockers,
            "notes": self.notes,
        }


def _destination(paths: DataPaths, profile_id: str) -> tuple[Path, Path]:
    validate_path_component(profile_id, "profile id")
    root, runtime = paths.profiles_dir / profile_id, paths.runtime_dir / profile_id
    for directory in (root, runtime):
        if _is_link(directory) or (directory.exists() and not directory.is_dir()):
            raise DataRootError("profile or runtime directory is unsafe", category="security_violation")
        ensure_within_root(directory, paths.root)
    state = runtime / "running.json"
    if _is_link(state) or (state.exists() and not state.is_file()):
        raise DataRootError("runtime state file is unsafe", category="security_violation")
    return root, runtime


def _managed_profile(paths: DataPaths, profile: Profile) -> tuple[Path, Path]:
    root, runtime = _destination(paths, profile.id)
    if ensure_within_root(Path(profile.data_dir), paths.root) != root / "browser-data":
        raise ValueError(f"unsafe profile data directory: {profile.id}")
    return root, runtime


def _active(plan: OperationPlan, paths: DataPaths, profile: Profile) -> None:
    _, runtime = _managed_profile(paths, profile)
    if is_active_for_mutation(profile.data_dir, runtime, read_only=True):
        plan.blockers.append(f"profile '{profile.name}' ({profile.id}) has active or ambiguous runtime state")


def plan_delete(paths: DataPaths, identifier: str, *, exact: bool = False) -> OperationPlan:
    profile = resolve_profile(load_profiles_read_only(paths), identifier, exact=exact)
    root, runtime = _managed_profile(paths, profile)
    for directory in (root, runtime):
        if directory.exists():
            ensure_tree_safe(directory, paths.root)
    plan = OperationPlan("delete", targets={profile.id: (profile.identity, profile.name)})
    _active(plan, paths, profile)
    plan.actions.append(
        {
            "operation": "delete",
            "profile_id": profile.id,
            "name": profile.name,
            "paths": [str(root), str(runtime)],
            "metadata_file": str(paths.profiles_file),
        }
    )
    return plan


def plan_backup(
    paths: DataPaths,
    identifier: str | None,
    all_profiles: bool,
    output: Path,
    force: bool = False,
    exclude_cache: bool = False,
    passphrase: str | None = None,
    *,
    exact: bool = False,
) -> OperationPlan:
    from .backup import (
        BackupError,
        _check_inventory,
        _check_preview_manifest,
        _collect_profile_files,
        validate_backup_output,
    )
    from .redaction import redact_sensitive_data

    if all_profiles == (identifier is not None):
        raise ValueError("specify a profile identifier or --all, but not both")
    profiles = load_profiles_read_only(paths)
    if not all_profiles:
        assert identifier is not None
        profiles = [resolve_profile(profiles, identifier, exact=exact)]
    if not profiles:
        raise ValueError("no profiles found to backup")
    destination = validate_backup_output(paths, output, force)
    if passphrase == "":
        raise ValueError("passphrase must not be empty")
    if passphrase is not None:
        from .crypto import _require_cryptography

        _require_cryptography()
    plan = OperationPlan(
        "backup", notes=["File counts and uncompressed sizes are estimates; files are not archived."]
    )
    if len({profile_name_key(p.name) for p in profiles}) != len(profiles):
        plan.blockers.append("Duplicate profile names. Rename by full ID before backing up together.")
    plan.notes.append("Final manifest bytes and combined restore size are checked during backup.")
    entries = []
    count = total = 0
    for profile in profiles:
        plan.targets[profile.id] = (profile.identity, profile.name)
        plan.target_tags[profile.id] = tuple(profile.tags)
        _active(plan, paths, profile)
        try:
            inventory = _collect_profile_files(
                Path(profile.data_dir),
                exclude_cache,
                profile_label=f"'{profile.name}' ({profile.id})",
            )
            sizes = [stamp.size for stamp in inventory.files.values()]
        except (BackupError, OSError) as exc:
            plan.blockers.append(redact_sensitive_data(str(exc)))
            sizes = []
        else:
            try:
                count, total = _check_inventory(inventory, count, total)
                entries.append((profile, inventory))
            except BackupError as exc:
                plan.blockers.append(str(exc))
        plan.actions.append(
            {
                "operation": "archive",
                "profile_id": profile.id,
                "name": profile.name,
                "source": profile.data_dir,
                "target": str(destination),
                "files": len(sizes),
                "bytes": sum(sizes),
                "replace_output": destination.exists(),
                "exclude_cache": exclude_cache,
                "encrypted": passphrase is not None,
            }
        )
    if not plan.blockers:
        try:
            _check_preview_manifest(entries, count, total)
        except BackupError as exc:
            plan.blockers.append(str(exc))
    if passphrase is not None:
        plan.notes.append("Encrypted archive size is checked after compression during execution.")
    return plan


def plan_restore(
    paths: DataPaths,
    archive: Path,
    force: bool = False,
    passphrase: str | None = None,
) -> OperationPlan:
    from .restore import (
        RestoreConflictError,
        _existing_profile_matches_archive,
        _restore_name_conflict,
        _restore_name_index,
        _restore_tags,
        inspect_restore_archive,
    )

    profiles = load_profiles_read_only(paths)
    archived = inspect_restore_archive(archive, passphrase)
    by_id = {profile.id: profile for profile in profiles}
    by_name = _restore_name_index(profiles)
    plan = OperationPlan(
        "restore",
        notes=["Archive paths, sizes, and SHA-256 checksums verified without extraction."],
        archive_digest=sha256(json.dumps(archived, sort_keys=True).encode("utf-8")).hexdigest(),
    )
    portable_ids = {key.casefold() for key in by_id}
    for item in archived:
        pid, name = item["id"], item["name"]
        if pid not in by_id and pid.casefold() in portable_ids:
            plan.blockers.append("destination profile ID differs only by case")
        root, runtime = _destination(paths, pid)
        if root.exists():
            ensure_tree_safe(root, paths.root)
        existing = by_id.get(pid)
        plan.targets[pid] = (existing.identity, existing.name) if existing else None
        if existing is not None:
            plan.target_tags[pid] = tuple(existing.tags)
            if force:
                try:
                    _restore_tags(item, existing)
                except RestoreConflictError as exc:
                    plan.blockers.append(str(exc))
        operation = "replace" if existing is not None or root.exists() else "restore"
        if existing is None and root.exists() and not force:
            plan.blockers.append(f"destination directory for '{pid}' exists without metadata; use --force")
        if existing is not None and not force:
            if _existing_profile_matches_archive(existing, item):
                operation = "skip"
            else:
                plan.blockers.append(
                    f"profile ID '{pid}' already exists with different attributes; use --force"
                )
        if operation != "skip" and is_active_for_mutation(
            str(root / "browser-data"), runtime, read_only=True
        ):
            plan.blockers.append(f"profile '{name}' ({pid}) has active or ambiguous runtime state")
        if operation != "skip" and _restore_name_conflict(by_name, name, pid) is not None:
            plan.blockers.append(f"profile name '{name}' already belongs to another ID")
        plan.actions.append(
            {
                "operation": operation,
                "profile_id": pid,
                "name": name,
                "source": str(archive.expanduser().resolve()),
                "target": str(root),
                "files": item["file_count"],
                "bytes": item["total_bytes"],
                "metadata_file": str(paths.profiles_file),
            }
        )
    return plan


def plan_migration(paths: DataPaths, source: Path, remove_source: bool = False) -> OperationPlan:
    from .migration import (
        _detect_source_layout,
        _directory_manifest,
        _identical_profile,
        _load_source_profiles,
        _paths_overlap,
        _source_profile_running,
        _validate_removal_scope,
    )

    profiles = load_profiles_read_only(paths)
    layout = _detect_source_layout(source)
    if _paths_overlap(layout.root, paths.root):
        raise ValueError("source and destination projects cannot overlap")
    incoming = _load_source_profiles(layout, read_document(layout.metadata_file))
    if remove_source:
        _validate_removal_scope(layout, incoming)
    plan = OperationPlan("migrate")
    by_id = {profile.id: profile for profile in profiles}
    if list(paths.profiles_dir.glob(".m-*")):
        plan.blockers.append("incomplete destination migration exists")
    portable_ids = {key.casefold() for key in by_id}
    for profile in incoming:
        if profile.id not in by_id and profile.id.casefold() in portable_ids:
            plan.blockers.append("destination profile ID differs only by case")
        if _source_profile_running(layout, profile.id, read_only=True):
            plan.blockers.append(
                f"source profile '{profile.name}' ({profile.id}) has active or ambiguous runtime state"
            )
        ensure_tree_safe(layout.profiles_dir / profile.id, layout.root)
        source_manifest = _directory_manifest(Path(profile.data_dir))
        root, runtime = _destination(paths, profile.id)
        if any(
            profile_name_key(p.name) == profile_name_key(profile.name) and p.id != profile.id
            for p in profiles
        ):
            plan.blockers.append(f"profile name '{profile.name}' already belongs to another ID")
        existing = by_id.get(profile.id)
        operation = "copy"
        if existing is not None:
            _managed_profile(paths, existing)
            if (root / "browser-data").is_dir():
                ensure_tree_safe(root, paths.root)
            if (
                _identical_profile(profile, existing)
                and (root / "browser-data").is_dir()
                and _directory_manifest(root / "browser-data") == source_manifest
            ):
                operation = "skip"
            else:
                plan.blockers.append(
                    f"profile ID '{profile.id}' already exists with different metadata or data"
                )
        else:
            if root.exists() or _is_link(root):
                plan.blockers.append(f"destination directory for profile '{profile.id}' already exists")
            if is_active_for_mutation(str(root / "browser-data"), runtime, read_only=True):
                plan.blockers.append(
                    f"destination profile '{profile.id}' has active or ambiguous runtime state"
                )
            if list(paths.profiles_dir.glob(f".temp_migrating_{profile.id}_*")):
                plan.blockers.append(f"incomplete destination migration exists for '{profile.id}'")
        plan.actions.append(
            {
                "operation": operation,
                "profile_id": profile.id,
                "name": profile.name,
                "source": profile.data_dir,
                "target": str(root / "browser-data"),
                "files": len(source_manifest[1]),
                "bytes": sum(value[0] for value in source_manifest[1].values()),
                "metadata_file": str(paths.profiles_file),
            }
        )
        if remove_source:
            removals = [layout.profiles_dir / profile.id]
            if layout.runtime_dir is not None:
                directory = layout.runtime_dir / profile.id
                if directory.exists():
                    ensure_tree_safe(directory, layout.root)
                    removals.append(directory)
            plan.actions.append(
                {
                    "operation": "remove_source",
                    "profile_id": profile.id,
                    "name": profile.name,
                    "paths": [str(path) for path in removals],
                }
            )
    if remove_source:
        plan.actions.append(
            {
                "operation": "remove_source_metadata",
                "paths": [str(layout.metadata_file)]
                + ([str(layout.backup_file)] if layout.backup_file.exists() else []),
            }
        )
    return plan
