"""Streamable HTTP transport for the ProfileDock MCP server.

Implements the request/response subset of the MCP Streamable HTTP
transport with the Python standard library only:

- single ``/mcp`` endpoint; POST JSON-RPC -> application/json response
- notifications (no ``id``) answer ``202 Accepted`` with an empty body
- GET on ``/mcp`` answers ``405`` (no SSE stream server-side)
- bearer-token auth is mandatory, including on loopback
- binds to ``127.0.0.1`` by default; any non-loopback bind requires
  ``allow_remote=True`` and an Origin allowlist check to blunt
  cross-site request forgery from browsers

The JSON-RPC handling is shared with the stdio transport via
``mcp_server._handle_request``; only the framing differs.
"""

from __future__ import annotations

import ipaddress
import json
import secrets
import select
import socket
import threading
from contextvars import copy_context
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .mcp_server import _handle_request
from .request_limits import MAX_REQUEST_BYTES, REQUEST_TOO_LARGE


def _is_loopback_host(host: str) -> bool:
    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback


class MCPSecurityError(RuntimeError):
    pass


class MCPHTTPServer(ThreadingHTTPServer):
    DEFAULT_HOST = "127.0.0.1"
    MAX_BODY_BYTES = MAX_REQUEST_BYTES
    MAX_DRAIN_BYTES = 64 * 1024 * 1024  # bodies up to this size are drained so error responses survive
    daemon_threads = True

    def __init__(
        self,
        host: str | None,
        port: int,
        token: str,
        allow_remote: bool = False,
        dispatcher: Any = None,
        allowed_origins: frozenset[str] | None = None,
    ) -> None:
        if not token or not token.strip():
            raise MCPSecurityError("a bearer token is required for the HTTP transport")
        resolved_host = host if host is not None else self.DEFAULT_HOST
        if not _is_loopback_host(resolved_host) and not allow_remote:
            raise MCPSecurityError(
                f"refusing to bind MCP HTTP transport to non-loopback host '{resolved_host}' "
                "without allow_remote=True"
            )
        if allowed_origins and _is_loopback_host(resolved_host):
            raise MCPSecurityError(
                "an Origin allowlist only applies to non-loopback binds; "
                "loopback binds refuse every Origin-bearing request regardless"
            )
        self.token = token
        self.request_context = copy_context()
        self.dispatcher = dispatcher
        self.allow_remote = allow_remote
        self.loopback_bind = _is_loopback_host(resolved_host)
        self.allowed_origins = allowed_origins
        self._ready = threading.Event()
        if ":" in resolved_host:
            self.address_family = socket.AF_INET6
        super().__init__((resolved_host, port), _MCPRequestHandler)

    def wait_until_ready(self, timeout: float = 5.0) -> None:
        if not self._ready.wait(timeout):
            raise MCPSecurityError("HTTP server did not become ready in time")

    def serve_forever_background(self) -> None:
        self._ready.set()
        super().serve_forever()

    def shutdown_background(self) -> None:
        threading.Thread(target=self.shutdown, daemon=True).start()

    def url(self, path: str) -> str:
        host, port = self.server_address[:2]
        if isinstance(host, bytes):
            host = host.decode("ascii")
        if ":" in host:
            host = f"[{host}]"
        return f"http://{host!s}:{port}{path}"


