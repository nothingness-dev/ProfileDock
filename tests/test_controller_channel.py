import os
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from profiledock import process_manager
from profiledock.process import channel, controller, ipc


@pytest.mark.parametrize("stamp", [None, -1, True, float("nan"), float("inf"), 1.0])
def test_unverified_record_never_connects(monkeypatch, stamp):
    connect = Mock(side_effect=OSError)
    monkeypatch.setattr(socket, "create_connection", connect)
    assert not ipc._controller_available(
        {
            "port": 12345,
            "token": "t" * 32,
            "controller_cert": "1" * 64,
            "controller_pid": os.getpid(),
            "controller_create_time": stamp,
        }
    )
    connect.assert_not_called()


@pytest.mark.parametrize("timeout", [None, 0, -1, True, "30", float("inf"), float("nan"), 3601])
def test_invalid_timeout(timeout):
    with pytest.raises(ValueError):
        channel.deadline_after(timeout)


@pytest.fixture
def endpoint():
    tls, pin = channel.server_context()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        server.settimeout(0.1)
        state = dict(
            controller_pid=os.getpid(),
            controller_cert=pin,
            controller_create_time=process_manager._get_process_create_time(os.getpid()),
            port=server.getsockname()[1],
            token="t" * 32,
        )
        yield server, tls, state


def test_wrong_certificate_sends_no_application_data(endpoint):
    server, tls, state = endpoint
    received = []

    def record():
        server.settimeout(3)
        raw, _ = server.accept()
        raw.settimeout(3)
        with tls.wrap_socket(raw, server_side=True) as conn:
            received.append(conn.recv(128))

    thread = threading.Thread(target=record, daemon=True)
    thread.start()
    with pytest.raises(OSError):
        channel.connect(dict(state, controller_cert="0" * 64), channel.deadline_after(3))
    thread.join(4)
    assert received == [b""]


def test_runtime_location_binding(endpoint, tmp_path):
    _, _, state = endpoint
    state["controller_location"] = channel.location(tmp_path / "first")
    with pytest.raises(OSError, match="Unverified"):
        channel.connect(state, channel.deadline_after(2), tmp_path / "other")


@pytest.mark.parametrize("reason", ["disconnect", "expired", "replaced", "cancelled", "shutdown", "valid"])
def test_pending_command(endpoint, monkeypatch, reason):
    server, tls, state = endpoint
    execute = Mock(return_value=({"status": "ok"}, False))
    monkeypatch.setattr(controller, "_execute_ipc_command", execute)
    release = threading.Event()
    queued = threading.Event()
    replaced = threading.Event()
    token = state["token"]
    original = controller.queue.Queue.put

    def observe(self, item, *args, **kwargs):
        original(self, item, *args, **kwargs)
        if isinstance(item, tuple) and len(item) == 3 and isinstance(item[0], socket.socket):
            queued.set()

    monkeypatch.setattr(controller.queue.Queue, "put", observe)

    if reason == "shutdown":
        send = controller._send_line
        stopped_at_ack = []

        def observe_ack(connection, payload):
            stopped_at_ack.append(stop_event.is_set())
            send(connection, payload)

        monkeypatch.setattr(controller, "_send_line", observe_ack)

    startup_entered = threading.Event()
    stop_event = None

    def startup(stop):
        nonlocal stop_event
        stop_event = stop
        startup_entered.set()
        release.wait(5)
        return []

    ctx = SimpleNamespace(pages=[object()])
    thread = threading.Thread(
        target=controller._wait_for_close,
        args=(server, ctx, token, startup),
        kwargs={"tls": tls, "active": lambda: not replaced.is_set()},
        daemon=True,
    )

    def close():
        with channel.connect(state, channel.deadline_after(3)) as client:
            client.sendall(ipc._encode_controller_command("close", {}, token))
            assert b'"ok"' in client.recv(256)

    thread.start()
    try:
        assert startup_entered.wait(2)
        until = channel.deadline_after(3)
        with channel.connect(state, until) as client:
            client.sendall(ipc._encode_controller_command("tabs", {}, token))
            assert queued.wait(2)
            if reason == "disconnect":
                client.close()
            elif reason == "cancelled":
                with channel.cancellation(lambda: True), pytest.raises(ConnectionAbortedError):
                    channel.receive(client, until)
                client.close()
            elif reason == "expired":
                time.sleep(max(0, until - time.monotonic()))
            elif reason == "replaced":
                replaced.set()
            elif reason == "shutdown":
                close()
                assert stopped_at_ack == [True]
            release.set()
            if client.fileno() != -1:
                client.settimeout(3)
                result = client.recv(256)
                if reason == "valid":
                    assert b'"ok"' in result
                else:
                    assert not result
    finally:
        release.set()
        if reason in ("disconnect", "cancelled"):
            # A second operation is a FIFO barrier for the abandoned request.
            with channel.connect(state, channel.deadline_after(3)) as barrier:
                barrier.sendall(ipc._encode_controller_command("tabs", {"barrier": True}, token))
                assert b'"ok"' in barrier.recv(256)
        replaced.clear()
        if reason != "shutdown":
            close()
        thread.join(4)
        assert not thread.is_alive()
    if reason in ("disconnect", "cancelled"):
        execute.assert_called_once()
        assert execute.call_args.args[0]["args"] == {"barrier": True}
    elif reason == "valid":
        execute.assert_called_once()
    else:
        execute.assert_not_called()


@pytest.mark.browser
def test_slow_startup_drops_expired_tab_creation(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from profiledock.profile_manager import ProfileManager

    entered = threading.Event()
    release = threading.Event()

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            entered.set()
            release.wait(10)
            self.send_response(204)
            self.end_headers()

    profile = ProfileManager(tmp_path).create("Delayed", engine="playwright")
    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        state = None
        try:
            state = process_manager.start_controller(
                profile.data_dir, 1, headless=True, start_urls=[f"http://127.0.0.1:{server.server_port}/"]
            )
            assert entered.wait(5)
            with pytest.raises(process_manager.BrowserLaunchError, match="outcome unknown"):
                ipc.send_controller_command(
                    profile.data_dir, "open_tab", timeout=0.5, auto_start_headless=False
                )
            release.set()
            tabs = ipc.send_controller_command(profile.data_dir, "tabs", auto_start_headless=False)
            assert len(tabs["tabs"]) == 1
        finally:
            release.set()
            server.shutdown()
            worker.join(3)
            if state:
                process_manager.close_controller(profile.data_dir)
