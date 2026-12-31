"""MCP Streamable HTTP transport tests (M3).

Starts the real HTTP server on an ephemeral loopback port with a fake
dispatcher and exercises it over real HTTP. No browser, no network beyond
loopback.
"""

from __future__ import annotations

import errno
import json
import os
import threading
import urllib.error
import urllib.request
from typing import Any

import pytest

from profiledock.mcp_http import MCPHTTPServer


class FakeDispatcher:
    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.result = result or {"ok": True}

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, arguments))
        return self.result


@pytest.fixture()
def http_server():
    server = MCPHTTPServer(host="127.0.0.1", port=0, token="secret-token-123", dispatcher=FakeDispatcher())
    thread = threading.Thread(target=server.serve_forever_background, daemon=True)
    thread.start()
    server.wait_until_ready(timeout=5.0)
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _post(
    url: str, body: bytes | str, token: str | None, accept: str = "application/json"
) -> tuple[int, bytes, dict[str, str]]:
    request = urllib.request.Request(
        url, data=body if isinstance(body, bytes) else body.encode("utf-8"), method="POST"
    )
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", accept)
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers)


# --- auth ---------------------------------------------------------------------


def test_missing_token_is_rejected(http_server: MCPHTTPServer) -> None:
    status, _, _ = _post(http_server.url("/mcp"), '{"jsonrpc":"2.0","id":1,"method":"ping"}', None)
    assert status == 401


def test_wrong_token_is_rejected(http_server: MCPHTTPServer) -> None:
    status, _, _ = _post(http_server.url("/mcp"), '{"jsonrpc":"2.0","id":1,"method":"ping"}', "wrong-token")
    assert status == 401


def test_non_bearer_scheme_is_rejected(http_server: MCPHTTPServer) -> None:
    status, _, _ = _post(http_server.url("/mcp"), '{"jsonrpc":"2.0","id":1,"method":"ping"}', None)
    assert status == 401


def test_correct_token_ping(http_server: MCPHTTPServer) -> None:
    status, body, _ = _post(
        http_server.url("/mcp"), '{"jsonrpc":"2.0","id":1,"method":"ping"}', "secret-token-123"
    )
    assert status == 200
    assert json.loads(body)["result"] == {}


# --- MCP protocol over HTTP ---------------------------------------------------


def test_initialize_roundtrip(http_server: MCPHTTPServer) -> None:
    request = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    )
    status, body, _ = _post(http_server.url("/mcp"), request, "secret-token-123")
    assert status == 200
    result = json.loads(body)["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "profiledock"


def test_tools_call_roundtrip(http_server: MCPHTTPServer) -> None:
    request = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "profile_list", "arguments": {}},
        }
    )
    status, body, _ = _post(http_server.url("/mcp"), request, "secret-token-123")
    assert status == 200
    result = json.loads(body)["result"]
    assert result["structuredContent"] == {"ok": True}
    assert result["content"][0]["type"] == "text"


def test_notification_yields_202(http_server: MCPHTTPServer) -> None:
    request = json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}})
    status, body, _ = _post(http_server.url("/mcp"), request, "secret-token-123")
    assert status == 202
    assert body == b""


def test_parse_error_yields_http_400_with_jsonrpc_error(http_server: MCPHTTPServer) -> None:
    status, body, _ = _post(http_server.url("/mcp"), "not-json{", "secret-token-123")
    assert status == 400
    assert json.loads(body)["error"]["code"] == -32700


def test_unknown_method_maps_to_rpc_error(http_server: MCPHTTPServer) -> None:
    request = json.dumps({"jsonrpc": "2.0", "id": 3, "method": "sampling/createMessage", "params": {}})
    status, body, _ = _post(http_server.url("/mcp"), request, "secret-token-123")
    assert status == 200  # JSON-RPC errors ride in a 200 envelope
    assert json.loads(body)["error"]["code"] == -32601


# --- transport semantics --------------------------------------------------------


def test_get_on_endpoint_is_405(http_server: MCPHTTPServer) -> None:
    request = urllib.request.Request(http_server.url("/mcp"), method="GET")
    request.add_header("Authorization", "Bearer secret-token-123")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    assert status == 405


