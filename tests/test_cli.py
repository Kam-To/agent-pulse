import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent_pulse import agy, codex, dsh, live
from agent_pulse.cli import changes, fits, resolve
from agent_pulse.common import Session, stamp

EXE = Path(__file__).resolve().parents[1] / "agpulse"


def write(path, *rows):
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.open("ab") as f:
        for row in rows:
            f.write(json.dumps(row).encode() + b"\n")


def event(kind, turn="t1", **kwargs):
    return {"type": "event_msg", "payload": {"type": kind, "turn_id": turn, **kwargs}}


def drow(kind, **data):
    return {"type": kind, "time": 1798280000000, "data": data}


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.c, self.a, self.d = [base / agent for agent in ("codex", "agy", "dsh")]
        for home in (self.c, self.a, self.d):
            home.mkdir()
        env = patch.dict(os.environ, CODEX_HOME=str(self.c), ANTIGRAVITY_HOME=str(self.a),
                         DSH_HOME=str(self.d))
        env.start()
        self.addCleanup(env.stop)
        self.log = self.c / "sessions/day/current.jsonl"
        self.trace = self.a / "brain/agy-one/.system_generated/logs/transcript.jsonl"
        self.z = self.d / "sessions/project/d1/session.v4.jsonl"

    def cli(self, *args, code=0):
        res = subprocess.run([sys.executable, str(EXE), *args], text=True,
                             capture_output=True, timeout=5)
        self.assertEqual(res.returncode, code, res.stderr)
        return res.stdout

    def db(self, path, sql, inserts=()):
        db = sqlite3.connect(path)
        try:
            db.executescript(sql)
            for query, args in inserts:
                db.execute(query, args)
            db.commit()
        finally:
            db.close()

    def setup_codex(self):
        self.db(self.c / "state_10.sqlite", """
            CREATE TABLE threads(id,title,cwd,source,archived,updated_at,rollout_path,attached_thread_parent_id);
            INSERT INTO threads VALUES('arch','a','/app','cli',1,0,'',null),
                ('sub','b','/app','{"subagent":"review"}',0,0,'',null),
                ('side','c','/app','vscode',0,0,'','c1');
        """, [("INSERT INTO threads VALUES('c1','primary','/app','vscode',0,0,?,null)", (str(self.log),))])
        self.db(self.c / "state_9.sqlite", "CREATE TABLE ignored (n)")
        self.db(self.c / "thread_history_1.sqlite", """
            CREATE TABLE thread_turns(thread_id,turn_id,status,rollout_ordinal);
            INSERT INTO thread_turns VALUES('c1','old','completed',0);
            CREATE TABLE thread_items(thread_id,item_type,item_json,created_at_ms,rollout_ordinal);
            INSERT INTO thread_items VALUES('c1','agentMessage','{"type":"agentMessage","text":"old"}',0,0);
        """)

    def test_codex_live_log_overrides_stale_history(self):
        self.setup_codex()
        self.assertEqual(len(codex.Index().scan(True)), 3)
        write(self.log, event("task_started"),
              event("item_completed", item={"type": "UserMessage", "content": [{"type": "text", "text": "hi"}]}),
              event("item_completed", item={"type": "Reasoning", "text": "private"}),
              event("item_completed", item={"type": "AgentMessage", "content": [{"type": "Text", "text": "ok"}]}))
        rows = json.loads(self.cli("list", "--json"))
        self.assertEqual([r["state"] for r in rows], ["running"])
        reply = json.loads(self.cli("read", "codex:c", "--json"))
        self.assertEqual([m["text"] for m in reply["messages"]], ["hi", "ok"])
        self.log.unlink()
        self.assertEqual(json.loads(self.cli("read", "c1", "--json"))["messages"][0]["text"], "old")

    def test_codex_fast_turn_and_partial_write(self):
        self.setup_codex()
        index = codex.Index()
        write(self.log, event("task_complete"))
        a, = index.scan()
        write(self.log, event("task_started", "t2"), event("task_complete", "t2"))
        with self.log.open("ab") as f:
            f.write(b'{"type":"event_msg",')
        b, = index.scan()
        self.assertEqual(list(changes({a.key: a}, {b.key: b})), [("turn.completed", b)])
        self.assertEqual(list(changes({b.key: b}, {b.key: index.scan()[0]})), [])

    def test_agy_visible_only(self):
        write(self.trace, {"type":"USER_INPUT","content":"<USER_REQUEST>hello</USER_REQUEST><ADDITIONAL_METADATA>private"},
              {"type":"PLANNER_RESPONSE","thinking":"private","tool_calls":[]},
              {"type":"GENERIC","content":"private"}, {"type":"PLANNER_RESPONSE","content":"world"})
        out = self.cli("read", "agy:agy-o", "--json")
        self.assertNotIn("private", out)
        self.assertEqual([x["text"] for x in json.loads(out)["messages"]], ["hello","world"])

    def test_agy_metadata_and_missing_body(self):
        self.db(self.a / "conversation_summaries.db", """
            CREATE TABLE conversation_summaries(conversation_id,title,preview,workspace_uris,last_modified_time,
             status,nesting_depth,parent_conversation_id,last_user_input_time,killed);
            INSERT INTO conversation_summaries VALUES('one','','preview','["file:///a%20b"]',
              '0001-01-01 00:00:00+00:00','CASCADE_RUN_STATUS_IDLE',0,null,null,0),
              ('two','child','','[]',null,'',1,'one',null,0);
        """)
        self.assertEqual(len(agy.scan(True)), 2)
        self.assertIn("preview", self.cli("list"))
        row = json.loads(self.cli("read", "one", "--json"))
        self.assertEqual(row["cwd"], "/a b")
        self.assertFalse(row["has_messages"])
        self.assertIsNone(row["updated_at"])

    def test_dsh_only_user_and_text(self):
        write(self.z.with_name("session.jsonl"), {"type":"session","id":"old"})
        write(self.z, {"type":"session","id":"d1","cwd":"/work"},
              drow("turn/start", turn=1),
              drow("user/message",source={"kind":"time-context"},content=[{"type":"text","text":"private"}]),
              drow("user/message",source={"kind":"user"},content=[{"type":"text","text":"hello"}]),
              drow("assistant/message",message={"content":[{"type":"reasoning","text":"private"},
                                                         {"type":"text","text":"ok"}]}),
              drow("turn/end",turn=1,reason={"kind":"completed"}))
        out = self.cli("read","dsh:d1","--json")
        self.assertNotIn("private",out)
        self.assertEqual(len(json.loads(out)["messages"]),2)
        self.assertEqual(json.loads(self.cli("watch","--once","--json"))["state"],"completed")

    def test_compressed_dsh(self):
        if not dsh.zstd and not shutil.which("zstd"):
            self.skipTest("no zstd")
        data = b'{"type":"session","id":"z"}\n{"type":"turn/end","data":{"reason":{"kind":"completed"}}}\n'
        path = Path(str(self.z) + ".zstd")
        path.parent.mkdir(parents=True)
        path.write_bytes(dsh.zstd.compress(data) if dsh.zstd else subprocess.check_output(["zstd", "-qc"], input=data))
        self.assertEqual(dsh.Index().scan()[0].state,"completed")

    def test_status(self):
        self.assertIsNone(live.active_state({"type":"notLoaded"}))
        for flag, state in [("waitingOnApproval","waiting_approval"),("waitingOnUserInput","waiting_input")]:
            self.assertEqual(live.active_state({"type":"active","activeFlags":[flag]}),state)

    def test_selection(self):
        s = Session("codex","ab1","","/dev/app",0)
        other = replace(s, id="ab2")
        with self.assertRaises(ValueError):
            resolve([s,other],"ab")
        self.assertEqual(resolve([s,other],"codex:ab1"),s)
        self.assertTrue(fits("/dev/app/dir","/dev/app"))
        self.assertFalse(fits("/dev/apple","/dev/app"))
        self.assertEqual(stamp("0001-01-01 00:00:00+00:00"),0)
        self.cli("read","missing",code=1)
        self.cli("watch","--interval","nan",code=2)

    def test_watch_pipeline(self):
        import select
        import time
        self.setup_codex()
        write(self.log, event("task_started"))
        write(self.trace, {"type":"USER_INPUT","step_index":0,"content":"hello"})
        write(self.z, {"type":"session","id":"d1"},
              {**drow("turn/start",turn=1),"time":int(time.time()*1000)})
        proc = subprocess.Popen([sys.executable,str(EXE),"watch","--initial","--json","--interval","0.2"],
                                stdout=subprocess.PIPE,bufsize=0)
        def take():
            self.assertTrue(select.select([proc.stdout],[],[],4)[0],"missing watch event")
            row = json.loads(proc.stdout.readline())
            return row["agent"], row["event"]
        try:
            self.assertEqual({take() for _ in range(3)}, {(a,"session.snapshot") for a in ("agy","dsh","codex")})
            write(self.log,event("task_complete"))
            write(self.trace, {"type":"PLANNER_RESPONSE","content":"world"})
            write(self.z,drow("turn/end",turn=1,reason={"kind":"completed"}))
            self.assertEqual({take() for _ in range(3)}, {("codex","turn.completed"),("agy","session.updated"),
                                                        ("dsh","turn.completed")})
            self.assertFalse(select.select([proc.stdout],[],[],0.45)[0],"duplicate event")
        finally:
            proc.terminate()
            proc.wait(timeout=3)
            proc.stdout.close()
