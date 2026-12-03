"""install / uninstall / doctor / init, run against fake `claude` and `codex`
CLIs in a temporary HOME. Real tool configs are never touched.

Set AGENT_BRIDGE_REAL_CLI_TESTS=1 to also exercise the real CLIs, still
pointed at throwaway config folders (CLAUDE_CONFIG_DIR / CODEX_HOME).
"""

import glob
import json
import os
import shutil
import subprocess
import sys
import unittest

from tests.helpers import BRIDGE_PY, TempCase, clean_env, install_fake_tools, make_project

from agent_bridge import integrations as ig


def run(env, *args, cwd=None, stdin=None):
    p = subprocess.run([sys.executable, "-I", BRIDGE_PY] + list(args), env=env, cwd=cwd,
                       capture_output=True, timeout=120, input=stdin)
    return p.returncode, p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")


def registrations(state):
    out = {}
    for tool in ("claude", "codex"):
        path = os.path.join(state, tool + ".json")
        if os.path.exists(path):
            with open(path) as f:
                out[tool] = json.load(f)
        else:
            out[tool] = {}
    return out


class InstallTests(TempCase):
    def setUp(self):
        super().setUp()
        self.env, self.state, self.paths = install_fake_tools(self.tmp)

    def test_dry_run_and_no_tty_change_nothing(self):
        rc, out = run(self.env, "install", "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("claude mcp add agent-bridge --scope user --", out.replace(self.paths["claude"], "claude"))
        self.assertIn("bundled with the ChatGPT/Codex editor extension", out)
        self.assertIn("Dry run", out)
        self.assertEqual(registrations(self.state), {"claude": {}, "codex": {}})
        rc, out = run(self.env, "install", stdin=b"")  # not a terminal, no --yes
        self.assertEqual(rc, 1)
        self.assertIn("--yes", out)
        self.assertEqual(registrations(self.state), {"claude": {}, "codex": {}})

    def test_install_doctor_reinstall_uninstall(self):
        rc, out = run(self.env, "install", "--yes")
        self.assertEqual(rc, 0, out)
        regs = registrations(self.state)
        self.assertEqual(regs["claude"]["agent-bridge"]["command"], [ig.stable_python(), BRIDGE_PY, "serve", "--as", "claude"])
        self.assertEqual(regs["codex"]["agent-bridge"]["command"], [ig.stable_python(), BRIDGE_PY, "serve", "--as", "codex"])

        rc, out = run(self.env, "doctor")
        self.assertEqual(rc, 0, out)
        self.assertIn("server starts and answers", out)
        self.assertIn("9.9.9 (fake claude)", out)
        self.assertIn("9.9.9 (fake codex)", out)
        self.assertIn("--as claude", out)
        self.assertIn("--as codex", out)
        self.assertNotIn("do-not-print-this-value", out)  # env values from tool configs never shown
        self.assertIn("All good.", out)

        rc, out = run(self.env, "install", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("already registered", out)
        self.assertIn("Nothing to change", out)

        # a stale registration gets replaced
        regs = registrations(self.state)
        regs["codex"]["agent-bridge"]["command"] = ["/old/path/agent-bridge", "serve", "--as", "codex"]
        with open(os.path.join(self.state, "codex.json"), "w") as f:
            json.dump(regs["codex"], f)
        rc, out = run(self.env, "doctor")
        self.assertEqual(rc, 0, out)
        self.assertIn("differs from the command", out)
        rc, out = run(self.env, "install", "--yes", "--only", "codex")
        self.assertEqual(rc, 0, out)
        self.assertIn("remove the existing", out)
        self.assertEqual(registrations(self.state)["codex"]["agent-bridge"]["command"][1], BRIDGE_PY)

        rc, out = run(self.env, "uninstall", "--yes", "--purge")
        self.assertEqual(rc, 0, out)
        self.assertEqual(registrations(self.state), {"claude": {}, "codex": {}})
        self.assertFalse(os.path.exists(self.env["AGENT_BRIDGE_DB"]))
        rc, out = run(self.env, "doctor")
        self.assertEqual(rc, 1)
        self.assertIn("not registered", out)

    def test_missing_tools_are_skipped(self):
        shutil.rmtree(os.path.join(self.env["HOME"], ".vscode"))
        os.remove(self.paths["claude"])
        rc, out = run(self.env, "install", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("Claude Code: not found", out)
        self.assertIn("Codex: not found", out)

    def test_server_command_choices(self):
        self.assertEqual(ig.server_command("/x/bin/agent-bridge"), ["/x/bin/agent-bridge"])
        self.assertEqual(ig.server_command("/anything/else.py"), [ig.stable_python(), BRIDGE_PY])

    def test_codex_found_in_extension_folder(self):
        old = os.environ.get("HOME"), os.environ.get("PATH")
        os.environ["HOME"], os.environ["PATH"] = self.env["HOME"], self.env["PATH"]
        try:
            self.assertEqual(ig.find_codex()[0], self.paths["codex"])
            self.assertEqual(ig.find_claude()[0], self.paths["claude"])
        finally:
            os.environ["HOME"], os.environ["PATH"] = old


class InitTests(TempCase):
    def setUp(self):
        super().setUp()
        self.proj = make_project(self.tmp, "proj")
        self.env = clean_env(AGENT_BRIDGE_DB=self.db, HOME=os.path.join(self.tmp, "home"))
        self.original = "# My project\n\nExisting rules stay.\n"
        with open(os.path.join(self.proj, "CLAUDE.md"), "w") as f:
            f.write(self.original)

    def read(self, name):
        with open(os.path.join(self.proj, name)) as f:
            return f.read()

    def test_dry_run_and_no_tty_change_nothing(self):
        rc, out = run(self.env, "init", "--dry-run", cwd=self.proj)
        self.assertEqual(rc, 0, out)
        self.assertIn("append the agent-bridge section", out)
        self.assertIn("create with the agent-bridge section", out)
        self.assertFalse(os.path.exists(os.path.join(self.proj, "AGENTS.md")))
        rc, out = run(self.env, "init", cwd=self.proj, stdin=b"")
        self.assertEqual(rc, 1)
        self.assertEqual(self.read("CLAUDE.md"), self.original)

    def test_add_update_remove(self):
        sub = os.path.join(self.proj, "src")
        os.makedirs(sub)
        rc, out = run(self.env, "init", "--yes", cwd=sub)  # finds the git root from a subfolder
        self.assertEqual(rc, 0, out)
        claude, agents = self.read("CLAUDE.md"), self.read("AGENTS.md")
        self.assertTrue(claude.startswith(self.original.rstrip("\n")))
        for text in (claude, agents):
            self.assertEqual(text.count(ig.MARK_START), 1)
            self.assertIn("check_inbox", text)
            self.assertIn("claim", text)
        rc, out = run(self.env, "init", "--yes", cwd=self.proj)
        self.assertIn("Nothing to change", out)

        edited = self.read("AGENTS.md").replace("Start of every task", "OLD WORDING")
        with open(os.path.join(self.proj, "AGENTS.md"), "w") as f:
            f.write("# Agents\n\n" + edited + "\nAfter the section.\n")
        rc, out = run(self.env, "init", "--yes", cwd=self.proj)
        self.assertIn("update the agent-bridge section", out)
        agents = self.read("AGENTS.md")
        self.assertNotIn("OLD WORDING", agents)
        self.assertTrue(agents.startswith("# Agents"))
        self.assertIn("After the section.", agents)

        rc, out = run(self.env, "init", "--remove", "--yes", cwd=self.proj)
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.read("CLAUDE.md"), self.original)
        self.assertNotIn(ig.MARK_START, self.read("AGENTS.md"))
        self.assertIn("After the section.", self.read("AGENTS.md"))

    def test_symlinked_and_damaged_files(self):
        os.remove(os.path.join(self.proj, "CLAUDE.md"))
        with open(os.path.join(self.proj, "AGENTS.md"), "w") as f:
            f.write("# Shared\n")
        os.symlink("AGENTS.md", os.path.join(self.proj, "CLAUDE.md"))
        rc, out = run(self.env, "init", "--yes", cwd=self.proj)
        self.assertEqual(rc, 0, out)
        self.assertIn("same file", out)
        self.assertTrue(os.path.islink(os.path.join(self.proj, "CLAUDE.md")))
        self.assertEqual(self.read("AGENTS.md").count(ig.MARK_START), 1)

        with open(os.path.join(self.proj, "AGENTS.md"), "w") as f:
            f.write("# Shared\n" + ig.MARK_START + "\nhalf a section\n")
        rc, out = run(self.env, "init", "--yes", cwd=self.proj)
        self.assertIn("markers are damaged", out)
        self.assertEqual(self.read("AGENTS.md"), "# Shared\n" + ig.MARK_START + "\nhalf a section\n")


    def test_custom_instruction_files(self):
        files = ("--file", "GEMINI.md", "--file", ".github/copilot-instructions.md")
        rc, out = run(self.env, "init", "--yes", *files, cwd=self.proj)
        self.assertEqual(rc, 0, out)
        self.assertIn(".github/copilot-instructions.md: create", out)
        for name in ("GEMINI.md", ".github/copilot-instructions.md"):
            self.assertEqual(self.read(name).count(ig.MARK_START), 1)
        self.assertEqual(self.read("CLAUDE.md"), self.original)  # defaults untouched when --file is given
        self.assertFalse(os.path.exists(os.path.join(self.proj, "AGENTS.md")))

        rc, out = run(self.env, "init", "--remove", "--yes", *files, cwd=self.proj)
        self.assertEqual(rc, 0, out)
        self.assertNotIn(ig.MARK_START, self.read("GEMINI.md"))

        for bad in ("../outside.md", "/tmp/abs.md", "~/x.md"):
            rc, out = run(self.env, "init", "--yes", "--file", bad, cwd=self.proj)
            self.assertEqual(rc, 1, bad)
            self.assertIn("--file", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "outside.md")))


