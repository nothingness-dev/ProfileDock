"""MCP protocol-correctness tests (M2): version negotiation, structured
content, tool annotations, and cancellation.

All tests run against the real request handler with a fake dispatcher;
no network, no browser, no profile state.
"""

from __future__ import annotations

import io
import json
from typing import Any

import pytest

from profiledock.mcp_server import _handle_request, list_tools, serve_stdio

SUPPORTED_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}
# Downgrades go to the server's LATEST supported version per the negotiation rules.
SERVER_VERSION = "2025-06-18"


class FakeDispatcher:
    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.result = result or {"ok": True}

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        return self.result


def handle(dispatcher: Any, request: dict[str, Any]) -> dict[str, Any] | None:
    return _handle_request(dispatcher, request)


# --- version negotiation -----------------------------------------------------


@pytest.mark.parametrize("client_version", sorted(SUPPORTED_VERSIONS))
def test_initialize_echoes_supported_client_version(client_version: str) -> None:
    dispatcher = FakeDispatcher()
    resp = handle(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": client_version},
        },
    )
    assert resp is not None
    assert resp["result"]["protocolVersion"] == client_version


def test_initialize_without_version_returns_server_default() -> None:
    resp = handle(FakeDispatcher(), {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert resp["result"]["protocolVersion"] == SERVER_VERSION


def test_initialize_unknown_future_version_downgrades_to_server_default() -> None:
    resp = handle(
        FakeDispatcher(),
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2099-01-01"},
        },
    )
    assert resp["result"]["protocolVersion"] == SERVER_VERSION


def test_initialize_non_string_version_ignored() -> None:
    resp = handle(
        FakeDispatcher(),
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 42}},
    )
    assert resp["result"]["protocolVersion"] == SERVER_VERSION


def test_initialize_advertises_capabilities_and_server_info() -> None:
    resp = handle(FakeDispatcher(), {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    result = resp["result"]
    assert "tools" in result["capabilities"]
    assert result["serverInfo"]["name"] == "profiledock"


# --- structured content ------------------------------------------------------


def test_tools_call_result_includes_structured_content() -> None:
    dispatcher = FakeDispatcher({"score": 100, "is_coherent": True})
    resp = handle(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "profile_coherence", "arguments": {"profile_id": "p1"}},
        },
    )
    result = resp["result"]
    assert result["isError"] is False
    assert result["structuredContent"] == {"score": 100, "is_coherent": True}
    # text content mirrors the structured payload for text-only clients
    assert json.loads(result["content"][0]["text"]) == {"score": 100, "is_coherent": True}


def test_capture_tool_result_keeps_image_block_and_structured_metadata() -> None:
    dispatcher = FakeDispatcher(
        {
            "profile_id": "p1",
            "url": "https://x.com",
            "title": "T",
            "bytes": 4,
            "content": [{"type": "image", "data": "AAAA", "mimeType": "image/png"}],
        }
    )
    resp = handle(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "profile_screenshot", "arguments": {"profile_id": "p1"}},
        },
    )
    result = resp["result"]
    types = [block["type"] for block in result["content"]]
    assert types[0] == "text"
    assert types[1] == "image"
    assert result["structuredContent"] == {
        "profile_id": "p1",
        "url": "https://x.com",
        "title": "T",
        "bytes": 4,
    }


def test_custom_content_is_omitted_from_structured_content() -> None:
    dispatcher = FakeDispatcher(
        {
            "profile_id": "p1",
            "cookies": [],
            "values_in_text_only": True,
            "content": [{"type": "text", "text": '{"cookies":[{"value":"secret"}]}'}],
        }
    )
    resp = handle(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "profile_cookies_get", "arguments": {"profile_id": "p1"}},
        },
    )
    result = resp["result"]
    assert result["structuredContent"] == {
        "profile_id": "p1",
        "cookies": [],
        "values_in_text_only": True,
    }
    assert result["content"][1]["text"] == '{"cookies":[{"value":"secret"}]}'


def test_error_result_has_no_structured_content() -> None:
    class Failing:
        def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("boom http://user:pass@proxy:1")

    resp = handle(
        Failing(),
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "profile_list", "arguments": {}},
        },
    )
    result = resp["result"]
    assert result["isError"] is True
    assert "structuredContent" not in result
    assert "pass@proxy:1" not in result["content"][0]["text"]


def test_large_result_text_mirror_is_capped() -> None:
    big = {"blob": "x" * 400_000}
    resp = handle(
        FakeDispatcher(big),
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "profile_list", "arguments": {}},
        },
    )
    result = resp["result"]
    text = result["content"][0]["text"]
    assert len(text) < 210_000
    assert "truncated" in text
    # The full payload still rides in structuredContent.
    assert result["structuredContent"] == big


# --- tool annotations --------------------------------------------------------


def test_list_tools_includes_annotations() -> None:
    tools = {spec["name"]: spec for spec in list_tools()}
    for name, spec in tools.items():
        assert "annotations" in spec, f"{name} missing annotations"
        assert isinstance(spec["annotations"].get("readOnlyHint"), bool)


def test_reports_with_automatic_metadata_migration_are_not_marked_read_only() -> None:
    tools = {spec["name"]: spec for spec in list_tools()}
    for name in ("profile_coherence", "profile_config_get"):
        assert tools[name]["annotations"]["readOnlyHint"] is False, name
        assert tools[name]["annotations"]["destructiveHint"] is True, name


def test_destructive_tools_are_marked() -> None:
    tools = {spec["name"]: spec for spec in list_tools()}
    for name in (
        "profile_eval",
        "profile_interact",
        "profile_cookies_set",
        "profile_cookies_delete",
        "profile_close",
        "profile_close_tab",
        "profile_config_set",
        "profile_launch",
        "profile_open_tab",
    ):
        assert tools[name]["annotations"]["destructiveHint"] is True, name
        assert tools[name]["annotations"]["readOnlyHint"] is False, name


# --- cancellation ------------------------------------------------------------


def test_cancelled_notification_produces_no_response() -> None:
    dispatcher = FakeDispatcher()
    resp = handle(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 5},
        },
    )
    assert resp is None


def test_cancelled_with_non_object_params_is_ignored_safely() -> None:
    # Notifications (no id) must never produce responses, whatever the params.
    resp = handle(
        FakeDispatcher(),
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": "garbage"},
    )
    assert resp is None


# --- stdio end-to-end regression ---------------------------------------------


def test_stdio_roundtrip_with_m2_features() -> None:
    dispatcher = FakeDispatcher({"ok": True})
    lines = [
        json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        ),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "profile_list", "arguments": {}},
            }
        ),
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": "ping"}),
    ]
    stdin = io.StringIO("\n".join(lines) + "\n")
    stdout = io.StringIO()
    serve_stdio(dispatcher, stdin, stdout)
    responses = [json.loads(line) for line in stdout.getvalue().splitlines()]
    ids = [resp.get("id") for resp in responses]
    # The notification produces no response; the others answer in order.
    assert ids == [1, 2, 3, 4]
    assert responses[0]["result"]["protocolVersion"] == "2025-06-18"
    assert any("annotations" in tool for tool in responses[1]["result"]["tools"])
    assert "structuredContent" in responses[2]["result"]
    assert responses[3]["result"] == {}
