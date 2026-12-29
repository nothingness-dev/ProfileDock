import json
from unittest.mock import MagicMock

import pytest

from profiledock.commands import mcp
from profiledock.mcp_server import validate_tool_arguments
from profiledock.navigation import navigate_and_wait
from profiledock.process import controller, direct_bridge
from profiledock.process.errors import BrowserLaunchError
from profiledock.process.ipc import _encode_controller_command


@pytest.mark.parametrize("tool", ["profile_navigate", "profile_read_state"])
@pytest.mark.parametrize(
    "options",
    [
        {"url": ""},
        {"url": "file:///secret"},
        {"url": "javascript:alert(1)"},
        {"url": "https://example.com/\nsecret"},
        {"url": None},
        {"timeout_ms": 0},
        {"timeout_ms": -1},
        {"timeout_ms": 25001},
        {"timeout_ms": True},
        {"timeout_ms": 1.5},
        {"timeout_ms": "1000"},
        {"wait_until": "networkidle"},
        {"wait_until": "commit"},
        {"wait_for_selector": " "},
        {"wait_for_selector": "x" * 8193},
        {"wait_for_selector": "\0"},
        {"wait_for_selector": None},
        {"tab_index": -1},
        {"tab_index": True},
    ],
)
def test_invalid_navigation_is_rejected_before_resolving_or_starting(tool, options, monkeypatch):
    manager = MagicMock()
    monkeypatch.setattr(mcp, "_get_manager", manager)
    with pytest.raises(ValueError):
        mcp.MCPToolDispatcher().call_tool(tool, {"profile_id": "p", "url": "about:blank", **options})
    manager.assert_not_called()


def test_navigation_requires_url():
    with pytest.raises(ValueError, match="missing required"):
        validate_tool_arguments("profile_navigate", {"profile_id": "p"})


@pytest.mark.parametrize("timeout", [1, 25000])
def test_navigation_accepts_bounded_timeout_and_wait_options(timeout):
    args = {
        "profile_id": "p",
        "url": "about:blank",
        "timeout_ms": timeout,
        "wait_until": "load",
        "wait_for_selector": "#ready",
        "tab_index": 1,
    }
    assert validate_tool_arguments("profile_navigate", args) == args


def test_navigation_and_selector_share_one_budget(monkeypatch):
    page = MagicMock()
    page.context.new_cdp_session.return_value.send.return_value = {}
    clock = iter([0.0, 0.1, 0.2, 0.7])
    monkeypatch.setattr("profiledock.navigation.time.monotonic", lambda: next(clock))
    navigate_and_wait(page, {"url": "about:blank", "wait_for_selector": "#ready", "timeout_ms": 1000})
    session = page.context.new_cdp_session.return_value
    assert session.send.call_args.args[1]["timeout"] == pytest.approx(900)
    session.detach.assert_called_once()
    assert page.goto.call_args.kwargs == {"wait_until": "domcontentloaded", "timeout": pytest.approx(800)}
    page.locator.assert_called_once_with("#ready")
    page.locator.return_value.wait_for.assert_called_once_with(state="visible", timeout=pytest.approx(300))


def test_expired_budget_never_passes_zero_to_playwright(monkeypatch):
    page = MagicMock()
    page.context.new_cdp_session.return_value.send.return_value = {}
    clock = iter([0.0, 0.1, 0.2, 1.1])
    monkeypatch.setattr("profiledock.navigation.time.monotonic", lambda: next(clock))
    with pytest.raises(ValueError, match="timed out"):
        navigate_and_wait(page, {"url": "about:blank", "wait_for_selector": "#ready", "timeout_ms": 1000})
    page.locator.return_value.wait_for.assert_not_called()


def test_ref_invalidation_failure_prevents_navigation():
    page = MagicMock()
    session = page.context.new_cdp_session.return_value
    session.send.return_value = {"exceptionDetails": {"text": "failed"}}
    with pytest.raises(ValueError, match="invalidate snapshot refs"):
        navigate_and_wait(page, {"url": "about:blank"})
    page.goto.assert_not_called()
    session.detach.assert_called_once()


@pytest.mark.parametrize("args", [{}, {"url": None}, {"url": ""}])
def test_existing_read_without_waits_does_not_touch_page(args):
    page = MagicMock()
    navigate_and_wait(page, args)
    assert not page.mock_calls


def test_wait_only_preserves_snapshot_refs_and_does_not_navigate():
    page = MagicMock()
    navigate_and_wait(page, {"wait_until": "load", "wait_for_selector": "#ready"})
    page.wait_for_load_state.assert_called_once()
    page.locator.return_value.wait_for.assert_called_once()
    page.goto.assert_not_called()
    page.context.new_cdp_session.assert_not_called()


