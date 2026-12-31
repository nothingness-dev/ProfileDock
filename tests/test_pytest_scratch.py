"""Exercise pytest startup without the checkout's ignored directories."""

import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "fresh تست"
    tests = root / "tests"
    tests.mkdir(parents=True)
    source = Path(__file__).resolve().parent
    shutil.copy(source.parent / "pyproject.toml", root)
    shutil.copy(source / "conftest.py", tests)
    (tests / "test_probe.py").write_text(
        "def test_probe(tmp_path, tmp_path_factory, pytestconfig):\n"
        "    print('BASE', tmp_path_factory.getbasetemp())\n"
        "    print('CACHE', pytestconfig.cache.mkdir('probe').parent.parent)\n"
    )
    return root


def run_probe(root, *args, success=True):
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-qs", *args],
        cwd=root / "tests",
        env=dict(env, PYTHONIOENCODING="utf-8"),
        capture_output=True,
        encoding="utf-8",
        timeout=45,
    )
    if not success:
        assert result.returncode == pytest.ExitCode.USAGE_ERROR
        assert ".tmp" in result.stderr
        return None
    assert result.returncode == 0, result.stdout + result.stderr
    return tuple(
        Path(line.split(" ", 1)[1])
        for line in result.stdout.splitlines()
        if line.startswith(("BASE ", "CACHE "))
    )


def test_clean_and_concurrent_runs(project):
    scratch = project / ".tmp"
    assert not scratch.exists()
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(run_probe, [project, project])
    for base, cache in (first, second):
        assert base.parent == cache.parent
        assert base.parent.parent == scratch
        assert not base.parent.exists()
    assert first != second
    assert not (scratch / "pytest-cache").exists()
    marker = scratch / "pytest" / "keep"
    marker.parent.mkdir()
    marker.touch()
    run_probe(project, "--junitxml=../.tmp/live.xml")
    assert marker.exists()
    assert (scratch / "live.xml").is_file()


def test_explicit_scratch_paths(project):
    base = project / "custom"
    cache = project / "cache"
    assert run_probe(project, "--basetemp", str(base), "-o", f"cache_dir={cache}") == (base, cache)


def test_conflicting_file(project):
    scratch = project / ".tmp"
    scratch.write_text("keep")
    run_probe(project, success=False)
    assert scratch.read_text() == "keep"


def test_unsafe_scratch(project):
    outside = project / "outside"
    outside.mkdir()
    scratch = project / ".tmp"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(scratch), str(outside)], check=True)
    else:
        scratch.symlink_to(outside, target_is_directory=True)
    run_probe(project, success=False)
    assert not list(outside.iterdir())
    if os.name == "nt":
        scratch.rmdir()
        return
    scratch.unlink()
    scratch.mkdir(mode=0o500)
    try:
        if not os.access(scratch, os.W_OK):
            run_probe(project, success=False)
    finally:
        scratch.chmod(0o700)
