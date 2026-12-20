import base64
import http.client
import http.server
import io
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from profiledock.commands.mcp import MCPToolDispatcher
from profiledock.data_root import resolve_data_root
from profiledock.mcp_server import list_tools, serve_stdio
from profiledock.process_manager import BrowserLaunchError, ProfileRunningError
from profiledock.profile_manager import ProfileManager

AUTO_TOOLS = [
    ("profile_read_state", {}, "read_page"),
    ("profile_get_snapshot", {}, "snapshot"),
    ("profile_eval", {"script": "1+1"}, "eval"),
    ("profile_cookies_get", {}, "cookies"),
    ("profile_cookies_set", {"cookies": []}, "set_cookies"),
    ("profile_cookies_delete", {"urls": ["https://example.com/"]}, "delete_cookies"),
    ("profile_open_tab", {"url": "about:blank"}, "open_tab"),
    ("profile_screenshot", {}, "screenshot"),
    ("profile_pdf", {}, "pdf"),
    ("profile_navigate", {"url": "about:blank"}, "navigate"),
    ("profile_read_state", {"url": "about:blank", "wait_for_selector": "h1"}, "read_page_wait"),
]
ACTIVE_TOOLS = [
    ("profile_tabs", {}, "tabs"),
    ("profile_close_tab", {"index": 0}, "close_tab"),
    ("profile_interact", {"action": "click", "ref": "@e1"}, "interact"),
]


@pytest.fixture
def lifecycle_env(tmp_path, monkeypatch):
    from profiledock import cli, process_manager
    from profiledock.commands import mcp

    manager = ProfileManager(resolve_data_root(tmp_path / "data"))
    profile = manager.create("Lifecycle", engine="playwright")
    profile = manager.update_launch_config(
        profile.id,
        default_tabs=2,
        start_urls=["about:blank"],
        browser="chromium",
        window_width=1280,
        window_height=720,
        proxy="http://user:secret@127.0.0.1:8080",
        user_agent="MCP identity test",
        locale="en-GB",
        timezone="Europe/London",
    )
    status = MagicMock(return_value="stopped")
    start = MagicMock()
    direct = MagicMock()
    mark = MagicMock(wraps=manager.mark_launched)

    def respond(data_dir, cmd, args=None, **kwargs):
        if cmd in {"screenshot", "pdf"}:
            Path(args["output"]).write_bytes(b"capture")
        return {"status": "ok", "cookies": [], "tabs": [{"index": 0}], "result": 2}

    send = MagicMock(side_effect=respond)
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr(cli, "runtime_path", lambda profile: manager.runtime_path(profile.id))
    monkeypatch.setattr(process_manager, "get_status", status)
    monkeypatch.setattr(cli, "start_controller", start)
    monkeypatch.setattr(cli, "start_direct_chrome", direct)
    monkeypatch.setattr(cli, "send_controller_command", send)
    monkeypatch.setattr(manager, "mark_launched", mark)
    return SimpleNamespace(
        manager=manager,
        profile=profile,
        status=status,
        start=start,
        direct=direct,
        send=send,
        mark=mark,
        dispatcher=MCPToolDispatcher(),
    )


@pytest.mark.parametrize("tool, arguments, command", AUTO_TOOLS)
@pytest.mark.parametrize("status", ["stopped", "crashed"])
def test_mcp_auto_start_honors_full_launch_preset(lifecycle_env, tool, arguments, command, status):
    env = lifecycle_env
    env.status.return_value = status
    result = env.dispatcher.call_tool(tool, {"profile_id": env.profile.id, **arguments})
    env.start.assert_called_once_with(
        env.profile.data_dir,
        2,
        runtime_dir=env.manager.runtime_path(env.profile.id),
        headless=True,
        browser_channel="chromium",
        start_urls=["about:blank"],
        window_width=1280,
        window_height=720,
        proxy="http://user:secret@127.0.0.1:8080",
        user_agent="MCP identity test",
        locale="en-GB",
        timezone="Europe/London",
    )
    env.mark.assert_called_once_with(env.profile.id, exact=True, expected=env.profile.identity)
    assert env.manager.resolve(env.profile.id).last_launched_at is not None
    assert env.send.call_args.kwargs["cmd"] == command
    assert env.send.call_args.kwargs["auto_start_headless"] is False
    hints = next(spec["annotations"] for spec in list_tools() if spec["name"] == tool)
    assert hints == {"readOnlyHint": False, "destructiveHint": True}
    env.direct.assert_not_called()
    if command in {"screenshot", "pdf"}:
        assert result["content"]
        assert not Path(env.send.call_args.kwargs["args"]["output"]).exists()


