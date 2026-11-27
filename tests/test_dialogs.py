import json
from unittest.mock import MagicMock

import pytest

from profiledock.commands import mcp
from profiledock.dialogs import DialogPolicy, validate_dialog_report
from profiledock.interaction import InteractionError, interact_and_wait
from profiledock.process import controller, direct_bridge, ipc
from test_interaction_waits import mock_connection, page_fixture


@pytest.mark.parametrize(
    "options",
    [
        {"dialog_action": "ignore"},
        {"dialog_action": None},
        {"dialog_action": True},
        {"dialog_prompt_text": "secret"},
        {"dialog_max_count": 1},
        {"dialog_action": "dismiss", "dialog_prompt_text": "secret"},
        {"dialog_action": "accept", "dialog_prompt_text": "s" * 4097},
        {"dialog_action": "accept", "dialog_max_count": 0},
        {"dialog_action": "accept", "dialog_max_count": 11},
        {"dialog_action": "accept", "dialog_max_count": True},
    ],
)
def test_invalid_policy_never_resolves_or_dispatches(monkeypatch, options):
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


def test_policy_uses_distinct_command_without_auto_start(monkeypatch):
    send = MagicMock(return_value={"status": "ok"})
    monkeypatch.setattr(mcp, "_get_manager", MagicMock())
    monkeypatch.setattr(mcp, "_send_ipc", send)
    mcp.MCPToolDispatcher().call_tool(
        "profile_interact",
        {
            "profile_id": "p",
            "action": "click",
            "ref": "@e1",
            "dialog_action": "accept",
        },
    )
    assert send.call_args.kwargs["cmd"] == "interact_dialog"
    assert not send.call_args.kwargs.get("auto_start_headless", False)


def test_missing_dialog_profile_is_a_classified_pre_action_failure(monkeypatch):
    manager = MagicMock()
    manager.resolve.side_effect = LookupError("profile not found")
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    send = MagicMock()
    monkeypatch.setattr(mcp, "_send_ipc", send)
    with pytest.raises(InteractionError) as caught:
        mcp.MCPToolDispatcher().call_tool(
            "profile_interact",
            {"profile_id": "missing", "action": "click", "ref": "@e1", "dialog_action": "accept"},
        )
    assert caught.value.phase == "pre_action" and caught.value.action_attempted is False
    send.assert_not_called()


@pytest.mark.parametrize("kind,action", [("alert", "accept"), ("confirm", "dismiss"), ("prompt", "accept")])
def test_listener_scope_and_redacted_report(kind, action):
    page, target = page_fixture()
    dialog = MagicMock(type=kind)
    target.click.side_effect = lambda **kw: page.on.call_args.args[1](dialog)
    result = interact_and_wait(
        page,
        {
            "action": "click",
            "ref": "@e1",
            "dialog_action": action,
            **({"dialog_prompt_text": "input-secret"} if kind == "prompt" else {}),
        },
    )
    assert result["dialog_report"] == {
        "handled": [{"type": kind, "action": action, "status": "handled"}],
        "error": None,
        "pending": False,
        "page_closed": False,
    }
    assert "input-secret" not in json.dumps(result)
    dialog.message.assert_not_called()
    dialog.default_value.assert_not_called()
    target.click.assert_called_once()
    page.remove_listener.assert_called_once_with("dialog", page.on.call_args.args[1])


def test_no_policy_never_installs_listener():
    page, _ = page_fixture()
    interact_and_wait(page, {"action": "click", "ref": "@e1"})
    page.on.assert_not_called()
    page.remove_listener.assert_not_called()


@pytest.mark.parametrize("failure", ["action", "wait", "install", "cleanup"])
def test_cleanup_and_error_phase(failure):
    page, target = page_fixture()
    if failure == "action":
        target.click.side_effect = RuntimeError("secret")
    elif failure == "wait":
        page.wait_for_url.side_effect = TimeoutError("secret")
    elif failure == "install":
        page.on.side_effect = RuntimeError("secret")
    else:
        page.remove_listener.side_effect = RuntimeError("secret")
    with pytest.raises(InteractionError) as caught:
        interact_and_wait(
            page,
            {
                "action": "click",
                "ref": "@e1",
                "dialog_action": "accept",
                "expected_url": "https://example.com/",
            },
        )
    assert caught.value.phase == {"install": "pre_action", "cleanup": "wait"}.get(failure, failure)
    assert "secret" not in str(caught.value)
    page.remove_listener.assert_called_once()
    assert target.click.call_count == (0 if failure == "install" else 1)


