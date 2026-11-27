import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from profiledock.interaction import InteractionError
from profiledock.process import direct_bridge
from profiledock.process_manager import BrowserLaunchError
from test_mcp_interaction_waits import prepare, ref_for, submit
from test_mcp_navigation import navigation_env as navigation_env

pytestmark = pytest.mark.browser


def setup(env, expression):
    args = prepare(env, '<button id="go">Submit</button><p id="dialog_done" hidden>Ready</p>')
    script = (
        "document.querySelector('#go').onclick=()=>{ window.submits++; window.result="
        + expression
        + "; document.querySelector('#dialog_done').hidden=false; }; true"
    )
    env.dispatcher.call_tool("profile_eval", {**args, "script": script})
    return args, ref_for(env, args, "button 'Submit'")


def result(env, args):
    return env.dispatcher.call_tool("profile_eval", {**args, "script": "window.result"})["result"]


def test_dialog_decisions_and_sensitive_values(navigation_env):
    env = navigation_env
    cases = [
        ("alert('message-secret')", "accept", {}, None, "alert"),
        ("alert('message-secret')", "dismiss", {}, None, "alert"),
        ("confirm('message-secret')", "accept", {}, True, "confirm"),
        ("confirm('message-secret')", "dismiss", {}, False, "confirm"),
        (
            "prompt('message-secret','default-secret')",
            "accept",
            {"dialog_prompt_text": "input-secret"},
            "input-secret",
            "prompt",
        ),
        ("prompt('message-secret','default-secret')", "accept", {}, "default-secret", "prompt"),
        ("prompt('message-secret','default-secret')", "accept", {"dialog_prompt_text": ""}, "", "prompt"),
        ("prompt('message-secret','default-secret')", "dismiss", {}, None, "prompt"),
    ]
    for expression, action, options, expected, kind in cases:
        args, ref = setup(env, expression)
        response = submit(
            env,
            args,
            ref,
            dialog_action=action,
            wait_for_selector="#dialog_done",
            timeout_ms=10000,
            **options,
        )
        assert response["dialog_report"] == {
            "handled": [{"type": kind, "action": action, "status": "handled"}],
            "error": None,
            "pending": False,
            "page_closed": False,
        }
        assert "secret" not in json.dumps(response)
        assert result(env, args) == expected
    args, ref = setup(env, "confirm('synchronous-secret')")
    response = submit(env, args, ref, dialog_action="accept")
    assert response["dialog_report"]["handled"][0]["status"] == "handled"
    assert result(env, args) is True


@pytest.mark.parametrize("navigation_env", ["direct"], indirect=True)
def test_direct_dialog_policy_is_isolated_from_a_concurrent_read(navigation_env, monkeypatch):
    env = navigation_env
    args, ref = setup(env, "confirm('Continue?')")
    attached = threading.Event()
    main_thread = threading.get_ident()
    original_connect = direct_bridge._connect

    def connect(*args, **kwargs):
        connection = original_connect(*args, **kwargs)
        if threading.get_ident() != main_thread:
            attached.set()
        return connection

    monkeypatch.setattr(direct_bridge, "_connect", connect)
    with ThreadPoolExecutor(max_workers=1) as executor:
        read = executor.submit(
            env.dispatcher.call_tool,
            "profile_read_state",
            {**args, "tab_index": 0, "wait_for_selector": "#absent", "timeout_ms": 3500},
        )
        assert attached.wait(10)
        response = submit(env, args, ref, dialog_action="accept", timeout_ms=5000)
        with pytest.raises(BrowserLaunchError, match="Timeout"):
            read.result(timeout=10)
    assert response["dialog_report"]["handled"] == [
        {"type": "confirm", "action": "accept", "status": "handled"}
    ]
    assert result(env, args) is True


def test_beforeunload_after_the_count_limit_keeps_unsaved_state(navigation_env):
    env = navigation_env
    args = prepare(env, '<button id="go">Leave</button><input value="Unsaved text">')
    env.dispatcher.call_tool(
        "profile_eval",
        {
            **args,
            "script": (
                "document.querySelector('#go').onclick = () => {"
                " confirm('First dialog');"
                " addEventListener('beforeunload', event => { event.preventDefault(); event.returnValue = ''; });"
                " location.href = '/ready?leave';"
                "}; true"
            ),
        },
    )
    ref = ref_for(env, args, "button 'Leave'")
    with pytest.raises(InteractionError) as caught:
        submit(
            env,
            args,
            ref,
            dialog_action="accept",
            dialog_max_count=1,
            expected_url=env.url + "/ready?leave",
            timeout_ms=5000,
        )
    report = caught.value.dialog_report
    assert report["error"] == "unsupported_type"
    assert report["page_closed"] is False and report["pending"] is False
    assert len(report["handled"]) == 1
    assert (
        env.dispatcher.call_tool("profile_eval", {**args, "script": "document.querySelector('input').value"})[
            "result"
        ]
        == "Unsaved text"
    )


