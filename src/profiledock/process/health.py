"""Small, read-only loopback probes. No renderer calls or page attachment."""

import json
import socket
import time
from pathlib import Path
from typing import Any

from . import channel
from .ipc import _encode_controller_command, dialog_blocked, direct_scope
from .state import StateDict

Health = tuple[str, list[dict[str, Any]]]


def _query(
    port: int, request: bytes, *, http: bool = False, state: StateDict | None = None, path: Path | None = None
) -> dict[str, Any]:
    deadline = time.monotonic() + 0.5
    with (
        socket.create_connection(("127.0.0.1", port), timeout=0.5)
        if http
        else channel.connect(state or {}, deadline, path)
    ) as conn:
        conn.settimeout(max(0, deadline - time.monotonic()))
        conn.sendall(request)
        raw = bytearray()
        while len(raw) < 16384:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {}
            conn.settimeout(remaining)
            part = conn.recv(4096)
            if not part:
                return {}
            raw.extend(part)
            if http:
                headers, sep, body = raw.partition(b"\r\n\r\n")
                if not sep:
                    continue
                if not headers.startswith((b"HTTP/1.1 200 ", b"HTTP/1.0 200 ")):
                    return {}
                sizes = [
                    int(line.split(b":", 1)[1])
                    for line in headers.splitlines()
                    if line.lower().startswith(b"content-length:")
                ]
                if sizes != [len(body)]:
                    continue
            else:
                body, sep, _ = raw.partition(b"\n")
                if not sep:
                    continue
            result = json.loads(body)
            return result if isinstance(result, dict) else {}
    return {}


def _direct_health(data_dir: str, path: Path, state: StateDict) -> str:
    port = state.get("cdp_port")
    if type(port) is not int or not 1 <= port <= 65535:
        return "unavailable"
    if dialog_blocked(path, direct_scope(data_dir, path, state)):
        return "blocked"
    active = Path(data_dir) / "DevToolsActivePort"
    if not active.is_file() or active.is_symlink():
        return "unavailable"
    with active.open("rb") as stream:
        contents = stream.read(1024)
        lines = contents.decode("ascii").splitlines()
    if (
        len(lines) < 2
        or lines[0] != str(port)
        or not lines[1].startswith("/devtools/browser/")
        or not lines[1].split("/")[-1]
    ):
        return "unavailable"
    request = f"GET /json/version HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    result = _query(port, request.encode("ascii"), http=True)
    if result.get("webSocketDebuggerUrl") != f"ws://127.0.0.1:{port}{lines[1]}" or not result.get(
        "Protocol-Version"
    ):
        return "unavailable"
    with active.open("rb") as stream:
        return "ready" if stream.read(1024) == contents else "unavailable"


def control_health(data_dir: str, path: Path, state: StateDict) -> Health:
    try:
        if state["engine"] == "direct":
            return _direct_health(data_dir, path, state), []
        if state["engine"] == "playwright" and not state.get("legacy_controller"):
            request = _encode_controller_command("probe", {"health": True}, state["token"])
            response = _query(state["port"], request, state=state, path=path)
            health = response.get("health")
            if response.get("status") == "ok" and health in ("ready", "starting", "blocked", "closing"):
                failures = []
                for item in response.get("startup_failures", []):
                    if (
                        not isinstance(item, dict)
                        or type(item.get("index")) is not int
                        or item.get("category")
                        not in ("ACCESS_RESTRICTED", "timeout", "navigation_failed", "occupied")
                    ):
                        return "unavailable", []
                    failures.append({"index": item["index"], "category": item["category"]})
                return health, failures
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        pass
    return "unavailable", []