@pytest.mark.parametrize(
    "kind,failed_dismiss", [("confirm", False), ("confirm", True), ("beforeunload", False)]
)
def test_failed_or_unsupported_dialog_is_dismissed_and_reported(kind, failed_dismiss):
    page, target = page_fixture()
    dialog = MagicMock(type=kind)
    dialog.accept.side_effect = RuntimeError("private-message")
    if failed_dismiss:
        dialog.dismiss.side_effect = RuntimeError("private-message")
    target.click.side_effect = lambda **kw: page.on.call_args.args[1](dialog)
    with pytest.raises(InteractionError) as caught:
        interact_and_wait(page, {"action": "click", "ref": "@e1", "dialog_action": "accept"})
    report = caught.value.to_result()["dialog_report"]
    assert report["error"] == ("unsupported_type" if kind == "beforeunload" else "handling_failed")
    assert report["pending"] is False
    assert report["page_closed"] is failed_dismiss
    assert "private-message" not in json.dumps(caught.value.to_result())
    dialog.dismiss.assert_called_once()
    assert page.close.call_count == int(failed_dismiss)
    page.remove_listener.assert_called_once()


def test_count_limit_is_bounded_and_no_later_accepts():
    page, _ = page_fixture()
    policy = DialogPolicy(page, {"dialog_action": "accept", "dialog_max_count": 1}, lambda: 1000)
    first, overflow, late = [MagicMock(type="alert") for _ in range(3)]
    policy.install()
    policy.handle(first)
    policy.handle(overflow)
    policy.close()
    policy.handle(late)
    assert len(policy.report()["handled"]) == 1
    assert policy.report()["error"] == "limit_exceeded"
    first.accept.assert_called_once()
    overflow.accept.assert_not_called()
    overflow.dismiss.assert_not_called()
    assert policy.report()["page_closed"] is True
    late.accept.assert_not_called()
    late.dismiss.assert_called_once()


def test_pending_iframe_dialog_never_forces_browser_crashing_tab_close():
    page, _ = page_fixture()
    child = MagicMock()
    child.is_detached.return_value = False
    page.frames = [page.main_frame, child]
    policy = DialogPolicy(page, {"dialog_action": "accept", "dialog_max_count": 1}, lambda: 1000)
    policy.install()
    first, overflow = MagicMock(type="alert"), MagicMock(type="alert")
    policy.handle(first)
    policy.handle(overflow)
    policy.close()
    assert policy.report()["pending"] is True
    assert policy.report()["page_closed"] is False
    assert policy.report()["error"] == "limit_exceeded"
    page.close.assert_not_called()
    page.remove_listener.assert_called_once()
    overflow.dismiss.assert_not_called()


def test_expired_dialog_budget_never_accepts_and_recovers_by_closing():
    page, _ = page_fixture()
    policy = DialogPolicy(page, {"dialog_action": "accept"}, MagicMock(side_effect=TimeoutError))
    dialog = MagicMock(type="alert")
    policy.handle(dialog)
    assert policy.report()["error"] == "deadline_exceeded"
    dialog.accept.assert_not_called()
    dialog.dismiss.assert_not_called()
    policy.close()
    page.close.assert_called_once()


def test_dialog_handling_consumes_shared_budget(monkeypatch):
    clock = iter([0, 0.1, 0.2, 0.3, 0.6, 0.7, 0.8, 0.9])
    monkeypatch.setattr("profiledock.interaction.time.monotonic", lambda: next(clock))
    page, target = page_fixture()
    dialog = MagicMock(type="confirm")
    target.click.side_effect = lambda **kw: page.on.call_args.args[1](dialog)
    interact_and_wait(
        page,
        {
            "action": "click",
            "ref": "@e1",
            "dialog_action": "accept",
            "expected_url": "https://example.com/",
            "wait_for_selector": "#ready",
            "timeout_ms": 1000,
        },
    )
    assert page.wait_for_url.call_args.kwargs["timeout"] == pytest.approx(300)
    assert page.locator.return_value.wait_for.call_args.kwargs["timeout"] == pytest.approx(200)


def test_failed_recovery_is_explicit_and_listener_removed():
    page, target = page_fixture()
    dialog = MagicMock(type="confirm")
    dialog.accept.side_effect = RuntimeError("secret")
    dialog.dismiss.side_effect = RuntimeError("secret")
    page.close.side_effect = RuntimeError("secret")
    target.click.side_effect = lambda **kw: page.on.call_args.args[1](dialog)
    with pytest.raises(InteractionError) as caught:
        interact_and_wait(page, {"action": "click", "ref": "@e1", "dialog_action": "accept"})
    assert caught.value.dialog_report["pending"] is True
    assert caught.value.dialog_report["page_closed"] is False
    assert "manually" in str(caught.value)
    assert "secret" not in str(caught.value)
    page.remove_listener.assert_called_once()


