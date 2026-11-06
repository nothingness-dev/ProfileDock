from .data_root import DataPaths, DataRootError, _is_link, ensure_within_root
from .models import Profile
from .storage import load_metadata


def load_profiles_read_only(paths: DataPaths) -> list[Profile]:
    for directory in (
        paths.metadata_dir,
        paths.profiles_dir,
        paths.runtime_dir,
        paths.logs_dir,
        paths.backups_dir,
    ):
        ensure_within_root(directory, paths.root)
        if _is_link(directory) or (directory.exists() and not directory.is_dir()):
            raise DataRootError(
                f"managed data directory is unsafe: {directory}", category="security_violation"
            )
    for path in (paths.profiles_file, paths.backup_file, paths.profiles_file.with_suffix(".lock")):
        ensure_within_root(path, paths.root)
        if _is_link(path) or (path.exists() and not path.is_file()):
            raise DataRootError(f"managed data file is unsafe: {path}", category="security_violation")
    return load_metadata(paths.profiles_file).profiles
