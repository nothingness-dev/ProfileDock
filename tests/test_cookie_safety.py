import sys
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from profiledock.cli import app
from profiledock.commands.mcp import MCPToolDispatcher
from profiledock.data_root import resolve_data_root
from profiledock.profile_manager import ProfileManager


@pytest.fixture
def profile():
    return ProfileManager(resolve_data_root()).create("Work")


def test_bad_import_does_not_echo_fields(tmp_path):
    source = tmp_path / "cookies.txt"
    source.write_text("localhost\tFALSE\t/\tFALSE\tCANARY\tsid\tsecret\n")
    result = CliRunner().invoke(app, ["cookies", "Work", "--load", str(source)])
    assert result.exit_code != 0
    assert "invalid expiry" in result.output and "CANARY" not in result.output


def test_export_collision_preserved(tmp_path, profile, monkeypatch):
    from profiledock import fsops
    from profiledock.commands import automation

    for module in [automation, fsops]:
        monkeypatch.setattr(module, "uuid4", lambda: Mock(hex="fixed"), raising=False)
    monkeypatch.setattr("profiledock.cli.send_controller_command", Mock(return_value={"cookies": []}))
    target = tmp_path / "export.txt"
    collision = tmp_path / ".export.txt.fixed.tmp"
    collision.write_text("owned by another writer")
    result = CliRunner().invoke(app, ["cookies", profile.id, "--format", "netscape", "-o", str(target)])
    assert result.exit_code != 0
    assert collision.read_text() == "owned by another writer"


@pytest.mark.parametrize(
    "filters",
    [
        {"entries": [], "urls": ["http://localhost/"]},
        {"urls": [], "entries": [{"name": "a"}]},
        {"entries": [{"name": "a", "domain": ""}]},
    ],
)
def test_empty_mcp_filters_never_dispatch(profile, monkeypatch, filters):
    monkeypatch.setattr("profiledock.commands.mcp._get_manager", lambda: ProfileManager(resolve_data_root()))
    send = Mock(return_value={})
    monkeypatch.setattr("profiledock.commands.mcp._send_ipc", send)
    with pytest.raises(ValueError):
        MCPToolDispatcher().call_tool("profile_cookies_delete", {"profile_id": profile.id, **filters})
    send.assert_not_called()


def test_changed_profile_cannot_clear(profile, monkeypatch):
    manager = ProfileManager(resolve_data_root())
    calls = []

    def send(data_dir, cmd, **kwargs):
        calls.append(cmd)
        if cmd == "cookies":
            manager.rename(profile.id, "Changed")
            return {"cookies": [{"domain": "localhost", "path": "/", "name": "sid"}]}
        return {"deleted": 1}

    monkeypatch.setattr("profiledock.cli.send_controller_command", send)
    result = CliRunner().invoke(app, ["cookies", profile.id, "--clear", "--json"])
    assert result.exit_code != 0
    assert calls == ["cookies"]


@pytest.mark.parametrize("fmt", ["netscape", "json"])
def test_changed_export_destination(tmp_path, profile, monkeypatch, fmt):
    from profiledock import fsops

    target = tmp_path / "jar"
    target.write_text("before")
    original = fsops.write_all

    def replace(fd, payload):
        original(fd, payload)
        other = tmp_path / "other"
        other.write_text("concurrent")
        other.replace(target)

    monkeypatch.setattr(fsops, "write_all", replace)
    monkeypatch.setattr("profiledock.cli.send_controller_command", Mock(return_value={"cookies": []}))
    result = CliRunner().invoke(app, ["cookies", profile.id, "-o", str(target), "--format", fmt])
    assert result.exit_code != 0 and target.read_text() == "concurrent"


def test_session_change_and_duplicate_dispatch_are_blocked():
    from profiledock.process.ipc import CookieSession, ProfileRunningError

    session = CookieSession()
    session.check("cookies", "first")
    with pytest.raises(ProfileRunningError):
        session.check("delete_cookies", "second")
    session.check("delete_cookies", "first")
    with pytest.raises(ProfileRunningError):
        session.check("delete_cookies", "first")


def test_tui_confirmation_expires_on_runtime_change(profile, monkeypatch):
    from profiledock.tui import backend
    from profiledock.tui.cookies import CookieDeletion, CookieScope

    paths = resolve_data_root()
    values = {"profile": profile.id, "clear_all": True}
    values["_approval"] = CookieDeletion.for_profile(paths.root, profile, CookieScope.parse(values))
    monkeypatch.setattr(backend, "read_runtime_state", lambda *_: {"pid": 42})
    send = Mock()
    monkeypatch.setattr(backend, "send_controller_command", send)
    assert not backend.run_action(paths, "cookies", values).ok
    send.assert_not_called()


def test_interactive_clear_cancellation(profile, monkeypatch):
    import typer

    def read(data_dir, cmd, **kwargs):
        assert cmd == "cookies"
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        return {"cookies": [{"domain": "localhost", "name": "sid", "path": "/", "value": "CANARY"}]}

    prompt = Mock(return_value=False)
    monkeypatch.setattr(typer, "confirm", prompt)
    monkeypatch.setattr("profiledock.cli.send_controller_command", read)
    result = CliRunner().invoke(app, ["cookies", profile.id, "--clear"])
    assert result.exit_code == 1
    assert "ALL cookies" in prompt.call_args.args[0]
    assert "CANARY" not in str(prompt.call_args)
