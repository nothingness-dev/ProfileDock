from dataclasses import dataclass, replace
from pathlib import Path

from ..data_root import DataPaths
from ..models import Profile, ProfileIdentity
from ..profile_manager import ProfileManager, ProfileNotFoundError
from ..profile_reader import load_profiles_read_only
from ..storage import MetadataLockedError, ProfileChangedError, ProfileTagsConflictError, StorageError
from ..validation import ValidationError

TAG_SAVE_NOTICE = "TUI only. Save checks for concurrent tag changes."
_MISSING = "Profile was removed. Reload or choose another profile."


@dataclass(frozen=True)
class TagSnapshot:
    root: Path
    identity: ProfileIdentity
    tags: tuple[str, ...]

    @property
    def profile_id(self) -> str:
        return self.identity.profile_id


@dataclass(frozen=True)
class TagResult:
    snapshot: TagSnapshot | None = None
    message: str = ""
    category: str = ""
    profiles: tuple[Profile, ...] | None = None


def load_tags(paths: DataPaths, profile_id: str) -> TagResult:
    try:
        profiles = load_profiles_read_only(paths)
    except (OSError, ValueError, StorageError):
        return TagResult(
            message="Could not load tags. Check the data root and reload.", category="storage_error"
        )

    choices = tuple(replace(profile, launch_config=None) for profile in profiles)
    if not profile_id:
        message = "Choose a profile to edit its tags." if profiles else "Create a profile to edit tags."
        return TagResult(message=message, profiles=choices)
    profile = next((profile for profile in profiles if profile.id == profile_id), None)
    if profile is None:
        return TagResult(message=_MISSING, category="not_found", profiles=choices)
    return TagResult(TagSnapshot(paths.root, profile.identity, tuple(profile.tags)), profiles=choices)


def save_tags(paths: DataPaths, baseline: TagSnapshot, draft: str) -> TagResult:
    if baseline.root != paths.root:
        return TagResult(message="The data root changed. Reload before saving.", category="conflict")

    lines = [line for line in draft.split("\n") if line.strip()]
    try:
        profile = ProfileManager(paths).set_tags_if_current(
            baseline.profile_id, lines, baseline.tags, expected=baseline.identity
        )
    except ValidationError:
        return TagResult(
            message="Enter one tag per line with no spaces inside a tag.", category="invalid_input"
        )
    except ProfileTagsConflictError:
        return TagResult(
            message="Tags changed in another session. Reload before saving.", category="conflict"
        )
    except (ProfileNotFoundError, ProfileChangedError):
        return TagResult(message=_MISSING, category="not_found")
    except MetadataLockedError:
        return TagResult(
            message="Profile metadata is locked. Try saving again shortly.", category="storage_error"
        )
    except (OSError, ValueError, StorageError):
        return TagResult(
            message="Could not save tags. Check the data root and try again.", category="storage_error"
        )

    return TagResult(TagSnapshot(paths.root, profile.identity, tuple(profile.tags)), "Tags saved.")