class McpConfigTests(TempCase):
    def setUp(self):
        super().setUp()
        self.env = clean_env(AGENT_BRIDGE_DB=self.db, HOME=os.path.join(self.tmp, "home"))

    def test_json_and_toml_snippets(self):
        rc, out = run(self.env, "mcp-config", "--as", "Gemini", cwd=self.tmp)
        self.assertEqual(rc, 0, out)
        entry = json.loads(out)["mcpServers"]["agent-bridge"]
        self.assertEqual([entry["command"]] + entry["args"], [ig.stable_python(), BRIDGE_PY, "serve", "--as", "gemini"])

        rc, out = run(self.env, "mcp-config", "--as", "cursor", "--room", "shared", "--format", "toml", cwd=self.tmp)
        self.assertEqual(rc, 0, out)
        self.assertIn("[mcp_servers.agent-bridge]", out)
        self.assertIn('"serve", "--as", "cursor", "--room", "shared"]', out)

        for bad in ("all", "has space"):
            rc, out = run(self.env, "mcp-config", "--as", bad, cwd=self.tmp)
            self.assertEqual(rc, 1, bad)


@unittest.skipUnless(os.environ.get("AGENT_BRIDGE_REAL_CLI_TESTS") == "1", "set AGENT_BRIDGE_REAL_CLI_TESTS=1")
class RealCliTests(TempCase):
    """Uses the real claude / codex binaries, pointed at throwaway config folders."""

    def test_install_doctor_uninstall_with_real_clis(self):
        claude = shutil.which("claude")
        codex = shutil.which("codex") or next(iter(sorted(glob.glob(os.path.expanduser(ig.CODEX_EXTENSION_GLOBS[0])))), None)
        if not claude or not codex:
            self.skipTest("needs both claude and codex")
        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir)
        for name, target in (("claude", claude), ("codex", codex)):
            os.symlink(target, os.path.join(bin_dir, name))
        env = clean_env(
            PATH=bin_dir + os.pathsep + "/usr/bin:/bin",
            CLAUDE_CONFIG_DIR=os.path.join(self.tmp, "claude-config"),
            CODEX_HOME=os.path.join(self.tmp, "codex-home"),
            AGENT_BRIDGE_DB=self.db,
        )
        os.makedirs(env["CODEX_HOME"])
        rc, out = run(env, "install", "--yes", cwd=self.tmp)
        self.assertEqual(rc, 0, out)
        rc, out = run(env, "doctor", cwd=self.tmp)
        self.assertEqual(rc, 0, out)
        self.assertIn("Connected", out)
        rc, out = run(env, "uninstall", "--yes", cwd=self.tmp)
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()
