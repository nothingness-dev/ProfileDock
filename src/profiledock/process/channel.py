"""One pinned TLS connection per local controller operation."""

from __future__ import annotations

import hashlib
import math
import os
import socket
import ssl
import struct
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..data_root import _is_link
from .state import StateDict, _read_state, _valid_process_create_time

MAX_SECONDS = 3600
_deadline: ContextVar[float | None] = ContextVar("controller_deadline", default=None)


@contextmanager
def operation(timeout: float) -> Iterator[float]:
    """Carry a single caller deadline across nested launch and command adapters."""
    end = operation_end(timeout)
    marker = _deadline.set(end)
    try:
        yield end
    finally:
        _deadline.reset(marker)


def operation_end(timeout: float) -> float:
    end = deadline_after(timeout)
    parent = _deadline.get()
    return min(end, parent) if parent is not None else end


_cancel: ContextVar[Callable[[], bool] | None] = ContextVar("controller_cancel", default=None)


@contextmanager
def cancellation(check: Callable[[], bool]) -> Iterator[None]:
    marker = _cancel.set(check)
    try:
        yield
    finally:
        _cancel.reset(marker)


def check_cancelled() -> None:
    check = _cancel.get()
    if check and check():
        raise ConnectionAbortedError("Request withdrawn")


def receive(conn: socket.socket, deadline: float) -> bytes:
    while True:
        check_cancelled()
        left = remaining(deadline)
        conn.settimeout(min(0.1, left) if _cancel.get() else left)
        try:
            return conn.recv(65536)
        except TimeoutError:
            if not _cancel.get():
                raise


def location(path: Path) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(str(path.resolve())))).hexdigest()


def deadline_after(timeout: float) -> float:
    if type(timeout) not in (int, float) or not 0 < timeout <= MAX_SECONDS:
        raise ValueError("Invalid controller timeout")
    return time.monotonic() + timeout


def remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if not math.isfinite(left) or left <= 0:
        raise TimeoutError("Controller deadline expired")
    return left


def server_context() -> tuple[ssl.SSLContext, str]:
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "ProfileDock")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.num_tickets = 0
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "identity.pem"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(cert.public_bytes(serialization.Encoding.PEM))
            stream.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
        ctx.load_cert_chain(path)
    return ctx, cert.fingerprint(hashes.SHA256()).hex()


def current(path: Path, state: StateDict) -> bool:
    return not _is_link(path) and not _is_link(path.parent) and _read_state(path) == state


def connect(state: StateDict, deadline: float, path: Path | None = None) -> ssl.SSLSocket:
    from profiledock.process_manager import _is_matching_process

    check_cancelled()
    stamp = state.get("controller_create_time")
    pin = state.get("controller_cert")
    if (
        state.get("legacy_controller")
        or (path is not None and location(path) != state.get("controller_location"))
        or not isinstance(pin, str)
        or len(pin) != 64
        or not _valid_process_create_time(stamp)
        or not _is_matching_process(state.get("controller_pid", 0), stamp, require_verification=True)
    ):
        raise OSError("Unverified controller. Quit the browser and relaunch the profile.")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    # Trust only the leaf pinned in private runtime state, never public CAs.
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection(("127.0.0.1", state["port"]), timeout=remaining(deadline)) as raw:
        # The deadline and request are separate TLS records. Avoid waiting for a delayed ACK.
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        raw.settimeout(remaining(deadline))
        conn = ctx.wrap_socket(raw)
    try:
        if hashlib.sha256(conn.getpeercert(binary_form=True) or b"").hexdigest() != pin or (
            path is not None and not current(path, state)
        ):
            raise OSError("Controller session changed")
        conn.settimeout(remaining(deadline))
        conn.sendall(struct.pack("!d", deadline))
        return conn
    except BaseException:
        conn.close()
        raise


def accept(raw: socket.socket, ctx: ssl.SSLContext) -> tuple[ssl.SSLSocket, float]:
    limit = deadline_after(30)
    raw.settimeout(remaining(limit))
    conn = ctx.wrap_socket(raw, server_side=True)
    try:
        header = bytearray()
        while len(header) < 8:
            conn.settimeout(remaining(limit))
            chunk = conn.recv(8 - len(header))
            if not chunk:
                raise OSError("Missing operation deadline")
            header.extend(chunk)
        deadline = float(struct.unpack("!d", header)[0])
        if remaining(deadline) > MAX_SECONDS:
            raise OSError("Invalid operation deadline")
        return conn, deadline
    except BaseException:
        conn.close()
        raise


def withdrawn(conn: socket.socket) -> bool:
    """One request per connection. EOF or further data invalidates queued work."""
    try:
        conn.setblocking(False)
        conn.recv(1)
    except (ssl.SSLWantReadError, BlockingIOError):
        return False
    except OSError:
        return True
    return True
