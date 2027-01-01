import os
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from .data_root import (
    DataPaths,
    DataRootError,
    _is_link,
    ensure_tree_safe,
    ensure_within_root,
    resolve_data_root,
    validate_path_component,
    verify_owned_path,
)
from .engine import resolve_engine_strict
from .fsops import rmtree_with_retry
from .models import LaunchConfig, MetadataDocument, Profile, ProfileIdentity, utc_now
from .process_manager import ProfileRunningError, is_active_for_mutation
from .storage import (
    ProfileChangedError,
    StorageError,
    add_profile_atomic,
    mark_launched_atomic,
    migrate_metadata,
    remove_profile_atomic,
    rename_profile_atomic,
    set_engine_atomic,
    set_tags_atomic,
    update_launch_config_atomic,
)
from .validation import (
    validate_browser,
    validate_engine,
    validate_launch_config,
    validate_start_urls,
    validate_tags,
    validate_url,
)


class ProfileNotFoundError(Exception):
    category = "not_found"


class AmbiguousProfileError(Exception):
    category = "ambiguous_profile"


def resolve_profile(profiles: list[Profile], identifier: str, *, exact: bool = False) -> Profile:
    if not isinstance(identifier, str) or not identifier:
        raise ProfileNotFoundError("profile not found: empty identifier")
    for profile in profiles:
        if profile.id == identifier:
            return profile
    if exact:
        raise ProfileNotFoundError("Selected profile no longer exists. Select another profile.")
    prefix_matches = [p for p in profiles if p.id.startswith(identifier)]
    if len(prefix_matches) == 1:
        return prefix_matches[0]
    if len(prefix_matches) > 1:
        matches = ", ".join(f"{p.id} ({p.name})" for p in prefix_matches)
        raise AmbiguousProfileError(f"ambiguous profile identifier '{identifier}' matches: {matches}")
    name_matches = [p for p in profiles if p.name == identifier]
    if len(name_matches) == 1:
        return name_matches[0]
    if len(name_matches) > 1:
        matches = ", ".join(f"{p.id} ({p.name})" for p in name_matches)
        raise AmbiguousProfileError(f"ambiguous profile name '{identifier}' matches: {matches}")
    raise ProfileNotFoundError(f"profile not found: {identifier}")


