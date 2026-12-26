import contextlib
import json
import os
import struct
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from agent_pulse import cli, desktop, dispatch, live, receipts, runtime, send
from agent_pulse.common import Session


class WindowSocket:
    """Fragment frames, include unrelated notifications and reverse owner replies."""

    def __init__(self):
        self.buffer = bytearray()
        self.requests = []
        self.pending = []

    def settimeout(self, timeout):
        pass

    def recv(self, count):
        block = self.buffer[:min(3, count)]
        del self.buffer[:len(block)]
        return block

    def push(self, value):
        body = json.dumps(value).encode()
        self.buffer.extend(struct.pack("<I", len(body)) + body)

    def sendall(self, data):
        assert len(data) == struct.unpack("<I", data[:4])[0] + 4
        req = json.loads(data[4:])
        self.requests.append(req)
        result = dict(type="response", requestId=req["requestId"], resultType="success")
        if req.get("method") == "initialize":
            self.push(dict(type="client-discovery-request", requestId="external"))
            self.push(dict(result, result=dict(clientId="local")))
        if req.get("method") == "thread-owner-discovery":
            self.pending.append(dict(result, handledByClientId=req["params"]["conversationId"] + "-owner"))
            if len(self.pending) == 2:
                for answer in reversed(self.pending):
                    self.push(answer)
        if req.get("method") == "thread-follower-start-turn":
            self.push(dict(result, handledByClientId="one-owner", result={"result":{"turn":{"id":"new"}}}))


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.log = self.home / "rollout.jsonl"
        self.log.touch()
        p = patch.dict(os.environ, AGPULSE_HOME=str(self.home/"state"), CODEX_HOME=str(self.home))
        p.start()
        self.addCleanup(p.stop)
        self.s = Session("codex", "abc123456", "", str(self.home), 3, "completed", "old", self.log)
        self.prompt = "private test prompt"
        self.scan = patch("agent_pulse.codex.Index.scan", return_value=[self.s])
        self.scan.start()
        self.addCleanup(self.scan.stop)

    def test_desktop_exact_owner_visible_input(self):
        sock = WindowSocket()
        gui = desktop.Window(sock, time.monotonic()+2)
        self.assertEqual(dict(gui.owners(["one", "two"])), {"one":"one-owner", "two":"two-owner"})
        self.assertEqual(gui.start("one", "one-owner", "m", "hello"), "new")
        req = sock.requests[-1]
        self.assertEqual(req["targetClientId"], "one-owner")
        start = req["params"]["turnStart"]
        self.assertEqual(start["request"]["threadId"], "one")
        self.assertEqual(start["request"]["input"][0]["text"], "hello")
        self.assertFalse(start["context"])
        self.assertFalse(sock.requests[1]["response"]["canHandle"])

    def test_origin_is_not_ownership_and_dry_run_is_read_only(self):
        self.s.originator = "Codex Desktop"
        self.assertIsNone(self.s.delivery()["host"])
        self.s.desktop_writer = True
        self.assertEqual(self.s.delivery()["host"], "desktop")
        self.assertEqual(self.s.delivery()["availability"], "unconfirmed")
        for route in ["gui","app-server"]:
            with self.assertRaises(ValueError):
                dispatch.dispatch(self.s,self.prompt,1,True,route)
        self.s.server = "idle"
        self.assertEqual(dispatch.dispatch(self.s,self.prompt,1,True)["route"], "app-server")
        self.s.window = "owner"
        self.assertEqual(dispatch.dispatch(self.s,self.prompt,1,True)["route"], "gui")
        self.assertFalse((self.home/"state").exists())

    def test_files_only_and_route_transitions(self):
        args = cli.parser().parse_args(["list","--files-only","--agent","codex"])
        with patch.object(live, "windows") as win, patch.object(live, "probe") as probe:
            cli.Catalog(args).scan()
            win.assert_not_called()
            probe.assert_not_called()
        self.assertEqual(cli.diff(self.s,replace(self.s,window="new")), "session.updated")
        for state in ("running","waiting_approval","waiting_input","unknown"):
            self.assertEqual(replace(self.s,state=state,window="window").delivery()["availability"], "blocked")

    def test_durable_claim_replay_and_collision(self):
        def queue(*args, on_queue, **kw):
            self.assertEqual(receipts.lookup("first")["status"], "unknown")
            on_queue("real-q")
            self.assertEqual(receipts.lookup("first")["queue_id"], "real-q")
            return dict(status="completed", turn_id="new", reply="secret answer")
        with patch.object(send, "deliver", side_effect=queue) as run:
            a = dispatch.dispatch(self.s,self.prompt,5,False,message_id="first")
            self.assertEqual(a["reply"], "secret answer")
            self.s.state = "running"
            b = dispatch.dispatch(self.s,self.prompt,5,False,message_id="first")
            self.assertTrue(b["duplicate"])
            self.assertEqual(b["turn_id"], "new")
            with self.assertRaises(ValueError):
                dispatch.dispatch(self.s,"changed",5,False,message_id="first")
            with self.assertRaises(ValueError):
                dispatch.dispatch(replace(self.s,id="other"),self.prompt,5,False,message_id="first")
            run.assert_called_once()
        raw = (self.home/"state/deliveries.sqlite3").read_bytes()
        self.assertNotIn(self.prompt.encode(),raw)
        self.assertNotIn(b"secret answer",raw)

    def test_gui_uncertain_never_switches_transports(self):
        def window(rows):
            rows[0].window = "owner"
        with patch.object(live,"windows",side_effect=window), patch.object(dispatch,"start_gui",side_effect=TimeoutError) as start, patch.object(send,"deliver") as queue:
            for _ in range(2):
                self.assertEqual(dispatch.dispatch(self.s,self.prompt,1,False,message_id="t")["status"], "unknown")
            start.assert_called_once()
            queue.assert_not_called()

    def test_server_checks_exact_thread_and_idle_again(self):
        for sid, state in [(self.s.id,"active"),("other","idle"),(self.s.id,"idle")]:
            c = Mock()
            c.rpc.side_effect = [{"thread":{"id":sid,"status":{"type":state}}},{"turn":{"id":"new"}}]
            with patch.object(live,"connection",return_value=contextlib.nullcontext(c)):
                if state == "active" or sid != self.s.id:
                    with self.assertRaises(dispatch.Unavailable):
                        dispatch.start_server(self.s,self.prompt,"cid",2)
                    self.assertEqual(c.rpc.call_count,1)
                else:
                    self.assertEqual(dispatch.start_server(self.s,self.prompt,"cid",2),"new")
                    self.assertEqual(c.rpc.call_args.args[0],"turn/start")
                    self.assertEqual(c.rpc.call_args.args[1]["threadId"],self.s.id)

    def event(self, kind, tid, **extra):
        with self.log.open("a") as f:
            print(json.dumps(dict(type="event_msg",payload=dict(type=kind,turn_id=tid,**extra))),file=f)

    def test_reconcile_after_timeout_and_later_turn(self):
        self.event("item_completed","earlier",item=dict(type="UserMessage",text=self.prompt))
        receipts.claim("m", self.s, self.prompt, "queue")
        self.assertIsNone(receipts.claim("m", self.s, self.prompt, "queue"))
        self.assertEqual(receipts.lookup("m")["status"], "unknown")
        self.event("item_completed","t",item=dict(type="UserMessage",text=self.prompt))
        self.assertEqual(receipts.lookup("m")["status"], "started")
        self.event("item_completed","t",item=dict(type="AgentMessage",text="answer",phase="final_answer"))
        self.event("task_complete","t")
        self.event("task_started","next")
        result = receipts.lookup("m")
        self.assertEqual((result["status"],result["turn_id"]),("completed","t"))
        self.assertNotIn("reply",result)

    def test_wrong_client_or_ambiguous_text_cannot_succeed(self):
        receipts.claim("via_gui", self.s, self.prompt, "gui")
        receipts.claim("via_q", self.s, self.prompt, "queue")
        for tid in ("new1","new2"):
            self.event("item_completed",tid,item=dict(type="UserMessage",text=self.prompt,client_id="someone"))
            self.event("task_complete",tid)
        self.assertEqual(receipts.lookup("via_gui")["status"],"unknown")
        self.assertEqual(receipts.lookup("via_q")["status"],"unknown")

    def test_same_session_lock_and_released_claim(self):
        with runtime.delivery_lock(self.s.key), self.assertRaises(ValueError):
            dispatch.dispatch(self.s,self.prompt,1,False,message_id="busy")
        with self.assertRaises(ValueError):
            receipts.lookup("busy")

    def test_window_changed_after_selection(self):
        gui = Mock()
        gui.owners.return_value = [(self.s.id, "owner2")]
        self.s.window = "owner1"
        with patch.object(desktop,"connect",return_value=contextlib.nullcontext(gui)):
            with self.assertRaises(dispatch.Unavailable):
                dispatch.start_gui(self.s,self.prompt,"id",1)
        gui.start.assert_not_called()

    def test_direct_ack_is_not_completion(self):
        def idle(rows):
            rows[0].server = "idle"
        with patch.object(live.Live,"update",side_effect=idle), \
             patch.object(dispatch,"start_server",return_value="ack") as start, \
             patch.object(send,"deliver") as queue:
            r = dispatch.dispatch(self.s,self.prompt,0,False,message_id="test-id")
            self.assertEqual((r["route"],r["status"],r["turn_id"]), ("app-server","started","ack"))
            start.assert_called_once()
            queue.assert_not_called()
        self.event("item_completed","other",item=dict(type="UserMessage",text=self.prompt))
        self.event("task_complete","other")
        self.assertEqual(receipts.lookup("test-id")["status"], "started")
        self.event("item_completed","ack",item=dict(type="UserMessage",text=self.prompt))
        self.event("turn_aborted","ack")
        self.assertEqual(receipts.lookup("test-id")["status"], "interrupted")

    def test_writer_file_alone_cannot_establish_ownership(self):
        locks = self.home / "thread-writer-locks"
        locks.mkdir()
        path = locks / (self.s.id+".lock")
        path.touch()
        writer = Mock(stdout=f"p123\nccodex\nu{os.getuid()}\nf1\nn{path}\n")
        with patch("sys.platform", "darwin"), patch("subprocess.run") as cmd:
            cmd.side_effect = [writer, Mock(stdout="123 /usr/bin/codex")]
            self.assertFalse(desktop.desktop_writers([self.s.id]))
            cmd.side_effect = [writer, Mock(stdout="123 /Applications/Codex.app/Contents/Resources/codex")]
            self.assertEqual(desktop.desktop_writers([self.s.id]), {self.s.id})