def test_multiple_dialogs_navigation_and_listener_cleanup(navigation_env):
    env = navigation_env
    args = prepare(env, '<button id="go">Submit</button>')
    env.dispatcher.call_tool(
        "profile_eval",
        {
            **args,
            "script": "document.querySelector('#go').onclick=()=>{alert('secret');confirm('secret');prompt('secret');location.href='/redirect'}; true",
        },
    )
    ref = ref_for(env, args, "button 'Submit'")
    response = submit(
        env,
        args,
        ref,
        dialog_action="accept",
        dialog_max_count=3,
        expected_url=env.url + "/ready",
        wait_for_selector="#ready",
        timeout_ms=10000,
    )
    assert [entry["type"] for entry in response["dialog_report"]["handled"]] == ["alert", "confirm", "prompt"]
    args, ref = setup(env, "confirm('later-secret')")
    submit(env, args, ref, wait_for_selector="#dialog_done", timeout_ms=10000)
    assert result(env, args) is False


def test_failure_cleanup_and_late_dialog_use_normal_default(navigation_env):
    env = navigation_env
    args, ref = setup(env, "confirm('secret')")
    with pytest.raises(InteractionError) as caught:
        submit(env, args, ref, dialog_action="accept", wait_for_selector="#missing", timeout_ms=5000)
    assert caught.value.phase == "wait"
    assert caught.value.dialog_report["handled"][0]["status"] == "handled"
    args, ref = setup(env, "confirm('after-timeout-secret')")
    submit(env, args, ref, timeout_ms=10000)
    assert result(env, args) is False
    args = prepare(env, '<button id="go">Submit</button><p id="dialog_done" hidden>Ready</p>')
    env.dispatcher.call_tool(
        "profile_eval",
        {
            **args,
            "script": "document.querySelector('#go').onclick=()=>setTimeout(()=>{window.result=confirm('late-secret');document.querySelector('#dialog_done').hidden=false},700); true",
        },
    )
    ref = ref_for(env, args, "button 'Submit'")
    response = submit(env, args, ref, dialog_action="accept", timeout_ms=10000)
    assert response["dialog_report"]["handled"] == []
    env.dispatcher.call_tool("profile_read_state", {**args, "wait_for_selector": "#dialog_done"})
    assert result(env, args) is False


def test_dialog_limit_interrupts_loop_and_session_recovers(navigation_env):
    env = navigation_env
    args, ref = setup(env, "(()=>{while(true)alert('secret')})()")
    with pytest.raises(InteractionError) as caught:
        submit(
            env,
            args,
            ref,
            dialog_action="accept",
            dialog_max_count=1,
            wait_for_selector="#dialog_done",
            timeout_ms=10000,
        )
    report = caught.value.dialog_report
    assert report["error"] == "limit_exceeded"
    assert report["pending"] is False
    assert len(report["handled"]) == 1
    assert "secret" not in str(caught.value)
    assert report["page_closed"] is True
    tabs = env.dispatcher.call_tool("profile_tabs", {"profile_id": env.profile.id})["tabs"]
    assert len(tabs) == 1
    remaining = {"profile_id": env.profile.id, "tab_index": 0}
    assert env.dispatcher.call_tool("profile_eval", {**remaining, "script": "1+1"})["result"] == 2
    env.dispatcher.call_tool("profile_navigate", {**remaining, "url": env.url + "/ready"})
    fresh_ref = ref_for(env, remaining, "button 'Submit'")
    submit(env, remaining, fresh_ref, timeout_ms=10000)


def test_last_tab_overflow_is_reported_without_replacement(navigation_env):
    env = navigation_env
    args, ref = setup(env, "(()=>{while(true)alert('secret')})()")
    env.dispatcher.call_tool("profile_close_tab", {"profile_id": env.profile.id, "index": 0})
    args["tab_index"] = 0
    with pytest.raises(InteractionError) as caught:
        submit(env, args, ref, dialog_action="accept", dialog_max_count=1, timeout_ms=5000)
    assert caught.value.dialog_report["error"] == "limit_exceeded"
    assert caught.value.dialog_report["page_closed"] is True
    assert caught.value.dialog_report["pending"] is False
    from profiledock.process_manager import ProfileRunningError

    try:
        assert env.dispatcher.call_tool("profile_tabs", {"profile_id": env.profile.id})["tabs"] == []
        opened = env.dispatcher.call_tool("profile_open_tab", {"profile_id": env.profile.id})
        assert opened["tab"]["index"] == 0
        assert len(env.dispatcher.call_tool("profile_tabs", {"profile_id": env.profile.id})["tabs"]) == 1
    except ProfileRunningError:
        pass
