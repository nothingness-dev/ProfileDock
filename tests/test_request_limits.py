import http.client
import io
import json
import socket
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from profiledock import mcp_server
from profiledock.commands.mcp import MCPToolDispatcher, _send_ipc
from profiledock.mcp_http import MCPHTTPServer
from profiledock.process import ipc
from profiledock.request_limits import MAX_REQUEST_BYTES, REQUEST_TOO_LARGE, encode_request


class Dispatcher:
    def __init__(self):
        self.calls = []

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        return {"ok": True}


def tool_request(script=""):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "profile_eval", "arguments": {"profile_id": "p", "script": script}},
    }


def fill_bytes(size, character):
    repeats, remainder = divmod(size, len(character.encode("utf-8")))
    return character * repeats + "x" * remainder


def sized_request(size, character="x"):
    overhead = len(encode_request(tool_request()))
    request = tool_request(fill_bytes(size - overhead, character))
    body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(body) == size
    return body


def stdio(body, dispatcher, source="bytes"):
    stream = io.BytesIO(body) if source != "text" else io.StringIO(body.decode("utf-8"))
    if source == "wrapper":
        stream = io.TextIOWrapper(stream, encoding="utf-8")
    output = io.StringIO()
    mcp_server.serve_stdio(dispatcher, stream, output)
    return [json.loads(line) for line in output.getvalue().splitlines()]