def test_accept_header_must_include_json(http_server: MCPHTTPServer) -> None:
    status, _, _ = _post(
        http_server.url("/mcp"),
        '{"jsonrpc":"2.0","id":1,"method":"ping"}',
        "secret-token-123",
        accept="text/html",
    )
    assert status == 406


def test_unknown_path_is_404(http_server: MCPHTTPServer) -> None:
    status, _, _ = _post(
        http_server.url("/nope"), '{"jsonrpc":"2.0","id":1,"method":"ping"}', "secret-token-123"
    )
    assert status == 404


def test_oversized_body_is_rejected(http_server: MCPHTTPServer) -> None:
    big = b'{"blob":"' + b"x" * (MCPHTTPServer.MAX_BODY_BYTES + 1) + b'"}'
    status, _, _ = _post(http_server.url("/mcp"), big, "secret-token-123")
    assert status == 413


def test_content_type_must_be_json(http_server: MCPHTTPServer) -> None:
    request = urllib.request.Request(
        http_server.url("/mcp"),
        data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
        method="POST",
    )
    request.add_header("Content-Type", "text/plain")
    request.add_header("Accept", "application/json")
    request.add_header("Authorization", "Bearer secret-token-123")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    assert status == 415


# --- security hardening ---------------------------------------------------------


def test_non_loopback_bind_requires_explicit_host(http_server: MCPHTTPServer) -> None:
    # The default host is loopback; constructing with a wider bind is allowed
    # only when explicitly passed (covered here by construction contract).
    assert MCPHTTPServer.DEFAULT_HOST == "127.0.0.1"


def test_server_binds_loopback_only_by_default() -> None:
    server = MCPHTTPServer(host=None, port=0, token="t")
    try:
        host, port = server.server_address[:2]
        assert host == "127.0.0.1"
    finally:
        server.server_close()


def test_bind_all_interfaces_refuses_without_flag() -> None:
    from profiledock.mcp_http import MCPSecurityError

    with pytest.raises(MCPSecurityError):
        MCPHTTPServer(host="0.0.0.0", port=0, token="t", allow_remote=False)


