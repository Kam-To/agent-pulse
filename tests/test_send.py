import contextlib
import io
import json
import subprocess
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent_pulse import cli, send
from agent_pulse.common import Session


class SendTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.target = Session("codex", "abc12345", "title", folder.name, 1, "completed", "old")
        self.message = "--flag; $(echo test)\n继续验证"
        which = patch.object(send.shutil, "which", return_value="/test/bin/agent")
        which.start()
        self.addCleanup(which.stop)
        run = patch.object(send.subprocess, "run")
        self.run = run.start()
        self.addCleanup(run.stop)

    def response(self, *events, code=0):
        stdout = "\n".join(json.dumps(e) for e in events)
        self.run.return_value = subprocess.CompletedProcess([], code, stdout, "")

    def test_resolve_stdin_and_dry_run(self):
        output = io.StringIO()
        with patch.object(cli.Catalog, "scan", return_value=[self.target]), \
                patch("sys.stdin", io.StringIO(self.message)), contextlib.redirect_stdout(output):
            rc = cli.main(["send", "codex:abc123", "-", "--dry-run", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output.getvalue())["key"], self.target.key)
        self.run.assert_not_called()

    def test_preflight_refuses_ambiguous_and_short_ids(self):
        for spec in ("abc", "abc123", "missing"):
            with patch.object(cli.Catalog, "scan", return_value=[self.target, replace(self.target,id="abc12399")]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertNotEqual(cli.main(["send", spec, "hello", "--json"]), 0)
        self.run.assert_not_called()

    def test_preflight_rejects_busy_and_unusable_sessions(self):
        for attr in [{"state":x} for x in ("waiting_input","waiting_approval","running","unknown")] + [
                {"cwd":""}, {"cwd":"relative"}, {"child":True}, {"id":"--flag"}]:
            with self.assertRaises(ValueError):
                send.deliver(replace(self.target, **attr), self.message)
        with self.assertRaises(ValueError):
            send.deliver(self.target, " \n")
        self.run.assert_not_called()

    def test_agy_uses_exact_conversation(self):
        s = replace(self.target, agent="agy")
        self.response({"status":"SUCCESS","conversation_id":s.id,"response":"OK\n"})
        self.assertEqual(send.deliver(s, self.message)["reply"], "OK")
        cmd, kwargs = self.run.call_args.args[0], self.run.call_args.kwargs
        self.assertEqual(cmd[1:3],["--conversation",s.id])
        self.assertEqual(cmd[-1],"--print=" + self.message)
        self.assertEqual(kwargs["cwd"], s.cwd)
        self.assertFalse(kwargs.get("shell"))

    def test_dsh_requires_turn_end_in_same_session(self):
        s = replace(self.target, agent="dsh")
        meta = {"type":"session","sessionId":s.id}
        end = {"type":"status","phase":"turn_end","turn":2,"reason":{"kind":"completed"}}
        final = {"type":"final","text":"answer"}
        self.response(meta,end,final)
        result = send.deliver(s,self.message)
        self.assertEqual((result["reply"],result["turn_id"]),("answer","2"))
        self.assertEqual(self.run.call_args.args[0][1:],["headless","--json","--session-id",s.id,"-"])
        self.assertEqual(self.run.call_args.kwargs["input"],self.message)
        self.response(meta,final)
        self.assertNotEqual(send.deliver(s,self.message)["status"],"completed")

    def test_wrong_session_cannot_succeed(self):
        for agent, reply in [("agy", {"status":"SUCCESS","conversation_id":"other","response":"oops"}),
                             ("dsh", {"type":"session","sessionId":"other"})]:
            self.response(reply)
            result = send.deliver(replace(self.target,agent=agent),self.message)
            self.assertEqual(result["status"],"unknown")
            self.assertNotIn("reply",result)

    def test_timeout_never_retries(self):
        self.run.side_effect = subprocess.TimeoutExpired(["agent"], 1)
        self.assertEqual(send.deliver(self.target, self.message)["status"],"unknown")
        self.run.assert_called_once()

    def test_codex_receipt_does_not_prove_completion(self):
        qid = "11111111-1111-1111-1111-111111111111"
        self.run.return_value = subprocess.CompletedProcess([],0,"Queued message "+qid,"resume failed")
        result = send.deliver(self.target, self.message, timeout=0)
        self.assertEqual((result["status"], result["queue_id"]), ("queued", qid))
        self.assertEqual(self.run.call_args.args[0][1:],["queue","--resume","--thread",self.target.id,
                                                         "--message="+self.message])
        self.run.assert_called_once()

    def test_codex_verifies_exact_new_turn(self):
        path = Path(self.target.cwd) / "rollout.jsonl"
        row = replace(self.target,turn="new",path=path)
        with path.open("w") as stream:
            for turn, role, text, phase in [("old","UserMessage","prior",None),
                                            ("old","AgentMessage","old answer","final_answer"),
                                            ("new","UserMessage",self.message,None),
                                            ("new","AgentMessage","working","commentary"),
                                            ("new","AgentMessage","result","final_answer")]:
                item = dict(type=role,text=text,phase=phase)
                event = dict(type="item_completed",item=item,turn_id=turn)
                stream.write(json.dumps(dict(type="event_msg",payload=event)) + "\n")
        self.assertIsNone(send.codex_result(row, "prior"))
        with patch.object(send.codex.Index, "scan", return_value=[row]):
            result = send.wait_codex(self.target,self.message,time.monotonic()+2)
        self.assertEqual(result, {"status":"completed","turn_id":"new","reply":"result"})
