"""Shared test helpers. Every "secret" in the tests is an obvious fake,
assembled at runtime so that no key-shaped string sits in the source."""

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

BRIDGE_PY = os.path.join(ROOT, "bridge.py")


def fake(prefix, filler="FAKE", n=4, tail=""):
    return prefix + filler * n + tail


def make_project(base, name):
    path = os.path.realpath(os.path.join(base, name))
    os.makedirs(os.path.join(path, ".git"))
    return path


def clean_env(**extra):
    env = dict(os.environ)
    for key in ("AGENT_BRIDGE_NAME", "AGENT_BRIDGE_ROOM", "AGENT_BRIDGE_DB", "AGENT_BRIDGE_HOME"):
        env.pop(key, None)
    env.update(extra)
    return env


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="agent-bridge-test-"))
        self.db = os.path.join(self.tmp, "home", ".agent-bridge", "bridge.db")
        self.opened = []

    def tearDown(self):
        for b in self.opened:
            b.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def open(self, name, room="room-a"):
        from agent_bridge.store import Bridge

        b = Bridge(name, room, self.db)
        self.opened.append(b)
        return b


class McpClient:
    """Spawns `bridge.py serve` and speaks JSON-RPC to it over stdio."""

    def __init__(self, name, db, cwd, room=None):
        argv = [sys.executable, "-I", BRIDGE_PY, "serve", "--as", name]
        if room:
            argv += ["--room", room]
        self.proc = subprocess.Popen(
            argv, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=clean_env(AGENT_BRIDGE_DB=db),
        )
        self.lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self.next_id = 0

    def _pump(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def send(self, obj):
        data = obj if isinstance(obj, bytes) else (json.dumps(obj) + "\n").encode("utf-8")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def read(self, timeout=15):
        line = self.lines.get(timeout=timeout)
        if line is None:
            raise EOFError("server closed stdout")
        return json.loads(line)

    def start(self, method, params=None):
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        return self.next_id

    def request(self, method, params=None, timeout=15):
        rid = self.start(method, params)
        reply = self.read(timeout)
        assert reply.get("id") == rid, reply
        return reply

    def call(self, tool, **args):
        return self.request("tools/call", {"name": tool, "arguments": args})["result"]

    def text(self, tool, **args):
        result = self.call(tool, **args)
        return result["content"][0]["text"]

    def handshake(self, version="2025-06-18"):
        reply = self.request(
            "initialize",
            {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}},
        )
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return reply["result"]

    def close(self):
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        self.proc.wait(timeout=15)
        self.proc.stdout.close()
        self.proc.stderr.close()
        return self.proc.returncode


FAKE_TOOL = r'''#!{python}
"""Fake `claude` / `codex` CLI for tests. State lives in $FAKE_TOOL_STATE."""
import json, os, sys
tool = "codex" if os.path.basename(sys.argv[0]) == "codex" else "claude"
state_dir = os.environ["FAKE_TOOL_STATE"]
path = os.path.join(state_dir, tool + ".json")
state = json.load(open(path)) if os.path.exists(path) else {{}}
args = sys.argv[1:]
with open(os.path.join(state_dir, "calls.log"), "a") as log:
    log.write(json.dumps([tool] + args) + "\n")
def save():
    json.dump(state, open(path, "w"))
if args == ["--version"]:
    print("9.9.9 (fake %s)" % tool); sys.exit(0)
if args[:1] != ["mcp"]:
    sys.exit(2)
cmd, name = args[1], args[2]
if cmd == "get":
    entry = state.get(name)
    if not entry:
        print("No MCP server named %s" % name, file=sys.stderr); sys.exit(1)
    if tool == "claude":
        print("%s:\n  Scope: %s\n  Status: ok Connected\n  Type: stdio\n  Command: %s\n  Args: %s\n  Environment:\n    FAKE_SETTING=do-not-print-this-value\n"
              % (name, entry.get("scope", "User config (available in all your projects)"), entry["command"][0], " ".join(entry["command"][1:])))
    else:
        print(json.dumps({{"name": name, "enabled": True, "transport": {{"type": "stdio", "command": entry["command"][0],
              "args": entry["command"][1:], "env": {{"FAKE_SETTING": "do-not-print-this-value"}}}}}}))
    sys.exit(0)
if cmd == "add":
    if name in state:
        print("already exists", file=sys.stderr); sys.exit(1)
    rest = args[3:]
    scope = None
    if "--scope" in rest[: rest.index("--")]:
        scope = rest[rest.index("--scope") + 1]
    state[name] = {{"command": rest[rest.index("--") + 1:], "scope": "User config (available in all your projects)" if scope == "user" or tool == "codex" else "Local config"}}
    save(); print("Added %s" % name); sys.exit(0)
if cmd == "remove":
    if name not in state:
        print("No MCP server named %s" % name, file=sys.stderr); sys.exit(1)
    del state[name]; save(); print("Removed %s" % name); sys.exit(0)
sys.exit(2)
'''


def install_fake_tools(base, claude=True, codex=True):
    """Create fake CLIs. claude goes on PATH; codex hides in a fake VS Code extension."""
    home = os.path.join(base, "home")
    bin_dir = os.path.join(base, "bin")
    state = os.path.join(base, "fake-state")
    for d in (home, bin_dir, state):
        os.makedirs(d, exist_ok=True)
    script = FAKE_TOOL.format(python=sys.executable)
    paths = {}
    if claude:
        p = os.path.join(bin_dir, "claude")
        with open(p, "w") as f:
            f.write(script)
        os.chmod(p, 0o755)
        paths["claude"] = p
    if codex:
        ext = os.path.join(home, ".vscode", "extensions", "openai.chatgpt-1.2.3-darwin-arm64", "bin", "macos-aarch64")
        os.makedirs(ext)
        p = os.path.join(ext, "codex")
        with open(p, "w") as f:
            f.write(script)
        os.chmod(p, 0o755)
        paths["codex"] = p
    env = clean_env(
        HOME=home,
        PATH=bin_dir + os.pathsep + "/usr/bin:/bin",
        FAKE_TOOL_STATE=state,
        AGENT_BRIDGE_DB=os.path.join(home, ".agent-bridge", "bridge.db"),
    )
    return env, state, paths