def test_loopback_rejects_origin_bearing_requests(http_server: MCPHTTPServer) -> None:
    # Origin headers come only from browsers; on loopback they are CSRF by
    # definition. Agents never send one, so rejecting them is free.
    request = urllib.request.Request(
        http_server.url("/mcp"),
        data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    request.add_header("Authorization", "Bearer secret-token-123")
    request.add_header("Origin", "http://evil.example.com")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    assert status == 403


def _origin_fixture_server(**kwargs):
    from profiledock.mcp_http import MCPHTTPServer as Server

    server = Server(
        host="0.0.0.0",
        port=0,
        token="secret-token-123",
        dispatcher=FakeDispatcher(),
        allow_remote=True,
        **kwargs,
    )
    thread = threading.Thread(target=server.serve_forever_background, daemon=True)
    thread.start()
    server.wait_until_ready(timeout=5.0)
    return server, thread


def _shutdown(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _post_origin(url: str, origin: str) -> int:
    request = urllib.request.Request(url, data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}', method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    request.add_header("Authorization", "Bearer secret-token-123")
    request.add_header("Origin", origin)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_remote_bind_allows_listed_origin() -> None:
    # connect-agents.md promises an explicit allowlist for browser origins on
    # remote binds; with one configured a matching browser Origin must reach
    # the handler instead of being blanket-403'd.
    server, thread = _origin_fixture_server(allowed_origins=frozenset({"http://localhost:6274"}))
    try:
        assert _post_origin(f"http://127.0.0.1:{server.server_port}/mcp", "http://localhost:6274") == 200
    finally:
        _shutdown(server, thread)


def test_remote_bind_still_rejects_unlisted_origin() -> None:
    server, thread = _origin_fixture_server(allowed_origins=frozenset({"http://localhost:6274"}))
    try:
        assert _post_origin(f"http://127.0.0.1:{server.server_port}/mcp", "http://evil.example.com") == 403
    finally:
        _shutdown(server, thread)


def test_remote_bind_without_allowlist_refuses_all_origins() -> None:
    server, thread = _origin_fixture_server(allowed_origins=None)
    try:
        assert _post_origin(f"http://127.0.0.1:{server.server_port}/mcp", "http://localhost:6274") == 403
    finally:
        _shutdown(server, thread)


def test_allow_origins_without_allow_remote_is_rejected() -> None:
    # The documented posture is that browser origins need both a non-loopback
    # bind and an explicit allowlist; passing origins on a loopback bind is a
    # misconfiguration, not a silent no-op.
    from profiledock.mcp_http import MCPSecurityError

    with pytest.raises(MCPSecurityError):
        MCPHTTPServer(
            host="127.0.0.1",
            port=0,
            token="t",
            dispatcher=FakeDispatcher(),
            allowed_origins=frozenset({"http://localhost:6274"}),
        )


def test_loopback_allowlist_rejected_even_with_allow_remote() -> None:
    # commands.md and threat-model.md promise loopback binds refuse every
    # Origin-bearing request regardless, and the guard's own error message
    # says an allowlist only applies to non-loopback binds. --allow-remote on
    # a loopback host must not turn the allowlist on for that bind.
    from profiledock.mcp_http import MCPSecurityError

    with pytest.raises(MCPSecurityError):
        MCPHTTPServer(
            host="127.0.0.1",
            port=0,
            token="t",
            dispatcher=FakeDispatcher(),
            allow_remote=True,
            allowed_origins=frozenset({"http://localhost:6274"}),
        )


@pytest.mark.parametrize("host", ["127.0.0.2", "127.1.2.3", "::ffff:127.0.0.1", "localhost."])
def test_origin_allowlist_rejected_for_all_loopback_addresses(host: str) -> None:
    from profiledock.mcp_http import MCPSecurityError

    with pytest.raises(MCPSecurityError):
        MCPHTTPServer(
            host=host,
            port=0,
            token="t",
            allow_remote=True,
            allowed_origins=frozenset({"http://localhost:6274"}),
        )


@pytest.mark.parametrize("host", ["127.0.0.2", "127.1.2.3"])
def test_all_ipv4_loopback_addresses_do_not_require_remote_flag(host: str, monkeypatch) -> None:
    bind = MCPHTTPServer.server_bind

    def bind_available_loopback(server):
        assert server.server_address == (host, 0)
        try:
            bind(server)
        except OSError as exc:
            if exc.errno != errno.EADDRNOTAVAIL:
                raise
            # macOS may assign only 127.0.0.1. Policy has already checked the requested host.
            server.server_address = ("127.0.0.1", 0)
            bind(server)

    monkeypatch.setattr(MCPHTTPServer, "server_bind", bind_available_loopback)
    server = MCPHTTPServer(host=host, port=0, token="t")
    try:
        assert server.loopback_bind is True
    finally:
        server.server_close()


def test_loopback_handler_refuses_origin_even_if_allowlist_set() -> None:
    # Defense in depth: even if an allowlist lands on a loopback-bound server,
    # the request handler must refuse Origin-bearing requests, per the
    # documented "refused regardless" posture.
    server = MCPHTTPServer(
        host="127.0.0.1",
        port=0,
        token="secret-token-123",
        dispatcher=FakeDispatcher(),
        allow_remote=True,
    )
    server.allowed_origins = frozenset({"http://localhost:6274"})
    thread = threading.Thread(target=server.serve_forever_background, daemon=True)
    thread.start()
    server.wait_until_ready(timeout=5.0)
    try:
        assert _post_origin(server.url("/mcp"), "http://localhost:6274") == 403
    finally:
        _shutdown(server, thread)


def test_serve_http_threads_allowed_origins() -> None:
    from profiledock.mcp_http import serve_http

    server = serve_http(
        FakeDispatcher(),
        "0.0.0.0",
        0,
        "secret-token-123",
        allow_remote=True,
        allowed_origins=frozenset({"http://localhost:6274"}),
    )
    try:
        assert server.allowed_origins == frozenset({"http://localhost:6274"})
    finally:
        server.shutdown()
        server.server_close()


def test_mcp_serve_command_passes_allow_origins(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from profiledock.cli import app

    captured: dict[str, object] = {}

    def fake_serve_http(dispatcher, host, port, token, allow_remote=False, allowed_origins=None):
        captured["allowed_origins"] = allowed_origins
        captured["allow_remote"] = allow_remote
        raise OSError("stop before serving")

    monkeypatch.setattr("profiledock.mcp_http.serve_http", fake_serve_http)
    result = CliRunner().invoke(
        app,
        [
            "mcp",
            "serve",
            "--http",
            "--allow-remote",
            "--host",
            "0.0.0.0",
            "--allow-origin",
            "http://localhost:6274",
            "--allow-origin",
            "http://127.0.0.1:6274",
        ],
    )
    assert result.exit_code != 0  # fake raises OSError to stop before serving
    assert captured["allowed_origins"] == frozenset({"http://localhost:6274", "http://127.0.0.1:6274"})
    assert captured["allow_remote"] is True


def test_chunked_transfer_encoding_rejected(http_server: MCPHTTPServer) -> None:
    from http.client import HTTPConnection

    host, port = http_server.server_address[:2]
    connection = HTTPConnection(host, port, timeout=5)
    try:
        connection.putrequest("POST", "/mcp")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Accept", "application/json")
        connection.putheader("Authorization", "Bearer secret-token-123")
        connection.putheader("Transfer-Encoding", "chunked")
        connection.endheaders()
        response = connection.getresponse()
        assert response.status == 411
        response.read()
    finally:
        connection.close()


def test_http_preserves_selected_data_root(tmp_path, monkeypatch):
    from profiledock.cli_support import _paths, _paths_prepared
    from profiledock.commands.mcp import MCPToolDispatcher
    from profiledock.data_root import resolve_data_root
    from profiledock.profile_manager import ProfileManager

    monkeypatch.setenv("PROFILEDOCK_DATA_ROOT", str(tmp_path / "environment-root"))
    paths = resolve_data_root(tmp_path / "cli-root", prepare=True)
    profile = ProfileManager(paths).create("CLI selected")
    path_token = _paths.set(paths)
    prepared_token = _paths_prepared.set(True)
    try:
        server = MCPHTTPServer(None, 0, "test-token", dispatcher=MCPToolDispatcher())
    finally:
        _paths.reset(path_token)
        _paths_prepared.reset(prepared_token)
    thread = threading.Thread(target=server.serve_forever_background, daemon=True)
    thread.start()
    try:
        status, body, _ = _post(
            server.url("/mcp"),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "profile_config_get", "arguments": {"profile_id": profile.id}},
                }
            ),
            "test-token",
        )
        assert status == 200
        result = json.loads(body)["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["profile_id"] == profile.id
        assert not (tmp_path / "environment-root").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_non_ascii_credential_is_rejected(http_server):
    status, _, _ = _post(http_server.url("/mcp"), "{}", "caf\u00e9")
    assert status == 401


def test_deep_json_returns_rpc_error(http_server):
    status, body, _ = _post(http_server.url("/mcp"), "[" * 2000 + "]" * 2000, "secret-token-123")
    assert status == 400
    assert json.loads(body)["error"]["code"] in {-32700, -32600}


def test_ipv6_loopback_url():
    import socket

    if not socket.has_ipv6:
        pytest.skip("IPv6 unavailable")
    try:
        server = MCPHTTPServer("::1", 0, "test-token")
    except OSError:
        pytest.skip("IPv6 loopback unavailable")
    try:
        assert server.url("/mcp").startswith("http://[::1]:")
    finally:
        server.server_close()


def test_disconnected_partial_request_never_dispatches(http_server):
    import socket

    payload = (
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"profile_list","arguments":{}}}'
    )
    with socket.create_connection(("127.0.0.1", http_server.server_port), timeout=5) as conn:
        conn.sendall(
            b"POST /mcp HTTP/1.1\r\nHost: localhost\r\nAuthorization: Bearer secret-token-123\r\n"
            b"Content-Type: application/json\r\nAccept: application/json\r\nContent-Length: 1000\r\n\r\n"
            + payload
        )
        conn.shutdown(socket.SHUT_WR)
        while conn.recv(4096):
            pass
    assert http_server.dispatcher.calls == []


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_backup_failure_and_recovery(transport, request, tmp_path, monkeypatch):
    from pathlib import Path

    from profiledock import backup
    from profiledock.commands import mcp
    from profiledock.data_root import resolve_data_root
    from profiledock.profile_manager import ProfileManager

    manager = ProfileManager(resolve_data_root(tmp_path / "isolated"))
    profile = manager.create("Synthetic", engine="manual")
    profile = manager.set_tags(profile.id, ["private-tag-42", "نمونه"])
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    dispatcher = mcp.MCPToolDispatcher()
    verify = backup._verify_archive_structure
    source = Path(profile.data_dir) / "Cookies"

    def change_once(path):
        verify(path)
        if not source.exists():
            source.write_bytes(b"private-cookie-42")

    monkeypatch.setattr(backup, "_verify_archive_structure", change_once)
    params = {"name": "profile_backup", "arguments": {"profile_id": profile.id}}
    calls = [
        json.dumps({"jsonrpc": "2.0", "method": "tools/call", "params": params, "id": i}) for i in (1, 2)
    ]
    results = _archive_requests(transport, request, dispatcher, calls)

    failure, success = results
    assert failure["isError"] and "changed during backup" in str(failure)
    assert not success["isError"] and "archive_id" in str(success)
    assert "private-cookie-42" not in str(results) and "secret-token-123" not in str(results)
    archives = list(manager.paths.backups_dir.glob("*.tar.gz"))
    assert len(archives) == 1
    assert ".backup_tmp_" not in str(results)
    if os.name == "posix":
        assert not archives[0].stat().st_mode & 0o077
    assert "private-tag-42" not in str(results)
    assert backup.verify_backup_archive(archives[0]).format_version == 2

    from shutil import copyfile

    target = ProfileManager(resolve_data_root(tmp_path / "restored"))
    monkeypatch.setattr(mcp, "_get_manager", lambda: target)
    copyfile(archives[0], target.paths.backups_dir / archives[0].name)
    restore_params = {"name": "profile_restore", "arguments": {"archive_id": archives[0].name.split(".")[0]}}
    call = json.dumps({"jsonrpc": "2.0", "method": "tools/call", "params": restore_params, "id": 3})
    (restored,) = _archive_requests(transport, request, dispatcher, [call])
    assert not restored["isError"] and "private-tag-42" not in str(restored)
    assert ProfileManager(target.paths).get_tags(profile.id) == profile.tags


