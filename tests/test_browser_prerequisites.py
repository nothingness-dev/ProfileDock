"""Run pytest in a fresh process to exercise actual fixture selection and exit codes."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("required", [False, True])
def test_absent_chromium_is_optional_only_for_local_runs(tmp_path, required):
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-rs",
        "--basetemp",
        str(tmp_path / "child"),
        "-o",
        f"cache_dir={tmp_path / 'cache'}",
        "tests/test_lifecycle.py::test_relaunch_retains_persistent_session_data",
    ]
    if required:
        command.append("--require-browser")
    env = dict(os.environ, PLAYWRIGHT_BROWSERS_PATH=str(tmp_path / "empty"))
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        command, cwd=Path(__file__).parents[1], env=env, text=True, capture_output=True, timeout=45
    )
    assert result.returncode == (1 if required else 0), result.stdout
    assert "Missing headless Chromium" in result.stdout
    assert ("1 skipped" if not required else "1 error") in result.stdout