@pytest.mark.parametrize("command", ["navigate", "read_page_wait"])
@pytest.mark.parametrize("engine", ["playwright", "direct"])
def test_engines_target_existing_tab_and_return_consistent_results(command, engine, monkeypatch):
    first, second = MagicMock(), MagicMock(url="https://example.com/final")
    second.title.return_value = "Ready"
    second.content.return_value = "<title>Ready</title><h1>Body</h1>"
    second.context.new_cdp_session.return_value.send.return_value = {}
    context = MagicMock(pages=[first, second])
    monkeypatch.setattr(controller, "_page_title", lambda context, page: page.title())
    monkeypatch.setattr(
        direct_bridge, "_with_connection", lambda port, handler, **kw: handler(context, first)
    )
    args = {"url": "https://example.com/final", "tab": 1, "wait_until": "load", "wait_for_selector": "h1"}
    assert _encode_controller_command(command, args)
    if engine == "playwright":
        result, should_exit = controller._execute_ipc_command(
            {"cmd": command, "token": "test", "args": args}, context, "test"
        )
        assert not should_exit
    else:
        result = direct_bridge.run_direct_cdp_command("unused", command, args, cdp_port=9225)
    assert result["status"] == "ok"
    assert result["url"] == second.url
    assert result["title"] == "Ready"
    if command == "read_page_wait":
        assert "Body" in result["content"]
    context.new_page.assert_not_called()
    first.goto.assert_not_called()
    second.goto.assert_called_once()
    second.locator.return_value.wait_for.assert_called_once()


@pytest.mark.parametrize("engine", ["playwright", "direct"])
@pytest.mark.parametrize("args", [{"tab": 5}, {"tab": True}, {"tab": -1}, {"timeout_ms": 0}])
def test_engines_reject_invalid_requests_without_navigation(engine, args, monkeypatch):
    page = MagicMock()
    context = MagicMock(pages=[page])
    monkeypatch.setattr(direct_bridge, "_with_connection", lambda port, handler, **kw: handler(context, page))
    args = {"url": "about:blank", **args}
    if engine == "playwright":
        result, _ = controller._execute_ipc_command(
            {"cmd": "navigate", "token": "t", "args": args}, context, "t"
        )
        assert result["status"] == "error"
    else:
        with pytest.raises((BrowserLaunchError, ValueError), match=r"tab index|timeout_ms"):
            direct_bridge.run_direct_cdp_command("unused", "navigate", args, cdp_port=9225)
    page.goto.assert_not_called()
    context.new_page.assert_not_called()


@pytest.mark.parametrize("command", ["navigate", "read_page_wait"])
@pytest.mark.parametrize("no_context", [False, True])
def test_direct_navigation_never_creates_a_missing_tab(command, no_context, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    context = MagicMock(pages=[])
    browser = MagicMock(contexts=[] if no_context else [context])
    playwright = MagicMock()
    playwright.chromium.connect_over_cdp.return_value = browser
    factory = MagicMock()
    factory.start.return_value = playwright
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: factory)
    with pytest.raises(BrowserLaunchError, match="no open tabs"):
        direct_bridge.run_direct_cdp_command("unused", command, {"url": "about:blank"}, cdp_port=9225)
    context.new_page.assert_not_called()
    browser.new_context.assert_not_called()
    playwright.stop.assert_called_once()


@pytest.mark.parametrize("command", ["navigate", "read_page_wait"])
def test_old_controller_wait_rejection_requests_relaunch_without_restart(command, monkeypatch):
    from profiledock import process_manager
    from profiledock.process import ipc

    state = {"protocol_version": 2, "engine": "playwright", "port": 12345, "token": "t" * 32}
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.recv.return_value = (
        json.dumps({"status": "error", "message": f"unknown command '{command}'"}).encode() + b"\n"
    )
    monkeypatch.setattr(ipc, "_read_state", lambda path: state)
    monkeypatch.setattr(ipc, "_upgrade_legacy_state", lambda *args: state)
    monkeypatch.setattr(ipc, "_valid_state", lambda *args: True)
    monkeypatch.setattr(process_manager, "_controller_available", lambda state, **kwargs: True)
    monkeypatch.setattr(ipc.channel, "connect", lambda *args, **kwargs: connection)
    start = MagicMock()
    monkeypatch.setattr(ipc, "start_controller", start)
    with pytest.raises(BrowserLaunchError, match="close and relaunch"):
        ipc.send_controller_command("unused", command, {"url": "about:blank"})
    start.assert_not_called()
