"""Session lifecycle commands. No implicit latest-session fallback."""
import json
import shutil
import subprocess
import time
from pathlib import Path

from . import codex, jobs, live, send
from .common import Session

CONTINUE = "请在原授权范围内继续上次未完成的工作。若已完成或需要确认，只说明当前状态和下一步。"


def create_command(agent, prompt):
    if agent == "codex":
        return ["codex", "exec", "--skip-git-repo-check", "--json", "-"], prompt
    if agent == "agy":
        return ["agy", "--disable-slash-commands", "--output-format", "stream-json", "--print=" + prompt], None
    if agent == "dsh":
        return ["dsh", "headless", "--json", "-"], prompt
    raise ValueError("未知客户端")


def created_reply(session, output):
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    ids = [sid for row in events if (sid := jobs.identity(session.agent, row))]
    if ids != [session.id]:
        raise ValueError("会话 ID 不一致")
    if session.agent == "agy":
        result = next(e["result"] for e in reversed(events) if "result" in e)
        return send.parse_result(session, json.dumps(result))
    if session.agent == "dsh":
        return send.parse_result(session, output)
    replies = [e["item"]["text"] for e in events if e.get("type") == "item.completed"
               and e.get("item", {}).get("type") == "agent_message"]
    if not replies or events[-1].get("type") != "turn.completed":
        raise ValueError("Codex 缺少最终回复")
    return {"status": "completed", "reply": replies[-1]}


def create(agent, workspace, prompt, timeout, dry_run):
    cwd = Path(workspace).expanduser().resolve()
    if not cwd.is_dir() or not prompt.strip() or "\x00" in prompt:
        raise ValueError("请指定现有工作区和非空消息")
    cmd, stdin = create_command(agent, prompt)
    result = dict(agent=agent, cwd=str(cwd))
    if dry_run:
        return dict(result, status="dry_run")
    exe = shutil.which(agent)
    if not exe:
        raise ValueError(f"未找到 {agent}")
    cmd[0] = str(Path(exe).absolute())
    try:
        proc = jobs.run(cmd, agent=agent, sid=None, cwd=str(cwd), input=stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        return dict(result, status="unknown", detail="创建超时，请先用 list 查看该工作区")
    if not proc.sid:
        return dict(result, status="unknown", detail="未取得新会话 ID，请检查客户端登录与本地配置")
    session = Session(agent, proc.sid, "", str(cwd), 0)
    result.update(key=session.key, id=session.id)
    if proc.stopped:
        return dict(result, status="interrupted")
    if proc.returncode == 0:
        try:
            return dict(result, **created_reply(session, proc.stdout))
        except (StopIteration, KeyError, TypeError, AttributeError, ValueError):
            pass
    return dict(result, status="unknown", detail="已取得会话 ID，首轮结果未确认，请用 read 检查")


def resume(session, prompt, timeout, dry_run):
    if session.agent != "codex":
        return send.deliver(session, prompt, timeout, dry_run)
    # Explicitly resume a paused conversation. Queue-only delivery may remain
    # pending after an interruption; never silently enqueue the prompt again.
    send.check_target(session, prompt)
    result = dict(key=session.key, id=session.id, agent=session.agent, cwd=session.cwd)
    if dry_run:
        return dict(result, status="dry_run", state=session.state)
    exe = shutil.which("codex")
    if not exe:
        raise ValueError("未找到 codex")
    cmd = [str(Path(exe).absolute()), "exec", "resume", "--json",
           "--skip-git-repo-check", session.id, "-"]
    try:
        proc = jobs.run(cmd, agent="codex", sid=session.id, cwd=session.cwd, input=prompt, timeout=timeout)
        if proc.stopped:
            return dict(result, status="interrupted")
        if proc.returncode == 0:
            return dict(result, **created_reply(session, proc.stdout))
    except (subprocess.TimeoutExpired, KeyError, TypeError, AttributeError, ValueError):
        pass
    return dict(result, status="unknown", detail="无法核实原线程续聊结果，请用 read 核对，不自动重发")


def stop(session, dry_run):
    result = dict(key=session.key, id=session.id, agent=session.agent, cwd=session.cwd, turn_id=session.turn)
    if session.child:
        raise ValueError("不支持停止子会话")
    if dry_run:
        return dict(result, status="dry_run", state=session.state)
    if jobs.stop(session.key):
        return dict(result, status="stopped", detail="本次 Pulse 启动的客户端进程已退出")
    if session.state not in ("running", "waiting_approval", "waiting_input"):
        return dict(result, status="not_running", detail="未发现可停止的运行任务")
    if session.agent == "codex" and session.turn and live.interrupt(session):
        index = codex.Index()
        for _ in range(15):
            rows = index.scan(thread_id=session.id)
            if not rows or rows[0].turn != session.turn:
                break
            if rows[0].state == "interrupted":
                return dict(result, status="stopped", detail="已核实 Codex 目标轮次中断")
            time.sleep(0.2)
        return dict(result, status="interrupt_requested", detail="Codex 已接受中断请求，最终状态未确认")
    return dict(result, status="unsupported", detail="无法精确控制该外部轮次，请在原客户端停止")
