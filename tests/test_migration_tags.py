import json
from pathlib import Path

import pytest

from profiledock.data_root import resolve_data_root
from profiledock.migration import ConflictError, migrate_project
from profiledock.operation_plans import plan_migration
from profiledock.profile_manager import ProfileManager


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("relative", [True, False])
def test_migrate_ordered_tags_and_refuse_changed_destination(tmp_path, legacy, relative):
    src, dst = (ProfileManager(resolve_data_root(tmp_path / k)) for k in ("src", "dst"))
    p = src.create("Work", engine="manual")
    tags = ["One", "نمونه", "one"]
    src.set_tags(p.id, tags)
    metadata = src.paths.profiles_file
    if legacy:
        metadata = metadata.rename(src.paths.root / "profiles.json")
    if relative:
        doc = json.loads(metadata.read_bytes())
        doc["profiles"][0]["data_dir"] = str(Path(p.data_dir).relative_to(src.paths.root))
        metadata.write_text(json.dumps(doc))
    original = metadata.read_bytes()
    migrate_project(src.paths.root, dst.paths)
    assert dst.get_tags(p.id) == tags
    assert plan_migration(dst.paths, src.paths.root).actions[0]["operation"] == "skip"
    assert migrate_project(src.paths.root, dst.paths).skipped
    dst.set_tags(p.id, tags[::-1])
    assert plan_migration(dst.paths, src.paths.root).blockers
    with pytest.raises(ConflictError):
        migrate_project(src.paths.root, dst.paths, remove_source=True)
    assert metadata.read_bytes() == original and Path(p.data_dir).is_dir()
    assert dst.get_tags(p.id) == tags[::-1]


def test_changed_destination_before_removal_preserves_source(tmp_path, monkeypatch):
    from profiledock import migration

    src, dst = (ProfileManager(resolve_data_root(tmp_path / k)) for k in ("src", "dst"))
    p = src.create("Work", engine="manual")
    src.set_tags(p.id, ["original"])
    check = migration._check_running_profiles

    def edit_after_copy(layout, profiles):
        check(layout, profiles)
        if dst.paths.profiles_file.exists():
            dst.set_tags(p.id, ["edited"])

    monkeypatch.setattr(migration, "_check_running_profiles", edit_after_copy)
    with pytest.raises(ConflictError):
        migrate_project(src.paths.root, dst.paths, remove_source=True)
    assert src.get_tags(p.id) == ["original"]
    assert dst.get_tags(p.id) == ["edited"]


@pytest.mark.parametrize("tags", [["private-tag value"], ["dup", "dup"], [" leading"]])
def test_migration_refuses_noncanonical_tags_without_echoing_input(tmp_path, tags):
    from profiledock.migration import MigrationError

    src, dst = (ProfileManager(resolve_data_root(tmp_path / k)) for k in ("src", "dst"))
    src.create("Work", engine="manual")
    metadata = src.paths.profiles_file
    doc = json.loads(metadata.read_bytes())
    doc["profiles"][0]["tags"] = tags
    metadata.write_text(json.dumps(doc))
    original = metadata.read_bytes()
    with pytest.raises(MigrationError) as error:
        plan_migration(dst.paths, src.paths.root)
    assert "private-tag" not in str(error.value)
    with pytest.raises(MigrationError):
        migrate_project(src.paths.root, dst.paths, remove_source=True)
    assert metadata.read_bytes() == original and not dst.list_profiles()