class _MCPRequestHandler(BaseHTTPRequestHandler):
    server: MCPHTTPServer
    protocol_version = "HTTP/1.1"
    # Bounds a stalled client's hold on a thread: a client that declares a
    # large Content-Length and then stops sending would otherwise pin a
    # daemon thread forever inside rfile.read.
    timeout = 30

    # -- quiet logging: MCP traffic is machine traffic ------------------------

    def log_message(self, format: str, *args: Any) -> None:
        pass

    # -- helpers ----------------------------------------------------------------

    def _send(self, status: int, body: bytes | None, content_type: str = "application/json") -> None:
        self.send_response(status)
        if body is None:
            self.send_header("Content-Length", "0")
        else:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
        if status != 200:
            # Error responses close the connection so clients cannot hit
            # keep-alive desyncs on non-200 semantics.
            self.send_header("Connection", "close")
            self.close_connection = True
        try:
            self.end_headers()
            if body is not None:
                self.wfile.write(body)
        except ConnectionError:
            # A completed operation must never be replayed after a disconnect.
            self.close_connection = True

    def _jsonrpc_body(self, payload: dict[str, Any]) -> bytes:
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    def _authorized(self) -> bool:
        if len(self.headers.get_all("Authorization", [])) != 1:
            return False
        header = self.headers.get("Authorization", "")
        scheme, _, credential = header.partition(" ")
        if scheme.lower() != "bearer":
            return False
        return secrets.compare_digest(credential.strip().encode("utf-8"), self.server.token.encode("utf-8"))

    def _origin_allowed(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True  # non-browser clients (agents, CLIs) legitimately omit Origin
        # A request with an Origin header comes from a browser. On loopback
        # that is cross-origin CSRF by definition — refused regardless of any
        # allowlist or allow_remote flag. On remote binds the allowlist decides.
        if self.server.loopback_bind:
            return False
        if self.server.allowed_origins is None:
            return False
        return origin in self.server.allowed_origins

    # -- request handling ---------------------------------------------------------

    def _drain_body(self) -> None:
        """Consume the request body so error responses are not lost to a TCP RST.

        A socket closed with unread data sends RST on some platforms and the
        client then never sees the response. Bodies are drained up to a
        generous cap; beyond it the connection is unrecoverable anyway.
        """
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return
        if 0 < length <= self.server.MAX_DRAIN_BYTES:
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)

    def do_POST(self) -> None:
        if self.path != "/mcp":
            self._drain_body()
            self._send(404, b"")
            return
        if not self._authorized():
            self._drain_body()
            self._send(
                401,
                self._jsonrpc_body(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "unauthorized"}}
                ),
            )
            return
        if not self._origin_allowed():
            self._drain_body()
            self._send(403, b"")
            return
        if self.headers.get("Transfer-Encoding"):
            # Chunked framing is not implemented; without Content-Length the
            # body cannot be drained safely, so require a framed body.
            self._send(411, b"")
            return
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._drain_body()
            self._send(415, b"")
            return
        accept = self.headers.get("Accept", "")
        if "application/json" not in accept:
            self._drain_body()
            self._send(406, b"")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            self._send(400, b"")
            return
        if length > self.server.MAX_BODY_BYTES:
            self._drain_body()
            self._send(
                413,
                self._jsonrpc_body(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": REQUEST_TOO_LARGE}}
                ),
            )
            return
        try:
            raw = self.rfile.read(length) if length else b""
        except (ConnectionError, TimeoutError):
            self.close_connection = True
            return
        if len(raw) != length:
            # An interrupted body can still contain parseable JSON. Do not dispatch it.
            self.close_connection = True
            return
        try:
            request = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            body = self._jsonrpc_body(
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
            )
            self._send(400, body)
            return

        def dispatch() -> dict[str, Any] | None:
            from .process.channel import cancellation

            def disconnected() -> bool:
                readable, _, _ = select.select([self.connection], [], [], 0)
                return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)

            with cancellation(disconnected):
                return _handle_request(self.server.dispatcher, request)

        response = self.server.request_context.copy().run(dispatch)
        if response is None:
            self._send(202, b"")
            return
        status = 200
        if response.get("error") and response["error"].get("code") in (-32600, -32602):
            status = 400
        self._send(status, self._jsonrpc_body(response))

    def do_GET(self) -> None:
        if not self._authorized():
            self._send(401, b"")
            return
        self._send(405, b"")

    def do_DELETE(self) -> None:
        if not self._authorized():
            self._send(401, b"")
            return
        self._send(405, b"")


def serve_http(
    dispatcher: Any,
    host: str | None,
    port: int,
    token: str,
    allow_remote: bool = False,
    allowed_origins: frozenset[str] | None = None,
) -> MCPHTTPServer:
    server = MCPHTTPServer(
        host,
        port,
        token,
        allow_remote=allow_remote,
        dispatcher=dispatcher,
        allowed_origins=allowed_origins,
    )
    thread = threading.Thread(target=server.serve_forever_background, daemon=True)
    thread.start()
    server.wait_until_ready()
    print(f"ProfileDock MCP HTTP transport listening on {server.url('/mcp')}")
    print("Press Ctrl+C to stop.")
    return server