class ProfileManager:
    def __init__(self, root: str | Path | DataPaths) -> None:
        paths = root if isinstance(root, DataPaths) else resolve_data_root(Path(root))
        self.paths = paths
        self.root = paths.root
        self.profiles_file = paths.profiles_file
        self.profiles_dir = paths.profiles_dir
        self.runtime_dir = paths.runtime_dir
        self.backup_file = paths.backup_file

    def runtime_path(self, profile_id: str) -> Path:
        try:
            validate_path_component(profile_id, "profile id")
            return ensure_within_root(self.runtime_dir / profile_id, self.root)
        except ValueError as exc:
            raise ValueError("unsafe profile id") from exc

    def ensure_migrated(self) -> MetadataDocument:
        return migrate_metadata(self.profiles_file, self.profiles_dir, backup_path=self.backup_file)

    def list_profiles(self) -> list[Profile]:
        return self.ensure_migrated().profiles

    def get(self, profile_id: str) -> Profile:
        for profile in self.list_profiles():
            if profile.id == profile_id:
                return profile
        raise ProfileNotFoundError(f"profile not found: {profile_id}")

    def resolve(self, identifier: str) -> Profile:
        if not isinstance(identifier, str) or not identifier:
            raise ProfileNotFoundError("profile not found: empty identifier")
        return resolve_profile(self.list_profiles(), identifier)

    def create(self, name: str, engine: str | None = None) -> Profile:
        name = name.strip()
        if not name:
            raise ValueError("profile name cannot be empty")
        validate_engine(engine)
        profile_id = ""
        profile_dir = self.profiles_dir
        for _ in range(16):
            candidate_id = uuid.uuid4().hex[:8]
            candidate_dir = self.profiles_dir / candidate_id
            try:
                candidate_dir.mkdir(mode=0o700, exist_ok=False)
            except FileExistsError:
                continue
            profile_id = candidate_id
            profile_dir = candidate_dir
            break
        if not profile_id:
            raise StorageError("could not allocate a unique profile ID")
        original = profile_dir.lstat()
        data_dir = profile_dir / "browser-data"
        created_data = None
        try:
            profile_dir.chmod(0o700)
            data_dir.mkdir(mode=0o700)
            created_data = data_dir.lstat()
            data_dir.chmod(0o700)
            profile = Profile(profile_id, name, utc_now(), str(data_dir), engine=engine)
            add_profile_atomic(profile, self.profiles_file, self.profiles_dir, self.backup_file)
        except Exception:
            try:
                verify_owned_path(profile_dir, self.root, original)
                if created_data is not None:
                    verify_owned_path(data_dir, self.root, created_data)
                    data_dir.rmdir()
                profile_dir.rmdir()
            except (OSError, DataRootError):
                raise StorageError(
                    "Creation failed and cleanup is incomplete. Inspect profile directories with Doctor."
                ) from None
            raise
        return profile

    def _target(self, identifier: str | Profile) -> Profile:
        return identifier if isinstance(identifier, Profile) else self.resolve(identifier)

    def delete(self, identifier: str | Profile) -> Profile:
        profile = self._target(identifier)
        validate_path_component(profile.id, "profile id")
        expected_root = ensure_within_root(self.profiles_dir / profile.id, self.root)
        expected_data = expected_root / "browser-data"
        profile_data = ensure_within_root(Path(profile.data_dir), self.root)
        profile_root = profile_data.parent
        if profile_data != expected_data or profile_root != expected_root:
            raise ValueError("refusing to delete unsafe profile directory")
        runtime_path = self.runtime_path(profile.id)
        if _is_link(self.runtime_dir / profile.id):
            raise DataRootError("runtime directory is a link or reparse point", category="security_violation")
        if runtime_path.exists():
            ensure_tree_safe(runtime_path, self.root)
        if is_active_for_mutation(profile.data_dir, runtime_path, read_only=True):
            raise ProfileRunningError("profile is already running; close it before deletion")
        if profile_root.exists():
            ensure_tree_safe(profile_root, self.root)
        moved: list[tuple[Path, Path, os.stat_result]] = []

        def quarantine(current: Profile) -> None:
            if current.identity != profile.identity or current.name != profile.name:
                raise ProfileChangedError("Profile changed. Review deletion again.")
            if is_active_for_mutation(current.data_dir, runtime_path, read_only=True):
                raise ProfileRunningError("profile is already running; close it before deletion")
            for source in (profile_root, runtime_path):
                if source.exists():
                    destination = ensure_within_root(
                        source.with_name(f".deleting-{profile.id}-{uuid.uuid4().hex}"), self.root
                    )
                    original = source.lstat()
                    source.replace(destination)
                    moved.append((source, destination, original))

        try:
            remove_profile_atomic(
                profile.id, self.profiles_file, self.profiles_dir, self.backup_file, before_remove=quarantine
            )
        except Exception:
            incomplete = False
            for source, destination, original in reversed(moved):
                try:
                    verify_owned_path(destination, self.root, original)
                    if os.path.lexists(source):
                        incomplete = True
                        continue
                    destination.replace(source)
                except (OSError, DataRootError):
                    incomplete = True
            if incomplete:
                raise StorageError(
                    "Deletion rollback incomplete. Preserve staged data and run Doctor."
                ) from None
            raise
        incomplete = False
        for _, destination, original in moved:
            try:
                ensure_tree_safe(destination, self.root)
                verify_owned_path(destination, self.root, original)
                rmtree_with_retry(destination)
            except (OSError, DataRootError):
                incomplete = True
        if incomplete:
            raise StorageError("Profile deleted, cleanup incomplete. Do not retry deletion. Run Doctor.")
        return profile

    def _updated_profile(self, doc: MetadataDocument, profile_id: str) -> Profile:
        for profile in doc.profiles:
            if profile.id == profile_id:
                return profile
        raise ProfileNotFoundError(f"profile not found: {profile_id}")

    def rename(self, identifier: str | Profile, new_name: str) -> Profile:
        new_name = new_name.strip()
        if not new_name:
            raise ValueError("profile name cannot be empty")
        profile = self._target(identifier)
        doc = rename_profile_atomic(
            profile.id,
            new_name,
            self.profiles_file,
            self.profiles_dir,
            self.backup_file,
            expected=profile.identity,
        )
        return self._updated_profile(doc, profile.id)

    def set_engine(self, identifier: str | Profile, engine: str | None) -> Profile:
        validate_engine(engine)
        profile = self._target(identifier)
        doc = set_engine_atomic(
            profile.id,
            engine,
            self.profiles_file,
            self.profiles_dir,
            self.backup_file,
            expected=profile.identity,
        )
        return self._updated_profile(doc, profile.id)

    def set_tags(self, identifier: str, tags: list[str]) -> Profile:
        cleaned = validate_tags(tags)
        profile = self.resolve(identifier)
        doc = set_tags_atomic(
            profile.id,
            cleaned,
            self.profiles_file,
            self.profiles_dir,
            self.backup_file,
            expected=profile.identity,
        )
        return self._updated_profile(doc, profile.id)

    def set_tags_if_current(
        self,
        profile_id: str,
        tags: list[str],
        expected_tags: tuple[str, ...],
        *,
        expected: ProfileIdentity | None = None,
    ) -> Profile:
        doc = set_tags_atomic(
            profile_id,
            validate_tags(tags),
            self.profiles_file,
            self.profiles_dir,
            self.backup_file,
            expected_tags=expected_tags,
            expected=expected,
        )
        return self._updated_profile(doc, profile_id)

    def get_tags(self, identifier: str) -> list[str]:
        return self.resolve(identifier).tags

    def list_by_tag(self, tag: str) -> list[Profile]:
        normalized = validate_tags([tag])[0]
        return [p for p in self.list_profiles() if normalized in p.tags]

    def edit_launch_config(
        self,
        profile_id: str,
        update: Callable[[Profile], LaunchConfig | None],
        *,
        expected: ProfileIdentity | None = None,
    ) -> Profile:
        def validate_update(current: Profile) -> LaunchConfig | None:
            if expected is not None and current.identity != expected:
                raise ProfileChangedError("Profile changed. Reload the preset.")
            config = update(current)
            if config is not None and config is not current.launch_config:
                previous = current.launch_config
                validate_launch_config(
                    config,
                    current.engine,
                    previous=previous,
                    require_browser_executable=previous is None or config.browser != previous.browser,
                )
            return config

        doc = update_launch_config_atomic(
            profile_id, validate_update, self.profiles_file, self.profiles_dir, self.backup_file
        )
        return self._updated_profile(doc, profile_id)

    def set_launch_config(self, identifier: str, config: LaunchConfig | None) -> Profile:
        profile = self.resolve(identifier)
        return self.edit_launch_config(profile.id, lambda _: config, expected=profile.identity)

    def get_launch_config(self, identifier: str) -> LaunchConfig:
        profile = self.resolve(identifier)
        return profile.launch_config or LaunchConfig()

    def apply_egress_suggestion(self, profile: Profile, **updates: str) -> Profile:
        """Compare the lookup inputs and destinations under the metadata lock."""
        if not updates.keys() <= {"locale", "timezone"}:
            raise ValueError("Invalid egress suggestion")

        def update(current: Profile) -> LaunchConfig:
            config = current.launch_config or LaunchConfig()
            previous = profile.launch_config or LaunchConfig()
            if any(
                getattr(previous, field) != getattr(config, field)
                for field in ("proxy", "timezone", "locale")
            ):
                raise ProfileChangedError("Preset changed during lookup. Review it and retry.")
            return replace(
                config,
                timezone=updates.get("timezone", config.timezone),
                locale=updates.get("locale", config.locale),
            )

        return self.edit_launch_config(profile.id, update, expected=profile.identity)

    def update_launch_config(self, identifier: str | Profile, **kwargs: Any) -> Profile:
        profile = self._target(identifier)

        def update(current: Profile) -> LaunchConfig:
            cfg_dict = (current.launch_config or LaunchConfig()).to_dict()
            for key, value in kwargs.items():
                if key not in cfg_dict:
                    raise ValueError(f"unknown launch configuration field: {key}")
                cfg_dict[key] = value
            if "start_urls" in kwargs:
                validate_start_urls(kwargs["start_urls"])
            config = LaunchConfig.from_dict(cfg_dict)
            if "browser" in kwargs and config.browser is not None:
                engine = resolve_engine_strict(None, replace(current, launch_config=config))
                validate_browser(config.browser, engine, require_executable=True)
            return config

        return self.edit_launch_config(profile.id, update, expected=profile.identity)

    def add_start_url(self, identifier: str, url: str) -> Profile:
        profile = self.resolve(identifier)
        validate_url(url)
        clean_url = url.strip()

        def add_url(current: Profile) -> LaunchConfig:
            config = current.launch_config or LaunchConfig()
            if clean_url in config.start_urls:
                return config
            return replace(config, start_urls=[*config.start_urls, clean_url])

        return self.edit_launch_config(profile.id, add_url, expected=profile.identity)

    def remove_start_url(self, identifier: str, url: str) -> Profile:
        profile = self.resolve(identifier)
        clean_url = url.strip()

        def remove_url(current: Profile) -> LaunchConfig:
            config = current.launch_config or LaunchConfig()
            urls = [url for url in config.start_urls if url != clean_url]
            return replace(config, start_urls=urls)

        return self.edit_launch_config(profile.id, remove_url, expected=profile.identity)

    def reset_launch_config(self, identifier: str) -> Profile:
        return self.set_launch_config(identifier, None)

    def mark_launched(
        self, identifier: str, *, exact: bool = False, expected: ProfileIdentity | None = None
    ) -> None:
        profile_id = identifier
        if not exact:
            selected = self.resolve(identifier)
            profile_id = selected.id
            expected = selected.identity
        doc = mark_launched_atomic(
            profile_id, utc_now(), self.profiles_file, self.profiles_dir, self.backup_file, expected=expected
        )
        if exact:
            self._updated_profile(doc, profile_id)
