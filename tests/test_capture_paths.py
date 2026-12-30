from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from profiledock.cli import app
from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager


@pytest.mark.parametrize("cmd", ["shot", "pdf"])
def test_default_capture_stays_local(tmp_path, monkeypatch, cmd):
    monkeypatch.chdir(tmp_path)
    profile = ProfileManager(resolve_data_root()).create("../outside")
    capture = Mock(return_value={})
    monkeypatch.setattr("profiledock.commands.automation._send_capture_command", capture)
    result = CliRunner().invoke(app, [cmd, profile.id, "--json"])
    assert result.exit_code == 0, result.output
    assert capture.call_args.kwargs["output"].resolve().parent == tmp_path.resolve()