@pytest.mark.parametrize("tool, arguments, command", [*AUTO_TOOLS, *ACTIVE_TOOLS])
def test_mcp_running_session_is_used_without_resolving_new_launch_settings(
    lifecycle_env, monkeypatch, tool, arguments, command
):
    env = lifecycle_env
    env.status.return_value = "running"
    env.manager.update_launch_config(env.profile.id, engine="direct")
    monkeypatch.setenv("PROFILEDOCK_DEFAULT_ENGINE", "invalid")
    env.dispatcher.call_tool(tool, {"profile_id": env.profile.id, **arguments})
    env.start.assert_not_called()
    env.direct.assert_not_called()
    env.mark.assert_not_called()
    assert env.send.call_args.kwargs["cmd"] == command
    assert env.send.call_args.kwargs["auto_start_headless"] is False


@pytest.mark.parametrize("tool, arguments, command", AUTO_TOOLS)
@pytest.mark.parametrize("status", ["starting", "closing", "error"])
def test_mcp_does_not_restart_ambiguous_or_transitioning_session(
    lifecycle_env, tool, arguments, command, status
):
    env = lifecycle_env
    env.status.return_value = status
    with pytest.raises(ProfileRunningError, match=f"is {status}"):
        env.dispatcher.call_tool(tool, {"profile_id": env.profile.id, **arguments})
    env.start.assert_not_called()
    env.direct.assert_not_called()
    env.send.assert_not_called()
    env.mark.assert_not_called()


@pytest.mark.parametrize("tool, arguments, command", ACTIVE_TOOLS)
def test_mcp_existing_session_tools_never_auto_start(lifecycle_env, tool, arguments, command):
    env = lifecycle_env
    with pytest.raises(ProfileRunningError, match="launch it first"):
        env.dispatcher.call_tool(tool, {"profile_id": env.profile.id, **arguments})
    env.start.assert_not_called()
    env.direct.assert_not_called()
    env.send.assert_not_called()


@pytest.mark.parametrize("tool, arguments, command", AUTO_TOOLS)
def test_mcp_auto_start_never_switches_stopped_direct_profile_to_playwright(
    lifecycle_env, tool, arguments, command
):
    env = lifecycle_env
    env.manager.update_launch_config(env.profile.id, engine="direct")
    with pytest.raises(ValueError, match="launch Direct profiles explicitly"):
        env.dispatcher.call_tool(tool, {"profile_id": env.profile.id, **arguments})
    env.start.assert_not_called()
    env.direct.assert_not_called()
    env.send.assert_not_called()
    env.mark.assert_not_called()


@pytest.mark.parametrize("tool, arguments, command", AUTO_TOOLS)
def test_mcp_startup_failure_does_not_send_command_or_mark_launch(lifecycle_env, tool, arguments, command):
    env = lifecycle_env
    env.start.side_effect = BrowserLaunchError("startup failed")
    with pytest.raises(BrowserLaunchError, match="startup failed"):
        env.dispatcher.call_tool(tool, {"profile_id": env.profile.id, **arguments})
    env.send.assert_not_called()
    env.mark.assert_not_called()


