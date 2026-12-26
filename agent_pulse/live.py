"""Local Codex status and targeted interrupt. Never start a server or load a thread."""
from contextlib import contextmanager
import base64
import hashlib
import http.client
import json
import os
import socket
import struct
import time

from . import desktop
from .common import root, warn


class Connection:
    """A short-lived WebSocket over the local Unix domain socket."""

    def __init__(self, sock):
        self.sock = sock
        self.deadline = time.monotonic() + 1.5
        nonce = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(("GET / HTTP/1.1\r\nHost: localhost\r\nConnection: Upgrade\r\n"
                      "Upgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                      f"Sec-WebSocket-Key: {nonce}\r\n\r\n").encode())
        self.http = http.client.HTTPResponse(sock)
        self.http.begin()
        digest = hashlib.sha1((nonce + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        if self.http.status != 101 or self.http.getheader("Sec-WebSocket-Accept") != base64.b64encode(digest).decode():
            raise ConnectionError("upgrade failed")
        self.seq = 0

    def send(self, data, code=1):
        size = len(data)
        mask = os.urandom(4)
        prefix = bytes([128 | code, 128 | (127 if size > 65535 else min(126, size))])
        if size > 65535:
            prefix += struct.pack(">Q", size)
        elif size >= 126:
            prefix += struct.pack(">H", size)
        self.sock.sendall(prefix + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def read(self, n):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(remaining)
        buf = self.http.fp.read(n)
        if len(buf) != n:
            raise ConnectionError
        return buf

    def receive(self):
        data = bytearray()
        while True:
            flags, size = self.read(2)
            if size & 128:
                raise ConnectionError
            if size in (126, 127):
                size = int.from_bytes(self.read(2 if size == 126 else 8), "big")
            if len(data) + size > 4 * 1024 * 1024:
                raise ConnectionError
            payload = self.read(size)
            op = flags & 15
            if op == 9:
                self.send(payload, 10)
            elif op in (0, 1):
                data.extend(payload)
                if flags & 128:
                    return json.loads(data)
            elif op != 10:
                raise ConnectionError

    def rpc(self, method, params):
        self.seq += 1
        self.send(json.dumps(dict(id=self.seq, method=method, params=params)).encode())
        while True:
            response = self.receive()
            if response.get("id") == self.seq and "method" not in response:
                return response.get("result")


def active_state(status):
    if status.get("type") != "active":
        return None
    flags = status.get("activeFlags") or []
    if "waitingOnApproval" in flags:
        return "waiting_approval"
    if "waitingOnUserInput" in flags:
        return "waiting_input"
    return "running"


@contextmanager
def connection():
    endpoint = root("CODEX_HOME", "~/.codex") / "app-server-control/app-server-control.sock"
    if not endpoint.is_socket():
        yield None
        return
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(1)
        sock.connect(str(endpoint))
        c = Connection(sock)
        try:
            if not c.rpc("initialize", {"clientInfo": {"name": "agpulse", "version": "0.3.0"}}):
                raise ConnectionError
            c.send(b'{"method":"initialized"}')
            yield c
        finally:
            c.http.close()


PROBE_ERRORS = (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError)


def windows(rows):
    by_id = {s.id: s for s in rows if not s.child}
    if not by_id:
        return
    writers = desktop.desktop_writers(by_id)
    for s in by_id.values():
        s.desktop_writer = s.id in writers
        s.window, s.desktop_probe = None, "unavailable"
    try:
        with desktop.connect() as gui:
            if gui:
                for sid, owner in gui.owners(by_id):
                    by_id[sid].window = owner
                    by_id[sid].desktop_probe = "owned" if owner else "unconfirmed"
    except PROBE_ERRORS:
        pass  # Optional, versioned desktop IPC. Missing evidence is not a negative.


def probe(rows):
    by_id = {row.id: row for row in rows}
    for row in rows:
        row.server = "unavailable"
    with connection() as c:
        if c is None or not rows:
            return
        params = {}
        while True:
            page = c.rpc("thread/loaded/list", params)
            for tid in page["data"]:
                if tid not in by_id:
                    continue
                by_id[tid].server = "loaded"
                result = c.rpc("thread/read", dict(threadId=tid, includeTurns=False))
                if result:
                    state = active_state(result["thread"]["status"])
                    if result["thread"]["status"].get("type") == "idle":
                        by_id[tid].server = "idle"
                    if state:
                        by_id[tid].server = state
                        by_id[tid].state = state
            if not page.get("nextCursor"):
                for row in rows:
                    if row.server == "unavailable":
                        row.server = "not_loaded"
                return
            params = dict(cursor=page["nextCursor"])


def interrupt(session):
    # The server checks the expected turn ID. Never substitute a newer turn.
    with connection() as c:
        if c is None:
            return False
        response = c.rpc("thread/read", dict(threadId=session.id, includeTurns=False))
        if not response or not active_state(response["thread"]["status"]):
            return False
        return c.rpc("turn/interrupt", dict(threadId=session.id, turnId=session.turn)) is not None


class Live:
    def __init__(self):
        self.unavailable = False

    def update(self, rows):
        try:
            probe(rows)
            self.unavailable = False
        except PROBE_ERRORS:
            if not self.unavailable:
                warn("Codex 实时状态不可用，已回退到本地日志")
            self.unavailable = True
