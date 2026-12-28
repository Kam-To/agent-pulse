import argparse
import json
import math
import sqlite3
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from . import actions, agy, codex, daemon, dispatch, dsh, live, pages, receipts, runtime
from .common import clean, iso, warn

AGENTS = {"codex": codex, "agy": agy, "dsh": dsh}
STATES = {"idle": "空闲", "running": "执行中", "completed": "本轮完成", "interrupted": "已中断",
          "waiting_input": "等待输入", "waiting_approval": "等待审批", "failed": "失败", "unknown": "未知"}


def positive(v):
    n = int(v)
    if n < 1:
        raise argparse.ArgumentTypeError("需要正整数")
    return n


def parser():
    p = argparse.ArgumentParser(prog="agpulse", description="Agent Pulse · 观测、创建、继续和停止本地 Agent 会话")
    subs = p.add_subparsers(dest="cmd", required=True)
    for cmd, help_text in [("list", "列出本地会话"), ("read", "读取最近的可见对话"), ("watch", "持续输出会话变化")]:
        q = subs.add_parser(cmd, help=help_text, description=help_text)
        q.add_argument("--agent", "-a", choices=AGENTS, help="只看指定客户端")
        q.add_argument("--json", action="store_true", help="输出 JSON，watch 每行一个事件")
        q.add_argument("--files-only", action="store_true", help="不查询本机 Codex 服务的实时状态")
        q.add_argument("--include-children", action="store_true", help="包含子会话和 Codex 侧边线程")
        if cmd != "read":
            q.add_argument("--daemon", action="store_true", help="使用后台观测服务共享的快照")
            q.add_argument("--workspace", "-w", help="工作区路径（含子目录）或目录名")
        if cmd == "read":
            q.add_argument("session", help="ID 或唯一前缀，可带 codex: / agy: / dsh:")
            selector = q.add_mutually_exclusive_group()
            selector.add_argument("--turn", help="只读指定完整轮次 ID 的消息")
            selector.add_argument("--since", metavar="CURSOR", help="从上次 next_cursor 之后按时间顺序读取，start 从头开始")
        if cmd == "watch":
            q.add_argument("--session", "-s", help="只看一个已有会话")
            q.add_argument("--interval", type=float, default=3, help="轮询秒数，默认 3")
            q.add_argument("--initial", action="store_true", help="先输出当前快照")
            q.add_argument("--once", action="store_true", help="只输出一次快照并退出")
        else:
            q.add_argument("--limit", "-n", type=positive, default=10 if cmd == "read" else None,
                           help="最近 N 条（--since 取接下来 N 条），list 默认全部，read 默认 10 条")
    for cmd, help_text in [("create", "在指定工作区创建会话并运行首轮"),
                           ("send", "向空闲主会话发送一次消息并等待结果"),
                           ("resume", "唤醒原会话，默认继续上一轮工作"),
                           ("stop", "停止指定会话正在运行的任务")]:
        q = subs.add_parser(cmd, help=help_text)
        q.add_argument("--agent", "-a", choices=AGENTS)
        if cmd == "create":
            q.epilog = "也可使用 agpulse create codex -w 目录 消息"
            q.add_argument("--workspace", "-w", default=".", help="现有工作目录，默认当前目录")
        else:
            q.add_argument("session", help="完整 ID 或唯一前缀，建议带客户端名")
        if cmd == "send":
            q.add_argument("--message-id", help="可重用的投递 ID，相同 ID 不重复发送")
            q.add_argument("--route", choices=("auto", "gui", "app-server", "queue"), default="auto",
                           help="指定 Codex 投递途径，默认自动选择")
        if cmd != "stop":
            if cmd == "resume":
                q.add_argument("message", nargs="?", default=actions.CONTINUE, help="可选续聊指令，- 从 stdin 读取")
            else:
                q.add_argument("message", help="消息内容，传 - 从 stdin 读取")
            q.add_argument("--timeout", type=positive, default=120, help="等待秒数，默认 120")
        q.add_argument("--json", action="store_true")
        q.add_argument("--dry-run", action="store_true", help="只核对目标，不执行")
        q.set_defaults(files_only=False, include_children=False)
    q = subs.add_parser("receipt", help="检查投递回执，绝不重新发送")
    q.add_argument("message_id")
    q.add_argument("--json", action="store_true")
    q = subs.add_parser("daemon", help="管理后台共享观测服务")
    q.add_argument("action", nargs="?", default="start", choices=("start", "status", "stop", "run"))
    q.add_argument("--interval", type=float, default=3, help="共享扫描间隔（秒）")
    q.add_argument("--json", action="store_true")
    q.set_defaults(agent=None, workspace=None, files_only=False, include_children=False)
    return p


def fits(cwd, scope):
    if not scope:
        return True
    if not cwd:
        return False
    if "/" not in scope and scope not in (".", "..", "~"):
        return Path(cwd).name == scope
    return Path(cwd).is_relative_to(Path(scope).expanduser().resolve())


