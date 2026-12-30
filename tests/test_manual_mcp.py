import http.client
import io
import json
import threading
from unittest.mock import Mock

import pytest

from profiledock import cli
from profiledock.commands import mcp
from profiledock.mcp_http import MCPHTTPServer
from profiledock.mcp_server import serve_stdio
from profiledock.process.errors import AutomationDisabled


@pytest.fixture
def dispatcher(manager, monkeypatch):
    monkeypatch.setattr("profiledock.commands.diagnostics.selected_paths", lambda **kwargs: manager.paths)
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr(cli, "runtime_path", lambda p: manager.runtime_path(p.id))
    return mcp.MCPToolDispatcher()


def test_manual_management_tools(dispatcher, manager):
    data = dispatcher.call_tool("profile_create", {"name": "Local"})
    args = {"profile_id": data["profile_id"]}
    assert data["engine"] == "manual"
    assert dispatcher.call_tool("profile_launch_preview", args)["engine"] == "manual"
    assert not dispatcher.call_tool("profile_capabilities", args)["automation_available"]
    assert dispatcher.call_tool("profile_metrics", args)["live"] is None
    backup = dispatcher.call_tool("profile_backup", args)
    assert set(backup) == {"archive_id", "bytes"}
    with pytest.raises(ValueError):
        dispatcher.call_tool("profile_restore", {"archive_id": "../bad"})
    manager.delete(data["profile_id"])
    restored = dispatcher.call_tool("profile_restore", {"archive_id": backup["archive_id"]})
    assert restored["restored"] == 1
    assert manager.get(data["profile_id"]).engine == "manual"


@pytest.mark.parametrize(
    ("tool", "fields"),
    [
        ("profile_tabs", {}),
        ("profile_cookies_get", {}),
        ("profile_read_state", {}),
        ("profile_eval", {"script": "1"}),
        ("profile_get_snapshot", {}),
        ("profile_screenshot", {}),
        ("profile_pdf", {}),
        ("profile_navigate", {"url": "about:blank"}),
        ("profile_frames", {}),
    ],
)
def test_manual_never_starts_automation(dispatcher, manager, monkeypatch, tool, fields):
    profile = manager.create("Local", engine="manual")
    spawn = Mock(side_effect=AssertionError)
    monkeypatch.setattr(cli, "start_controller", spawn)
    monkeypatch.setattr(cli, "start_direct_chrome", spawn)
    with pytest.raises(AutomationDisabled):
        dispatcher.call_tool(tool, {"profile_id": profile.id, **fields})
    spawn.assert_not_called()


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_manual_transport_error(dispatcher, manager, transport):
    profile = manager.create("Personal", engine="manual")
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "profile_read_state", "arguments": {"profile_id": profile.id}},
        }
    ).encode()
    if transport == "stdio":
        out = io.StringIO()
        serve_stdio(dispatcher, io.BytesIO(body + b"\n"), out)
        response = json.loads(out.getvalue())
    else:
        server = MCPHTTPServer("127.0.0.1", 0, "unit-test", dispatcher=dispatcher)
        thread = threading.Thread(target=server.serve_forever_background, daemon=True)
        thread.start()
        server.wait_until_ready()
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request(
                "POST",
                "/mcp",
                body,
                {
                    "Authorization": "Bearer unit-test",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            response = json.loads(conn.getresponse().read())
        finally:
            conn.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
    result = response["result"]
    assert result["isError"]
    assert result["structuredContent"]["error"]["code"] == "AUTOMATION_DISABLED"
    assert not result["structuredContent"]["error"]["retryable"]


@pytest.mark.browser
@pytest.mark.system_browser
def test_manual_real_management(dispatcher, manager):
    import os

    binary = os.environ.get("PROFILEDOCK_TEST_MANUAL_BROWSER")
    if not binary:
        pytest.skip("Set PROFILEDOCK_TEST_MANUAL_BROWSER to a test browser executable")
    profile = manager.create("Manual integration", engine="manual")
    manager.update_launch_config(profile, browser=binary)
    args = {"profile_id": profile.id}
    assert dispatcher.call_tool("profile_launch", args)["status"] == "started"
    try:
        assert dispatcher.call_tool("profile_launch", args)["engine"] == "manual"
        report = dispatcher.call_tool("profile_capabilities", args)
        assert report["browser_available"] and report["automation_state"] == "disabled"
        assert dispatcher.read_resource(profile.id, "status")["status"] == "running"
        with pytest.raises(AutomationDisabled):
            dispatcher.call_tool("profile_tabs", args)
    finally:
        dispatcher.call_tool("profile_close", args)
    assert dispatcher.read_resource(profile.id, "status")["status"] == "stopped"
