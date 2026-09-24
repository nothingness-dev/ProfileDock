"""MCP resources and prompts tests (M4).

Exercises the real request handler against a fake dispatcher for
resources/prompts discovery, and against the real dispatcher (isolated
data root) for resource content. No browser, no network beyond loopback.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from profiledock.mcp_server import _handle_request


class FakeDispatcher:
    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.result = result or {"ok": True}

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, dict(arguments)))
        return self.result


def handle(dispatcher: Any, request: dict[str, Any]) -> dict[str, Any] | None:
    return _handle_request(dispatcher, request)


# --- capability advertisement -------------------------------------------------


def test_initialize_advertises_resources_and_prompts() -> None:
    resp = handle(FakeDispatcher(), {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    capabilities = resp["result"]["capabilities"]
    assert "resources" in capabilities
    assert "prompts" in capabilities


# --- resources ----------------------------------------------------------------


def test_resources_list_returns_templates_for_fake_profiles() -> None:
    # With the fake dispatcher, profile_list returns no real profiles, so the
    # concrete list is empty; templates live under resources/templates/list.
    resp = handle(FakeDispatcher(), {"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}})
    assert resp["result"]["resources"] == []
    resp_t = handle(
        FakeDispatcher(), {"jsonrpc": "2.0", "id": 22, "method": "resources/templates/list", "params": {}}
    )
    templates = resp_t["result"]["resourceTemplates"]
    names = [t["name"] for t in templates]
    assert "Profile status" in names
    assert "Cookie summary" in names
    assert "Coherence report" in names
    for template in templates:
        assert template["uriTemplate"].startswith("profiledock://")
        assert template["mimeType"] == "application/json"


def test_resources_read_requires_profile_id(http_server: Any = None) -> None:
    resp = handle(
        FakeDispatcher(),
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "resources/read",
            "params": {"uri": "profiledock://profiles//status"},
        },
    )
    assert resp["error"]["code"] == -32602


def test_resources_read_unknown_uri(http_server: Any = None) -> None:
    resp = handle(
        FakeDispatcher(),
        {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "https://elsewhere/x"}},
    )
    assert resp["error"]["code"] == -32602


def test_resources_read_unknown_kind(http_server: Any = None) -> None:
    resp = handle(
        FakeDispatcher(),
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "resources/read",
            "params": {"uri": "profiledock://profiles/p1/unknown"},
        },
    )
    assert resp["error"]["code"] == -32602


# --- prompts ------------------------------------------------------------------


def test_prompts_list_returns_three_templates() -> None:
    resp = handle(FakeDispatcher(), {"jsonrpc": "2.0", "id": 4, "method": "prompts/list", "params": {}})
    prompts = resp["result"]["prompts"]
    names = {p["name"] for p in prompts}
    assert {"login-and-persist", "verify-coherence", "fleet-sweep"} <= names
    for prompt in prompts:
        assert prompt["description"].strip()
        assert isinstance(prompt.get("arguments", []), list)


def test_prompts_get_login_and_persist(http_server: Any = None) -> None:
    resp = handle(
        FakeDispatcher(),
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "prompts/get",
            "params": {"name": "login-and-persist", "arguments": {"profile": "work"}},
        },
    )
    result = resp["result"]
    text = result["messages"][0]["content"]["text"]
    assert "work" in text
    assert "profile_launch" in text
    assert "profile_cookies_get" in text


def test_prompts_get_missing_required_argument() -> None:
    resp = handle(
        FakeDispatcher(),
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "prompts/get",
            "params": {"name": "login-and-persist", "arguments": {}},
        },
    )
    assert resp["error"]["code"] == -32602


def test_prompts_get_rejects_non_string_argument() -> None:
    resp = handle(
        FakeDispatcher(),
        {
            "jsonrpc": "2.0",
            "id": 61,
            "method": "prompts/get",
            "params": {"name": "login-and-persist", "arguments": {"profile": {"x": 1}}},
        },
    )
    assert resp["error"]["code"] == -32602
    assert "must be a string" in resp["error"]["message"]


def test_prompts_get_unknown_name() -> None:
    resp = handle(
        FakeDispatcher(),
        {"jsonrpc": "2.0", "id": 7, "method": "prompts/get", "params": {"name": "nope", "arguments": {}}},
    )
    assert resp["error"]["code"] == -32602


def test_fleet_sweep_prompt_needs_no_arguments() -> None:
    resp = handle(
        FakeDispatcher(),
        {"jsonrpc": "2.0", "id": 8, "method": "prompts/get", "params": {"name": "fleet-sweep"}},
    )
    text = resp["result"]["messages"][0]["content"]["text"]
    assert "profile_list" in text
    assert "profile_read_state" in text


# --- resource content via the real dispatcher ----------------------------------


@pytest.fixture()
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from profiledock.cli_support import _paths, _paths_prepared
    from profiledock.commands.mcp import MCPToolDispatcher
    from profiledock.data_root import resolve_data_root
    from profiledock.profile_manager import ProfileManager

    monkeypatch.setenv("PROFILEDOCK_DATA_ROOT", str(tmp_path / "data"))
    _paths.set(None)
    _paths_prepared.set(False)
    paths = resolve_data_root(prepare=True)
    manager = ProfileManager(paths)
    profile = manager.create("ResourceWork")
    manager.update_launch_config(profile.id, timezone="Europe/Berlin", locale="de-DE")
    return MCPToolDispatcher(), profile


def test_status_resource_content(data_root: Any) -> None:
    dispatcher, profile = data_root
    resp = handle(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "resources/read",
            "params": {"uri": f"profiledock://profiles/{profile.id}/status"},
        },
    )
    contents = resp["result"]["contents"]
    assert contents[0]["uri"].endswith("/status")
    payload = json.loads(contents[0]["text"])
    assert payload["id"] == profile.id
    assert payload["status"] == "stopped"


def test_cookie_summary_resource_redacts(data_root: Any) -> None:
    dispatcher, profile = data_root
    resp = handle(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "resources/read",
            "params": {"uri": f"profiledock://profiles/{profile.id}/cookies-summary"},
        },
    )
    payload = json.loads(resp["result"]["contents"][0]["text"])
    assert payload["profile_id"] == profile.id
    # Stopped profiles have no live jar: explicit empty state, never an error.
    assert payload["status"] == "stopped"
    assert payload["cookies"] == []
    assert payload["total"] == 0
    assert "value" not in json.dumps(payload["cookies"])


def test_coherence_resource_content(data_root: Any) -> None:
    dispatcher, profile = data_root
    resp = handle(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "resources/read",
            "params": {"uri": f"profiledock://profiles/{profile.id}/coherence-report"},
        },
    )
    payload = json.loads(resp["result"]["contents"][0]["text"])
    assert payload["score"] == 100
    assert payload["profile"] == profile.id


def test_unknown_profile_resource(data_root: Any) -> None:
    dispatcher, _ = data_root
    resp = handle(
        dispatcher,
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "resources/read",
            "params": {"uri": "profiledock://profiles/does-not-exist/status"},
        },
    )
    # A well-formed URI pointing at a missing profile is a server-side
    # failure, not a client parameter error.
    assert resp["error"]["code"] == -32603


def test_resource_listing_uses_supplied_dispatcher():
    dispatcher = FakeDispatcher({"profiles": [{"id": "selected-profile"}]})
    response = handle(dispatcher, {"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
    resources = response["result"]["resources"]
    assert len(resources) == 3
    assert all("/selected-profile/" in item["uri"] for item in resources)
    assert dispatcher.calls == [("profile_list", {})]


def test_unserializable_resource_returns_rpc_error():
    class Dispatcher:
        def read_resource(self, profile_id, kind):
            return {"value": float("nan")}

    response = handle(
        Dispatcher(),
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "resources/read",
            "params": {"uri": "profiledock://profiles/p1/status"},
        },
    )
    assert response["error"]["code"] == -32603
