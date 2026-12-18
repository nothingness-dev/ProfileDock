"""MCP protocol conformance and fuzz suite (M5).

Adversarial input battery against both transports with the real handler
code and a fake dispatcher: malformed JSON, wrong types, oversized and
deeply nested payloads, unicode/NUL injection, id abuse, and concurrent
HTTP requests. Every case must produce a well-formed JSON-RPC response
(or silence for notifications) and never kill the server loop.
"""

from __future__ import annotations

import io
import json
import socket
import threading
from typing import Any

import pytest

from profiledock.mcp_http import MCPHTTPServer
from profiledock.mcp_server import _handle_request, serve_stdio
from profiledock.request_limits import MAX_REQUEST_BYTES

SUPPORTED_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}


class FakeDispatcher:
    def __init__(self, result: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.result = result or {"ok": True}

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((name, dict(arguments)))
        return self.result

    def read_resource(self, profile_id: str, kind: str) -> dict[str, Any]:
        return {"profile_id": profile_id, "kind": kind}


def handle(dispatcher: Any, request: Any) -> dict[str, Any] | None:
    return _handle_request(dispatcher, request)


def run_stdio(dispatcher: Any, lines: list[Any]) -> list[dict[str, Any]]:
    stdin = io.StringIO(
        "\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines) + "\n"
    )
    stdout = io.StringIO()
    serve_stdio(dispatcher, stdin, stdout)
    return [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]


# --- malformed input battery (handler level) ---------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        None,
        42,
        "string",
        [],
        {"jsonrpc": "1.0", "id": 1, "method": "ping"},
        {"id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": 1, "method": 42},
        {"jsonrpc": "2.0", "id": None, "method": "ping"},
        {"jsonrpc": "2.0", "id": [], "method": "ping"},
        {"jsonrpc": "2.0", "id": {}, "method": "ping"},
        {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": "str"},
        {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call"},
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}},
        {"jsonrpc": "2.0", "id": 1, "method": "prompts/get", "params": {}},
        {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {}},
        {"jsonrpc": "2.0", "id": 1.5, "method": "ping"},
    ],
)
def test_malformed_requests_get_jsonrpc_errors(payload: Any) -> None:
    resp = handle(FakeDispatcher(), payload)
    assert resp is not None
    assert resp["jsonrpc"] == "2.0"
    assert "error" in resp
    code = resp["error"]["code"]
    assert code in (-32600, -32601, -32602, -32700), code


def test_malformed_json_line_does_not_kill_stdio() -> None:
    responses = run_stdio(FakeDispatcher(), ["{not json", '{"jsonrpc":"2.0","id":1,"method":"ping"}'])
    assert len(responses) == 2
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["result"] == {}


def test_null_byte_and_unicode_survive() -> None:
    responses = run_stdio(
        FakeDispatcher(),
        [
            '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"profile_list","arguments":{"x":"\\u0000"}}}',
            '{"jsonrpc":"2.0","id":2,"method":"initialize","params":{"protocolVersion":"\\u00e9\\u4e2d\\u6587"}}',
        ],
    )
    assert responses[0]["error"]["code"] == -32602
    assert responses[1]["result"]["protocolVersion"] in SUPPORTED_VERSIONS


def test_deeply_nested_arguments_rejected_not_crash() -> None:
    deep: dict[str, Any] = {"leaf": 1}
    for _ in range(2000):
        deep = {"n": deep}
    resp = handle(
        FakeDispatcher(),
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "profile_list", "arguments": {"arg": deep}},
        },
    )
    assert "error" in resp or resp["result"]["isError"] is True


