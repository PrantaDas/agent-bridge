import os
import subprocess
import sys
import unittest

from tests.helpers import BRIDGE_PY, TempCase, clean_env, make_project

from agent_bridge import __version__
from agent_bridge.cli import parse_age
from agent_bridge.store import Bridge, BridgeError


class OwnerCliTests(TempCase):
    def setUp(self):
        super().setUp()
        self.proj_a = make_project(self.tmp, "app-one")
        self.proj_b = make_project(self.tmp, "app-two")
        self.env = clean_env(AGENT_BRIDGE_DB=self.db)

    def cli(self, *args, cwd=None):
        p = subprocess.run([sys.executable, "-I", BRIDGE_PY] + list(args), env=self.env, cwd=cwd or self.proj_a,
                           capture_output=True, timeout=30)
        return p.returncode, p.stdout.decode() + p.stderr.decode()

    def test_send_log_rooms_and_all_projects(self):
        rc, out = self.cli("send", "--to", "codex", "--topic", "phone", "Leave", "the", "phone", "alone")
        self.assertEqual(rc, 0, out)
        self.assertIn("from owner to codex in app-one", out)
        self.cli("send", "--to", "all", "hello project two", cwd=self.proj_b)
        rc, out = self.cli("log")
        self.assertIn("Leave the phone alone", out)
        self.assertNotIn("hello project two", out)
        rc, out = self.cli("log", "--all-projects")
        self.assertIn("hello project two", out)
        self.assertIn("@app-two", out)
        rc, out = self.cli("log", "--room", self.proj_b)
        self.assertIn("hello project two", out)
        rc, out = self.cli("rooms")
        self.assertIn("app-one", out)
        self.assertIn("app-two", out)
        codex = Bridge("codex", self.proj_a, self.db)
        self.opened.append(codex)
        self.assertEqual(codex.inbox()[0]["sender"], "owner")
        self.assertEqual(self.cli("send", "--to", "codex", "password=" + "fakeplaceholder1")[0], 1)

    def test_claims_release_decide_notes_clear(self):
        claude = Bridge("claude", self.proj_a, self.db)
        codex = Bridge("codex", self.proj_a, self.db)
        self.opened += [claude, codex]
        claude.claim("emulator", 30, "UI tests")
        did = codex.propose("Use the staging API for demos")
        codex.share_note("Idea: cache the fixtures", ["idea"])

        rc, out = self.cli("claims", cwd=self.proj_b)  # machine-wide, visible from another project
        self.assertIn("emulator", out)
        self.assertIn("machine-wide", out)
        rc, out = self.cli("release", "emulator")
        self.assertIn("was held by claude", out)
        self.assertEqual(claude.claims(), [])

        rc, out = self.cli("decisions")
        self.assertIn("[open]", out)
        rc, out = self.cli("decide", str(did), "--accept", "--note", "Go ahead")
        self.assertEqual(rc, 0, out)
        self.assertIn("accepted-by-human", out)
        self.assertEqual(codex.get_decision(did)["status"], "accepted-by-human")
        notice = claude.inbox()
        self.assertEqual(notice[0]["sender"], "owner")
        self.assertIn("accepted by the human", notice[0]["body"])

        rc, out = self.cli("notes", "--tag", "idea")
        self.assertIn("cache the fixtures", out)
        rc, out = self.cli("who", "--all-projects")
        self.assertEqual(rc, 0, out)

        rc, out = self.cli("clear", "--older-than", "0", "--everything")
        self.assertIn("1 notes", out)
        self.assertIn("1 decisions", out)

    def test_version_and_help(self):
        self.assertIn("agent-bridge " + __version__, self.cli("--version")[1])
        self.assertEqual(self.cli()[0], 2)

    def test_parse_age(self):
        self.assertEqual(parse_age("7d"), 7 * 86400)
        self.assertEqual(parse_age("12h"), 12 * 3600)
        self.assertEqual(parse_age("30m"), 1800)
        self.assertEqual(parse_age("0"), 0)
        with self.assertRaises(BridgeError):
            parse_age("soon")


if __name__ == "__main__":
    unittest.main()
