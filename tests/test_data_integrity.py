from concurrent.futures import ThreadPoolExecutor

import pytest

from profiledock import doctor, storage
from profiledock.data_root import DataRootError, validate_path_component


@pytest.mark.parametrize("name", ["Café", "CAFÉ", "Cafe\u0301"])
def test_name_collision(manager, name):
    manager.create("Café")
    before = manager.profiles_file.read_bytes()
    with pytest.raises(ValueError):
        manager.create(name)
    assert manager.profiles_file.read_bytes() == before
    assert len(list(manager.profiles_dir.iterdir())) == 1


def test_concurrent_names(manager):
    def create(i):
        try:
            manager.create("کار")
            return True
        except ValueError:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(create, range(2))) == 1


def test_reserved():
    with pytest.raises(DataRootError):
        validate_path_component("CON", "profile id")


def test_rename_collision(manager):
    manager.create("Work")
    target = manager.create("Other")
    before = manager.profiles_file.read_bytes()
    with pytest.raises(ValueError, match="duplicate"):
        manager.rename(target, " work ")
    assert manager.profiles_file.read_bytes() == before


def test_bad_encoding(manager):
    manager.create("A")
    manager.create("B")
    raw = b"\xffsecret"
    manager.profiles_file.write_bytes(raw)
    with pytest.raises(storage.MetadataCorruptedError):
        storage.load_metadata(manager.profiles_file)
    doctor.repair_environment(manager.root)
    assert storage.load_metadata(manager.profiles_file).profiles
    assert any(p.read_bytes() == raw for p in manager.profiles_file.parent.glob(".profiles.json.corrupt-*"))


def test_limits_and_schema(manager):
    from profiledock.process.state import state_file_is_unreadable
    from profiledock.structured_io import METADATA_LIMIT, STATE_LIMIT

    manager.create("A")
    manager.create("B")
    path = manager.profiles_file
    for raw in (b'{"schema_version":999,"profiles":[]}', b"[" * 5000):
        path.write_bytes(raw)
        with pytest.raises(storage.MetadataCorruptedError):
            storage.load_metadata(path)
        if b"999" in raw:
            doctor.repair_environment(manager.root)
            assert path.read_bytes() == raw
    with path.open("wb") as file:
        file.truncate(METADATA_LIMIT + 1)
    with pytest.raises(storage.MetadataUnreadableError):
        storage.load_metadata(path)
    with path.open("wb") as file:
        file.truncate(STATE_LIMIT + 1)
    assert state_file_is_unreadable(path)
