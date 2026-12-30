from concurrent.futures import ThreadPoolExecutor

import pytest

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
