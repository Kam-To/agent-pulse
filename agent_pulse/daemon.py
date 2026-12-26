"""Share one read-only catalog between local subscribers. No transcript cache."""
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

from . import runtime
from .common import Session, iso


class Observer:
    def __init__(self, catalog, interval):
        self.catalog = catalog
        self.interval = interval
        self.condition = threading.Condition()
        self.done = threading.Event()
        self.version = 0
        self.data = b""
        self.status = {}

    def refresh(self):
        rows = self.catalog.scan()
        status = dict(status="running", pid=os.getpid(), sessions=len(rows),
                      errors=sorted(self.catalog.error), interval=self.interval,
                      updated_at=iso(time.time()))
        # Do not broadcast transcript paths, full titles or message bodies.
        snapshot = [dict(asdict(s), title=s.public()["title"], path=None) for s in rows]
        data = json.dumps(dict(**status, rows=snapshot), ensure_ascii=False).encode() + b"\n"
        with self.condition:
            self.status = status
            self.data = data
            self.version += 1
            self.condition.notify_all()

    def client(self, conn):
        with conn:
            conn.settimeout(3)
            try:
                with conn.makefile("rb") as stream:
                    op = stream.readline(32)
                if op in (b"status\n", b"stop\n"):
                    conn.sendall(json.dumps(self.status).encode() + b"\n")
                    if op == b"stop\n":
                        self.done.set()
                    return
                if op not in (b"watch\n", b"list\n"):
                    return
                last = -1
                while not self.done.is_set():
                    with self.condition:
                        self.condition.wait_for(lambda: self.done.is_set() or self.version != last)
                        if self.done.is_set():
                            return
                        last, data = self.version, self.data
                    conn.sendall(data)
                    if op == b"list\n":
                        return
            except OSError:
                return

    def serve(self):
        with runtime.listener() as server:
            server.settimeout(0.2)
            next_scan = 0
            try:
                while not self.done.is_set():
                    if time.monotonic() >= next_scan:
                        self.refresh()
                        next_scan = time.monotonic() + self.interval
                    try:
                        conn, _ = server.accept()
                    except socket.timeout:
                        continue
                    threading.Thread(target=self.client, args=(conn,), daemon=True).start()
            finally:
                self.done.set()
                with self.condition:
                    self.condition.notify_all()


def control(op):
    try:
        with runtime.connect() as sock:
            sock.sendall((op + "\n").encode())
            with sock.makefile("rb") as stream:
                return json.loads(stream.readline())
    except (FileNotFoundError, ConnectionRefusedError):
        return {"status": "stopped"}


def manage(args, catalog):
    if args.action == "run":
        observer = Observer(catalog, args.interval)
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: observer.done.set())
        observer.serve()
        return {"status": "stopped"}
    status = control("status")
    if args.action == "status":
        return status
    if args.action == "stop":
        if status["status"] == "stopped":
            return status
        control("stop")
        for _ in range(100):
            if not Path(runtime.endpoint()).exists():
                return {"status": "stopped"}
            time.sleep(0.05)
        raise RuntimeError("观测服务尚未退出")
    if status["status"] == "running":
        return status
    child = subprocess.Popen([sys.executable, "-B", "-m", "agent_pulse", "daemon", "run",
                              "--interval", str(args.interval)], cwd=Path(__file__).resolve().parents[1],
                             start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        time.sleep(0.05)
        status = control("status")
        if status["status"] == "running":
            return status
        if child.poll() is not None:
            break
    raise RuntimeError("未确认启动，请用 agpulse daemon run 查看前台错误")


def snapshots(args, fits):
    if args.include_children or args.files_only:
        raise ValueError("--daemon 使用默认的主会话快照，不能与 --files-only 或 --include-children 合用")
    try:
        with runtime.connect() as sock:
            follow = args.cmd == "watch" and not args.once
            sock.sendall(b"watch\n" if follow else b"list\n")
            with sock.makefile("rb") as stream:
                for line in stream:
                    obj = json.loads(line)
                    args.interval = obj["interval"]
                    sock.settimeout(args.interval + 15)
                    rows = [Session(**s) for s in obj["rows"]
                            if (not args.agent or args.agent == s["agent"]) and fits(s["cwd"], args.workspace)]
                    yield rows, set(obj["errors"])
                    if not follow:
                        return
    except (FileNotFoundError, ConnectionRefusedError):
        raise RuntimeError("观测服务未启动，请先运行 agpulse daemon start") from None
