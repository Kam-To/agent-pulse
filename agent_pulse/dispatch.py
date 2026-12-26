"""Select exactly one live route or CLI handoff. Never retry ambiguous I/O."""
import sqlite3
import time
import uuid

from . import codex, desktop, live, receipts, send
from .runtime import delivery_lock


class Unavailable(Exception):
    """The selected route disappeared before sending any input."""


def start_gui(s, prompt, client_id, timeout):
    with desktop.connect(timeout) as gui:
        if gui is None or dict(gui.owners([s.id])).get(s.id) != s.window:
            raise Unavailable("桌面窗口归属已变化，未投递")
        return gui.start(s.id, s.window, client_id, prompt)


def start_server(s, prompt, client_id, timeout):
    with live.connection() as c:
        if c is None:
            raise Unavailable("app-server 已离线")
        c.deadline = time.monotonic() + timeout
        result = c.rpc("thread/read", dict(threadId=s.id, includeTurns=False))
        thread = result["thread"]
        if thread["id"] != s.id or thread["status"]["type"] != "idle":
            raise Unavailable("app-server 线程已不可用")
        result = c.rpc("turn/start", dict(threadId=s.id, clientUserMessageId=client_id,
                                          input=[dict(type="text", text=prompt, text_elements=[])]))
        return result["turn"]["id"]


def select(s, requested):
    if requested == "auto":
        return s.delivery()["route"]
    if s.agent != "codex":
        raise ValueError("--route 只适用于 Codex")
    if requested == "gui" and not s.window:
        raise ValueError("未确认原窗口，未发送")
    if requested == "app-server" and s.server != "idle":
        raise ValueError("未确认 app-server 已加载空闲线程，未发送")
    return requested


def dispatch(s, prompt, timeout, dry_run, requested="auto", message_id=None):
    if message_id is not None and not receipts.ID_PATTERN.fullmatch(message_id):
        raise ValueError("消息 ID 限 1–128 位字母、数字及 . _ : -，以字母或数字开头")
    if dry_run:
        send.check_target(s, prompt)
        return dict(key=s.key, id=s.id, agent=s.agent, cwd=s.cwd, state=s.state, status="dry_run",
                    route=select(s, requested), delivery=s.delivery())
    mid = message_id if message_id is not None else str(uuid.uuid4())
    prior = receipts.existing(mid, s, prompt)
    if prior:
        return prior
    send.check_target(s, prompt)
    with delivery_lock(s.key):
        if s.agent == "codex":
            rows = codex.Index().scan(thread_id=s.id)
            if not rows or rows[0].cwd != s.cwd or rows[0].turn != s.turn:
                raise ValueError("目标线程或轮次已变化，请重新检查")
            live.windows(rows)
            live.Live().update(rows)
            s = rows[0]
            send.check_target(s, prompt)
        route = select(s, requested)
        data = receipts.claim(mid, s, prompt, route)
        if data is None:
            return receipts.existing(mid, s, prompt)
        try:
            if route in ("cli", "queue"):
                def accepted(qid):
                    receipts.update(mid, status="queued", queue_id=qid)
                result = send.deliver(s, prompt, timeout, on_queue=accepted)
            else:
                start = start_gui if route == "gui" else start_server
                deadline = time.monotonic() + timeout
                turn = start(s, prompt, data["_client"], min(timeout, 10))
                if not isinstance(turn, str) or not turn or turn == s.turn:
                    raise ValueError("无法确认新轮次")
                receipts.update(mid, status="started", turn_id=turn)
                result = send.wait_codex(s, prompt, deadline, expected=turn)
        except Unavailable as exc:
            result = dict(status="refused", detail=str(exc))
        except live.PROBE_ERRORS + (sqlite3.Error,):
            result = dict(status="unknown", detail="投递未确认，使用 receipt 核对，勿重复发送")
        saved = receipts.update(mid, **{k: result[k] for k in ("status", "queue_id", "turn_id") if k in result})
        return {**result, **receipts.public(saved), "cwd": s.cwd}