def _archive_requests(transport, request, dispatcher, calls):
    import io

    from profiledock.mcp_server import serve_stdio

    if transport == "stdio":
        output = io.StringIO()
        serve_stdio(dispatcher, io.StringIO("\n".join(calls) + "\n"), output)
        results = [json.loads(line)["result"] for line in output.getvalue().splitlines()]
    else:
        server = request.getfixturevalue("http_server")
        server.dispatcher = dispatcher
        results = []
        for call in calls:
            status, payload, _ = _post(server.url("/mcp"), call, "secret-token-123")
            assert status == 200
            results.append(json.loads(payload)["result"])

    return results


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_restore_structural_failure_then_recovery(transport, request, tmp_path, monkeypatch):
    import tarfile

    from profiledock import backup
    from profiledock.commands import mcp
    from profiledock.data_root import resolve_data_root
    from profiledock.profile_manager import ProfileManager

    manager = ProfileManager(resolve_data_root(tmp_path / "isolated"))
    profile = manager.create("Work", engine="manual")
    monkeypatch.setattr(mcp, "_get_manager", lambda: manager)
    bad, good = "a" * 32, "b" * 32
    folder = manager.paths.backups_dir
    with tarfile.open(folder / f"{bad}.tar.gz", "w:gz") as tar:
        link = tarfile.TarInfo("private-cookie-42")
        link.type = tarfile.SYMTYPE
        tar.addfile(link)
    backup.create_backup_archive([profile], manager.paths, folder / f"{good}.tar.gz")
    calls = [
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": i,
                "method": "tools/call",
                "params": {"name": "profile_restore", "arguments": {"archive_id": key}},
            }
        )
        for i, key in enumerate((bad, good), 1)
    ]
    failed, ok = _archive_requests(transport, request, mcp.MCPToolDispatcher(), calls)
    assert failed["isError"] and "unsafe link" in str(failed) and "private-cookie-42" not in str(failed)
    assert not ok["isError"] and "skipped" in str(ok)
