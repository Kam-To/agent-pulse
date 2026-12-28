import json
import os
import re
import time
from collections import deque
from contextlib import ExitStack
from pathlib import Path

from .common import Session, database, message, root, signature, stamp, tail, text_blocks


TURN_STATES = {"inProgress": "running", "in_progress": "running", "completed": "completed",
               "failed": "failed", "interrupted": "interrupted"}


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
                    s.state = TURN_STATES.get(last[1], "unknown")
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


def indexed_state(s, turn_id):
    """Only report an older turn's own terminal status, never the current one's."""
    history = latest(root("CODEX_HOME", "~/.codex"), "thread_history")
    if history:
        with database(history) as db:
            row = db.execute("SELECT status FROM thread_turns WHERE thread_id=? AND turn_id=?",
                             (s.id, turn_id)).fetchone()
            if row and TURN_STATES.get(row[0]) in {"failed", "interrupted", "completed"}:
                return TURN_STATES[row[0]]
    return "unknown"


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


def log_rows(stream, offset, turn_id=None):
    """Seek to the last delivered record and ignore an unfinished final line."""
    stream.seek(offset)
    while True:
        pos = stream.tell()
        line = stream.readline()
        if not line.endswith(b"\n"):
            return
        try:
            obj = json.loads(line)
        except (UnicodeError, ValueError):
            continue
        if not isinstance(obj, dict) or obj.get("type") != "event_msg":
            continue
        payload = obj.get("payload") or {}
        if turn_id is not None and payload.get("turn_id") != turn_id:
            continue
        kind = payload.get("type")
        if kind == "task_started" and turn_id is not None:
            yield "start", pos, None
            continue
        if kind == "item_completed":
            msg = visible(payload.get("item") or {}, payload.get("completed_at_ms") or obj.get("timestamp"))
            source = "log"
        elif kind in ("user_message", "agent_message") and payload.get("message"):
            role = "user" if kind == "user_message" else "assistant"
            msg = message(role, payload["message"], obj.get("timestamp"))
            source = "legacy"
        else:
            continue
        if msg:
            msg["turn_id"] = payload.get("turn_id")
            yield source, pos, msg


def recent_log(path, limit, turn_id):
    # Preserve the old tail optimization. Only expand for sparse or older results.
    with path.open("rb") as stream:
        end = os.fstat(stream.fileno()).st_size
        size = 512 * 1024
        while True:
            offset = max(0, end - size)
            if offset:
                stream.seek(offset - 1)
                stream.readline()
                offset = stream.tell()
            items, legacy = deque(maxlen=limit), deque(maxlen=limit)
            found_start = False
            for row in log_rows(stream, offset, turn_id):
                if row[0] == "start":
                    found_start = True
                else:
                    (items if row[0] == "log" else legacy).append(row)
            if found_start or len(items) >= limit or size >= end:
                return items or legacy
            size *= 4


def history_rows(s, limit, turn_id, position, forward):
    history = latest(root("CODEX_HOME", "~/.codex"), "thread_history")
    if not history:
        return
    with database(history) as db:
        columns = {r[1] for r in db.execute("PRAGMA table_info(thread_items)")}
        if turn_id is not None and "turn_id" not in columns:
            return
        turn = "turn_id" if "turn_id" in columns else "NULL"
        query = f"""SELECT rollout_ordinal, {turn}, item_json, created_at_ms FROM thread_items
                    WHERE thread_id=? AND item_type IN ('userMessage','agentMessage')"""
        params = [s.id]
        if turn_id is not None:
            query += " AND turn_id=?"
            params.append(turn_id)
        if forward:
            query += " AND rollout_ordinal>=? ORDER BY rollout_ordinal"
            params.append(position)
        else:
            query += " ORDER BY rollout_ordinal DESC LIMIT ?"
            params.append(limit)
        rows = db.execute(query, params)
        ordered = rows if forward else reversed(rows.fetchall())
        for ordinal, tid, text, ts in ordered:
            msg = visible(json.loads(text), ts)
            if msg:
                yield "db", ordinal, dict(msg, turn_id=tid)


def transcript(s, limit, turn_id, source, position, forward):
    if s.path and s.path.is_file() and source != "db":
        if not forward:
            rows = recent_log(s.path, limit, turn_id)
            if rows:
                yield from rows
                return
        else:
            # Avoid duplicates on clients that emit both legacy and item events.
            with s.path.open("rb") as stream:
                selected = source
                if selected is None:
                    selected = next((kind for kind, _, _ in log_rows(stream, 0) if kind == "log"), "legacy")
                found = False
                if position > os.fstat(stream.fileno()).st_size:
                    raise ValueError("读取游标已超出会话日志范围")
                for row in log_rows(stream, position):
                    if selected == "legacy" and row[0] == "log":
                        raise ValueError("会话日志来源已变化，请核对后重新读取")
                    if row[0] == selected:
                        yield row
                        found = True
                if found or source in ("log", "legacy"):
                    return
    yield from history_rows(s, limit, turn_id, position, forward)


def read(s, limit, *, turn_id=None):
    return [msg for _, _, msg in transcript(s, limit, turn_id, None, 0, False)]
