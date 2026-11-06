import json
import time

import pytest

from profiledock.interaction import InteractionError
from profiledock.process_manager import state_path
from test_mcp_navigation import navigation_env as navigation_env

pytestmark = pytest.mark.browser


def prepare(env, html):
    args = {"profile_id": env.profile.id, "tab_index": 1}
    env.dispatcher.call_tool("profile_navigate", {**args, "url": env.url + "/ready"})
    env.dispatcher.call_tool(
        "profile_eval",
        {
            **args,
            "script": "(function(){ window.submits=0; document.body.innerHTML="
            + json.dumps(html)
            + "; return true; })()",
        },
    )
    return args


def ref_for(env, args, text):
    snapshot = env.dispatcher.call_tool("profile_get_snapshot", args)["snapshot"]
    return next(line.split(":")[0][1:] for line in snapshot.splitlines() if text in line)


def submit(env, args, ref, **options):
    return env.dispatcher.call_tool("profile_interact", {**args, "action": "click", "ref": ref, **options})


def test_fast_navigation_redirect_and_combined_expectations(navigation_env):
    env = navigation_env
    args = prepare(env, '<a href="/redirect">Continue</a>')
    ref = ref_for(env, args, "link 'Continue'")
    state = state_path(env.profile.data_dir, env.runtime).read_bytes()
    result = submit(
        env, args, ref, expected_url=env.url + "/ready", wait_for_selector="#ready", timeout_ms=5000
    )
    assert result["phase"] == "completed" and result["action_attempted"] is True
    with pytest.raises(InteractionError) as caught:
        submit(env, args, ref, timeout_ms=1000)
    assert caught.value.phase == "pre_action"
    assert state_path(env.profile.data_dir, env.runtime).read_bytes() == state


def test_fragment_navigation_invalidates_refs(navigation_env):
    env = navigation_env
    args = prepare(env, '<a href="#done">Continue</a><p id="ready">Ready</p>')
    ref = ref_for(env, args, "link 'Continue'")
    submit(env, args, ref, expected_url=env.url + "/ready#done", timeout_ms=5000)
    with pytest.raises(InteractionError) as caught:
        submit(env, args, ref, timeout_ms=1000)
    assert caught.value.action_attempted is False
    env.dispatcher.call_tool("profile_eval", {**args, "script": "history.back(); true"})
    env.dispatcher.call_tool("profile_read_state", {**args, "wait_for_selector": "a"})
    with pytest.raises(InteractionError):
        submit(env, args, ref, timeout_ms=1000)


def test_wait_timeout_never_repeats_submission_and_session_recovers(navigation_env):
    env = navigation_env
    args = prepare(env, '<button onclick="window.submits++">Submit</button>')
    ref = ref_for(env, args, "button 'Submit'")
    started = time.monotonic()
    with pytest.raises(InteractionError) as caught:
        submit(env, args, ref, wait_for_selector="#missing", timeout_ms=5000)
    assert caught.value.phase == "wait" and caught.value.action_attempted is True, str(caught.value)
    assert time.monotonic() - started < 15
    assert env.dispatcher.call_tool("profile_eval", {**args, "script": "window.submits"})["result"] == 1
    with pytest.raises(InteractionError) as caught:
        submit(env, args, ref, expected_url=env.url + "/wrong", timeout_ms=5000)
    assert caught.value.phase == "wait" and caught.value.action_attempted is True
    assert env.dispatcher.call_tool("profile_eval", {**args, "script": "window.submits"})["result"] == 2
    submit(env, args, ref, expected_url=env.url + "/ready", timeout_ms=5000)
    assert env.dispatcher.call_tool("profile_eval", {**args, "script": "window.submits"})["result"] == 3


def test_delayed_selector_and_same_document_url_change(navigation_env):
    env = navigation_env
    args = prepare(
        env,
        """<button onclick="window.submits++; history.pushState({}, '', '/done');
        setTimeout(() => document.querySelector('#ready').hidden=false, 150)">Submit</button>
        <p id="ready" hidden>Done</p>""",
    )
    ref = ref_for(env, args, "button 'Submit'")
    submit(env, args, ref, expected_url=env.url + "/done", wait_for_selector="#ready", timeout_ms=5000)
    assert env.dispatcher.call_tool("profile_eval", {**args, "script": "window.submits"})["result"] == 1
    with pytest.raises(InteractionError):
        submit(env, args, ref, timeout_ms=1000)


def test_invalid_and_ambiguous_selectors_do_not_submit(navigation_env):
    env = navigation_env
    args = prepare(env, '<button onclick="window.submits++">Submit</button><p>One</p><p>Two</p>')
    ref = ref_for(env, args, "button 'Submit'")
    for selector in ("css=[", "p"):
        with pytest.raises(InteractionError) as caught:
            submit(env, args, ref, wait_for_selector=selector, timeout_ms=1000)
        assert caught.value.phase == "pre_action" and caught.value.action_attempted is False
    assert env.dispatcher.call_tool("profile_eval", {**args, "script": "window.submits"})["result"] == 0
