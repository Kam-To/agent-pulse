"""Own the actual CLI process and interrupt only that process, never a stored PID."""
import json
import os
import selectors
import signal
import subprocess
import time
from contextlib import ExitStack

from . import runtime


def identity(agent, obj):
    if agent == "codex" and obj.get("type") == "thread.started":
        return obj.get("thread_id")
    if agent == "agy" and obj.get("event") == "init":
        return obj.get("conversation_id")
    if agent == "dsh" and obj.get("type") == "session":
        return obj.get("sessionId")


def cancel(child):
    if child.poll() is None:
        child.send_signal(signal.SIGINT)
        try:
            child.wait(timeout=4)
        except subprocess.TimeoutExpired:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def run(cmd, *, agent, sid, cwd, input, timeout):
    """Bind before resuming, or as soon as a create stream announces its new ID."""
    with ExitStack() as stack:
        sel = stack.enter_context(selectors.DefaultSelector())

        def bind(session_id):
            server = stack.enter_context(runtime.listener(f"{agent}:{session_id}"))
            sel.register(server, selectors.EVENT_READ, "stop")

        if sid:
            bind(sid)
        child = stack.enter_context(subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True))
        stack.callback(cancel, child)
        deadline = time.monotonic() + timeout
        sel.register(child.stdout, selectors.EVENT_READ, "out")
        if input is not None:
            pending = memoryview(input.encode())
            sel.register(child.stdin, selectors.EVENT_WRITE, "in")
        buf = bytearray()
        result = subprocess.CompletedProcess(cmd, None, "", "")
        result.sid = sid
        result.stopped = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            for key, _ in sel.select(remaining):
                if key.data == "stop":
                    client, _ = key.fileobj.accept()
                    with client:
                        client.settimeout(1)
                        try:
                            if client.recv(16) == b"stop\n" and child.poll() is None:
                                cancel(child)
                                result.stopped = True
                                result.returncode = child.returncode
                                client.sendall(b"stopped\n")
                                return result
                        except OSError:
                            pass
                elif key.data == "in":
                    try:
                        pending = pending[os.write(key.fd, pending[:4096]):]
                    except BrokenPipeError:
                        pending = b""
                    if not pending:
                        sel.unregister(child.stdin)
                        child.stdin.close()
                else:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        result.returncode = child.wait(timeout=max(0, deadline - time.monotonic()))
                        result.stdout = buf.decode("utf-8", errors="replace")
                        return result
                    buf.extend(chunk)
                    if not result.sid and b"\n" in chunk:
                        for line in buf.splitlines(keepends=True):
                            if not line.endswith(b"\n"):
                                continue
                            try:
                                evt = json.loads(line)
                            except ValueError:
                                continue
                            result.sid = identity(agent, evt)
                            if result.sid:
                                bind(result.sid)
                                break


def stop(key):
    try:
        with runtime.connect(key, timeout=9) as sock:
            sock.sendall(b"stop\n")
            return sock.recv(32) == b"stopped\n"
    except (FileNotFoundError, ConnectionRefusedError):
        return False
