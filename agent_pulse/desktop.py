"""Optional local Codex window transport. No window creation or hidden input."""
import json
import os
import socket
import struct
import time
import uuid
from contextlib import contextmanager

from .common import root

MAX_FRAME = 4 * 1024 * 1024


class Window:
    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.client = "initializing-client"
        rid = self.request("initialize", 0, {"clientType": "agpulse"})
        reply = self.response({rid})
        self.client = (reply.get("result") or {}).get("clientId")
        if reply.get("resultType") != "success" or not self.client:
            raise ConnectionError("无法初始化 Codex 窗口连接")

    def timeout(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        self.sock.settimeout(left)

    def write(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        if len(data) > MAX_FRAME:
            raise ValueError("IPC 消息过长")
        self.timeout()
        self.sock.sendall(struct.pack("<I", len(data)) + data)

    def read(self, size):
        buf = bytearray()
        while len(buf) < size:
            self.timeout()
            block = self.sock.recv(size - len(buf))
            if not block:
                raise ConnectionError("Codex 窗口连接已关闭")
            buf.extend(block)
        return buf

    def request(self, method, version, params, **extra):
        rid = str(uuid.uuid4())
        self.write(dict(type="request", requestId=rid, sourceClientId=self.client,
                        version=version, method=method, params=params, **extra))
        return rid

    def response(self, pending):
        while True:
            size, = struct.unpack("<I", self.read(4))
            if size > MAX_FRAME:
                raise ConnectionError("Codex IPC 响应过长")
            reply = json.loads(self.read(size))
            rid = reply.get("requestId")
            if reply.get("type") == "client-discovery-request":
                self.write(dict(type="client-discovery-response", requestId=rid,
                                response={"canHandle": False}))
            elif reply.get("type") == "response" and rid in pending:
                return reply

    def owners(self, ids):
        pending = {self.request("thread-owner-discovery", 1,
                                dict(hostId="local", conversationId=sid)): sid for sid in ids}
        while pending:
            reply = self.response(pending)
            sid = pending.pop(reply["requestId"])
            owner = reply.get("handledByClientId")
            if reply.get("resultType") == "success" and isinstance(owner, str) and owner:
                yield sid, owner
            else:
                yield sid, None

    def start(self, sid, owner, message_id, text):
        request = dict(threadId=sid, clientUserMessageId=message_id,
                       input=[dict(type="text", text=text, text_elements=[])])
        rid = self.request("thread-follower-start-turn", 2,
                           dict(conversationId=sid, turnStart=dict(request=request, context={})),
                           targetClientId=owner, timeoutMs=max(1, int(1000*(self.deadline-time.monotonic()))))
        reply = self.response({rid})
        if reply.get("resultType") != "success" or reply.get("handledByClientId") != owner:
            raise ConnectionError("原窗口未确认启动")
        return reply["result"]["result"]["turn"]["id"]


@contextmanager
def connect(timeout=1.5):
    path = root("CODEX_HOME", "~/.codex") / "ipc/ipc.sock"
    if not path.is_socket():
        yield None
        return
    if path.stat().st_uid != os.getuid():
        raise PermissionError("Codex IPC 不属于当前用户")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(timeout)
        sock.connect(str(path))
        yield Window(sock, time.monotonic()+timeout)


def desktop_writers(ids):
    """macOS desktop builds can hold a thread without advertising a window.

    The current user's open writer file and the bundled executable path
    are observational evidence only. Never send to a process or reuse its PID.
    """
    import subprocess
    import sys
    if sys.platform != "darwin":
        return set()
    folder = root("CODEX_HOME", "~/.codex") / "thread-writer-locks"
    files = {}
    for sid in ids:
        path = folder / (sid + ".lock")
        if path.parent == folder and path.is_file() and not path.is_symlink():
            files[str(path)] = sid
    if not files:
        return set()

    def output(cmd):
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=1, text=True, errors="replace").stdout.splitlines()

    owners = {}
    try:
        pid = uid = name = ""
        for line in output(["/usr/sbin/lsof", "-nP", "-Fpcufn", *files]):
            field, value = line[:1], line[1:]
            if field == "p":
                pid, uid, name = value, "", ""
            elif field == "c":
                name = value
            elif field == "u":
                uid = value
            elif (field == "n" and value in files and name == "codex"
                  and uid == str(os.getuid()) and pid.isdecimal()):
                owners.setdefault(pid, set()).add(files[value])
        if not owners:
            return set()
        found = set()
        for line in output(["/bin/ps", "-p", ",".join(owners), "-o", "pid=,comm="]):
            parts = line.split(None, 1)
            if len(parts) == 2 and parts[1].endswith((
                "/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
                "/Codex.app/Contents/Resources/codex",
            )):
                found.update(owners.get(parts[0], ()))
        return found
    except (OSError, subprocess.TimeoutExpired):
        return set()