@pytest.mark.parametrize("tool, arguments, command", AUTO_TOOLS)
def test_mcp_metadata_warning_survives_tool_result_transforms(lifecycle_env, tool, arguments, command):
    env = lifecycle_env
    env.mark.side_effect = OSError("metadata unavailable")
    result = env.dispatcher.call_tool(tool, {"profile_id": env.profile.id, **arguments})
    assert "launch timestamp was not saved" in result["warning"]
    env.send.assert_called_once()


@pytest.mark.parametrize(
    "tool,command", [("profile_navigate", "navigate"), ("profile_read_state", "read_page_wait")]
)
def test_mcp_forwards_all_navigation_options(lifecycle_env, tool, command):
    env = lifecycle_env
    arguments = {
        "url": "https://example.com",
        "wait_until": "load",
        "wait_for_selector": "h1",
        "timeout_ms": 1500,
    }
    env.dispatcher.call_tool(tool, {"profile_id": env.profile.id, "tab_index": 1, **arguments})
    assert env.send.call_args.kwargs["args"] == {"tab": 1, **arguments}
    assert env.send.call_args.kwargs["cmd"] == command


def test_mcp_cookie_resource_uses_running_session_without_exposing_values(lifecycle_env):
    env = lifecycle_env
    env.status.return_value = "running"
    env.send.side_effect = None
    env.send.return_value = {
        "cookies": [{"name": "sid", "domain": "example.com", "path": "/", "value": "secret"}]
    }
    result = env.dispatcher.read_resource(env.profile.id, "cookies-summary")
    assert result["cookies"] == [{"name": "sid", "domain": "example.com", "path": "/"}]
    assert "secret" not in json.dumps(result)
    assert env.send.call_args.kwargs["auto_start_headless"] is False
    env.start.assert_not_called()
    env.mark.assert_not_called()


def test_mcp_cookie_resource_does_not_restart_a_disappearing_session(lifecycle_env):
    env = lifecycle_env
    env.status.side_effect = ["running", "stopped"]
    with pytest.raises(ProfileRunningError):
        env.dispatcher.read_resource(env.profile.id, "cookies-summary")
    env.start.assert_not_called()
    env.send.assert_not_called()


def test_mcp_unredacted_cookie_values_stay_out_of_structured_startup_warning(lifecycle_env):
    env = lifecycle_env
    env.mark.side_effect = OSError("metadata unavailable")
    env.send.side_effect = None
    env.send.return_value = {"cookies": [{"name": "sid", "domain": "example.com", "value": "private-value"}]}
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "profile_cookies_get",
            "arguments": {"profile_id": env.profile.id, "redact_values": False},
        },
    }
    output = io.StringIO()
    serve_stdio(env.dispatcher, io.StringIO(json.dumps(request) + "\n"), output)
    result = json.loads(output.getvalue())["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["cookies"] == []
    assert "private-value" not in json.dumps(result["structuredContent"])
    assert "launch timestamp was not saved" in result["structuredContent"]["warning"]
    assert json.loads(result["content"][1]["text"])["cookies"][0]["value"] == "private-value"


def test_mcp_invalid_preset_does_not_launch(lifecycle_env):
    env = lifecycle_env
    env.manager.update_launch_config(env.profile.id, default_tabs=1, start_urls=["about:blank"] * 2)
    with pytest.raises(ValueError, match="start URLs cannot exceed"):
        env.dispatcher.call_tool("profile_read_state", {"profile_id": env.profile.id})
    env.start.assert_not_called()
    env.send.assert_not_called()


def test_mcp_stdio_recovers_after_startup_failure(lifecycle_env):
    env = lifecycle_env
    env.start.side_effect = [BrowserLaunchError("startup failed"), None]
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "profile_read_state", "arguments": {"profile_id": env.profile.id}},
    }
    output = io.StringIO()
    serve_stdio(env.dispatcher, io.StringIO((json.dumps(request) + "\n") * 2), output)
    first, second = [json.loads(line)["result"] for line in output.getvalue().splitlines()]
    assert first["isError"] is True
    assert "startup failed" in first["content"][0]["text"]
    assert second["isError"] is False
    env.send.assert_called_once()


