"""Explicit, single-shot delivery to a known local session."""
import json
import re
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

from . import codex, jobs

QUEUE = re.compile(r"Queued message ([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\b", re.I)


def check_target(s, prompt):
    if not prompt.strip() or "\x00" in prompt:
        raise ValueError("消息不能为空或包含 NUL")
    if s.child or s.state not in {"idle", "completed", "failed", "interrupted"}:
        raise ValueError(f"会话不是空闲的主会话（{s.state}），未发送")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", s.id):
        raise ValueError("会话 ID 无效，未发送")
    if not s.cwd or not Path(s.cwd).is_absolute() or not Path(s.cwd).is_dir():
        raise ValueError("原工作区不可用，未发送")


def command(s, prompt):
    if s.agent == "codex":
        return ["codex", "queue", "--resume", "--thread", s.id, "--message=" + prompt], None
    if s.agent == "agy":
        return ["agy", "--conversation", s.id, "--output-format", "json",
                "--disable-slash-commands", "--print=" + prompt], None
    if s.agent == "dsh":
        return ["dsh", "headless", "--json", "--session-id", s.id, "-"], prompt
    raise ValueError("未知客户端")


def parse_result(s, output):
    if s.agent == "agy":
        obj = json.loads(output)
        if obj.get("conversation_id") != s.id:
            raise ValueError("agy 返回了其他会话 ID")
        if obj.get("status") != "SUCCESS":
            return {"status": "failed", "detail": "agy 未报告成功"}
        return {"status": "completed", "reply": obj["response"].strip()}
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    if [e.get("sessionId") for e in events if e.get("type") == "session"] != [s.id]:
        raise ValueError("dsh 返回的会话 ID 不符")
    end = next((e for e in reversed(events) if e.get("phase") == "turn_end"), None)
    final = next((e for e in reversed(events) if e.get("type") == "final"), None)
    if not end or end.get("reason", {}).get("kind") != "completed" or final is None:
        return {"status": "failed", "detail": "dsh 没有完成本轮"}
    return {"status": "completed", "reply": final["text"].strip(), "turn_id": str(end["turn"])}


def codex_result(latest, prompt):
    # Never attribute the last answer from an earlier turn to this delivery.
    rows = codex.read(latest, 1024, turn_id=latest.turn)
    users = [r["text"] for r in rows if r["role"] == "user"]
    if not users and latest.state == "interrupted":
        return {"status": "unknown", "turn_id": latest.turn,
                "detail": "原线程的新轮次已中断，尚未写入用户消息，无法确认该队列项是否已消费"}
    if users != [prompt.strip()]:
        return None
    if latest.state != "completed":
        return {"status": latest.state, "turn_id": latest.turn}
    replies = [r["text"] for r in rows if r["role"] == "assistant" and r.get("phase") != "commentary"]
    if replies:
        return {"status": "completed", "turn_id": latest.turn, "reply": replies[-1]}


def wait_codex(s, prompt, deadline, expected=None):
    """Poll only the destination. A queue receipt alone does not prove execution."""
    index = codex.Index()
    while time.monotonic() < deadline:
        try:
            sessions = index.scan(thread_id=s.id)
            if sessions:
                latest = sessions[0]
                terminal = latest.state in {"completed", "failed", "interrupted"}
                if (terminal and latest.turn and latest.turn != s.turn
                        and (not expected or latest.turn == expected)):
                    result = codex_result(latest, prompt)
                    if result:
                        return result
        except (sqlite3.Error, OSError):
            pass  # A transient index failure must never trigger a second delivery.
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    if expected:
        return {"status": "started", "turn_id": expected, "detail": "已确认启动，尚未核实完成"}
    return {"status": "queued", "detail": "仅确认入队，尚未确认原线程完成。请用 read 核对，勿重复发送"}


def invoke(cmd, *, agent, sid, cwd, input, timeout):
    if agent == "codex":
        return subprocess.run(cmd, cwd=cwd, text=True, encoding="utf-8", errors="replace",
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    return jobs.run(cmd, agent=agent, sid=sid, cwd=cwd, input=input, timeout=timeout)


def deliver(s, prompt, timeout=120, dry_run=False, on_queue=None):
    check_target(s, prompt)
    cmd, stdin = command(s, prompt)
    result = dict(key=s.key, agent=s.agent, id=s.id, cwd=s.cwd)
    if dry_run:
        return dict(result, status="dry_run", state=s.state)
    # Resolve the executable before changing to the target session's directory.
    binary = shutil.which(cmd[0])
    if not binary:
        raise ValueError(f"未找到 {s.agent}，未发送")
    cmd[0] = str(Path(binary).absolute())
    deadline = time.monotonic() + timeout
    try:
        proc = invoke(cmd, agent=s.agent, sid=s.id, cwd=s.cwd, input=stdin, timeout=timeout)
        if getattr(proc, "stopped", False):
            return dict(result, status="interrupted")
    except subprocess.TimeoutExpired:
        return dict(result, status="unknown", detail="客户端超时，执行结果未知，请先用 read 核对")
    if s.agent == "codex":
        receipt = QUEUE.search(proc.stdout + "\n" + proc.stderr)
        if receipt:
            result["queue_id"] = receipt[1]
            if on_queue:
                on_queue(receipt[1])
            return dict(result, **wait_codex(s, prompt, deadline))
    elif proc.returncode == 0:
        try:
            return dict(result, **parse_result(s, proc.stdout))
        except (ValueError, KeyError, AttributeError, TypeError):
            pass
    return dict(result, status="unknown", detail=f"无法核实 {s.agent} 回执（退出码 {proc.returncode}），请先用 read 核对")
