import http.client
import io
import json
import threading
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from profiledock import mcp_server
from profiledock.commands.mcp import MCPToolDispatcher
from profiledock.data_root import resolve_data_root
from profiledock.mcp_http import MCPHTTPServer
from profiledock.mcp_server import list_tools, serve_stdio
from profiledock.profile_manager import ProfileManager

EXPECTED_HINTS = {
    "profile_list": (False, True),
    "profile_launch": (False, True),
    "profile_read_state": (False, True),
    "profile_navigate": (False, True),
    "profile_frames": (False, True),
    "profile_get_snapshot": (False, True),
    "profile_interact": (False, True),
    "profile_eval": (False, True),
    "profile_close": (False, True),
    "profile_cookies_get": (False, True),
    "profile_cookies_set": (False, True),
    "profile_cookies_delete": (False, True),
    "profile_tabs": (False, True),
    "profile_open_tab": (False, True),
    "profile_close_tab": (False, True),
    "profile_screenshot": (False, True),
    "profile_pdf": (False, True),
    "profile_coherence": (False, True),
    "profile_config_get": (False, True),
    "profile_config_set": (False, True),
    "profile_create": (False, True),
    "profile_capabilities": (False, True),
    "profile_launch_preview": (False, True),
    "profile_metrics": (False, True),
    "profile_backup": (False, True),
    "profile_restore": (False, True),
}


def annotations(name):
    return next(tool["annotations"] for tool in list_tools() if tool["name"] == name)


def assert_catalog(tools):
    assert {tool["name"] for tool in tools} == EXPECTED_HINTS.keys()
    for tool in tools:
        read_only, destructive = EXPECTED_HINTS[tool["name"]]
        assert tool["annotations"] == {"readOnlyHint": read_only, "destructiveHint": destructive}


def test_complete_annotation_contract_and_independent_discovery_results():
    tools = list_tools()
    assert_catalog(tools)
    tools[0]["annotations"]["readOnlyHint"] = True
    tools[0]["inputSchema"]["properties"]["changed"] = {}
    assert_catalog(list_tools())
    assert "changed" not in list_tools()[0]["inputSchema"]["properties"]


def test_new_tools_default_to_potentially_destructive(monkeypatch):
    spec = {"name": "future_action", "description": "Future action", "inputSchema": {"type": "object"}}
    monkeypatch.setattr(mcp_server, "TOOL_SPECS", [*mcp_server.TOOL_SPECS, spec])
    assert annotations("future_action") == {"readOnlyHint": False, "destructiveHint": True}


@pytest.mark.parametrize("transport", ["stdio", "http"])
@pytest.mark.parametrize("protocol", ["2024-11-05", "2025-03-26", "2025-06-18"])
def test_annotations_reach_clients_without_executing_tools(transport, protocol):
    dispatcher = MagicMock()
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": protocol}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    if transport == "stdio":
        output = io.StringIO()
        serve_stdio(dispatcher, io.StringIO("\n".join(map(json.dumps, requests)) + "\n"), output)
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
    else:
        server = MCPHTTPServer("127.0.0.1", 0, "annotation-test", dispatcher=dispatcher)
        thread = threading.Thread(target=server.serve_forever_background, daemon=True)
        thread.start()
        server.wait_until_ready()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        responses = []
        try:
            for request in requests:
                connection.request(
                    "POST",
                    "/mcp",
                    json.dumps(request).encode(),
                    {
                        "Authorization": "Bearer annotation-test",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                )
                response = connection.getresponse()
                assert response.status == 200
                responses.append(json.loads(response.read()))
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
    assert responses[0]["result"]["protocolVersion"] == protocol
    assert_catalog(responses[1]["result"]["tools"])
    dispatcher.call_tool.assert_not_called()


def test_annotations_remain_advisory_for_tool_execution():
    dispatcher = MagicMock()
    dispatcher.call_tool.return_value = {"status": "ok", "result": 2}
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "profile_eval", "arguments": {"profile_id": "p", "script": "1+1"}},
    }
    output = io.StringIO()
    serve_stdio(dispatcher, io.StringIO(json.dumps(request) + "\n"), output)
    result = json.loads(output.getvalue())["result"]
    assert annotations("profile_eval")["destructiveHint"] is True
    assert result["isError"] is False
    dispatcher.call_tool.assert_called_once_with("profile_eval", request["params"]["arguments"])