def test_mcp_defaults_to_one_tab_without_preset(lifecycle_env):
    env = lifecycle_env
    env.manager.update_launch_config(env.profile.id, default_tabs=None, start_urls=[])
    env.dispatcher.call_tool("profile_eval", {"profile_id": env.profile.id, "script": "1+1"})
    assert env.start.call_args.args[1] == 1


@pytest.mark.parametrize(
    "profile_engine, preset_engine, default_engine, expected",
    [
        (None, None, "playwright", "playwright"),
        (None, None, None, "direct"),
        ("direct", "playwright", "direct", "playwright"),
        ("direct", None, "playwright", "direct"),
    ],
)
def test_mcp_auto_start_respects_engine_precedence(
    lifecycle_env, monkeypatch, profile_engine, preset_engine, default_engine, expected
):
    env = lifecycle_env
    env.manager.set_engine(env.profile.id, profile_engine)
    env.manager.update_launch_config(env.profile.id, engine=preset_engine)
    monkeypatch.delenv("PROFILEDOCK_DEFAULT_ENGINE", raising=False)
    if default_engine is not None:
        monkeypatch.setenv("PROFILEDOCK_DEFAULT_ENGINE", default_engine)
    if expected == "direct":
        with pytest.raises(ValueError, match="launch Direct profiles explicitly"):
            env.dispatcher.call_tool("profile_read_state", {"profile_id": env.profile.id})
        env.start.assert_not_called()
    else:
        env.dispatcher.call_tool("profile_read_state", {"profile_id": env.profile.id})
        env.start.assert_called_once()
    env.direct.assert_not_called()


def test_mcp_explicit_direct_launch_still_honors_preset(lifecycle_env):
    env = lifecycle_env
    env.manager.update_launch_config(env.profile.id, engine="direct", proxy="http://127.0.0.1:8080")
    result = env.dispatcher.call_tool("profile_launch", {"profile_id": env.profile.id})
    assert result["engine"] == "direct"
    env.direct.assert_called_once_with(
        env.profile.data_dir,
        2,
        runtime_dir=env.manager.runtime_path(env.profile.id),
        browser="chromium",
        start_urls=["about:blank"],
        window_width=1280,
        window_height=720,
        proxy_server="http://127.0.0.1:8080",
        extra_args=[
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--user-agent=MCP identity test",
            "--lang=en-GB",
            "--accept-lang=en-GB",
        ],
    )
    env.start.assert_not_called()
    env.mark.assert_called_once_with(env.profile.id, exact=True, expected=env.profile.identity)


def test_mcp_session_loss_during_command_does_not_trigger_replacement_launch(lifecycle_env):
    env = lifecycle_env
    env.status.return_value = "running"
    env.send.side_effect = ProfileRunningError("session stopped during command")
    with pytest.raises(ProfileRunningError, match="session stopped"):
        env.dispatcher.call_tool("profile_read_state", {"profile_id": env.profile.id})
    env.start.assert_not_called()
    env.mark.assert_not_called()
    env.send.assert_called_once()


def test_mcp_command_failure_keeps_successful_launch_recorded(lifecycle_env):
    env = lifecycle_env
    env.send.side_effect = BrowserLaunchError("navigation failed")
    with pytest.raises(BrowserLaunchError, match="navigation failed"):
        env.dispatcher.call_tool("profile_eval", {"profile_id": env.profile.id, "script": "1+1"})
    env.start.assert_called_once()
    env.mark.assert_called_once_with(env.profile.id, exact=True, expected=env.profile.identity)


def test_mcp_pdf_headed_session_error_does_not_restart_or_leak_capture_file(lifecycle_env):
    env = lifecycle_env
    env.status.return_value = "running"
    env.send.side_effect = BrowserLaunchError("PDF export requires a headless Chromium session")
    with pytest.raises(BrowserLaunchError, match="requires a headless"):
        env.dispatcher.call_tool("profile_pdf", {"profile_id": env.profile.id})
    env.start.assert_not_called()
    env.direct.assert_not_called()
    assert not Path(env.send.call_args.kwargs["args"]["output"]).exists()


