import os
import socket
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from profiledock.commands import mcp
from profiledock.process import controller
from profiledock.process.errors import BrowserLaunchError
from profiledock.process_manager import start_direct_chrome


def test_manual_early_exit(executable_stub, manager, tmp_path):
    p = manager.create("Early", engine="manual")
    executable = tmp_path / "browser.exe"
    executable_stub(executable)
    child = Mock(pid=321)
    child.poll.side_effect = [None, 1, 1, 1]
    with (
        patch("profiledock.process.direct.subprocess.Popen", return_value=child),
        patch("profiledock.process_manager._get_process_create_time", return_value=2.0),
        patch("profiledock.process.direct._cdp_port_from_active_port_file", side_effect=AssertionError),
        pytest.raises(BrowserLaunchError, match="exited"),
    ):
        start_direct_chrome(p.data_dir, 1, manual=True, executable_path=executable)
    assert not (manager.runtime_path(p.id) / "running.json").exists()


def test_manual_attach_ignored(manager, monkeypatch):
    p = manager.create("Attached", engine="manual")
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr("profiledock.cli.runtime_path", lambda profile: manager.runtime_path(profile.id))
    with (
        patch("profiledock.process_manager.get_status", return_value="running"),
        patch("profiledock.cli.send_controller_command", side_effect=AssertionError),
    ):
        result = mcp.MCPToolDispatcher().call_tool(
            "profile_launch", dict(profile_id=p.id, tabs=5, headless=True)
        )
    assert result["status"] == "attached"
    assert result["ignored_options"] == ["headless", "tabs"]


@pytest.mark.parametrize("code", [403, 429, 451])
def test_retained_tab_generation(code):
    context = Mock()
    page = context.new_page.return_value
    context.pages = [page]
    page.goto.return_value.status = code
    previous = controller._tabs_generation
    result, _ = controller._execute_ipc_command(
        dict(token="t", cmd="open_tab", args={"url": "http://127.0.0.1/"}), context, "t"
    )
    assert result["category"] == "ACCESS_RESTRICTED"
    page.close.assert_not_called()
    assert controller._tabs_generation == previous + 1
    assert controller._generation_stale({"generation": previous})


def test_tcp_only_endpoint(manager, monkeypatch):
    p = manager.create("Listening", engine="direct")
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    executable = Path(os.sys.executable)
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]

        def spawn(*args, **kwargs):
            (Path(p.data_dir) / "DevToolsActivePort").write_text(f"{port}\n/devtools/browser/demo\n")
            return Mock(pid=os.getpid(), poll=lambda: None)

        with patch("profiledock.process.direct.subprocess.Popen", side_effect=spawn):
            start_direct_chrome(p.data_dir, 1, executable_path=executable)
        report = mcp.MCPToolDispatcher().call_tool("profile_capabilities", dict(profile_id=p.id))
        assert report["browser_available"] and not report["automation_available"]


def test_startup_redaction_and_cancellation():
    import threading

    shutdown = threading.Event()
    pages = [Mock(url="about:blank") for _ in range(6)]
    pages[0].goto.side_effect = TimeoutError("SECRET")
    pages[1].goto.side_effect = OSError("SECRET")
    pages[2].url = "http://127.0.0.1/owned"
    pages[3].goto.return_value.status = 200
    pages[3].goto.return_value.headers = {}
    pages[4].goto.side_effect = lambda *a, **kw: shutdown.set()
    failures = controller._navigate_start_urls(pages, ["http://127.0.0.1/?SECRET"] * 6, shutdown)
    assert failures == [
        {"index": 0, "category": "timeout"},
        {"index": 1, "category": "navigation_failed"},
        {"index": 2, "category": "occupied"},
    ]
    pages[2].goto.assert_not_called()
    pages[5].goto.assert_not_called()


def test_markers_are_scoped(tmp_path):
    import json

    from profiledock.process.ipc import dialog_blocked

    path = tmp_path / "running.json"
    marker = tmp_path / "pending-dialog.json"
    marker.write_text(json.dumps({"scope": "a" * 64}))
    assert dialog_blocked(path, "a" * 64)
    assert not dialog_blocked(path, "b" * 64)
    assert marker.exists()
    marker.write_bytes(b"\xff")
    assert dialog_blocked(path, "b" * 64)


def test_runtime_probe_race_and_dependency(manager):
    from profiledock import capabilities

    p = manager.create("Live", engine="playwright")
    runtime = manager.runtime_path(p.id)
    state = {"engine": "direct"}
    with (
        patch.object(capabilities, "get_status", return_value="running"),
        patch.object(capabilities, "control_health", return_value=("ready", [])),
        patch.object(capabilities, "_read_state", return_value=state) as read,
    ):
        with patch.object(capabilities, "find_spec", return_value=None):
            report = capabilities.runtime_report(p, runtime)
        assert not report["automation_available"]
        assert report["configured_engine"] == "playwright" and report["engine"] == "direct"
        read.side_effect = [state, state, {"engine": "manual"}]
        assert not capabilities.runtime_report(p, runtime)["automation_available"]


def test_malformed_status_is_not_ready(manager, monkeypatch):
    import json

    p = manager.create("Broken", engine="direct")
    path = manager.runtime_path(p.id) / "running.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    state = dict(
        engine="direct",
        profile_id=p.id,
        pid=123,
        launcher_pid=1,
        channel="chrome",
        protocol_version=2,
        tabs=1,
        status=[],
        process_create_time=1,
        started_at="2026-01-01T00:00:00+00:00",
    )
    path.write_text(json.dumps(state))
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    report = mcp.MCPToolDispatcher().call_tool("profile_capabilities", {"profile_id": p.id})
    assert report["state"] == "error" and not report["automation_available"]
    assert json.loads(path.read_text()) == state