def test_limit_still_closes_tab_after_an_earlier_handling_error():
    page, _ = page_fixture()
    policy = DialogPolicy(page, {"dialog_action": "accept", "dialog_max_count": 1}, lambda: 1000)
    first, overflow = MagicMock(type="alert"), MagicMock(type="alert")
    first.accept.side_effect = RuntimeError("secret")
    policy.install()
    policy.handle(first)
    first.dismiss.assert_called_once()
    policy.handle(overflow)
    overflow.accept.assert_not_called()
    overflow.dismiss.assert_not_called()
    policy.close()
    assert policy.report()["error"] == "handling_failed"
    assert policy.report()["page_closed"] is True
    assert len(policy.report()["handled"]) == 1


def test_handling_failure_does_not_hide_unremoved_listener():
    page, target = page_fixture()
    page.remove_listener.side_effect = RuntimeError("listener remains")
    dialog = MagicMock(type="alert")
    dialog.accept.side_effect = RuntimeError("dialog command failed")
    target.click.side_effect = lambda **kw: page.on.call_args.args[1](dialog)
    with pytest.raises(InteractionError) as caught:
        interact_and_wait(page, {"action": "click", "ref": "@e1", "dialog_action": "accept"})
    assert caught.value.dialog_report["page_closed"] is True
    assert caught.value.dialog_report["error"] == "handling_failed"
    page.close.assert_called_once_with(run_before_unload=False)


def test_cleanup_failure_without_open_dialog_does_not_report_a_pending_modal():
    page, _ = page_fixture()
    page.remove_listener.side_effect = RuntimeError("listener remains")
    page.close.side_effect = RuntimeError("tab unavailable")
    with pytest.raises(InteractionError) as caught:
        interact_and_wait(page, {"action": "click", "ref": "@e1", "dialog_action": "dismiss"})
    report = caught.value.dialog_report
    assert report["error"] == "cleanup_failed"
    assert report["pending"] is False and report["page_closed"] is False
    assert "relaunch" in str(caught.value)


def test_policy_does_not_send_a_second_dismissal_when_the_first_fails():
    page, target = page_fixture()
    dialog = MagicMock(type="confirm")
    dialog.dismiss.side_effect = RuntimeError("dialog command failed")
    target.click.side_effect = lambda **kw: page.on.call_args.args[1](dialog)
    with pytest.raises(InteractionError) as caught:
        interact_and_wait(page, {"action": "click", "ref": "@e1", "dialog_action": "dismiss"})
    assert caught.value.dialog_report["error"] == "handling_failed"
    dialog.dismiss.assert_called_once()


def test_deadline_applies_even_after_an_earlier_dialog_error():
    page = MagicMock()
    remaining = MagicMock(return_value=1000)
    policy = DialogPolicy(page, {"dialog_action": "accept"}, remaining)
    first, late = MagicMock(type="alert"), MagicMock(type="alert")
    first.accept.side_effect = RuntimeError("dialog command failed")
    policy.install()
    policy.handle(first)
    first.dismiss.assert_called_once()
    remaining.side_effect = TimeoutError
    policy.handle(late)
    late.accept.assert_not_called()
    late.dismiss.assert_not_called()
    assert policy.report()["pending"] is True


def test_policy_error_during_installation_stops_action_dispatch():
    page, target = page_fixture()
    dialog = MagicMock(type="beforeunload")
    page.on.side_effect = lambda event, handler: handler(dialog)
    with pytest.raises(InteractionError) as caught:
        interact_and_wait(page, {"action": "click", "ref": "@e1", "dialog_action": "accept"})
    assert caught.value.phase == "pre_action"
    assert caught.value.action_attempted is False
    target.click.assert_not_called()


def test_beforeunload_is_cancelled_when_the_dialog_count_is_already_full():
    page, _ = page_fixture()
    policy = DialogPolicy(page, {"dialog_action": "accept", "dialog_max_count": 1}, lambda: 1000)
    confirm, beforeunload = MagicMock(type="confirm"), MagicMock(type="beforeunload")
    policy.install()
    policy.handle(confirm)
    policy.handle(beforeunload)
    policy.close()
    beforeunload.dismiss.assert_called_once()
    beforeunload.accept.assert_not_called()
    assert policy.report() == {
        "handled": [{"type": "confirm", "action": "accept", "status": "handled"}],
        "error": "unsupported_type",
        "pending": False,
        "page_closed": False,
    }
    page.close.assert_not_called()