@pytest.fixture
def http_server():
    dispatcher = Dispatcher()
    server = MCPHTTPServer("127.0.0.1", 0, "request-limit-test", dispatcher=dispatcher)
    thread = threading.Thread(target=server.serve_forever_background, daemon=True)
    thread.start()
    server.wait_until_ready()
    try:
        yield server, dispatcher
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def http_post(server, body):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        connection.request(
            "POST",
            "/mcp",
            body,
            {
                "Authorization": "Bearer request-limit-test",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def test_all_request_limits_share_ten_megabyte_budget():
    assert MAX_REQUEST_BYTES == 10 * 1024 * 1024
    assert (
        mcp_server.MAX_REQUEST_BYTES
        == MCPHTTPServer.MAX_BODY_BYTES
        == ipc._MAX_COMMAND_BYTES
        == MAX_REQUEST_BYTES
    )


@pytest.mark.parametrize("source", ["text", "bytes", "wrapper"])
@pytest.mark.parametrize("character", ["x", "é", "🍀"])
@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("delimiter", [b"\n", b"\r\n"])
def test_stdio_counts_utf8_document_bytes_and_recovers(monkeypatch, source, character, delta, delimiter):
    monkeypatch.setattr(mcp_server, "MAX_REQUEST_BYTES", 512)
    dispatcher = Dispatcher()
    body = sized_request(512 + delta, character)
    ping = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    responses = stdio(body + delimiter + ping, dispatcher, source)
    if delta > 0:
        assert responses[0]["error"] == {"code": -32600, "message": REQUEST_TOO_LARGE}
        assert responses[0]["id"] is None
        assert not dispatcher.calls
    else:
        assert responses[0]["result"]["isError"] is False
        assert len(dispatcher.calls) == 1
    assert responses[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_stdio_accepts_actual_ten_megabyte_document():
    dispatcher = Dispatcher()
    response = stdio(sized_request(MAX_REQUEST_BYTES, "🍀") + b"\n", dispatcher)
    assert response[0]["result"]["isError"] is False
    assert len(dispatcher.calls) == 1


@pytest.mark.parametrize("source", ["text", "bytes"])
@pytest.mark.parametrize("delta", [0, 1])
def test_stdio_accepts_final_frame_without_line_ending(monkeypatch, source, delta):
    monkeypatch.setattr(mcp_server, "MAX_REQUEST_BYTES", 512)
    responses = stdio(sized_request(512 + delta), Dispatcher(), source)
    assert ("error" in responses[0]) is (delta > 0)


def test_stdio_drains_oversized_frame_and_rejects_invalid_utf8(monkeypatch):
    monkeypatch.setattr(mcp_server, "MAX_REQUEST_BYTES", 512)
    body = sized_request(3000, "é") + b'\n{"bad":"\xff"}\n{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    responses = stdio(body, Dispatcher())
    assert [response.get("error", {}).get("code") for response in responses] == [-32600, -32700, None]
    assert responses[-1]["result"] == {}


@pytest.mark.parametrize("character", ["x", "é", "🍀"])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_http_matches_stdio_byte_boundary(monkeypatch, http_server, character, delta):
    monkeypatch.setattr(MCPHTTPServer, "MAX_BODY_BYTES", 512)
    server, dispatcher = http_server
    status, response = http_post(server, sized_request(512 + delta, character))
    if delta > 0:
        assert status == 413
        assert response["error"] == {"code": -32600, "message": REQUEST_TOO_LARGE}
        assert not dispatcher.calls
    else:
        assert status == 200
        assert response["result"]["isError"] is False
        assert len(dispatcher.calls) == 1
    status, response = http_post(server, b'{"jsonrpc":"2.0","id":2,"method":"ping"}')
    assert status == 200
    assert response["result"] == {}


@pytest.mark.parametrize("transport", ["stdio", "http"])
def test_large_cookie_jar_reaches_dispatcher(transport, http_server):
    cookies = [{"name": f"sid{i}", "value": "é" * 512, "url": "https://example.com/"} for i in range(120)]
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "profile_cookies_set", "arguments": {"profile_id": "p", "cookies": cookies}},
    }
    body = encode_request(request)
    assert len(body) > 65536
    server, dispatcher = http_server
    if transport == "stdio":
        response = stdio(body + b"\n", dispatcher)[0]
    else:
        status, response = http_post(server, body)
        assert status == 200
    assert response["result"]["isError"] is False
    assert dispatcher.calls == [("profile_cookies_set", request["params"]["arguments"])]


@pytest.mark.parametrize("character", ["x", "é", "🍀"])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_controller_encoder_uses_same_utf8_budget(monkeypatch, character, delta):
    monkeypatch.setattr(ipc, "_MAX_COMMAND_BYTES", 512)
    overhead = len(ipc._encode_controller_command("eval", {"script": ""})) - 1
    arguments = {"script": fill_bytes(512 + delta - overhead, character)}
    if delta > 0:
        with pytest.raises(ValueError, match=REQUEST_TOO_LARGE):
            ipc._encode_controller_command("eval", arguments)
    else:
        frame = ipc._encode_controller_command("eval", arguments)
        assert len(frame) == 512 + delta + 1
        assert json.loads(frame)["args"] == arguments


@pytest.mark.parametrize("entrypoint", ["mcp", "controller"])
def test_controller_packet_overflow_is_rejected_before_state_or_startup(monkeypatch, entrypoint):
    monkeypatch.setattr(ipc, "_MAX_COMMAND_BYTES", 512)
    arguments = {"script": "x" * 500}
    with (
        patch("profiledock.process.ipc._read_state") as read,
        patch("profiledock.process.ipc.start_controller") as start,
        patch("profiledock.process_manager.get_status") as status,
        patch("profiledock.commands.mcp._start_profile") as launch,
        patch("profiledock.process.direct_bridge.run_direct_cdp_command") as bridge,
    ):
        with pytest.raises(ValueError, match=REQUEST_TOO_LARGE):
            if entrypoint == "mcp":
                _send_ipc(
                    SimpleNamespace(id="p", data_dir="unused"), "eval", arguments, auto_start_headless=True
                )
            else:
                ipc.send_controller_command("unused", "eval", arguments)
    read.assert_not_called()
    start.assert_not_called()
    status.assert_not_called()
    launch.assert_not_called()
    bridge.assert_not_called()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), b"bytes", "\ud800"])
