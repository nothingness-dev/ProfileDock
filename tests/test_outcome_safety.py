import json
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from profiledock.cli import app
from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager


@pytest.fixture
def profile():
    return ProfileManager(resolve_data_root()).create("Work")


@pytest.mark.parametrize("selector", [["--all"], ["--tag", "work"]])
def test_machine_batch_never_prompts(profile, selector):
    if "--tag" in selector:
        assert CliRunner().invoke(app, ["tags", profile.id, "work"]).exit_code == 0
    result = subprocess.run(
        [sys.executable, "-m", "profiledock", "launch", *selector, "--json"],
        capture_output=True,
        input="",
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)["data"]
    assert data["started"] == 0 and data["failed"] == 1
    assert "--tabs" in data["outcomes"][0]["error"]


def test_legacy_terminal_controls():
    result = CliRunner().invoke(app, ["show", "bad\rname\u202eend"])
    assert result.exit_code != 0
    assert "\u202e" not in result.output and "bad\nname" not in result.output


def test_status_preserves_machine_name_and_escapes_human_output():
    name = "سلام\u202eWork"
    profile = ProfileManager(resolve_data_root()).create(name)
    runner = CliRunner()
    human = runner.invoke(app, ["status", profile.id])
    machine = runner.invoke(app, ["status", profile.id, "--json"])
    assert human.exit_code == machine.exit_code == 0
    assert json.loads(machine.stdout)["data"][0]["name"] == name
    assert "\u202e" not in human.stdout and "سلام" in human.stdout
