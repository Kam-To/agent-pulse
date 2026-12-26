"""Durable send claims. Store routing metadata and digests, never message bodies."""
import hashlib
import json
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager

from . import codex, runtime
from .common import iso, records

PENDING = {"unknown", "queued", "started"}
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def store():
    path = runtime.private_dir() / "deliveries.sqlite3"
    with closing(sqlite3.connect(path, timeout=3)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
            id TEXT PRIMARY KEY, data TEXT NOT NULL)""")
        yield db


def load(db, mid):
    row = db.execute("SELECT data FROM deliveries WHERE id=?", (mid,)).fetchone()
    return json.loads(row[0]) if row else None


def public(data):
    return {k: v for k, v in data.items() if not k.startswith("_")}


def update(mid, **fields):
    with store() as db, db:
        db.execute("BEGIN IMMEDIATE")
        data = load(db, mid)
        if data["status"] in PENDING:
            if data["status"] == "started" and fields.get("status") in {"queued", "unknown"}:
                return data
            data.update(fields)
            db.execute("UPDATE deliveries SET data=? WHERE id=?", (json.dumps(data), mid))
        return data


def observe(data):
    """Find a turn in the original thread, even after another turn started."""
    if data["agent"] != "codex" or data["status"] not in PENDING:
        return data
    rows = codex.Index().scan(thread_id=data["id"])
    if not rows or not rows[0].path or "_offset" not in data:
        return data
    path = rows[0].path
    turn = data.get("turn_id")
    matched = {}
    replies = set()
    with path.open("rb") as stream:
        if data.get("_inode") != path.stat().st_ino or data["_offset"] > path.stat().st_size:
            return data
        stream.seek(data["_offset"])
        for obj in records(stream):
            if obj.get("type") != "event_msg":
                continue
            event = obj.get("payload") or {}
            kind = event.get("type")
            tid = event.get("turn_id")
            if not tid or tid == data["_previous"]:
                continue
            if turn and tid != turn:
                continue
            if kind == "item_completed":
                item = event.get("item") or {}
                msg = codex.visible(item, None)
                if msg and msg["role"] == "assistant" and msg.get("phase") != "commentary":
                    replies.add(tid)
                if msg and msg["role"] == "user" and digest(msg["text"]) == data["_digest"]:
                    if data["route"] == "queue" or turn == tid or item.get("client_id") == data["_client"]:
                        matched.setdefault(tid, "started")
            if kind == "task_complete" and tid not in replies:
                continue
            if tid in matched and kind in ("task_complete", "turn_failed", "turn_aborted"):
                matched[tid] = {"task_complete": "completed", "turn_failed": "failed",
                                "turn_aborted": "interrupted"}[kind]
    if len(matched) != 1:
        return data
    tid, status = next(iter(matched.items()))
    return update(data["message_id"], status=status, turn_id=tid)


def lookup(mid):
    with store() as db:
        data = load(db, mid)
    if not data:
        raise ValueError("未找到投递回执")
    return public(observe(data))


def existing(mid, s, prompt):
    with store() as db:
        data = load(db, mid)
    if data is None:
        return None
    if data["key"] != s.key or data["_request"] != digest(prompt):
        raise ValueError("消息 ID 已用于其他会话或不同内容，未再次投递")
    return dict(public(observe(data)), duplicate=True)


def claim(mid, s, prompt, route):
    data = dict(message_id=mid, agent=s.agent, id=s.id, key=s.key, route=route,
                status="unknown", created_at=iso(time.time()), _request=digest(prompt),
                _digest=digest(prompt.strip()), _previous=s.turn, _client=str(uuid.uuid4()))
    if s.agent == "codex" and s.path:
        info = s.path.stat()
        data.update(_inode=info.st_ino, _offset=info.st_size)
    with store() as db, db:
        result = db.execute("INSERT OR IGNORE INTO deliveries VALUES (?,?)", (mid, json.dumps(data)))
        return data if result.rowcount else None
