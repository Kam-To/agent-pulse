import json
from collections import deque
import re
from urllib.parse import unquote, urlparse

from .common import Session, database, iso, message, records, root, signature, stamp, tail


def workspace(value):
    try:
        uri = json.loads(value or "[]")[0]
        return unquote(urlparse(uri).path)
    except (ValueError, IndexError, KeyError, TypeError):
        return ""


def scan(children=False):
    home = root("ANTIGRAVITY_HOME", "~/.gemini/antigravity-cli")
    base = home / "brain"
    db = home / "conversation_summaries.db"
    sessions = {}
    if db.is_file():
        with database(db) as conn:
            for row in conn.execute("""SELECT conversation_id,title,preview,workspace_uris,last_modified_time,
                status,nesting_depth,parent_conversation_id,last_user_input_time,killed
                FROM conversation_summaries"""):
                sid = row["conversation_id"]
                if not sid or not re.fullmatch(r"[\w.-]+", sid) or sid in (".", ".."):
                    continue
                raw = row["status"].removeprefix("CASCADE_RUN_STATUS_") if row["status"] else ""
                state = {"IDLE": "idle", "RUNNING": "running", "WAITING_FOR_USER": "waiting_input",
                         "WAITING_FOR_PERMISSION": "waiting_approval", "ERROR": "failed"}.get(raw, "unknown")
                sessions[sid] = Session("agy", sid, row["title"] or row["preview"] or "", workspace(row["workspace_uris"]),
                                        stamp(row["last_modified_time"]), "interrupted" if row["killed"] else state,
                                        iso(stamp(row["last_user_input_time"])) or "",
                                        child=bool(row["parent_conversation_id"] or row["nesting_depth"]))
    for path in base.glob("*/.system_generated/logs/transcript.jsonl"):
        if not path.resolve().is_relative_to(base) or not path.is_file():
            continue
        sid = path.parents[2].name
        s = sessions.setdefault(sid, Session("agy", sid, "", "", 0))
        s.path = path
        s.revision = signature(path) or ()
        if s.revision:
            s.updated = max(s.updated, s.revision[2] / 1e9)
        if not s.turn:
            for event in tail(path, 65536):
                if event.get("type") == "USER_INPUT":
                    s.turn = str(event.get("step_index", ""))
    return [s for s in sessions.values() if children or not s.child]


def transcript(s):
    if not s.path:
        return
    turn = None
    with s.path.open("rb") as stream:
        for pos, r in enumerate(records(stream)):
            explicit = r.get("type") == "USER_INPUT" and r.get("source", "USER_EXPLICIT") == "USER_EXPLICIT"
            if explicit:
                step = r.get("step_index")
                turn = str(step) if step is not None else None
            body = r.get("content")
            if not isinstance(body, str) or not body.strip():
                continue
            if explicit:
                request = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", body, re.S)
                body = request[1] if request else body.split("<ADDITIONAL_METADATA>")[0]
                role = "user"
            elif r.get("type") == "PLANNER_RESPONSE" and r.get("source", "MODEL") == "MODEL":
                role = "assistant"
            else:
                continue
            if body.strip():
                yield "agy", pos, dict(message(role, body, r.get("created_at")), turn_id=turn)


def read(s, limit):
    return list(deque((msg for _, _, msg in transcript(s)), maxlen=limit))