def test_pending_beforeunload_never_forces_the_tab_closed():
    page, _ = page_fixture()
    policy = DialogPolicy(page, {"dialog_action": "accept"}, MagicMock(side_effect=TimeoutError))
    dialog = MagicMock(type="beforeunload")
    policy.install()
    policy.handle(dialog)
    policy.close()
    dialog.accept.assert_not_called()
    dialog.dismiss.assert_not_called()
    assert policy.report()["pending"] is True
    assert policy.report()["page_closed"] is False
    page.close.assert_not_called()


@pytest.mark.parametrize(
    "command,options",
    [
        ("interact_dialog", {}),
        ("interact_dialog", {"dialog_action": "invalid"}),
        ("interact_wait", {"dialog_action": "accept"}),
        ("interact", {"dialog_action": "accept"}),
    ],
)
def test_dialog_arguments_are_bound_to_the_correct_command(monkeypatch, command, options):
    from profiledock import ax_snapshot

    page, target = page_fixture()
    context = MagicMock(pages=[page])
    legacy = MagicMock(return_value={"status": "ok"})
    monkeypatch.setattr(ax_snapshot, "execute_snapshot_command", legacy)
    attach = MagicMock(side_effect=lambda port, handler, **kw: handler(context, None))
    monkeypatch.setattr(direct_bridge, "_with_connection", attach)
    args = {"action": "click", "ref": "@e1", **options}

    response, _ = controller._execute_ipc_command({"cmd": command, "token": "t", "args": args}, context, "t")
    assert response["phase"] == "pre_action"
    assert response["action_attempted"] is False
    with pytest.raises(InteractionError) as caught:
        direct_bridge.run_direct_cdp_command("unused", command, args, cdp_port=9222)
    assert caught.value.phase == "pre_action"
    assert caught.value.action_attempted is False
    attach.assert_not_called()
    target.click.assert_not_called()
    legacy.assert_not_called()


def test_dialog_ipc_does_not_auto_start_with_an_old_ref(tmp_path, monkeypatch):
    launch = MagicMock()
    monkeypatch.setattr(ipc, "_read_state", lambda path: None)
    monkeypatch.setattr(ipc, "start_controller", launch)
    with pytest.raises(ipc.ProfileRunningError):
        ipc.send_controller_command(
            str(tmp_path),
            "interact_dialog",
            {"action": "click", "ref": "@e1", "dialog_action": "accept"},
            auto_start_headless=True,
        )
    launch.assert_not_called()


@pytest.mark.parametrize("new_context", [False, True])
def test_explicit_direct_open_creates_only_one_page(monkeypatch, new_context):
    from profiledock.process.direct_bridge import run_direct_cdp_command

    pytest.importorskip("playwright.sync_api")
    page, context = MagicMock(url="about:blank"), MagicMock(pages=[])
    context.new_page.side_effect = lambda: context.pages.append(page) or page
    browser = MagicMock(contexts=[] if new_context else [context])
    browser.new_context.return_value = context
    playwright = MagicMock()
    playwright.chromium.connect_over_cdp.return_value = browser
    factory = MagicMock()
    factory.start.return_value = playwright
    monkeypatch.setattr("playwright.sync_api.sync_playwright", lambda: factory)
    response = run_direct_cdp_command("unused", "open_tab", {}, cdp_port=9222)
    assert response["tab"]["index"] == 0
    context.new_page.assert_called_once()
    assert browser.new_context.call_count == int(new_context)
    playwright.stop.assert_called_once()


def test_old_controller_rejects_without_fallback(monkeypatch):
    connection = mock_connection(
        monkeypatch,
        json.dumps(
            {
                "status": "error",
                "message": "unknown command 'interact_dialog'",
            }
        ).encode()
        + b"\n",
    )
    with pytest.raises(InteractionError) as caught:
        ipc.send_controller_command(
            "unused", "interact_dialog", {"action": "click", "ref": "@e1", "dialog_action": "accept"}
        )
    assert caught.value.phase == "pre_action" and caught.value.action_attempted is False
    connection.sendall.assert_called_once()


def test_error_report_survives_ipc_without_private_fields(monkeypatch):
    report = {"handled": [], "error": "limit_exceeded", "pending": False, "page_closed": False}
    mock_connection(
        monkeypatch,
        json.dumps(
            {
                "status": "error",
                "message": "Dialog policy failed",
                "phase": "action",
                "action_attempted": True,
                "dialog_report": report,
            }
        ).encode()
        + b"\n",
    )
    with pytest.raises(InteractionError) as caught:
        ipc.send_controller_command(
            "unused", "interact_dialog", {"action": "click", "ref": "@e1", "dialog_action": "accept"}
        )
    assert caught.value.to_result()["dialog_report"] == report
    with pytest.raises(ValueError):
        validate_dialog_report({**report, "prompt_text": "private"})
