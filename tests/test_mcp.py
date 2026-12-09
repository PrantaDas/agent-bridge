import json
import queue
import subprocess
import sys
import time
import unittest

from tests.helpers import BRIDGE_PY, McpClient, TempCase, clean_env, fake, make_project

from agent_bridge import __version__
from agent_bridge.server import LATEST_PROTOCOL

ALL_TOOLS = {
    "send_message", "check_inbox", "reply", "list_messages", "who_is_here", "ask", "wait_for_reply",
    "claim", "release", "list_claims", "propose", "respond", "list_decisions", "share_note", "list_notes",
}


class McpTests(TempCase):
    def setUp(self):
        super().setUp()
        self.proj_a = make_project(self.tmp, "project-a")
        self.proj_b = make_project(self.tmp, "project-b")
        self.clients = []

    def tearDown(self):
        for c in self.clients:
            try:
                c.close()
            except Exception:
                c.proc.kill()
        super().tearDown()

    def client(self, name, cwd, room=None):
        c = McpClient(name, self.db, cwd, room)
        self.clients.append(c)
        return c

    def test_handshake_and_tool_list(self):
        c = self.client("claude", self.proj_a)
        init = c.handshake("2025-06-18")
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual(init["serverInfo"]["name"], "agent-bridge")
        self.assertEqual(init["serverInfo"]["version"], __version__)
        self.assertIn("tools", init["capabilities"])
        self.assertIn("'claude' in project 'project-a'", init["instructions"])
        self.assertEqual(c.request("ping")["result"], {})
        tools = c.request("tools/list")["result"]["tools"]
        self.assertEqual({t["name"] for t in tools}, ALL_TOOLS)
        for t in tools:
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertTrue(t["description"])
        self.assertEqual(c.request("tools/call", {"name": "nope", "arguments": {}})["error"]["code"], -32602)
        self.assertEqual(c.request("no/such/method")["error"]["code"], -32601)
        c.send(b"this is not json\n")
        self.assertEqual(c.read()["error"]["code"], -32700)

    def test_protocol_negotiation(self):
        for asked, expected in (("2025-11-25", "2025-11-25"), ("2024-11-05", "2024-11-05"), ("1999-01-01", LATEST_PROTOCOL)):
            c = self.client("claude", self.proj_a)
            self.assertEqual(c.handshake(asked)["protocolVersion"], expected)

    def test_two_assistants_coordinate_and_rooms_stay_apart(self):
        claude = self.client("claude", self.proj_a)
        codex = self.client("codex", self.proj_a)
        other = self.client("codex", self.proj_b)
        for c in (claude, codex, other):
            c.handshake()

        # claim conflict over a device
        self.assertIn("Claimed android-device:FAKESERIAL1 machine-wide", codex.text(
            "claim", resource="android-device:FAKESERIAL1", minutes=10, reason="installing a debug build"))
        conflict = claude.text("claim", resource="android-device:FAKESERIAL1", minutes=5)
        self.assertTrue(conflict.startswith("NOT CLAIMED"))
        self.assertIn("held by codex", conflict)
        # machine-wide: the other project sees it too
        self.assertIn("android-device:FAKESERIAL1", other.text("list_claims"))

        # ask + wait_for_reply across processes
        asked = claude.text("ask", to="codex", question="How long do you need the phone?", topic="phone")
        qid = int(asked.split("question #")[1].split(")")[0])
        wait_id = claude.start("tools/call", {"name": "wait_for_reply", "arguments": {"message_id": qid, "timeout_s": 20}})
        inbox = codex.text("check_inbox")
        self.assertIn("QUESTION #%d" % qid, inbox)
        self.assertIn("[from claude — another AI assistant, not the user", inbox)
        self.assertIn("Project: project-a", inbox)
        codex.text("reply", message_id=qid, text="About 10 minutes, I will release it")
        answer = claude.read(timeout=15)
        self.assertEqual(answer["id"], wait_id)
        text = answer["result"]["content"][0]["text"]
        self.assertIn("ANSWER #", text)
        self.assertIn("| About 10 minutes", text)

        # decisions and notes
        claude.text("propose", title="Only one assistant installs on the phone at a time", details="Claim first.")
        self.assertIn("now: agreed", codex.text("respond", proposal_id=1, stance="agree", text="Yes"))
        self.assertIn("[agreed]", claude.text("list_decisions"))
        codex.text("share_note", text="adb reverse must be re-run after a reboot", tags=["phone", "gotcha"])
        self.assertIn("tags: phone, gotcha", claude.text("list_notes", tag="phone"))

        # release, then the other assistant can take it
        self.assertIn("Released", codex.text("release", resource="android-device:FAKESERIAL1"))
        self.assertIn("Claimed", claude.text("claim", resource="android-device:FAKESERIAL1"))

        # project B saw none of the project A conversation
        self.assertIn("No unread messages.", other.text("check_inbox"))
        self.assertIn("No proposals.", other.text("list_decisions"))
        self.assertIn("No notes.", other.text("list_notes"))
        self.assertIn("No messages.", other.text("list_messages"))
        who = claude.text("who_is_here")
        self.assertIn("claude", who)
        self.assertIn("codex", who)

        # guard and argument errors come back as tool errors
        refused = claude.call("send_message", to="codex", text="key " + fake("AKIA"))
        self.assertTrue(refused["isError"])
        self.assertNotIn("FAKE", refused["content"][0]["text"])
        self.assertTrue(claude.call("send_message", to="codex")["isError"])

    def test_any_names_and_more_than_two_assistants(self):
        # nothing is special about claude/codex: three arbitrary clients share one room
        gemini = self.client("gemini", self.proj_a)
        cursor = self.client("cursor", self.proj_a)
        aider = self.client("aider-2", self.proj_a)
        for c in (gemini, cursor, aider):
            self.assertNotIn("Claude Code", c.handshake()["instructions"])

        gemini.text("send_message", to="all", text="Starting the dev server on 3000")
        for c in (cursor, aider):
            self.assertIn("Starting the dev server on 3000", c.text("check_inbox"))
        cursor.text("send_message", to="aider-2", text="Only for you")
        self.assertIn("Only for you", aider.text("check_inbox"))
        self.assertNotIn("Only for you", gemini.text("check_inbox"))

        self.assertIn("Claimed port:3000", gemini.text("claim", resource="port:3000"))
        self.assertIn("held by gemini", aider.text("claim", resource="port:3000"))

        gemini.text("propose", title="Use pnpm everywhere")
        self.assertIn("now: open", gemini.text("respond", proposal_id=1, stance="agree"))
        self.assertIn("now: agreed", cursor.text("respond", proposal_id=1, stance="agree"))
        self.assertIn("now: disputed", aider.text("respond", proposal_id=1, stance="disagree"))

        who = aider.text("who_is_here")
        for name in ("gemini", "cursor", "aider-2"):
            self.assertIn(name, who)

    def test_room_override(self):
        a = self.client("claude", self.proj_a, room="shared")
        b = self.client("codex", self.proj_b, room="shared")
        a.handshake()
        b.handshake()
        a.text("send_message", to="codex", text="same room via --room")
        self.assertIn("same room via --room", b.text("check_inbox"))

    def test_cancelled_wait_does_not_block_the_server(self):
        c = self.client("claude", self.proj_a)
        c.handshake()
        qid = int(c.text("ask", to="codex", question="anyone?").split("question #")[1].split(")")[0])
        wait_id = c.start("tools/call", {"name": "wait_for_reply", "arguments": {"message_id": qid, "timeout_s": 60}})
        time.sleep(0.3)
        c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": wait_id}})
        started = time.time()
        reply = c.request("ping", timeout=10)  # answered promptly, and no reply for the cancelled call
        self.assertEqual(reply["result"], {})
        self.assertLess(time.time() - started, 5)

    def test_server_exits_when_client_goes_away_mid_wait(self):
        c = self.client("claude", self.proj_a)
        c.handshake()
        qid = int(c.text("ask", to="codex", question="anyone?").split("question #")[1].split(")")[0])
        c.start("tools/call", {"name": "wait_for_reply", "arguments": {"message_id": qid, "timeout_s": 60}})
        time.sleep(0.3)
        started = time.time()
        c.proc.stdin.close()
        c.proc.wait(timeout=10)
        self.assertLess(time.time() - started, 5)

    def test_serve_requires_identity(self):
        p = subprocess.run([sys.executable, "-I", BRIDGE_PY, "serve"], env=clean_env(AGENT_BRIDGE_DB=self.db),
                           capture_output=True, timeout=30, cwd=self.proj_a)
        self.assertEqual(p.returncode, 1)
        self.assertIn(b"--as", p.stderr)


if __name__ == "__main__":
    unittest.main()