@pytest.fixture
def real_mcp_env(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from profiledock import cli
    from profiledock.commands import mcp
    from profiledock.process_manager import close_controller, get_status

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = (
                b"<title>MCP lifecycle</title><h1>Local MCP page</h1>"
                b"<button onclick=\"this.textContent='Clicked'\">Submit</button>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/"
    manager = ProfileManager(resolve_data_root(tmp_path / "real-data"))
    profile = manager.create("Real MCP", engine="playwright")
    profile = manager.update_launch_config(
        profile.id,
        default_tabs=2,
        start_urls=[url],
        user_agent="MCP lifecycle UA",
        locale="en-GB",
        timezone="Europe/London",
        window_width=1024,
        window_height=700,
        browser="chromium",
    )
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr(cli, "runtime_path", lambda profile: manager.runtime_path(profile.id))
    try:
        yield SimpleNamespace(
            profile=profile,
            manager=manager,
            dispatcher=MCPToolDispatcher(),
            url=url,
            runtime=manager.runtime_path(profile.id),
        )
    finally:
        try:
            if get_status(profile.data_dir, runtime_dir=manager.runtime_path(profile.id)) == "running":
                close_controller(profile.data_dir, runtime_dir=manager.runtime_path(profile.id), timeout=5)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


@pytest.mark.browser
@pytest.mark.parametrize("tool, arguments", [item[:2] for item in AUTO_TOOLS[:3]])
def test_real_mcp_read_snapshot_and_eval_auto_start(real_mcp_env, tool, arguments):
    from profiledock.process_manager import get_status, state_path

    env = real_mcp_env
    result = env.dispatcher.call_tool(tool, {"profile_id": env.profile.id, **arguments})
    assert result["status"] == "ok"
    state = json.loads(state_path(env.profile.data_dir, env.runtime).read_text(encoding="utf-8"))
    assert state["headless"] is True
    assert get_status(env.profile.data_dir, runtime_dir=env.runtime) == "running"
    tabs = env.dispatcher.call_tool("profile_tabs", {"profile_id": env.profile.id})
    assert len(tabs["tabs"]) == 2
    assert tabs["tabs"][0]["url"] == env.url
    identity = env.dispatcher.call_tool(
        "profile_eval", {"profile_id": env.profile.id, "script": "navigator.userAgent+'|'+navigator.language"}
    )
    assert identity["result"] == "MCP lifecycle UA|en-GB"
    assert env.manager.resolve(env.profile.id).last_launched_at is not None


@pytest.mark.browser
def test_real_mcp_reuses_session_captures_and_persists_after_close(real_mcp_env):
    from profiledock.process_manager import get_status, state_path

    env = real_mcp_env
    args = {"profile_id": env.profile.id}
    read = env.dispatcher.call_tool("profile_read_state", args)
    assert "Local MCP page" in read["content"]
    path = state_path(env.profile.data_dir, env.runtime)
    original = path.read_bytes()
    env.dispatcher.call_tool(
        "profile_eval", {**args, "script": "localStorage.setItem('mcp', 'retained'); 'ok'"}
    )
    snapshot = env.dispatcher.call_tool("profile_get_snapshot", args)["snapshot"]
    ref = next(line.split(":")[0][1:] for line in snapshot.splitlines() if "button 'Submit'" in line)
    env.dispatcher.call_tool("profile_interact", {**args, "action": "click", "ref": ref})
    read = env.dispatcher.call_tool("profile_read_state", args)
    assert "Clicked" in read["content"]
    env.dispatcher.call_tool(
        "profile_cookies_set", {**args, "cookies": [{"name": "mcp", "value": "secret", "url": env.url}]}
    )
    cookies = env.dispatcher.call_tool("profile_cookies_get", args)["cookies"]
    assert next(cookie for cookie in cookies if cookie["name"] == "mcp")["value"] == ""
    env.dispatcher.call_tool("profile_cookies_delete", {**args, "urls": [env.url]})
    assert env.dispatcher.call_tool("profile_cookies_get", args)["cookies"] == []
    opened = env.dispatcher.call_tool("profile_open_tab", {**args, "url": "about:blank"})
    env.dispatcher.call_tool("profile_close_tab", {**args, "index": opened["tab"]["index"]})
    screenshot = env.dispatcher.call_tool("profile_screenshot", args)
    assert base64.b64decode(screenshot["content"][0]["data"]).startswith(b"\x89PNG")
    pdf = env.dispatcher.call_tool("profile_pdf", args)
    assert base64.b64decode(pdf["content"][0]["resource"]["blob"]).startswith(b"%PDF")
    assert path.read_bytes() == original
    env.dispatcher.call_tool("profile_close", args)
    assert get_status(env.profile.data_dir, runtime_dir=env.runtime) == "stopped"
    env.dispatcher.call_tool("profile_read_state", args)
    persisted = env.dispatcher.call_tool("profile_eval", {**args, "script": "localStorage.getItem('mcp')"})
    assert persisted["result"] == "retained"


@pytest.mark.browser
@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_real_mcp_large_cookie_import_passes_through_controller(real_mcp_env, transport):
    from profiledock.mcp_http import MCPHTTPServer
    from profiledock.request_limits import encode_request

    env = real_mcp_env
    cookies = [{"name": f"large{i}", "value": "x" * 1024, "url": env.url} for i in range(120)]
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "profile_cookies_set",
            "arguments": {"profile_id": env.profile.id, "cookies": cookies},
        },
    }
    body = encode_request(request)
    assert len(body) > 65536
    if transport == "stdio":
        output = io.StringIO()
        serve_stdio(env.dispatcher, io.BytesIO(body + b"\n"), output)
        response = json.loads(output.getvalue())
    else:
        server = MCPHTTPServer("127.0.0.1", 0, "cookie-test", dispatcher=env.dispatcher)
        thread = threading.Thread(target=server.serve_forever_background, daemon=True)
        thread.start()
        server.wait_until_ready()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
        try:
            connection.request(
                "POST",
                "/mcp",
                body,
                {
                    "Authorization": "Bearer cookie-test",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            reply = connection.getresponse()
            assert reply.status == 200
            response = json.loads(reply.read())
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
    assert response["result"]["isError"] is False, response
    result = env.dispatcher.call_tool("profile_cookies_get", {"profile_id": env.profile.id})
    assert {cookie["name"] for cookie in result["cookies"]} == {cookie["name"] for cookie in cookies}


@pytest.mark.browser
def test_saved_storage_after_controller_failure(real_mcp_env):
    from profiledock.process_manager import get_status, state_path
    from test_controller import _terminate_owned_tree

    env = real_mcp_env
    call = env.dispatcher.call_tool
    args = {"profile_id": env.profile.id}
    call("profile_read_state", args)
    call(
        "profile_eval",
        {
            **args,
            "script": "localStorage.setItem('saved','yes');document.cookie='fixture=ok; Max-Age=3600; Path=/';true",
        },
    )
    call("profile_close", args)
    for attempt in range(2):
        call("profile_read_state", args)
        result = call(
            "profile_eval",
            {
                **args,
                "script": "localStorage.getItem('saved')==='yes' && document.cookie.includes('fixture=ok')",
            },
        )
        assert result["result"] is True
        if attempt == 0:
            runtime = state_path(env.profile.data_dir, env.runtime)
            state = json.loads(runtime.read_text())
            assert state["profile_id"] == env.profile.id and state["controller_pid"] > 0
            _terminate_owned_tree(state["controller_pid"])
            assert get_status(env.profile.data_dir, runtime_dir=env.runtime) in {"crashed", "stopped"}
