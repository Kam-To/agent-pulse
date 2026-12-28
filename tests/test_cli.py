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

    def read_json(self, key, *args, code=0):
        return json.loads(self.cli("read", key, "--files-only", "--json", *args, code=code))

    def test_read_turn_exact_then_follow(self):
        self.setup_codex()
        write(self.log, event("task_started", "a"),
              event("item_completed", "a", item={"type":"UserMessage", "text":"test WS"}),
              event("item_completed", "a", item={"type":"AgentMessage","text":"checking","phase":"commentary"}),
              event("item_completed", "a", item={"type":"AgentMessage","text":"WS down","phase":"final_answer"}),
              event("turn_failed", "a"), event("task_started", "ab"),
              event("item_completed", "ab", item={"type":"AgentMessage","text":"UI passed"}),
              event("task_complete", "ab"))
        self.db(self.c / "thread_history_1.sqlite",
                "INSERT INTO thread_turns VALUES('c1','a','failed',1),('c1','ab','completed',2);")
        page = self.read_json("codex:c1","--turn","a")
        self.assertEqual((page["turn_state"], page["state"]), ("failed", "completed"))
        self.assertEqual(page["turn_id"], "a")
        self.assertEqual(page["latest_turn_id"], "ab")
        self.assertEqual([m["text"] for m in page["messages"]], ["test WS","checking","WS down"])
        self.assertTrue(all(m["turn_id"] == "a" for m in page["messages"]))
        self.assertEqual(page["messages"][-1]["phase"], "final_answer")
        one = self.read_json("c1","--turn","a","-n","1")
        self.assertEqual(one["messages"], page["messages"][-1:])
        later = self.read_json("c1","--since",page["next_cursor"])
        self.assertEqual([m["text"] for m in later["messages"]], ["UI passed"])
        self.assertEqual(later["messages"][0]["turn_id"], "ab")
        bad = self.read_json("c1","--turn","missing",code=1)
        self.assertEqual(bad["status"],"error")
        self.assertNotIn("messages", bad)
        self.cli("read","c1","--turn","a","--since","start",code=2)

    def test_incremental_paging_duplicate_text_partial_writes(self):
        self.setup_codex()
        msg = event("item_completed",item={"type":"AgentMessage","text":"identical"})
        write(self.log, msg, msg, event("item_completed",item={"type":"Reasoning","text":"private"}), msg)
        page = self.read_json("c1","--since","start","-n","1")
        self.assertTrue(page["has_more"])
        self.assertEqual(len(page["messages"]),1)
        cursor = page["next_cursor"]
        self.assertNotIn("identical",cursor)
        rest = self.read_json("c1","--since",cursor,"-n","2")
        self.assertEqual([m["text"] for m in rest["messages"]],["identical"]*2)
        self.assertFalse(rest["has_more"])
        self.assertEqual(rest, self.read_json("c1","--since",cursor,"-n","2"))
        cursor = rest["next_cursor"]
        with self.log.open("ab") as f:
            f.write(json.dumps(msg).encode())
        empty = self.read_json("c1","--since",cursor)
        self.assertFalse(empty["has_messages"])
        self.assertEqual(empty["next_cursor"],cursor)
        with self.log.open("ab") as f:
            f.write(b"\n")
        new = self.read_json("c1","--since",cursor)
        self.assertEqual(len(new["messages"]),1)
        self.assertNotEqual(new["next_cursor"],cursor)

    def test_cursor_rejects_wrong_session_rewrite_and_invalid_input(self):
        self.setup_codex()
        write(self.log,event("item_completed",item={"type":"UserMessage","text":"before"}))
        cursor = self.read_json("c1")["next_cursor"]
        self.db(self.c/"state_10.sqlite","INSERT INTO threads SELECT 'c2',title,cwd,source,archived,updated_at,rollout_path,null FROM threads WHERE id='c1';")
        for key,token in [("c2",cursor),("c1",""),("c1","not-a-cursor"),("c1",cursor+"x")]:
            self.assertEqual(self.read_json(key,"--since",token,code=1)["status"],"error")
        self.log.write_bytes(self.log.read_bytes().replace(b"before",b"after!"))
        self.read_json("c1","--since",cursor,code=1)
        self.log.write_bytes(b"")
        self.read_json("c1","--since",cursor,code=1)

    def test_history_turn_and_forward_pagination(self):
        self.setup_codex()
        db = self.c/"thread_history_1.sqlite"
        self.db(db, "ALTER TABLE thread_items ADD COLUMN turn_id; UPDATE thread_items SET turn_id='old';")
        baseline = self.read_json("c1","--turn","old")
        self.db(db, "", [("INSERT INTO thread_items VALUES(?,?,?,?,?,?)",
                          ("c1","agentMessage",json.dumps({"type":"agentMessage","text":t}),0,i,t))
                          for i,t in [(1,"next"),(2,"last")]])
        page = self.read_json("c1","--since",baseline["next_cursor"],"-n","1")
        self.assertEqual(page["messages"][0]["text"], "next")
        self.assertTrue(page["has_more"])
        page = self.read_json("c1","--since",page["next_cursor"])
        self.assertEqual(page["messages"][0]["turn_id"], "last")
        self.assertFalse(page["has_more"])

    def test_legacy_codex_does_not_duplicate_modern_messages(self):
        self.setup_codex()
        write(self.log,event("agent_message",message="legacy"))
        initial = self.read_json("c1","--since","start")
        self.assertEqual(initial["messages"][0]["text"], "legacy")
        write(self.log,event("item_completed",item={"type":"AgentMessage","text":"modern"}))
        self.assertEqual([m["text"] for m in self.read_json("c1","--since","start")["messages"]], ["modern"])
        self.read_json("c1","--since",initial["next_cursor"],code=1)

    def test_agy_turn_and_empty_baseline(self):
        self.trace.parent.mkdir(parents=True)
        self.trace.touch()
        cursor = self.read_json("agy:agy-one")["next_cursor"]
        write(self.trace, {"type":"USER_INPUT","step_index":0,"content":"A<ADDITIONAL_METADATA>secret"},
              {"type":"PLANNER_RESPONSE","content":"B"}, {"type":"USER_INPUT","step_index":4,"content":"C"})
        rows = self.read_json("agy:agy-one","--since",cursor,"-n","2")
        self.assertTrue(rows["has_more"])
        self.assertEqual([m["text"] for m in rows["messages"]],["A","B"])
        self.assertEqual(self.read_json("agy:agy-one","--turn","0")["messages"],rows["messages"])
        self.assertEqual(self.read_json("agy:agy-one","--since",rows["next_cursor"])["messages"][0]["text"],"C")

    def test_dsh_turn_incremental_and_compression(self):
        write(self.z,{"type":"session","id":"d1"},drow("turn/start",turn=1),
              drow("assistant/message",content="first"),drow("turn/end",turn=1),
              drow("turn/start",turn=2),drow("assistant/message",content="second"))
        a = self.read_json("dsh:d1","--turn","1")
        self.assertEqual([m["text"] for m in a["messages"]],["first"])
        result = self.read_json("dsh:d1","--since",a["next_cursor"])
        self.assertEqual([m["text"] for m in result["messages"]],["second"])
        if dsh.zstd:
            Path(str(self.z)+".zstd").write_bytes(dsh.zstd.compress(self.z.read_bytes()))
            self.z.unlink()
            again = self.read_json("dsh:d1","--since",a["next_cursor"])
            self.assertEqual(again["messages"], result["messages"])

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
