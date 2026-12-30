import json
import os
from collections import UserDict
from unittest.mock import Mock

import pytest
import typer
from typer.testing import CliRunner

from profiledock.cli import app
from profiledock.cli_support import fail, safe_profile_dict
from profiledock.commands.mcp import MCPToolDispatcher
from profiledock.doctor import DiagnosticCheck
from profiledock.interaction import InteractionError
from profiledock.launch_service import LaunchPlan
from profiledock.logger import read_profile_logs, redact_sensitive_data, sanitize_url, write_log_entry
from profiledock.mcp_server import _handle_request
from profiledock.models import LaunchConfig
from profiledock.process.state import _write_error
from profiledock.validation import ValidationError, validate_proxy

MARK = "synthetic-only-481"
URL = f"https://example.invalid/path?access_token={MARK}&page=2"
PROXY = f"http://user:{MARK}@example.invalid:8000"


def check_clean(value):
    if MARK in str(value):
        pytest.fail("diagnostic contains the synthetic marker", pytrace=False)


def test_log_scrubs_nested_fields_and_explicit_values_without_mutating_input(tmp_path):
    details = {
        "items": (UserDict({"Authorization": MARK, "ok": 23}), [MARK, {"refreshToken": MARK}]),
        "cookie": [{"value": MARK}],
        "urls": [URL],
        "note": "safe",
        "short": "q7!",
    }
    write_log_entry(
        tmp_path, "INFO", "done", profile_id="p1", details=details, secrets_to_redact=[MARK, "q7!"]
    )
    assert details["items"][0]["Authorization"] == MARK
    assert details["urls"] == [URL]
    for name in ("profiledock.log", "profile_p1.log"):
        path = tmp_path / name
        raw = path.read_text(encoding="utf-8")
        check_clean(raw)
        assert "q7!" not in raw
        output = json.loads(raw)["details"]
        assert output["items"][0]["ok"] == 23
        assert output["note"] == "safe"
        assert output["urls"] == ["https://example.invalid/path"]
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600
            assert tmp_path.stat().st_mode & 0o777 == 0o700


def test_log_field_names_and_fallback_values(tmp_path):
    class Private:
        def __str__(self):
            return MARK

    write_log_entry(
        tmp_path,
        "ERROR",
        "failed",
        details={
            "nested": [{"X-API-Key": MARK, "proxyPassword": MARK, "cookie_value": MARK}],
            "passphrase": MARK,
            "Authorization": MARK,
            "obj": Private(),
            "monkey": "ok",
        },
    )
    raw = (tmp_path / "profiledock.log").read_text()
    check_clean(raw)
    assert json.loads(raw)["details"]["monkey"] == "ok"


def test_recursive_details_keep_sibling_diagnostics(tmp_path):
    loop = []
    loop.append(loop)
    write_log_entry(tmp_path, "ERROR", "failed", details={"cycle": loop, "count": 2})
    assert read_profile_logs(tmp_path)[0]["details"]["count"] == 2


def test_legacy_read_is_sanitized_without_rewriting(tmp_path):
    path = tmp_path / "profiledock.log"
    raw = json.dumps({"event": "done", "details": {"token": MARK}})
    path.write_text(raw)
    check_clean(read_profile_logs(tmp_path))
    assert path.read_text() == raw


@pytest.mark.parametrize(
    "template",
    [
        "Authorization: Basic {}",
        "Cookie: alpha=1; beta={}",
        'failed {{"access_token":"{}", "count":2}}',
        'passphrase="two words {}"',
        "request https://example.invalid/path?opaque={}",
        "failed https://{}@example.invalid/path",
        "Bearer {}",
        "error: token={}",
        'error: {{"password":"{}"}}',
        "bad http://user:it's_{}@host",
        "bad //user:{}@host",
        "error: accessToken={}",
        "error: --passphrase {}",
        "error: --passphrase=test,{}",
        "error: --passphrase test&{}",
    ],
)
def test_diagnostic_text(template):
    check_clean(redact_sensitive_data(template.format(MARK)))


@pytest.mark.parametrize(
    "url", [f"//user:{MARK}@example.invalid/path", f"about:blank?x={MARK}", f"data:text/plain,{MARK}"]
)
def test_nonstandard_diagnostic_urls(url):
    check_clean(sanitize_url(url))


def test_launch_repr_keeps_serialization_and_execution_values():
    cfg = LaunchConfig(start_urls=[URL], proxy=PROXY, user_agent=MARK)
    plan = LaunchPlan("playwright", 1, (URL,), None, None, None, proxy=PROXY, user_agent=MARK)
    check_clean(repr(cfg))
    check_clean(repr(plan))
    assert cfg.to_dict()["proxy"] == plan.proxy == PROXY
    assert cfg.to_dict()["start_urls"] == list(plan.urls) == [URL]
    assert cfg.to_dict()["user_agent"] == plan.user_agent == MARK


def test_config_display_preserves_normal_queries(manager, monkeypatch, tmp_path):
    normal = "https://example.invalid/path?q=two%20words&next=x,y"
    urls = [URL, normal, f"https://user:{MARK}@example.invalid/", f"https://example.invalid/?%74oken={MARK}"]
    p = manager.create("Example")
    p = manager.update_launch_config(p.id, start_urls=urls, proxy=PROXY)
    monkeypatch.setattr("profiledock.commands.mcp._get_manager", lambda: manager)
    mcp = MCPToolDispatcher().call_tool("profile_config_get", {"profile_id": p.id})
    result = CliRunner().invoke(app, ["--data-root", str(tmp_path), "config", "show", p.id, "--json"])
    assert result.exit_code == 0
    for cfg in [
        json.loads(result.output)["data"],
        safe_profile_dict(p)["launch_config"],
        mcp["launch_config"],
    ]:
        check_clean(cfg)
        assert cfg["start_urls"][1] == normal
        assert cfg["proxy"] == "http://user:***@example.invalid:8000"
    assert manager.get_launch_config(p.id).start_urls == urls


