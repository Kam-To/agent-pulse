"""Read-only transcript pages. Cursors refer to visible rows, never wall-clock time."""
import hashlib
import json
import re
from collections import deque
from contextlib import closing

from . import agy, codex, dsh

INVALID = "读取游标失效、会话不符或历史已变化，请核对后重新读取"


def cursor(key, source, position, msg):
    # Hash the anchor as well as its address. Do not put text or paths in the token.
    payload = json.dumps([key, source, position, msg], sort_keys=True, ensure_ascii=False)
    checksum = hashlib.sha256(payload.encode()).hexdigest()[:32]
    return f"v1.{source}.{position}.{checksum}"


def decode(token):
    if token in (None, "start"):
        return None, 0
    match = re.fullmatch(r"v1\.([a-z]+)\.([0-9]{1,19})\.[0-9a-f]{32}", token)
    if not match or int(match[2]) > 2**63 - 1:
        raise ValueError(INVALID)
    return match[1], int(match[2])


def read(s, limit, *, turn=None, since=None):
    if turn is not None and (not turn.strip() or since is not None):
        raise ValueError("请指定非空的轮次 ID，--turn 和 --since 不能同时使用")
    if since and since == cursor(s.key, "empty", 0, None):
        since = "start"
    source, position = decode(since)
    if source == "empty":
        raise ValueError(INVALID)
    if s.agent == "codex":
        stream = codex.transcript(s, limit, turn, source, position, since is not None)
    elif s.agent == "agy":
        stream = agy.transcript(s)
    elif s.agent == "dsh":
        stream = dsh.transcript(s)
    else:
        raise ValueError("不支持的客户端")

    page = deque(maxlen=limit)
    more = False
    anchor = source is not None
    with closing(stream):
        for origin, pos, msg in stream:
            if anchor:
                if origin != source:
                    raise ValueError(INVALID)
                if pos < position:
                    continue
                if pos != position or cursor(s.key, origin, pos, msg) != since:
                    raise ValueError(INVALID)
                anchor = False
                continue
            if turn is not None and msg.get("turn_id") != turn:
                continue
            if since is not None and len(page) == limit:
                more = True
                break
            page.append((origin, pos, msg))
    if anchor:
        raise ValueError(INVALID)
    if turn is not None and not page:
        raise ValueError("指定轮次不存在或没有可见消息，未回退到其他轮次")
    if page:
        next_cursor = cursor(s.key, *page[-1])
    elif source:
        next_cursor = since
    else:
        next_cursor = cursor(s.key, "empty", 0, None)
    result = dict(messages=[row[2] for row in page], has_messages=bool(page),
                  next_cursor=next_cursor, has_more=more)
    if turn is not None:
        result.update(turn_id=turn, latest_turn_id=s.turn or None, turn_state="unknown")
        if turn == s.turn:
            result["turn_state"] = s.state
        elif s.agent == "codex":
            result["turn_state"] = codex.indexed_state(s, turn)
    return result