def test_oversized_stdio_line_gets_error_and_loop_continues() -> None:
    dispatcher = FakeDispatcher()
    stdin = io.StringIO(
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"profile_list","arguments":{"blob":"'
        + "x" * MAX_REQUEST_BYTES
        + '"}}}\n'
        + '{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    )
    stdout = io.StringIO()
    serve_stdio(dispatcher, stdin, stdout)
    responses = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
    assert responses[0]["error"]["code"] == -32600
    assert responses[1]["result"] == {}


def test_batch_array_rejected_cleanly() -> None:
    resp = handle(FakeDispatcher(), [{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert resp["error"]["code"] == -32600


def test_notification_abuse_is_silent() -> None:
    for method in ("ping", "tools/call", "initialize", "notifications/cancelled", "anything"):
        assert (
            handle(
                FakeDispatcher(),
                {"jsonrpc": "2.0", "method": method, "params": {"name": "profile_list", "arguments": {}}},
            )
            is None
        )


def test_result_ids_roundtrip_exactly() -> None:
    for request_id in (1, "text-id", 0, -5, 2**53):
        resp = handle(FakeDispatcher(), {"jsonrpc": "2.0", "id": request_id, "method": "ping"})
        assert resp["id"] == request_id


# --- HTTP transport conformance ----------------------------------------------


@pytest.fixture()
def http_server():
    server = MCPHTTPServer(host="127.0.0.1", port=0, token="conf-tok", dispatcher=FakeDispatcher())
    thread = threading.Thread(target=server.serve_forever_background, daemon=True)
    thread.start()
    server.wait_until_ready(timeout=5.0)
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _raw_socket_request(
    server: MCPHTTPServer, payload: bytes, timeout: float = 2.0, expect_bodies: int = 1
) -> bytes:
    host, port = server.server_address[:2]
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(payload)
        sock.settimeout(timeout)
        chunks: list[bytes] = []
        try:
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                chunks.append(data)
                remaining = b"".join(chunks)
                complete = 0
                while b"\r\n\r\n" in remaining:
                    headers, body = remaining.split(b"\r\n\r\n", 1)
                    lengths = [
                        line.split(b":", 1)[1].strip()
                        for line in headers.split(b"\r\n")
                        if line.lower().startswith(b"content-length:")
                    ]
                    if not lengths or len(body) < int(lengths[0]):
                        break
                    complete += 1
                    remaining = body[int(lengths[0]) :]
                if complete >= expect_bodies:
                    break
        except TimeoutError:
            pass
        return b"".join(chunks)


def _post_request(server: MCPHTTPServer, headers: list[bytes], body: bytes) -> bytes:
    head = b"POST /mcp HTTP/1.1\r\nHost: x\r\n"
    for header in headers:
        head += header + b"\r\n"
    head += b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n"
    return _raw_socket_request(server, head + body)


def test_http_garbage_bytes_do_not_crash_server(http_server: MCPHTTPServer) -> None:
    _raw_socket_request(http_server, b"\x00\xff\xfe garbage not http\r\n\r\n")
    # Server must still answer a valid request afterwards.
    import urllib.request

    request = urllib.request.Request(
        http_server.url("/mcp"),
        data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    request.add_header("Authorization", "Bearer conf-tok")
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 200


@pytest.mark.parametrize("credentials", [(b"wrong", b"conf-tok"), (b"conf-tok", b"wrong")])
def test_http_duplicate_authorization_headers(http_server: MCPHTTPServer, credentials) -> None:
    response = _post_request(
        http_server,
        [
            b"Content-Type: application/json",
            b"Accept: application/json",
            b"Authorization: Bearer " + credentials[0],
            b"Authorization: Bearer " + credentials[1],
        ],
        b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
    )
    # Either both headers are seen (fail-closed 401) or the first only (401
    # too, since it is wrong); a 200 would mean header-smuggling acceptance.
    assert b"401" in response


def test_http_concurrent_requests_all_answer(http_server: MCPHTTPServer) -> None:
    import urllib.request

    results: list[tuple[int, int]] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        request = urllib.request.Request(
            http_server.url("/mcp"),
            data=json.dumps({"jsonrpc": "2.0", "id": index, "method": "ping"}).encode(),
            method="POST",
        )
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        request.add_header("Authorization", "Bearer conf-tok")
        with urllib.request.urlopen(request, timeout=10) as response:
            body = json.loads(response.read())
        with lock:
            results.append((index, body["id"]))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(results) == 20
    assert {index for index, response_id in results} == {response_id for index, response_id in results}


def test_http_sequential_keepalive_requests(http_server: MCPHTTPServer) -> None:
    host, port = http_server.server_address[:2]
    body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    raw = (
        b"POST /mcp HTTP/1.1\r\n"
        b"Host: x\r\n"
        b"Content-Type: application/json\r\n"
        b"Accept: application/json\r\n"
        b"Authorization: Bearer conf-tok\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        b"\r\n" + body + b"POST /mcp HTTP/1.1\r\n"
        b"Host: x\r\n"
        b"Content-Type: application/json\r\n"
        b"Accept: application/json\r\n"
        b"Authorization: Bearer conf-tok\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n"
        b"\r\n" + body
    )
    response = _raw_socket_request(http_server, raw, expect_bodies=2)
    assert response.count(b'"result":{}') == 2


def test_http_short_content_length_stall_does_not_hang_server(http_server: MCPHTTPServer) -> None:
    # Wait for the disconnected client's handler at server_close so its
    # diagnostics cannot leak into a later CLI test's captured output.
    http_server.daemon_threads = False
    # Declared longer than sent: the handler's socket timeout eventually
    # closes the stalled connection. The client gives up first; the
    # invariant under test is that the SERVER survives and keeps serving.
    host, port = http_server.server_address[:2]
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(
            b"POST /mcp HTTP/1.1\r\n"
            b"Host: x\r\n"
            b"Content-Type: application/json\r\n"
            b"Accept: application/json\r\n"
            b"Authorization: Bearer conf-tok\r\n"
            b"Content-Length: 1000\r\n"
            b"\r\n"
            b'{"jsonrpc":"2.0","id":1,"method":"ping"}'  # 41 bytes, then stall
        )
        sock.settimeout(3)
        try:
            sock.recv(65536)  # expect silence until client gives up
        except TimeoutError:
            pass
    # Server must still answer a valid request afterwards.
    import urllib.request

    request = urllib.request.Request(
        http_server.url("/mcp"),
        data=b'{"jsonrpc":"2.0","id":2,"method":"ping"}',
        method="POST",
    )
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    request.add_header("Authorization", "Bearer conf-tok")
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 200
