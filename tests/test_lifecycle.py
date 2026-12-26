import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_pulse import actions, cli, dsh, jobs, runtime, send
from agent_pulse.common import Session

EXE = Path(__file__).resolve().parents[1] / "agpulse"


class Lifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.base = base
        env = patch.dict(os.environ, AGPULSE_HOME=str(base / "ipc"), CODEX_HOME=str(base/"codex"),
                         DSH_HOME=str(base/"dsh"), ANTIGRAVITY_HOME=str(base/"agy"))
        env.start()
        self.addCleanup(env.stop)
        self.s = Session("codex", "abc12345", "", str(base), 1, "completed", "first")

    def test_create_cli(self):
        for agent in ("codex", "agy", "dsh"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["create",agent,"-w",str(self.base),"hello","--dry-run","--json"])
            self.assertEqual(rc,0)
            self.assertEqual(json.loads(out.getvalue())["agent"],agent)

    def test_create_verifies_id_and_reply(self):
        dat = [{"type":"thread.started","thread_id":self.s.id},
               {"type":"item.completed","item":{"type":"agent_message","text":"ok"}},
               {"type":"turn.completed"}]
        self.assertEqual(actions.created_reply(self.s,"\n".join(map(json.dumps,dat)))["reply"],"ok")
        dat[0]["thread_id"] = "other"
        with self.assertRaises(ValueError):
            actions.created_reply(self.s,"\n".join(map(json.dumps,dat)))

    def test_created_streams(self):
        self.s.agent = "agy"
        rows = [{"event":"init","conversation_id":self.s.id},
                {"event":"result","result":{"status":"SUCCESS","conversation_id":self.s.id,"response":"ok"}}]
        self.assertEqual(actions.created_reply(self.s, "\n".join(map(json.dumps,rows)))["reply"], "ok")
        self.s.agent = "dsh"
        rows = [{"type":"session","sessionId":self.s.id},
                {"type":"status","phase":"turn_end","turn":1,"reason":{"kind":"completed"}},
                {"type":"final","text":"done"}]
        self.assertEqual(actions.created_reply(self.s, "\n".join(map(json.dumps,rows)))["reply"], "done")

    def test_resume_codex_explicit_id_no_second_delivery(self):
        with patch.object(actions.shutil, "which", return_value="/test/codex"), \
             patch.object(jobs, "run", side_effect=subprocess.TimeoutExpired(["codex"], 1)) as job:
            status = actions.resume(self.s, "next", 1, False)
        self.assertEqual(status["status"], "unknown")
        job.assert_called_once()
        self.assertEqual(job.call_args.args[0][1:3], ["exec", "resume"])
        self.assertEqual(job.call_args.args[0][-2:], [self.s.id, "-"])
        self.assertEqual(job.call_args.kwargs["input"], "next")

    def test_stop_dry_run_no_contact(self):
        with patch.object(jobs, "stop") as cancel, patch.object(actions.live, "interrupt") as interrupt:
            self.assertEqual(actions.stop(self.s,True)["status"],"dry_run")
            cancel.assert_not_called()
            interrupt.assert_not_called()

    def test_resume_defaults(self):
        with patch.object(cli.Catalog,"scan",return_value=[self.s]), \
             patch.object(actions,"resume",return_value={"status":"completed"}) as mock, \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["resume",self.s.key]),0)
            self.assertEqual(mock.call_args.args[1],actions.CONTINUE)

    def test_stop_only_targets_expected_turn(self):
        self.s.state = "running"
        with patch.object(jobs,"stop",return_value=False),patch.object(actions.live,"interrupt",return_value=False) as rpc:
            self.assertEqual(actions.stop(self.s,False)["status"],"unsupported")
            rpc.assert_called_once_with(self.s)
            self.s.agent = "agy"
            self.assertEqual(actions.stop(self.s,False)["status"],"unsupported")
            self.assertEqual(rpc.call_count,1)

    def test_early_interrupt_is_not_a_delivery_confirmation(self):
        self.s.state="interrupted"
        with patch.object(send.codex,"read",return_value=[]):
            self.assertEqual(send.codex_result(self.s,"hello")["status"],"unknown")

    def test_dsh_aborted_without_end_record(self):
        import fcntl
        d = self.base/"dsh/sessions/project/sid"
        d.mkdir(parents=True)
        with (d/"session.v4.jsonl").open("w") as f:
            print(json.dumps({"type":"session","id":"sid"}),file=f)
            print(json.dumps({"type":"turn/start","time":time.time(),"data":{"turn":1}}),file=f)
        index = dsh.Index()
        with (d/"session.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(index.scan()[0].state,"running")
        self.assertEqual(index.scan()[0].state,"interrupted")

    def test_stop_owned_process(self):
        import concurrent.futures
        script = 'import time; print(\'{"type":"thread.started","thread_id":"abc12345"}\',flush=True);time.sleep(12)'
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            result=pool.submit(jobs.run,[sys.executable,"-c",script],agent="codex",sid=None,
                               cwd=str(self.base),input=None,timeout=6)
            for _ in range(150):
                if Path(runtime.endpoint(self.s.key)).exists() or result.done():
                    break
                time.sleep(.02)
            if result.done():
                result.result()
            self.assertFalse(jobs.stop("codex:different"))
            self.assertTrue(jobs.stop(self.s.key))
            self.assertTrue(result.result(timeout=5).stopped)
        self.assertFalse(jobs.stop(self.s.key))

    def test_daemon_two_subscribers(self):
        import select
        path = self.base/"agy/brain/aid/.system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text('{"type":"USER_INPUT","content":"first"}\n')
        def command(*args):
            return json.loads(subprocess.check_output([sys.executable,str(EXE),*args,"--json"],timeout=10))
        processes=[]
        try:
            status = command("daemon","start","--interval","0.2")
            self.assertEqual(status["pid"],command("daemon","start")["pid"])
            self.assertEqual(command("list","--daemon")[0]["id"],"aid")
            for _ in range(2):
                p=subprocess.Popen([sys.executable,str(EXE),"watch","--daemon","--initial","--json"],
                                   stdout=subprocess.PIPE)
                processes.append(p)
                self.assertTrue(select.select([p.stdout],[],[],4)[0])
                self.assertEqual(json.loads(p.stdout.readline())["event"],"session.snapshot")
            with path.open("a") as f:
                print('{"type":"PLANNER_RESPONSE","content":"done"}',file=f)
            for p in processes:
                self.assertTrue(select.select([p.stdout],[],[],4)[0])
                self.assertEqual(json.loads(p.stdout.readline())["event"],"session.updated")
        finally:
            command("daemon","stop")
            for p in processes:
                if p.poll() is None:
                    p.terminate()
                p.wait(timeout=5)
                p.stdout.close()
        self.assertEqual(command("daemon","status")["status"],"stopped")
