import http.server
import threading
import time
from types import SimpleNamespace

import pytest

from profiledock.commands.mcp import MCPToolDispatcher
from profiledock.data_root import resolve_data_root
from profiledock.process_manager import (
    BrowserLaunchError,
    ProfileRunningError,
    close_controller,
    get_status,
    state_path,
)
from profiledock.profile_manager import ProfileManager


@pytest.fixture(params=["playwright", "direct"])
def navigation_env(request, tmp_path, monkeypatch):
    from profiledock import cli
    from profiledock.commands import mcp
    from profiledock.process_manager import start_direct_chrome

    playwright = pytest.importorskip("playwright.sync_api")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/ready")
                self.end_headers()
                return
            if self.path == "/asset":
                time.sleep(0.5)
                body = b"asset"
            else:
                body = (
                    b"<title>Navigation test</title><h1>Local navigation</h1>"
                    b"<button onclick=\"this.textContent='Clicked'\">Submit</button>"
                    b"<p id='ready' style='display:none'>Ready content</p>"
                    b"<script>setTimeout(() => document.querySelector('#ready').style.display='block', 350);"
                    b"window.addEventListener('load', () => window.loaded = true);</script>"
                )
                if self.path == "/loaded":
                    body += b"<img src='/asset'>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}"
    manager = ProfileManager(resolve_data_root(tmp_path / "data"))
    profile = manager.create("Navigation", engine=request.param)
    profile = manager.update_launch_config(profile.id, default_tabs=2, browser="chromium")
    runtime = manager.runtime_path(profile.id)
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr(cli, "runtime_path", lambda profile: runtime)
    try:
        if request.param == "direct":
            with playwright.sync_playwright() as pw:
                from pathlib import Path

                executable = Path(pw.chromium.executable_path)
            start_direct_chrome(
                profile.data_dir,
                1,
                runtime_dir=runtime,
                executable_path=executable,
                extra_args=["--headless=new", "--no-sandbox", "--disable-dev-shm-usage"],
            )
            MCPToolDispatcher().call_tool("profile_open_tab", {"profile_id": profile.id})
        yield SimpleNamespace(
            dispatcher=MCPToolDispatcher(), profile=profile, runtime=runtime, url=url, engine=request.param
        )
    finally:
        try:
            if get_status(profile.data_dir, runtime_dir=runtime) == "running":
                try:
                    close_controller(profile.data_dir, runtime_dir=runtime, timeout=5)
                except ProfileRunningError as exc:
                    if not exc.stopped:
                        raise
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


@pytest.mark.browser
def test_mcp_navigates_existing_tab_waits_and_reuses_session(navigation_env):
    env = navigation_env
    args = {"profile_id": env.profile.id, "tab_index": 1}
    result = env.dispatcher.call_tool(
        "profile_navigate",
        {**args, "url": env.url + "/redirect", "wait_for_selector": "#ready", "timeout_ms": 5000},
    )
    assert result == {"status": "ok", "url": env.url + "/ready", "title": "Navigation test"}
    path = state_path(env.profile.data_dir, env.runtime)
    original = path.read_bytes()
    tabs = env.dispatcher.call_tool("profile_tabs", {"profile_id": env.profile.id})["tabs"]
    assert len(tabs) == 2
    assert tabs[0]["url"] == "about:blank"
    state = env.dispatcher.call_tool("profile_read_state", {**args, "wait_for_selector": "#ready"})
    assert "Ready content" in state["content"]
    loaded = env.dispatcher.call_tool(
        "profile_read_state", {**args, "url": env.url + "/loaded", "wait_until": "load", "timeout_ms": 5000}
    )
    assert loaded["url"].endswith("/loaded")
    assert env.dispatcher.call_tool("profile_eval", {**args, "script": "window.loaded"})["result"] is True
    assert path.read_bytes() == original


@pytest.mark.browser
def test_navigation_invalidates_refs_including_same_document(navigation_env):
    env = navigation_env
    args = {"profile_id": env.profile.id}
    env.dispatcher.call_tool("profile_navigate", {**args, "url": env.url + "/ready"})
    for tool, target in [
        ("profile_navigate", env.url + "/ready#section"),
        ("profile_read_state", env.url + "/ready?another"),
    ]:
        snapshot = env.dispatcher.call_tool("profile_get_snapshot", args)["snapshot"]
        ref = next(line.split(":")[0][1:] for line in snapshot.splitlines() if "button 'Submit'" in line)
        env.dispatcher.call_tool("profile_read_state", {**args, "wait_for_selector": "button"})
        env.dispatcher.call_tool(tool, {**args, "url": target})
        with pytest.raises(BrowserLaunchError, match="stale snapshot ref"):
            env.dispatcher.call_tool("profile_interact", {**args, "action": "click", "ref": ref})
    snapshot = env.dispatcher.call_tool("profile_get_snapshot", args)["snapshot"]
    ref = next(line.split(":")[0][1:] for line in snapshot.splitlines() if "button 'Submit'" in line)
    env.dispatcher.call_tool(
        "profile_read_state", {**args, "wait_until": "load", "wait_for_selector": "button"}
    )
    env.dispatcher.call_tool("profile_interact", {**args, "action": "click", "ref": ref})
    assert "Clicked" in env.dispatcher.call_tool("profile_read_state", args)["content"]


@pytest.mark.browser
def test_navigation_timeout_and_errors_leave_session_usable(navigation_env):
    env = navigation_env
    args = {"profile_id": env.profile.id}
    env.dispatcher.call_tool("profile_navigate", {**args, "url": env.url + "/ready"})
    path = state_path(env.profile.data_dir, env.runtime)
    original = path.read_bytes()
    for tool, options in [("profile_read_state", {}), ("profile_navigate", {"url": env.url + "/ready"})]:
        started = time.monotonic()
        with pytest.raises(BrowserLaunchError, match=r"Timeout|timed out"):
            env.dispatcher.call_tool(
                tool, {**args, **options, "wait_for_selector": "#absent", "timeout_ms": 250}
            )
        assert time.monotonic() - started < 10
    with pytest.raises(BrowserLaunchError, match="tab index out of range"):
        env.dispatcher.call_tool("profile_navigate", {**args, "url": "about:blank", "tab_index": 99})
    with pytest.raises(BrowserLaunchError, match=r"selector|Unexpected token"):
        env.dispatcher.call_tool(
            "profile_read_state", {**args, "wait_for_selector": "css=[", "timeout_ms": 250}
        )
    assert "Local navigation" in env.dispatcher.call_tool("profile_read_state", args)["content"]
    assert len(env.dispatcher.call_tool("profile_tabs", args)["tabs"]) == 2
    assert path.read_bytes() == original