class Catalog:
    def __init__(self, args):
        self.args = args
        self.sources = {"codex": codex.Index().scan, "agy": agy.scan, "dsh": dsh.Index().scan}
        self.live = live.Live()
        self.previous = {}
        self.error = set()

    def scan(self):
        rows = []
        for agent, scan in self.sources.items():
            if self.args.agent and self.args.agent != agent:
                continue
            try:
                found = scan(self.args.include_children)
                if agent == "codex" and not self.args.files_only:
                    self.live.update(found)
                self.previous[agent] = found
                self.error.discard(agent)
            except (sqlite3.Error, OSError, RuntimeError, ValueError, EOFError) as exc:
                if agent not in self.error:
                    warn(f"{agent} 读取失败，保留上次快照 ({exc})")
                self.error.add(agent)
                found = self.previous.get(agent, [])
            rows.extend(s for s in found if fits(s.cwd, getattr(self.args, "workspace", None)))
        rows.sort(key=lambda s: (-s.updated, s.key))
        if not self.args.files_only and "codex" not in self.error:
            spec = getattr(self.args, "session", None)
            targets = [s for s in rows if s.agent == "codex"]
            if spec:
                targets = [s for s in targets if s.id.startswith(spec) or s.key.startswith(spec)]
            live.windows(targets[:40])
        return rows


def resolve(rows, spec):
    pool = [s for s in rows if s.id == spec or s.key == spec]
    if not pool:
        pool = [s for s in rows if s.id.startswith(spec) or s.key.startswith(spec)]
    if not pool:
        raise ValueError("未找到会话，请检查 ID、筛选条件或 --include-children")
    if len(pool) != 1:
        raise ValueError(f"匹配 {len(pool)} 条会话，请使用更长的 ID 或指定 --agent")
    return pool[0]


def diff(old, new):
    if old is None:
        return "session.created"
    if new.state != old.state or new.turn != old.turn:
        return {"running": "turn.resumed" if old.state in ("waiting_input", "waiting_approval") and old.turn == new.turn else "turn.started",
                "waiting_input": "input.requested", "waiting_approval": "approval.requested",
                "completed": "turn.completed", "failed": "turn.failed", "interrupted": "turn.interrupted",
                "idle": "session.idle"}.get(new.state, "session.updated")
    if ((old.window, old.desktop_probe, old.desktop_writer, old.server) !=
            (new.window, new.desktop_probe, new.desktop_writer, new.server)):
        return "session.updated"
    if (new.updated, new.revision, new.title, new.cwd) != (old.updated, old.revision, old.title, old.cwd):
        return "session.updated"
    return None


def changes(previous, current):
    for key, row in current.items():
        event = diff(previous.get(key), row)
        if event:
            yield event, row
    for key in previous.keys() - current.keys():
        yield "session.removed", previous[key]


def emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def samples(catalog, args):
    if args.daemon:
        for rows, errors in daemon.snapshots(args, fits):
            if errors and errors != catalog.error:
                warn("观测服务读取失败，部分状态可能过期：" + ", ".join(sorted(errors)))
            catalog.error = errors
            yield rows
    else:
        while True:
            yield catalog.scan()
            time.sleep(args.interval)


def watch(catalog, args):
    previous = None
    key = None
    for rows in samples(catalog, args):
        if args.session:
            if key is None:
                key = resolve(rows, args.session).key
            rows = [s for s in rows if s.key == key]
        current = {s.key: s for s in rows}
        if previous is None:
            events = [("session.snapshot", s) for s in rows] if args.once or args.initial else []
            if not args.json and not args.once:
                print(f"正在观测 {len(rows)} 个会话，每 {args.interval:g} 秒检查一次，Ctrl+C 结束。", file=sys.stderr)
        else:
            events = changes(previous, current)
        for event, s in events:
            if args.json:
                emit(dict(event=event, timestamp=iso(time.time()), **s.public()))
            else:
                print(datetime.now().strftime("%H:%M:%S"), event.ljust(20), s.key, STATES[s.state],
                      clean(s.title)[:50], flush=True)
        if args.once:
            return 1 if catalog.error else 0
        previous = current
    return 0


def column(value, width):
    chars, size = [], 0
    for ch in clean(value):
        size += 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if size > width:
            return "".join(chars) + "…"
        chars.append(ch)
    return "".join(chars) + " " * (width + 1 - size)


def display(rows, limit):
    if not rows:
        print("没有匹配的会话")
        return
    print("最近更新      会话                       状态        投递路径    工作区              标题")
    for s in rows[:limit]:
        n = 15
        while n < len(s.id) and any(t is not s and t.key.startswith(f"{s.agent}:{s.id[:n]}") for t in rows):
            n += 1
        when = datetime.fromtimestamp(s.updated).strftime("%m-%d %H:%M") if s.updated else "     -     "
        print(when, column(f"{s.agent}:{s.id[:n]}", 25), column(STATES[s.state], 10), column(s.delivery()["route"] or "-", 10),
              column(Path(s.cwd).name or "-", 18), column(s.title or "(无标题)", 54).rstrip())


