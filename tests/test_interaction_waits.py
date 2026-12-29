import json
from unittest.mock import MagicMock

import pytest

from profiledock.commands import mcp
from profiledock.interaction import InteractionError, interact_and_wait
from profiledock.mcp_server import _handle_request
from profiledock.process import controller, direct_bridge, ipc


@pytest.mark.parametrize(
    "options",
    [
        {"timeout_ms": 0},
        {"timeout_ms": 25001},
        {"timeout_ms": True},
        {"expected_url": "about:blank"},
        {"expected_url": "/relative"},
        {"expected_url": "https://example.com/\nsecret"},
        {"expected_url": "https://host:bad"},
        {"wait_for_selector": ""},
        {"wait_for_selector": "\0"},
        {"action": "submit"},
        {"ref": "button"},
        {"action": "fill"},
        {"action": "press", "value": ""},
    ],
)
def test_invalid_arguments_never_resolve_or_dispatch(monkeypatch, options):
    manager = MagicMock()
    monkeypatch.setattr(mcp, "_get_manager", manager)
    with pytest.raises(ValueError):
        mcp.MCPToolDispatcher().call_tool(
            "profile_interact",
            {
                "profile_id": "p",
                "action": "click",
                "ref": "@e1",
                **options,
            },
        )
    manager.assert_not_called()


@pytest.mark.parametrize(
    "options,command",
    [
        ({}, "interact"),
        ({"timeout_ms": 1000}, "interact_wait"),
        ({"expected_url": "https://example.com/"}, "interact_wait"),
        ({"wait_for_selector": "#ready"}, "interact_wait"),
    ],
)
def test_routing_is_backward_compatible(monkeypatch, options, command):
    manager, send = MagicMock(), MagicMock(return_value={"status": "ok"})
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr(mcp, "_send_ipc", send)
    mcp.MCPToolDispatcher().call_tool(
        "profile_interact",
        {
            "profile_id": "p",
            "action": "click",
            "ref": "@e1",
            **options,
        },
    )
    assert send.call_args.kwargs["cmd"] == command
    assert not send.call_args.kwargs.get("auto_start_headless", False)
    for key, value in options.items():
        assert send.call_args.kwargs["args"][key] == value


def page_fixture():
    page = MagicMock()
    page.locator.return_value.count.return_value = 0
    page.is_closed.return_value = False
    page.close.side_effect = lambda **kw: setattr(page.is_closed, "return_value", True)
    return page, page.wait_for_function.return_value.as_element.return_value


def test_resolution_action_and_both_expectations_share_budget(monkeypatch):
    clock = iter([0, 0.1, 0.3, 0.6, 0.8, 0.9])
    monkeypatch.setattr("profiledock.interaction.time.monotonic", lambda: next(clock))
    page, target = page_fixture()
    result = interact_and_wait(
        page,
        {
            "action": "click",
            "ref": "@e1",
            "expected_url": "https://example.com/",
            "wait_for_selector": "#ready",
            "timeout_ms": 1000,
        },
    )
    assert result["phase"] == "completed"
    assert page.wait_for_function.call_args.kwargs["timeout"] == pytest.approx(900)
    assert target.click.call_args.kwargs["timeout"] == pytest.approx(700)
    assert page.wait_for_url.call_args.kwargs["timeout"] == pytest.approx(400)
    assert page.locator.return_value.wait_for.call_args.kwargs["timeout"] == pytest.approx(200)
    predicate = page.wait_for_url.call_args.args[0]
    assert predicate("https://example.com/")
    assert not predicate("https://example.com/else")
    target.click.assert_called_once()


@pytest.mark.parametrize(
    "failure,phase,attempted",
    [
        ("selector", "pre_action", False),
        ("stale", "pre_action", False),
        ("action", "action", True),
        ("url", "wait", True),
        ("selector_wait", "wait", True),
    ],
)
def test_failures_do_not_replay_or_leak_values(failure, phase, attempted):
    page, target = page_fixture()
    secret = "https://user:password@example.com/?token=secret"
    if failure == "selector":
        page.locator.return_value.count.side_effect = ValueError(secret)
    elif failure == "stale":
        page.wait_for_function.return_value.as_element.return_value = None
    elif failure == "action":
        target.click.side_effect = TimeoutError(secret)
    elif failure == "url":
        page.wait_for_url.side_effect = TimeoutError(secret)
    else:
        page.locator.return_value.wait_for.side_effect = TimeoutError(secret)
    with pytest.raises(InteractionError) as caught:
        interact_and_wait(
            page,
            {
                "action": "click",
                "ref": "@e1",
                "expected_url": secret,
                "wait_for_selector": "#ready",
                "timeout_ms": 100,
            },
        )
    assert caught.value.phase == phase
    assert caught.value.action_attempted is attempted
    assert "password" not in str(caught.value) and "secret" not in str(caught.value)
    assert target.click.call_count == int(attempted)


