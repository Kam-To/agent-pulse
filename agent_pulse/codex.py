import json
import re
import time
from collections import deque
from contextlib import ExitStack
from pathlib import Path

from .common import Session, database, message, root, signature, stamp, tail, text_blocks


def latest(home, prefix):
    files = [(int(m[1]), p) for p in home.glob(prefix + "_*.sqlite")
             if (m := re.fullmatch(prefix + r"_(\d+)\.sqlite", p.name))]
    return max(files)[1] if files else None


def turn_state(path):
    state = turn = ""
    for obj in tail(path, 2 * 1024 * 1024):
        if obj.get("type") != "event_msg":
            continue
        p = obj.get("payload") or {}
        kind = p.get("type")
        if kind in ("task_started", "task_complete", "turn_aborted", "turn_failed"):
            state = {"task_started": "running", "task_complete": "completed",
                     "turn_aborted": "interrupted", "turn_failed": "failed"}[kind]
            turn = p.get("turn_id") or turn
        elif kind == "item_completed" and p.get("turn_id") and p["turn_id"] != turn:
            state, turn = "running", p["turn_id"]
    return state, turn


class Index:
    def __init__(self):
        self.cache = {}

    def scan(self, children=False, *, thread_id=None):
        home = root("CODEX_HOME", "~/.codex")
        db = latest(home, "state")
        if not db:
            return []
        history = latest(home, "thread_history")
        cache = {}
        sessions = []
        with ExitStack() as stack:
            conn = stack.enter_context(database(db))
            hist = stack.enter_context(database(history)) if history else None
            cols = {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
            wanted = ["id", "name", "title", "cwd", "originator", "source", "agent_role", "agent_nickname",
                      "attached_thread_parent_id", "updated_at_ms", "updated_at", "rollout_path"]
            fields = ",".join(k for k in wanted if k in cols)
            sql = f"SELECT {fields} FROM threads WHERE archived=0"
            if not children:
                sql += """ AND source NOT LIKE '%subagent%'"""
                for name in ["agent_role", "agent_nickname", "attached_thread_parent_id"]:
                    if name in cols:
                        sql += f" AND COALESCE({name},'')=''"
            params = ()
            if thread_id is not None:
                sql += " AND id=?"
                params = (thread_id,)
            for row in conn.execute(sql, params):
                row = dict(row)
                sid = row["id"]
                child = bool("subagent" in (row.get("source") or "") or row.get("agent_role")
                             or row.get("agent_nickname") or row.get("attached_thread_parent_id"))
                s = Session("codex", sid, (row.get("name") or row.get("title") or "")[:160],
                            row["cwd"], stamp(row.get("updated_at_ms") or row["updated_at"]), child=child,
                            originator=row.get("originator") or "")
                last = hist.execute("""SELECT turn_id,status FROM thread_turns WHERE thread_id=?
                    ORDER BY rollout_ordinal DESC LIMIT 1""", (sid,)).fetchone() if hist else None
                if last:
                    s.turn = last[0]
                    s.state = {"inProgress": "running", "in_progress": "running", "completed": "completed",
                               "failed": "failed", "interrupted": "interrupted"}.get(last[1], "unknown")
                path = Path(row.get("rollout_path") or "").resolve()
                if path.suffix == ".jsonl" and path.is_relative_to(home / "sessions") and path.is_file():
                    sig = signature(path)
                    if sig:
                        s.path, s.revision = path, sig
                        s.updated = max(s.updated, sig[2] / 1e9)
                        if self.cache.get(path, (None,))[0] == sig:
                            cache[path] = self.cache[path]
                        else:
                            cache[path] = (sig, turn_state(path))
                        state, turn = cache[path][1]
                        if state:
                            s.state, s.turn = state, turn
                if s.state == "running" and time.time() - s.updated > 1800:
                    s.state = "unknown"
                sessions.append(s)
        self.cache = cache
        return sessions


def visible(item, timestamp):
    kind = str(item.get("type", "")).lower()
    if kind not in ("usermessage", "agentmessage"):
        return None
    text = item.get("text") or text_blocks(item.get("content"))
    if not text or not text.strip():
        return None
    role = "user" if kind == "usermessage" else "assistant"
    result = message(role, text, timestamp)
    if role == "assistant" and item.get("phase"):
        result["phase"] = item["phase"]
    return result


def log_messages(path, limit, turn_id=None):
    # Expand the tail only if the last page contains too few visible messages.
    size = 512 * 1024
    while True:
        result = deque(maxlen=limit)
        legacy = deque(maxlen=limit)
        found_start = False
        for obj in tail(path, size):
            if obj.get("type") != "event_msg":
                continue
            p = obj.get("payload") or {}
            if turn_id is not None:
                if p.get("turn_id") != turn_id:
                    continue
                if p.get("type") == "task_started":
                    found_start = True
            if p.get("type") == "item_completed":
                msg = visible(p.get("item") or {}, p.get("completed_at_ms") or obj.get("timestamp"))
                if msg:
                    result.append(msg)
            elif p.get("type") in ("user_message", "agent_message") and p.get("message"):
                role = "user" if p["type"] == "user_message" else "assistant"
                legacy.append(message(role, p["message"], obj.get("timestamp")))
        if found_start or len(result) >= limit or size >= path.stat().st_size:
            return list(result or legacy)
        size *= 4


def read(s, limit, *, turn_id=None):
    if s.path and s.path.is_file():
        rows = log_messages(s.path, limit, turn_id)
        if rows:
            return rows
    history = latest(root("CODEX_HOME", "~/.codex"), "thread_history")
    if not history:
        return []
    with database(history) as db:
        query = """SELECT item_json,created_at_ms FROM thread_items
            WHERE thread_id=? AND item_type IN ('userMessage','agentMessage')
            """
        params = [s.id]
        if turn_id is not None:
            query += " AND turn_id=?"
            params.append(turn_id)
        rows = db.execute(query + " ORDER BY rollout_ordinal DESC LIMIT ?", (*params, limit))
        return [m for text, ts in reversed(rows.fetchall()) if (m := visible(json.loads(text), ts))]