def execute(args, catalog):
    if args.cmd != "stop":
        if args.timeout > 86400:
            raise ValueError("--timeout 不能超过 86400")
        prompt = sys.stdin.read() if args.message == "-" else args.message
    if args.cmd == "create":
        if not args.agent:
            raise ValueError("请用位置参数或 --agent 指定一个客户端")
        return actions.create(args.agent, args.workspace, prompt, args.timeout, args.dry_run)
    rows = catalog.scan()
    if catalog.error:
        raise ValueError("会话列表不完整，请明确指定可用的 --agent")
    target = resolve(rows, args.session)
    raw_id = args.session.split(":", 1)[-1]
    if raw_id != target.id and len(raw_id.removeprefix("session-").removeprefix("cmhub-")) < 6:
        raise ValueError("请使用完整 ID 或至少 6 位的唯一前缀（不含 session- 或 cmhub-）")
    if args.cmd == "stop":
        return actions.stop(target, args.dry_run)
    if args.cmd == "resume":
        if args.dry_run:
            return actions.resume(target, prompt, args.timeout, True)
        with runtime.delivery_lock(target.key):
            return actions.resume(target, prompt, args.timeout, False)
    return dispatch.dispatch(target, prompt, args.timeout, args.dry_run, args.route, args.message_id)


def present(result, as_json):
    if as_json:
        emit(result)
    else:
        print(result.get("key", result.get("agent", "")), result["status"], clean(result.get("cwd")))
        if result.get("route"):
            print("route", result["route"], result.get("message_id", ""), "重复请求，未重发" if result.get("duplicate") else "")
        if result.get("queue_id"):
            print("queue", result["queue_id"])
        for line in (result.get("reply") or result.get("detail") or "").splitlines():
            print(clean(line, strip=False))
    return 0 if result["status"] in ("completed", "dry_run", "stopped", "interrupt_requested") else 1


def main(argv=None):
    p = parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) > 1 and argv[0] == "create" and argv[1] in AGENTS:
        if "--agent" in argv or "-a" in argv:
            p.error("重复指定客户端")
        argv.insert(1, "--agent")
    args = p.parse_args(argv)
    spec = getattr(args, "session", None)
    if spec and ":" in spec and not args.agent and spec.split(":")[0] in AGENTS:
        args.agent = spec.split(":")[0]
    catalog = Catalog(args)
    try:
        if args.cmd == "receipt":
            return present(receipts.lookup(args.message_id), args.json)
        if args.cmd in ("watch", "daemon"):
            if not math.isfinite(args.interval) or not 0.2 <= args.interval <= 86400:
                p.error("--interval 范围为 0.2 到 86400 秒")
            if args.cmd == "watch":
                return watch(catalog, args)
            result = daemon.manage(args, catalog)
            if args.json:
                emit(result)
            elif result["status"] == "running":
                print(f"运行中 · PID {result['pid']} · {result['sessions']} 个会话 · 每 {result['interval']:g} 秒")
                if result["errors"]:
                    warn("读取失败：" + ", ".join(result["errors"]))
            else:
                print("观测服务已停止")
            return 0
        if args.cmd in ("create", "send", "resume", "stop"):
            return present(execute(args, catalog), args.json)
        rows = next(samples(catalog, args), None) if args.cmd == "list" else catalog.scan()
        if rows is None:
            raise RuntimeError("未收到后台观测快照")
        if args.cmd == "list":
            if args.json:
                emit([s.public() for s in rows[:args.limit]])
            else:
                display(rows, args.limit)
            return 1 if catalog.error else 0
        s = resolve(rows, spec)
        page = pages.read(s, args.limit, turn=args.turn, since=args.since)
        if args.json:
            emit({**s.public(), **page})
        else:
            if args.turn is not None:
                print(s.key, "轮次", clean(args.turn), STATES[page["turn_state"]], clean(s.cwd))
            else:
                print(f"{s.key}  {STATES[s.state]}  {clean(s.cwd)}")
            if not page["messages"]:
                print("暂无新消息。" if args.since else "会话存在，暂无可读的用户或助手消息。")
            for msg in page["messages"]:
                who = "你" if msg["role"] == "user" else "助手"
                print(f"\n[{who} · {msg['timestamp'] or '-'}]")
                print("\n".join(clean(line, strip=False) for line in msg["text"].splitlines()))
            if args.since is not None:
                print("next_cursor", page["next_cursor"], "还有更多" if page["has_more"] else "")
        return 0
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    except (ValueError, OSError, sqlite3.Error, RuntimeError, EOFError) as exc:
        if args.json:
            emit({"status": "error", "detail": str(exc)})
        else:
            warn(exc)
        return 1