def test_mcp_preserves_structured_failure():
    dispatcher = MagicMock()
    dispatcher.call_tool.side_effect = InteractionError("Action may have taken effect.", "wait", True)
    result = _handle_request(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "profile_interact",
                "arguments": {"profile_id": "p", "action": "click", "ref": "@e1", "timeout_ms": 100},
            },
        },
    )
    assert result["result"]["isError"] is True
    assert result["result"]["structuredContent"]["phase"] == "wait"
    assert result["result"]["structuredContent"]["action_attempted"] is True


@pytest.mark.parametrize(
    "action,value,method",
    [
        ("click", None, "click"),
        ("fill", "Alice", "fill"),
        ("press", None, "press"),
        ("select", "b", "select_option"),
    ],
)
def test_all_actions_execute_once(action, value, method):
    page, target = page_fixture()
    interact_and_wait(page, {"action": action, "ref": "@e1", "value": value, "timeout_ms": 1000})
    getattr(target, method).assert_called_once()
    if action == "press":
        assert target.press.call_args.args == ("Enter",)


def test_expired_budget_before_action_does_not_click(monkeypatch):
    clock = iter([0, 0.01, 2])
    monkeypatch.setattr("profiledock.interaction.time.monotonic", lambda: next(clock))
    page, target = page_fixture()
    with pytest.raises(InteractionError) as caught:
        interact_and_wait(page, {"action": "click", "ref": "@e1", "timeout_ms": 1000})
    assert caught.value.phase == "pre_action"
    target.click.assert_not_called()


def test_stopped_session_never_starts_browser(tmp_path, monkeypatch):
    from profiledock import cli
    from profiledock.data_root import resolve_data_root
    from profiledock.profile_manager import ProfileManager

    manager = ProfileManager(resolve_data_root(tmp_path / "data"))
    profile = manager.create("Stopped", engine="playwright")
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    monkeypatch.setattr(cli, "runtime_path", lambda p: manager.runtime_path(p.id))
    start, direct = MagicMock(), MagicMock()
    monkeypatch.setattr(cli, "start_controller", start)
    monkeypatch.setattr(cli, "start_direct_chrome", direct)
    with pytest.raises(InteractionError) as caught:
        mcp.MCPToolDispatcher().call_tool(
            "profile_interact",
            {
                "profile_id": profile.id,
                "action": "click",
                "ref": "@e1",
                "timeout_ms": 1000,
            },
        )
    assert caught.value.phase == "pre_action"
    assert caught.value.action_attempted is False
    start.assert_not_called()
    direct.assert_not_called()


@pytest.mark.parametrize("engine", ["playwright", "direct"])
def test_missing_tab_never_creates_or_acts(engine, monkeypatch):
    context = MagicMock(pages=[])
    monkeypatch.setattr(direct_bridge, "_with_connection", lambda port, handler, **kw: handler(context, None))
    if engine == "playwright":
        result, _ = controller._execute_ipc_command(
            {"cmd": "interact_wait", "token": "t", "args": {"action": "click", "ref": "@e1"}}, context, "t"
        )
        assert result["phase"] == "pre_action" and result["action_attempted"] is False
    else:
        with pytest.raises(InteractionError) as caught:
            direct_bridge.run_direct_cdp_command(
                "unused", "interact_wait", {"action": "click", "ref": "@e1"}, cdp_port=9222
            )
        assert caught.value.action_attempted is False
    context.new_page.assert_not_called()


def mock_connection(monkeypatch, response):
    from profiledock import process_manager

    state = {"protocol_version": 2, "engine": "playwright", "port": 12345, "token": "t" * 32}
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.recv.return_value = response
    monkeypatch.setattr(ipc, "_read_state", lambda path: state)
    monkeypatch.setattr(ipc, "_upgrade_legacy_state", lambda *args: state)
    monkeypatch.setattr(ipc, "_valid_state", lambda *args: True)
    monkeypatch.setattr(process_manager, "_controller_available", lambda state, **kwargs: True)
    monkeypatch.setattr(ipc.channel, "connect", lambda *args, **kw: connection)
    return connection


@pytest.mark.parametrize(
    "response,phase,attempted",
    [
        ({"status": "error", "message": "unknown command 'interact_wait'"}, "pre_action", False),
        (
            {"status": "error", "message": "Wait failed", "phase": "wait", "action_attempted": True},
            "wait",
            True,
        ),
        (None, "transport", None),
    ],
)
def test_old_controller_and_uncertain_response_never_replay(monkeypatch, response, phase, attempted):
    raw = b"" if response is None else json.dumps(response).encode() + b"\n"
    connection = mock_connection(monkeypatch, raw)
    with pytest.raises(InteractionError) as caught:
        ipc.send_controller_command("unused", "interact_wait", {"action": "click", "ref": "@e1"})
    assert caught.value.phase == phase
    assert caught.value.action_attempted is attempted
    connection.sendall.assert_called_once()