def test_non_json_arguments_do_not_launch_browser(value):
    with patch("profiledock.commands.mcp._get_manager") as manager:
        with pytest.raises(ValueError, match="valid UTF-8 JSON"):
            MCPToolDispatcher().call_tool(
                "profile_cookies_set", {"profile_id": "p", "cookies": [{"value": value}]}
            )
    manager.assert_not_called()


def test_direct_dispatcher_rejects_oversized_arguments_before_manager_resolution():
    with patch("profiledock.commands.mcp._get_manager") as manager:
        with pytest.raises(ValueError, match=REQUEST_TOO_LARGE):
            MCPToolDispatcher().call_tool(
                "profile_eval", {"profile_id": "p", "script": "x" * MAX_REQUEST_BYTES}
            )
    manager.assert_not_called()


def test_old_controller_rejection_gives_relaunch_hint_without_restarting():
    from profiledock.process_manager import BrowserLaunchError

    state = {"protocol_version": 2, "engine": "playwright", "port": 12345, "token": "t" * 32}
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.recv.return_value = b"error\n"
    with (
        patch("profiledock.process.ipc._read_state", return_value=state),
        patch("profiledock.process.ipc._upgrade_legacy_state", return_value=state),
        patch("profiledock.process.ipc._valid_state", return_value=True),
        patch("profiledock.process_manager._controller_available", return_value=True),
        patch("profiledock.process.ipc.channel.connect", return_value=connection),
        patch("profiledock.process.ipc.start_controller") as start,
    ):
        with pytest.raises(BrowserLaunchError, match="close and relaunch"):
            ipc.send_controller_command("unused", "eval", {"script": "x" * 100_000})
    start.assert_not_called()


@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("delimiter", [b"\n", b"\r\n"])
def test_controller_receiver_enforces_document_limit_before_dispatch(monkeypatch, delta, delimiter):
    from profiledock.process import controller

    monkeypatch.setattr("profiledock.process_manager._MAX_COMMAND_BYTES", 512)
    execute = MagicMock(return_value=({"status": "ok"}, False))
    monkeypatch.setattr(controller, "_execute_ipc_command", execute)
    token = "t" * 32
    overhead = len(ipc._encode_controller_command("eval", {"script": ""}, token)) - 1
    arguments = {"script": fill_bytes(512 + delta - overhead, "🍀")}
    packet = encode_request({"cmd": "eval", "token": token, "args": arguments}) + delimiter
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.1)
    import os

    from profiledock.process import channel
    from profiledock.process.identity import _get_process_create_time

    tls, pin = channel.server_context()
    state = dict(
        port=listener.getsockname()[1],
        controller_pid=os.getpid(),
        controller_cert=pin,
        controller_create_time=_get_process_create_time(os.getpid()),
    )
    context = SimpleNamespace(pages=[object()])
    thread = threading.Thread(
        target=controller._wait_for_close, args=(listener, context, token), kwargs={"tls": tls}, daemon=True
    )
    thread.start()
    try:
        with channel.connect(state, channel.deadline_after(3)) as connection:
            connection.settimeout(3)
            for index in range(0, len(packet), 7):
                connection.sendall(packet[index : index + 7])
            response = json.loads(connection.makefile("rb").readline())
        if delta > 0:
            assert response == {"status": "error", "message": REQUEST_TOO_LARGE}
            execute.assert_not_called()
        else:
            assert response == {"status": "ok"}
            assert execute.call_args.args[0]["args"] == arguments
        with channel.connect(state, channel.deadline_after(3)) as connection:
            connection.sendall(f"probe:{token}\n".encode())
            assert connection.recv(16) == b"ok\n"
    finally:
        with channel.connect(state, channel.deadline_after(3)) as connection:
            connection.sendall(f"close:{token}\n".encode())
            assert connection.recv(16) == b"ok\n"
        thread.join(timeout=3)
        assert not thread.is_alive()
