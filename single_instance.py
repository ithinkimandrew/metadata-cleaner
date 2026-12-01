"""Single-instance aggregator over a loopback TCP socket.

Windows Explorer launches one process per selected file (MultiSelectModel =
Player). The first process binds ``127.0.0.1:<port>`` and becomes the primary;
every sibling connects, receives a hello line, sends one newline-terminated
UTF-8 JSON message, waits for ``ok`` and exits immediately.

No lockfile or temp file is used: the OS releases the port when the primary
exits, so nothing can be left behind. A handshake (app id + per-user tag)
guards against talking to an unrelated program that happens to own the port;
in that case the next port in a small range is tried.

Kept dependency-free (stdlib only, no tkinter import) so siblings start and
exit as fast as possible.
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import socket
import threading
import time

APP_ID = "metadata-clearer"
PROTO = 1
HOST = "127.0.0.1"
BASE_PORT = 47831
PORT_RANGE = 4
MAX_MSG = 8 * 1024 * 1024


def _user_tag() -> str:
    who = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}"
    return hashlib.sha256(who.encode("utf-8", "replace")).hexdigest()[:16]


def _hello() -> bytes:
    return json.dumps({"app": APP_ID, "v": PROTO, "user": _user_tag()}).encode("utf-8") + b"\n"


def _readline(sock: socket.socket, limit: int = MAX_MSG) -> bytes:
    buf = bytearray()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        buf += chunk
        nl = buf.find(b"\n")
        if nl >= 0:
            return bytes(buf[:nl])
        if len(buf) > limit:
            raise ValueError("message too large")
    return bytes(buf)


def _try_bind(port: int) -> socket.socket | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if excl is not None:
            s.setsockopt(socket.SOL_SOCKET, excl, 1)
        s.bind((HOST, port))
        s.listen(128)
        s.settimeout(0.25)
        return s
    except OSError:
        s.close()
        return None


def _try_send(port: int, msg: dict):
    """True = delivered, False = a *foreign* program answered (definitive),
    None = transient (refused / timeout / reset / EOF / not acked) -> retry."""
    try:
        with socket.create_connection((HOST, port), timeout=0.5) as s:
            s.settimeout(2.0)
            raw = _readline(s, 4096).strip()
            if not raw:
                return None  # EOF before hello: primary busy or exiting
            try:
                hello = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return False  # spoke, but not our protocol
            if not isinstance(hello, dict) or hello.get("app") != APP_ID or hello.get("user") != _user_tag():
                return False
            s.sendall(json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n")
            return True if _readline(s, 64).strip() == b"ok" else None
    except (OSError, ValueError):
        return None


class InstanceServer:
    """Primary-side listener. Messages are delivered to ``handler(msg)`` on a
    background thread; messages received before a handler is set are queued."""

    def __init__(self, sock: socket.socket | None, port: int | None):
        self._sock = sock
        self.port = port
        self._handler = None
        self._backlog: list[dict] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        atexit.register(self.close)

    def start(self) -> "InstanceServer":
        if self._sock is not None and self._thread is None:
            self._thread = threading.Thread(target=self._serve, name="ipc-server", daemon=True)
            self._thread.start()
        return self

    def set_handler(self, handler) -> None:
        with self._lock:
            self._handler = handler
            backlog, self._backlog = self._backlog, []
        for msg in backlog:
            handler(msg)

    def _dispatch(self, msg: dict) -> None:
        with self._lock:
            handler = self._handler
            if handler is None:
                self._backlog.append(msg)
                return
        try:
            handler(msg)
        except Exception:
            pass

    def _serve(self) -> None:
        sock = self._sock
        while not self._stop.is_set():
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                with conn:
                    conn.settimeout(2.0)
                    conn.sendall(_hello())
                    msg = json.loads(_readline(conn).decode("utf-8"))
                    if isinstance(msg, dict):
                        conn.sendall(b"ok\n")
                        self._dispatch(msg)
            except (OSError, ValueError):
                continue

    def close(self) -> None:
        self._stop.set()
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def acquire_or_forward(msg: dict, timeout: float = 3.0) -> tuple[InstanceServer | None, bool]:
    """Become the primary or forward ``msg`` to the existing one.

    Returns ``(server, False)`` when this process is the primary (server is
    already listening; a sockless server is returned if no port could be
    used, so the app still works standalone) or ``(None, True)`` when the
    message was delivered to a running primary.
    """
    for i in range(PORT_RANGE):
        port = BASE_PORT + i
        deadline = time.monotonic() + timeout
        while True:
            sock = _try_bind(port)
            if sock is not None:
                return InstanceServer(sock, port).start(), False
            res = _try_send(port, msg)
            if res is True:
                return None, True
            if res is False:
                break  # a foreign program owns this port: try the next one
            # transient (refused/timeout/reset/EOF): primary is starting, busy
            # or exiting -> retry the same port until the deadline
            if time.monotonic() > deadline:
                break
            time.sleep(0.015)
    return InstanceServer(None, None), False
