"""`agent-bridge worker`, driven by a fake agent so no real assistant runs."""

import io
import os
import sys
import textwrap
import unittest
from unittest import mock

from tests.helpers import BRIDGE_PY, ROOT, TempCase, make_project

from agent_bridge import worker as wk
from agent_bridge.store import BridgeError
from agent_bridge.tools import call_tool

FAKE_AGENT = textwrap.dedent('''
    import os, sys, time
    sys.path.insert(0, sys.argv[1])
    from agent_bridge.store import Bridge
    db, behaviour = sys.argv[2], sys.argv[3]
    prompt = sys.stdin.read()
    with open(os.path.join(os.path.dirname(db), "prompts.txt"), "a") as f:
        f.write(prompt + "\\n----\\n")
    if behaviour == "sleep":
        time.sleep(30)
    if behaviour == "ignore":
        sys.exit(0)
    b = Bridge(os.environ["AGENT_BRIDGE_NAME"], os.environ["AGENT_BRIDGE_ROOM"], db)
    for m in b.inbox():
        if m["kind"] == "question" or m["reply_to"] is None:
            b.reply(m["id"], "auto: " + m["body"])
''')


class WorkerTests(TempCase):
    def setUp(self):
        super().setUp()
        self.proj = make_project(self.tmp, "proj")
        self.room = self.proj
        self.script = os.path.join(self.tmp, "fake_agent.py")
        with open(self.script, "w") as f:
            f.write(FAKE_AGENT)
        self.home = os.path.join(self.tmp, "home")
        patcher = mock.patch.dict(os.environ, {"AGENT_BRIDGE_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def worker(self, name="helper", behaviour="answer", **kw):
        b = self.open(name, self.room)
        cmd = [sys.executable, "-I", self.script, ROOT, self.db, behaviour]
        self.out = io.StringIO()
        w = wk.Worker(b, self.proj, "custom", "read-only", cmd, out=self.out, **kw)
        b.register_worker(w.pid, "custom", "read-only")
        return w

    def prompts(self):
        path = os.path.join(os.path.dirname(self.db), "prompts.txt")
        if not os.path.exists(path):
            return ""
        with open(path) as f:
            return f.read()

    def test_question_wakes_the_agent_and_gets_answered(self):
        w = self.worker()
        tester = self.open("tester", self.room)
        qid = tester.ask("helper", "Which port does the dev server use?")
        self.assertEqual(w.tick(), 0)
        answer = tester.inbox()[0]
        self.assertEqual((answer["kind"], answer["reply_to"], answer["body"]),
                         ("answer", qid, "auto: Which port does the dev server use?"))
        prompt = self.prompts()
        self.assertIn("as 'helper' in project 'proj'", prompt)
        self.assertIn("read-only", prompt)
        self.assertIn("Call check_inbox", prompt)
        self.assertIsNone(w.tick())  # nothing new: no second run

    def test_replies_and_answers_never_wake_a_worker(self):
        a, b = self.worker("alpha"), self.open("beta", self.room)
        b_worker_view = self.open("beta", self.room)
        mid = b.send("alpha", "Please review the parser")
        self.assertEqual(a.tick(), 0)  # alpha's agent replies to beta
        self.assertEqual(b_worker_view.wake_candidates(), [])  # the reply does not wake beta
        qid = b.ask("alpha", "Done yet?")
        a.tick()
        self.assertEqual(b_worker_view.wake_candidates(), [])  # nor does the answer
        self.assertEqual(len(b.inbox()), 2)  # both still arrive normally
        self.assertTrue(mid and qid)

    def test_broadcast_questions_wake_broadcast_messages_do_not(self):
        w = self.worker()
        owner = self.open("owner", self.room)
        owner.send("all", "FYI: dev server on 3000")
        self.assertEqual(w.pending(), [])
        qid = owner.ask("all", "Who is touching the auth module?")
        self.assertEqual(w.pending(), [qid])

    def test_waits_while_a_chat_uses_the_same_name(self):
        w = self.worker(idle_minutes=5)
        self.open("helper", self.room).heartbeat()  # an open chat as 'helper'
        self.open("tester", self.room).ask("helper", "Are you there?")
        self.assertIsNone(w.tick())
        self.assertIn("a chat is using 'helper'", self.out.getvalue())
        w.idle_s = 0
        self.assertEqual(w.tick(), 0)

    def test_own_runs_do_not_count_as_a_chat(self):
        w = self.worker(idle_minutes=5)
        tester = self.open("tester", self.room)
        tester.ask("helper", "first")
        self.open("helper", self.room).heartbeat()
        w.idle_s = 0
        w.tick()
        w.idle_s = 300
        w.b.heartbeat()  # presence written during the run, before last_run_end
        w.last_run_end = w.b.last_seen() + 1
        tester.ask("helper", "second")
        self.assertEqual(w.tick(), 0)

    def test_rate_limit(self):
        w = self.worker(max_runs_per_hour=1)
        tester = self.open("tester", self.room)
        tester.ask("helper", "one")
        self.assertEqual(w.tick(), 0)
        tester.ask("helper", "two")
        self.assertIsNone(w.tick())
        self.assertIn("is the limit", self.out.getvalue())

    def test_unread_messages_are_reported_and_not_retried(self):
        w = self.worker(behaviour="ignore")
        self.open("tester", self.room).ask("helper", "hello?")
        self.assertEqual(w.tick(), 0)
        self.assertIn("did not read #", self.out.getvalue())
        self.assertIsNone(w.tick())
        with open(w.log) as f:
            log = f.read()
        self.assertIn("exit 0", log)
        self.assertEqual(oct(os.stat(w.log).st_mode & 0o777), "0o600")

    def test_timeout_stops_the_run(self):
        w = self.worker(behaviour="sleep", timeout_s=1)
        self.open("tester", self.room).ask("helper", "slow?")
        self.assertEqual(w.tick(), 124)
        self.assertIn("was stopped", self.out.getvalue())

    def test_one_worker_per_name_and_visible_to_others(self):
        w = self.worker()
        other = self.open("helper", self.room)
        holder = other.register_worker(os.getppid(), "custom", "read-only")
        self.assertIsNotNone(holder)
        self.assertEqual(holder["pid"], w.pid)
        tester = self.open("tester", self.room)
        who = call_tool(tester, "who_is_here", {})
        self.assertIn("headless worker", who)
        self.assertIn("helper (custom, read-only)", who)
        self.assertNotIn("Note:", call_tool(tester, "send_message", {"to": "helper", "text": "hi"}))
        w.b.unregister_worker(w.pid)
        self.assertEqual(tester.workers(), [])


class CommandTests(TempCase):
    def build(self, agent, mode="read-only", **kw):
        with mock.patch.object(wk, "find_binary", return_value="/bin/" + agent):
            return wk.build_command(agent, "helper", "/p", "/p", mode, **kw)

    def test_claude_preset(self):
        cmd = self.build("claude")
        self.assertEqual(cmd[:2], ["/bin/claude", "-p"])
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "default")
        tools = cmd[cmd.index("--allowedTools") + 1].split(",")
        self.assertEqual(tools, ["mcp__agent-bridge", "Read", "Grep", "Glob"])
        mcp = cmd[cmd.index("--mcp-config") + 1]
        self.assertIn('"serve", "--as", "helper", "--room", "/p"', mcp)

        cmd = self.build("claude", "workspace-write", allow_tools=["Bash(npm test)"])
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "acceptEdits")
        self.assertIn("Edit", cmd[cmd.index("--allowedTools") + 1])
        self.assertIn("Bash(npm test)", cmd[cmd.index("--allowedTools") + 1])

    def test_codex_preset(self):
        cmd = self.build("codex")
        self.assertEqual(cmd[:2], ["/bin/codex", "exec"])
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertEqual(cmd[-1], "-")  # prompt on stdin
        self.assertTrue(any(a.startswith("mcp_servers.agent-bridge.args=[") and '"helper"' in a for a in cmd))
        self.assertEqual(self.build("codex", "workspace-write")[cmd.index("--sandbox") + 1], "workspace-write")
        with self.assertRaises(BridgeError):
            self.build("codex", allow_tools=["Bash"])

    def test_custom_and_missing_agents(self):
        self.assertEqual(wk.build_command("custom", "h", "/p", "/p", "read-only", ["x", "--y"]), ["x", "--y"])
        with self.assertRaises(BridgeError):
            wk.build_command("custom", "h", "/p", "/p", "read-only", [])
        with mock.patch.object(wk, "find_binary", return_value=None), self.assertRaises(BridgeError):
            wk.build_command("codex", "h", "/p", "/p", "read-only")

    def test_cli_once_and_dry_run(self):
        import subprocess

        from tests.helpers import clean_env

        proj = make_project(self.tmp, "cli")
        env = clean_env(AGENT_BRIDGE_DB=self.db, AGENT_BRIDGE_HOME=os.path.join(self.tmp, "home"))
        script = os.path.join(self.tmp, "fake_agent.py")
        with open(script, "w") as f:
            f.write(FAKE_AGENT)
        run = lambda *a: subprocess.run([sys.executable, "-I", BRIDGE_PY] + list(a), env=env, cwd=proj,
                                        capture_output=True, timeout=60)
        p = run("worker", "--as", "helper", "--agent", "custom", "--dry-run", "--", "mytool", "--stdin")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"mytool --stdin", p.stdout)
        self.open("tester", proj).ask("helper", "ping?")
        p = run("worker", "--as", "helper", "--agent", "custom", "--once", "--",
                sys.executable, "-I", script, ROOT, self.db, "answer")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(b"waking helper", p.stdout)
        self.assertEqual(self.open("tester", proj).inbox()[0]["body"], "auto: ping?")
        self.assertEqual(self.open("tester", proj).workers(), [])  # unregistered on exit


if __name__ == "__main__":
    unittest.main()
