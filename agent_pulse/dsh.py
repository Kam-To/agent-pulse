import fcntl
import re
from dataclasses import replace
import subprocess
import time
from collections import deque

from .common import Session, message, records, root, signature, stamp, text_blocks, warn

try:
    from compression import zstd
except ImportError:
    zstd = None


def events(path):
    if path.suffix != ".zstd":
        with path.open("rb") as stream:
            yield from records(stream)
    elif zstd:
        try:
            with zstd.open(path, "rb") as stream:
                yield from records(stream)
        except zstd.ZstdError as exc:
            raise ValueError("invalid zstd data") from exc
    else:
        try:
            with subprocess.Popen(["zstd", "-qdc", "--", str(path)], stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL) as proc:
                yield from records(proc.stdout)
                if proc.wait():
                    raise ValueError("zstd failed")
        except FileNotFoundError as exc:
            raise RuntimeError("读取 dsh 需要 Python 3.14+ 或 zstd 命令") from exc


def visible(obj, turn):
    kind = obj.get("type")
    if kind not in ("user/message", "assistant/message"):
        return None
    data = obj.get("data") or {}
    msg = data.get("message", data)
    role = kind.split("/")[0]
    if role == "user" and (msg.get("source") or {}).get("kind") != "user":
        return None
    body = text_blocks(msg.get("content")).strip()
    tid = data.get("turn", turn)
    if body:
        return dict(message(role, body, obj.get("time")), turn_id=str(tid) if tid is not None else None)


def transcript(s):
    turn = None
    seen_session = False
    for pos, obj in enumerate(events(s.path)):
        kind, data = obj.get("type"), obj.get("data") or {}
        if kind == "session":
            if str(obj.get("id")) != s.id:
                raise ValueError("dsh 会话已变化")
            seen_session = True
        elif kind == "turn/start":
            turn = data.get("turn", obj.get("seq"))
        elif kind == "turn/end":
            turn = None
        elif seen_session:
            msg = visible(obj, turn)
            if msg:
                yield "dsh", pos, msg


def parse(path, limit=0):
    s = None
    messages = deque(maxlen=limit)
    for obj in events(path):
        kind = obj.get("type")
        data = obj.get("data") or {}
        if kind == "session" and obj.get("id"):
            s = Session("dsh", str(obj["id"]), "", obj.get("cwd") or "", stamp(obj.get("createdAt")),
                        path=path, child=bool(obj.get("delegationDepth")))
            continue
        if not s:
            continue
        s.updated = max(s.updated, stamp(obj.get("time")))
        if kind == "turn/start":
            s.state, s.turn = "running", str(data.get("turn", obj.get("seq")))
        elif kind == "turn/end":
            reason = data.get("reason") or {}
            if isinstance(reason, dict):
                reason = reason.get("kind")
            s.state = {"completed": "completed", "error": "failed", "failed": "failed",
                       "aborted": "interrupted", "interrupted": "interrupted",
                       "cancelled": "interrupted"}.get(reason, "unknown")
            s.turn = str(data.get("turn", s.turn))
        elif kind == "session/title" and data.get("title"):
            s.title = data["title"]
        elif kind in ("user/message", "assistant/message"):
            if not limit and (kind == "assistant/message" or s.title):
                continue
            row = visible(obj, s.turn or None)
            if row:
                if not s.title and row["role"] == "user":
                    s.title = row["text"][:120]
                if limit:
                    messages.append(row)
    if s is None:
        raise ValueError("missing session header")
    return s, list(messages)


def abandoned(path):
    # dsh owns an exclusive flock throughout the write handle's lifetime.
    # A cancelled headless process can leave turn/start without turn/end.
    try:
        with path.with_name("session.lock").open("rb") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(handle, fcntl.LOCK_UN)
            return True
    except OSError:
        return False


class Index:
    def __init__(self):
        self.cache = {}

    def scan(self, children=False):
        home = root("DSH_HOME", "~/.dsh") / "sessions"
        # Keep only the newest generation per session directory.
        chosen = {}
        for p in home.glob("*/*/session*.jsonl*"):
            m = re.fullmatch(r"session(?:\.v(\d+))?\.jsonl(?:\.zstd)?", p.name)
            if m and p.resolve().is_relative_to(home) and p.is_file():
                rank = (int(m[1] or 0), p.stat().st_mtime_ns)
                if p.parent not in chosen or rank > chosen[p.parent][0]:
                    chosen[p.parent] = (rank, p)
        rows = []
        for _, path in chosen.values():
            sig = signature(path)
            s = self.cache.get(path)
            if not s or s.revision != sig:
                try:
                    fresh, _ = parse(path)
                    fresh.revision = sig
                    self.cache[path] = s = fresh
                except (OSError, ValueError, EOFError):
                    warn("dsh 日志暂不可读，下一轮重试")
            if s and (children or not s.child):
                if s.state == "running" and abandoned(path):
                    s = replace(s, state="interrupted")
                elif s.state == "running" and time.time() - s.updated > 1800:
                    s = replace(s, state="unknown")
                rows.append(s)
        self.cache = {s.path: self.cache[s.path] for s in rows}
        return rows


def read(s, limit):
    return parse(s.path, limit)[1]
