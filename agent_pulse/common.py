from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path


def stamp(value):
    try:
        if isinstance(value, str) and not value.isnumeric():
            n = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
            return n if n > 0 else 0
        n = float(value or 0)
        n = n / 1000 if n > 1e11 else n
        return n if 0 < n < 253402214400 else 0
    except (ValueError, OverflowError, OSError, TypeError):
        return 0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds") if t else None


def root(env, default):
    return Path(os.environ.get(env) or default).expanduser().resolve()


def signature(path):
    try:
        s = path.stat()
        return (s.st_ino, s.st_size, s.st_mtime_ns)
    except FileNotFoundError:
        return None


@contextmanager
def database(path):
    # Never create a missing database. Without a WAL, immutable also avoids
    # creating SQLite sidecars for an idle client. Reopen on each scan.
    suffix = "?mode=ro"
    if not Path(str(path) + "-wal").exists():
        suffix += "&immutable=1"
    conn = sqlite3.connect(path.as_uri() + suffix, uri=True, timeout=0.25)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


def records(stream):
    for line in stream:
        if not line.endswith(b"\n"):
            break  # a writer may still be appending this record
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                yield obj
        except (ValueError, UnicodeError):
            continue


def tail(path, size=1024 * 1024):
    with path.open("rb") as f:
        start = max(0, os.fstat(f.fileno()).st_size - size)
        if start:
            f.seek(start - 1)
            f.readline()
        yield from records(f)


def text_blocks(parts):
    if isinstance(parts, str):
        return parts
    return "\n".join(p["text"] for p in parts or [] if isinstance(p, dict)
                     and str(p.get("type")).lower() in ("text", "input_text", "output_text")
                     and isinstance(p.get("text"), str))


def message(role, text, at):
    return dict(role=role, text=text.strip(), timestamp=iso(stamp(at)))


def clean(text, *, strip=True):
    value = re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(text or ""))
    return value.strip() if strip else value


def warn(msg):
    print(f"agpulse: {clean(msg)}", file=sys.stderr)


@dataclass
class Session:
    agent: str
    id: str
    title: str
    cwd: str
    updated: float
    state: str = "unknown"
    turn: str = ""
    path: Path | None = None
    revision: tuple = field(default_factory=tuple)
    child: bool = False
    originator: str = ""
    window: str | None = None
    desktop_writer: bool = False
    desktop_probe: str = "unchecked"
    server: str = "unchecked"

    def delivery(self):
        # A queue can accept a message even if no running client will consume it.
        blocked = (self.child or self.state not in {"idle", "completed", "failed", "interrupted"}
                   or not self.cwd or not Path(self.cwd).is_absolute() or not Path(self.cwd).is_dir())
        if self.agent != "codex":
            return dict(route=None if blocked else "cli", availability="blocked" if blocked else "resumable")
        route = "gui" if self.window else "app-server" if self.server == "idle" else "queue"
        return dict(route=None if blocked else route,
                    availability="blocked" if blocked else "live" if route != "queue" else "unconfirmed",
                    originator=self.originator or None, desktop_probe=self.desktop_probe,
                    window_owner=self.window, app_server=self.server,
                    host="desktop" if self.window or self.desktop_writer else
                    "app-server" if self.server not in ("unchecked", "unavailable", "not_loaded") else None)

    @property
    def key(self):
        return f"{self.agent}:{self.id}"

    def public(self):
        return dict(agent=self.agent, id=self.id, key=self.key, title=clean(self.title)[:160],
                    cwd=self.cwd, updated_at=iso(self.updated), state=self.state,
                    turn_id=self.turn or None, child=self.child, delivery=self.delivery())