def test_profile_listing_accounts_for_orphan_cleanup(tmp_path, monkeypatch):
    from profiledock.commands import mcp

    manager = ProfileManager(resolve_data_root(tmp_path / "data"))
    profile = manager.create("Orphan", engine="playwright")
    runtime = manager.runtime_path(profile.id)
    runtime.mkdir(parents=True, exist_ok=True)
    state_path = runtime / "running.json"
    state_path.write_text(
        json.dumps(
            {
                "protocol_version": 2,
                "profile_id": profile.id,
                "engine": "playwright",
                "controller_pid": 4343,
                "controller_started_at": datetime.now(timezone.utc).isoformat(),
                "token": "t" * 32,
                "port": 12345,
                "tabs": 1,
                "status": "running",
                "browser_pid": 4242,
                "browser_create_time": 100.0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    with (
        patch("profiledock.cli.runtime_path", return_value=runtime),
        patch("profiledock.process_manager._alive", side_effect=lambda pid: pid == 4242),
        patch("profiledock.process.manager._terminate_matching_process", return_value=True) as terminate,
    ):
        result = MCPToolDispatcher().call_tool("profile_list")
    assert result["profiles"][0]["status"] == "crashed"
    terminate.assert_called_once_with(4242, 100.0, 1.0)
    assert not state_path.exists()
    assert annotations("profile_list") == {"readOnlyHint": False, "destructiveHint": True}


@pytest.mark.parametrize("new_context", [False, True])
def test_tab_inspection_does_not_create_direct_bridge_pages(new_context):
    pytest.importorskip("playwright.sync_api")
    from profiledock.process.direct_bridge import run_direct_cdp_command
    from profiledock.process_manager import BrowserLaunchError

    context = MagicMock(pages=[])
    browser = MagicMock(contexts=[] if new_context else [context])
    playwright = MagicMock()
    playwright.chromium.connect_over_cdp.return_value = browser
    with patch("playwright.sync_api.sync_playwright") as start:
        start.return_value.start.return_value = playwright
        if new_context:
            with pytest.raises(BrowserLaunchError, match="no open tabs"):
                run_direct_cdp_command("unused", "tabs", cdp_port=9222)
        else:
            result = run_direct_cdp_command("unused", "tabs", cdp_port=9222)
            assert result["tabs"] == []
    context.new_page.assert_not_called()
    browser.new_context.assert_not_called()
    playwright.stop.assert_called_once()
    assert annotations("profile_tabs") == {"readOnlyHint": False, "destructiveHint": True}


@pytest.mark.parametrize("tool", ["profile_config_get", "profile_coherence"])
def test_reports_keep_conservative_hints_when_current_metadata_does_not_change(tmp_path, monkeypatch, tool):
    from profiledock.commands import mcp

    paths = resolve_data_root(tmp_path / "data")
    manager = ProfileManager(paths)
    profile = manager.create("Reports", engine="playwright")
    manager.update_launch_config(profile.id, locale="en-GB", timezone="Europe/London")
    original = paths.profiles_file.read_bytes()
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    with (
        patch("profiledock.cli.start_controller") as start,
        patch("profiledock.cli.start_direct_chrome") as direct,
        patch("profiledock.cli.send_controller_command") as send,
        patch.object(manager, "update_launch_config") as update,
        patch.object(manager, "mark_launched") as mark,
    ):
        MCPToolDispatcher().call_tool(tool, {"profile_id": profile.id})
    for operation in (start, direct, send, update, mark):
        operation.assert_not_called()
    assert paths.profiles_file.read_bytes() == original
    assert annotations(tool) == {"readOnlyHint": False, "destructiveHint": True}


@pytest.mark.parametrize("tool", ["profile_config_get", "profile_coherence"])
def test_report_annotations_account_for_legacy_metadata_and_backup_replacement(tmp_path, monkeypatch, tool):
    from profiledock.commands import mcp

    paths = resolve_data_root(tmp_path / "data")
    manager = ProfileManager(paths)
    profile = manager.create("Legacy report", engine="playwright")
    previous_backup = paths.profiles_file.read_bytes()
    paths.backup_file.write_bytes(previous_backup)
    legacy_profile = profile.to_dict()
    legacy_profile.pop("tags")
    legacy = json.dumps([legacy_profile]).encode("utf-8")
    paths.profiles_file.write_bytes(legacy)
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    MCPToolDispatcher().call_tool(tool, {"profile_id": profile.id})
    assert paths.profiles_file.read_bytes() != legacy
    assert paths.backup_file.read_bytes() == legacy
    assert paths.backup_file.read_bytes() != previous_backup
    assert annotations(tool) == {"readOnlyHint": False, "destructiveHint": True}