def test_diagnostic_transports_hide_marker_without_losing_context(tmp_path, capsys):
    msg = f"connection failed at {URL}"
    with pytest.raises(typer.Exit):
        fail(msg, category="network", hint=msg)
    err = capsys.readouterr().err
    check_clean(err)
    assert "network" in err and "connection failed" in err
    check = DiagnosticCheck("test", "failed", msg, msg)
    check_clean(check.to_dict())
    check_clean(check.summary)
    _write_error(tmp_path / "err.json", "network", msg)
    check_clean((tmp_path / "err.json").read_text())


def test_mcp_error_mirrors_are_safe_and_success_is_unchanged():
    dispatcher = Mock()
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "profile_list"}}
    dispatcher.call_tool.side_effect = InteractionError(f"failed {URL}", "pre_action", False)
    response = _handle_request(dispatcher, request)["result"]
    check_clean(response)
    assert response["isError"] and response["structuredContent"]["action_attempted"] is False
    dispatcher.call_tool.side_effect = None
    dispatcher.call_tool.return_value = {"data": URL}
    assert _handle_request(dispatcher, request)["result"]["structuredContent"]["data"] == URL


def test_invalid_proxy_does_not_echo_input():
    with pytest.raises(ValidationError) as err:
        validate_proxy(f"//user:{MARK}@example.invalid")
    check_clean(err.value)


def test_tui_diagnostics_and_previews(tmp_path, monkeypatch):
    from profiledock.tui import backend
    from profiledock.tui.actions import ACTIONS_BY_ID, build_argv
    from profiledock.tui.preview import command_preview

    action = ACTIONS_BY_ID["open-tab"]
    values = {"profile": "p1", "url": URL}
    assert command_preview(action, values, tmp_path).startswith("Command preview hidden")
    assert URL in build_argv(action, values)
    msg = f"failed {URL}"
    monkeypatch.setitem(backend._HINTS, "network", msg)
    monkeypatch.setattr(backend, "_dispatch", Mock(side_effect=backend.BackendError(msg, "network")))
    result = backend.run_action(None, "open-tab", values)
    check_clean(result.body)
    check_clean(result.hint)
    assert result.category == "network"


def test_cli_tab_table_filters_url_but_explicit_json_is_preserved(manager, monkeypatch, tmp_path):
    p = manager.create("Example")
    tabs = [{"index": 0, "title": "News", "url": URL}]
    monkeypatch.setattr("profiledock.cli.send_controller_command", Mock(return_value={"tabs": tabs}))
    args = ["--data-root", str(tmp_path), "tabs", p.id]
    human = CliRunner().invoke(app, args)
    assert human.exit_code == 0 and "News" in human.output
    check_clean(human.output)
    explicit = CliRunner().invoke(app, [*args, "--json"])
    assert explicit.exit_code == 0
    assert json.loads(explicit.output)["data"] == tabs


@pytest.mark.parametrize("query", ["code", "sig", "accessToken", "X-Amz-Signature"])
def test_tab_label_masks_signed_links(query):
    from profiledock.tui.backend import _tab_label_url

    check_clean(_tab_label_url(f"https://example.invalid/path?{query}={MARK}"))


def test_proxy_password_can_contain_spaces():
    from profiledock.cli_support import redact_proxy

    check_clean(redact_proxy(f"http://demo:two words{MARK}@example.invalid"))


def test_log_rotation_does_not_restore_masked_values(tmp_path):
    for _ in range(2):
        write_log_entry(tmp_path, "INFO", "done", profile_id="p1", details={"api_key": MARK}, max_bytes=1)
    assert len(list(tmp_path.glob("*.log.1"))) == 2
    for path in tmp_path.iterdir():
        check_clean(path.read_text())


def test_multiple_addresses_in_one_diagnostic():
    check_clean(redact_sensitive_data(f"addresses: https://one.invalid/,http://user:{MARK}@two.invalid/"))


def test_authorization_assignment_hides_the_entire_header():
    check_clean(redact_sensitive_data(f"Authorization=Basic {MARK}"))


def test_inline_data_not_used_as_a_tab_label():
    from profiledock.tui.backend import _tab_label_url

    check_clean(_tab_label_url(f"data:text/plain,{MARK}"))


def test_nested_subprocess_error_diagnostics(tmp_path, capsys):
    import subprocess

    error = subprocess.CalledProcessError(
        1, ["example", "--token", MARK, "--passphrase", MARK, f"--passphrase=one, two&{MARK}"]
    )
    message = f"worker failed: {error}"
    dispatcher = Mock()
    dispatcher.call_tool.side_effect = RuntimeError(message)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "profile_list"}}
    check_clean(_handle_request(dispatcher, request))
    with pytest.raises(typer.Exit):
        fail(message, category="network")
    check_clean(capsys.readouterr().err)
    write_log_entry(tmp_path, "ERROR", "failed", details={"nested": {"message": message}})
    check_clean((tmp_path / "profiledock.log").read_text())
