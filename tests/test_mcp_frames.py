import http.server
import json
import threading
from collections import Counter
from pathlib import Path

import pytest

from profiledock.interaction import InteractionError
from profiledock.process_manager import BrowserLaunchError, ProfileRunningError, state_path
from test_mcp_navigation import navigation_env as navigation_env

pytestmark = pytest.mark.browser


@pytest.fixture
def frame_env(navigation_env):
    env = navigation_env
    env.frame_requests = Counter()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            env.frame_requests[self.path] += 1
            if self.path == "/switch":
                self.send_response(302)
                self.send_header("Location", "/target")
                self.end_headers()
                return
            if self.path.startswith("/root"):
                body = f"""<title>Root</title><h1>Parent only</h1>
                    <iframe name="duplicate" src="/child?token=secret"></iframe>
                    <iframe name="duplicate" src="/child?token=secret"></iframe>
                    <iframe name="cross" src="http://localhost:{self.server.server_port}/cross"></iframe>"""
            elif self.path == "/cross":
                body = '<h1>Cross body</h1><iframe name="nested" src="/leaf"></iframe>' + controls()
            elif self.path == "/target":
                body = '<h1 id="target">Target document</h1><button>Target</button>'
            else:
                body = "<title>Child</title><h1>Child only</h1>" + controls()
            content = ('<!doctype html><meta charset="utf-8">' + body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            try:
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    def controls():
        return """<button onclick="window.clickCount=(window.clickCount||0)+1;document.querySelector('#count').textContent='Clicked '+window.clickCount;
            setTimeout(()=>document.querySelector('#done').hidden=false,150)">Submit</button>
            <p id="count">Clicked 0</p><p id="done" hidden>Done</p>
            <button onclick="document.querySelector('#confirmation').textContent='Confirmed '+confirm('private-message')">Confirm</button>
            <p id="confirmation"></p>
            <label>Input<input onkeydown="if(event.key==='Enter')document.querySelector('#value').textContent=this.value"></label>
            <label>Choice<select onchange="document.querySelector('#choice').textContent=this.value"><option value="a">A</option><option value="b">B</option></select></label>
            <p id="value"></p><p id="choice"></p><a href="/target">Go</a>
            <button onclick="parent.datasetCount=(parent.datasetCount||0)+1;frameElement.remove()">Remove</button>
            <button onclick="while(true)alert('private-message')">Loop</button>"""

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env.frame_url = f"http://127.0.0.1:{server.server_port}"
    env.args = {"profile_id": env.profile.id, "tab_index": 1}
    try:
        env.dispatcher.call_tool(
            "profile_navigate", {**env.args, "url": env.frame_url + "/root", "wait_until": "load"}
        )
        yield env
    finally:
        server.shutdown()
        server.server_close()


def discover(env):
    return env.dispatcher.call_tool("profile_frames", env.args)["frames"]


def snapshot(env, fid, label="Submit"):
    response = env.dispatcher.call_tool("profile_get_snapshot", {**env.args, "frame_id": fid})
    ref = next(
        line.split(":")[0][1:] for line in response["snapshot"].splitlines() if f"button '{label}'" in line
    )
    return response, ref


def interact(env, fid, ref, **options):
    return env.dispatcher.call_tool(
        "profile_interact",
        {**env.args, "frame_id": fid, "ref": ref, "action": "click", "timeout_ms": 10000, **options},
    )


def read(env, fid, **options):
    return env.dispatcher.call_tool("profile_read_state", {**env.args, "frame_id": fid, **options})


def test_discovery_and_scoped_snapshots_across_origins(frame_env):
    env = frame_env
    rows = discover(env)
    assert len(rows) == 5, json.dumps(rows)
    assert [row["frame_id"] for row in rows] == [row["frame_id"] for row in discover(env)]
    assert all("secret" not in row["url"] and "?" not in row["url"] for row in rows)
    root, left, right, cross, nested = rows
    assert left["name"] == right["name"] and left["url"] == right["url"]
    assert left["frame_id"] != right["frame_id"]
    assert nested["parent_id"] == cross["frame_id"]
    main_snapshot = env.dispatcher.call_tool(
        "profile_get_snapshot", {**env.args, "frame_id": root["frame_id"]}
    )
    assert "Parent only" in main_snapshot["snapshot"] and "[@f" in main_snapshot["snapshot"]
    assert "Child only" not in main_snapshot["snapshot"]
    _, left_ref = snapshot(env, left["frame_id"])
    _, right_ref = snapshot(env, right["frame_id"])
    assert left_ref != right_ref
    with pytest.raises(InteractionError) as caught:
        interact(env, right["frame_id"], left_ref)
    assert caught.value.phase == "pre_action" and caught.value.action_attempted is False
    assert "Clicked 0" in read(env, right["frame_id"])["content"]
    for row in (left, cross, nested):
        response, ref = snapshot(env, row["frame_id"])
        assert "Parent only" not in response["snapshot"]
        content = read(env, row["frame_id"])["content"]
        assert "Parent only" not in content
        interact(env, row["frame_id"], ref, wait_for_selector="#done")
        assert "Clicked 1" in read(env, row["frame_id"])["content"]
    assert "Child only" not in read(env, root["frame_id"])["content"]
    assert len(env.dispatcher.call_tool("profile_tabs", {"profile_id": env.profile.id})["tabs"]) == 2


def test_new_snapshot_invalidates_previous_refs_and_leaves_text_readable(frame_env):
    env = frame_env
    frame_id = discover(env)[1]["frame_id"]
    _, first_ref = snapshot(env, frame_id)
    result, current_ref = snapshot(env, frame_id)
    assert current_ref != first_ref
    assert "[StaticText 'Child only']" in result["snapshot"]
    with pytest.raises(InteractionError) as caught:
        interact(env, frame_id, first_ref)
    assert caught.value.phase == "pre_action" and caught.value.action_attempted is False
    interact(env, frame_id, current_ref, wait_for_selector="#done")
    assert "Clicked 1" in read(env, frame_id)["content"]


def test_frame_keeps_identity_when_switching_renderer_processes(frame_env):
    env = frame_env
    _, _, _, cross, nested = discover(env)
    frame_id = cross["frame_id"]
    _, prior_ref = snapshot(env, frame_id)
    for url, expected in (
        (env.frame_url + "/switch", env.frame_url + "/target"),
        (cross["url"], cross["url"]),
    ):
        response = env.dispatcher.call_tool(
            "profile_navigate", {**env.args, "frame_id": frame_id, "url": url, "wait_until": "load"}
        )
        assert response["url"] == expected
        ids = {row["frame_id"] for row in discover(env)}
        assert frame_id in ids and nested["frame_id"] not in ids
    assert env.frame_requests["/switch"] == 1
    assert env.frame_requests["/target"] == 1
    with pytest.raises(InteractionError) as caught:
        interact(env, frame_id, prior_ref)
    assert caught.value.action_attempted is False
    _, new_ref = snapshot(env, frame_id)
    interact(env, frame_id, new_ref, wait_for_selector="#done")
    assert "Clicked 1" in read(env, frame_id)["content"]


def test_document_rewrite_invalidates_main_frame_identity(frame_env):
    env = frame_env
    before = discover(env)
    env.dispatcher.call_tool(
        "profile_eval",
        {
            **env.args,
            "script": (
                "document.open();document.write('<title>Rewritten</title><h1>New document</h1>');"
                "document.close();true"
            ),
        },
    )
    after = discover(env)
    assert len(after) == 1
    assert after[0]["url"] == before[0]["url"]
    assert after[0]["frame_id"] != before[0]["frame_id"]
    with pytest.raises(BrowserLaunchError, match="stale frame"):
        read(env, before[0]["frame_id"])
    assert "New document" in read(env, after[0]["frame_id"])["content"]


def test_sandboxed_srcdoc_frame_supports_read_and_snapshot(frame_env):
    env = frame_env
    env.dispatcher.call_tool(
        "profile_eval",
        {
            **env.args,
            "script": (
                "new Promise(resolve => {"
                " const iframe = document.createElement('iframe');"
                " iframe.name = 'sandboxed'; iframe.setAttribute('sandbox', '');"
                " iframe.srcdoc = '<title>Sandbox</title><h1>Sandbox content</h1><button>Static</button>';"
                " iframe.onload = () => resolve(true); document.body.append(iframe);"
                "})"
            ),
        },
    )
    sandboxed = next(frame for frame in discover(env) if frame["name"] == "sandboxed")
    state = read(env, sandboxed["frame_id"], wait_for_selector="h1")
    assert state["url"] == "about:srcdoc" and state["title"] == "Sandbox"
    result, _ = snapshot(env, sandboxed["frame_id"], "Static")
    assert "Sandbox content" in result["snapshot"]
    assert "Parent only" not in result["snapshot"]


def test_frame_navigation_preserves_siblings_and_invalidates_refs(frame_env):
    env = frame_env
    before = discover(env)
    child = before[1]["frame_id"]
    _, old_ref = snapshot(env, child)
    response = env.dispatcher.call_tool(
        "profile_navigate",
        {**env.args, "frame_id": child, "url": env.frame_url + "/target", "wait_for_selector": "#target"},
    )
    assert response["url"] == env.frame_url + "/target"
    assert [row["frame_id"] for row in discover(env)] == [row["frame_id"] for row in before]
    assert "Clicked 0" in read(env, before[2]["frame_id"])["content"]
    with pytest.raises(InteractionError):
        interact(env, child, old_ref)
    _, ref = snapshot(env, child, "Target")
    env.dispatcher.call_tool(
        "profile_read_state",
        {
            **env.args,
            "frame_id": child,
            "url": env.frame_url + "/target#section",
            "wait_for_selector": "#target",
        },
    )
    with pytest.raises(InteractionError):
        interact(env, child, ref)
    env.dispatcher.call_tool("profile_navigate", {**env.args, "url": env.frame_url + "/root#section"})
    new_rows = discover(env)
    assert not set(row["frame_id"] for row in new_rows).intersection(row["frame_id"] for row in before)
    with pytest.raises(BrowserLaunchError):
        read(env, child)
    with pytest.raises(InteractionError):
        interact(env, new_rows[1]["frame_id"], old_ref)
    legacy = env.dispatcher.call_tool("profile_get_snapshot", env.args)
    assert "[@e" in legacy["snapshot"] and "Parent only" in legacy["snapshot"]


def test_detach_reattach_and_document_replacement(frame_env):
    env = frame_env
    before = discover(env)
    old_id = before[1]["frame_id"]
    env.dispatcher.call_tool(
        "profile_eval",
        {
            **env.args,
            "script": "window.removed=document.querySelector('iframe');window.removed.remove();true",
        },
    )
    with pytest.raises(BrowserLaunchError):
        read(env, old_id)
    env.dispatcher.call_tool(
        "profile_eval",
        {
            **env.args,
            "script": "new Promise(resolve=>{window.removed.onload=()=>resolve(true);document.body.append(window.removed)})",
        },
    )
    after = discover(env)
    assert old_id not in {row["frame_id"] for row in after}
    assert before[2]["frame_id"] in {row["frame_id"] for row in after}
    fresh = next(
        row["frame_id"]
        for row in after
        if row["name"] == "duplicate" and row["frame_id"] != before[2]["frame_id"]
    )
    assert "Child only" in read(env, fresh, wait_for_selector="h1")["content"]
    _, ref = snapshot(env, fresh)
    env.dispatcher.call_tool(
        "profile_navigate", {**env.args, "frame_id": fresh, "url": env.frame_url + "/child"}
    )
    with pytest.raises(InteractionError) as caught:
        interact(env, fresh, ref)
    assert caught.value.action_attempted is False


def test_frame_timeouts_dialogs_and_safe_pending_recovery(frame_env):
    env = frame_env
    child = next(row["frame_id"] for row in discover(env) if row["name"] == "cross")
    _, ref = snapshot(env, child)
    with pytest.raises(InteractionError) as caught:
        interact(env, child, ref, wait_for_selector="#missing", timeout_ms=5000)
    assert caught.value.phase == "wait" and caught.value.action_attempted is True
    assert "Clicked 1" in read(env, child)["content"]
    _, ref = snapshot(env, child, "Confirm")
    accepted = interact(env, child, ref, dialog_action="accept", wait_for_selector="#confirmation")
    assert accepted["dialog_report"]["handled"][0]["type"] == "confirm"
    assert "Confirmed true" in read(env, child)["content"]
    _, ref = snapshot(env, child, "Confirm")
    interact(env, child, ref, wait_for_selector="#confirmation")
    assert "Confirmed false" in read(env, child)["content"]
    _, ref = snapshot(env, child, "Loop")
    with pytest.raises(InteractionError) as caught:
        interact(env, child, ref, dialog_action="accept", dialog_max_count=1, timeout_ms=5000)
    assert caught.value.phase == "action" and caught.value.action_attempted is True
    assert caught.value.dialog_report["page_closed"] is False
    assert caught.value.dialog_report["pending"] is True
    assert caught.value.dialog_report["error"] == "limit_exceeded"
    report = env.dispatcher.call_tool("profile_capabilities", {"profile_id": env.profile.id})
    assert report["automation_state"] == "blocked" and not report["automation_available"]
    assert report["browser_available"] and "reopen" in report["recovery"]
    assert len(env.dispatcher.call_tool("profile_tabs", {"profile_id": env.profile.id})["tabs"]) == 2
    with pytest.raises(BrowserLaunchError):
        env.dispatcher.call_tool("profile_frames", {**env.args, "tab_index": 99})
    with pytest.raises(InteractionError) as caught:
        env.dispatcher.call_tool(
            "profile_interact", {**env.args, "tab_index": 0, "frame_id": child, "action": "click", "ref": ref}
        )
    assert caught.value.action_attempted is False


def test_session_restart_never_reuses_frame_targets(frame_env):
    env = frame_env
    old = discover(env)[1]["frame_id"]
    env.dispatcher.call_tool("profile_close", {"profile_id": env.profile.id})
    with pytest.raises(ProfileRunningError):
        discover(env)
    assert not state_path(env.profile.data_dir, env.runtime).exists()
    if env.engine == "direct":
        from playwright.sync_api import sync_playwright

        from profiledock.process_manager import start_direct_chrome

        with sync_playwright() as pw:
            executable = Path(pw.chromium.executable_path)
        start_direct_chrome(
            env.profile.data_dir,
            1,
            runtime_dir=env.runtime,
            executable_path=executable,
            extra_args=["--headless=new", "--no-sandbox", "--disable-dev-shm-usage"],
        )
        env.dispatcher.call_tool("profile_open_tab", {"profile_id": env.profile.id})
    else:
        env.dispatcher.call_tool(
            "profile_launch", {"profile_id": env.profile.id, "headless": True, "tabs": 2}
        )
    env.dispatcher.call_tool(
        "profile_navigate", {**env.args, "url": env.frame_url + "/root", "wait_until": "load"}
    )
    assert old not in {row["frame_id"] for row in discover(env)}
    with pytest.raises(BrowserLaunchError):
        read(env, old)


def test_frame_fill_press_select_and_navigation_outcome(frame_env):
    env = frame_env
    fid = discover(env)[1]["frame_id"]

    def action(role, label, operation, **options):
        response = env.dispatcher.call_tool("profile_get_snapshot", {**env.args, "frame_id": fid})
        ref = next(
            line.split(":")[0][1:]
            for line in response["snapshot"].splitlines()
            if f"{role} '{label}'" in line
        )
        return env.dispatcher.call_tool(
            "profile_interact", {**env.args, "frame_id": fid, "ref": ref, "action": operation, **options}
        )

    action("textbox", "Input", "fill", value="Example")
    action("textbox", "Input", "press", value="Enter", wait_for_selector="#value")
    assert "Example" in read(env, fid)["content"]
    action("combobox", "Choice", "select", value="b", wait_for_selector="#choice")
    action("link", "Go", "click", expected_url=env.frame_url + "/target", wait_for_selector="#target")
    assert "Target document" in read(env, fid)["content"]


def test_action_detachment_is_never_replayed(frame_env):
    env = frame_env
    fid = discover(env)[1]["frame_id"]
    _, ref = snapshot(env, fid, "Remove")
    with pytest.raises(InteractionError) as caught:
        interact(env, fid, ref, wait_for_selector="#missing", timeout_ms=5000)
    assert caught.value.action_attempted is True
    assert caught.value.phase in {"action", "wait"}
    count = env.dispatcher.call_tool("profile_eval", {**env.args, "script": "window.datasetCount"})["result"]
    assert count == 1
    with pytest.raises(InteractionError) as caught:
        interact(env, fid, ref)
    assert caught.value.action_attempted is False
    assert (
        env.dispatcher.call_tool("profile_eval", {**env.args, "script": "window.datasetCount"})["result"] == 1
    )
