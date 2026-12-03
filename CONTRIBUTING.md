# Contributing

Thanks for helping. A few ground rules keep agent-bridge easy to install and trust.

## Principles

- **Standard library only, Python 3.9 or newer.** Don't add runtime or build dependencies. Check that new code runs on 3.9: no `match`, no `X | Y` type hints, no `tomllib`.
- **Local only.** No network calls and no telemetry. Text written to the bridge goes into the SQLite database and nowhere else. Never log message bodies.
- **Use the tools' own CLIs.** `install` and `uninstall` change Claude Code and Codex only through `claude mcp …` and `codex mcp …`. Don't edit their config files directly. Always show the plan and ask before changing anything.
- **Stay agent-neutral.** The server, tool descriptions and project section must work for any MCP client and any number of assistants. Don't hard-code `claude` or `codex` outside the `install`/`uninstall`/`doctor` helpers.
- **Safety framing stays.** Any new tool that returns text another identity wrote must label it with `frame_for()` and quote it with `quote()`. Any new free-text field must go through `guard()`.
- **Never print secrets.** The guard's errors never repeat what it matched. `doctor` never prints environment values from tool configs.

## Layout

```
agent_bridge/
  store.py         SQLite schema and operations: rooms, messages, claims, decisions, notes
  guard.py         secret detection
  tools.py         MCP tool definitions, dispatch and the safety framing
  server.py        JSON-RPC over stdio
  integrations.py  install / uninstall / doctor / init
  cli.py           the `agent-bridge` command
bridge.py          entry point for running without installing
build_backend/     the standard-library PEP 517 backend used by pip, pipx and uv
tests/             unittest suite
```

## Tests

```sh
python3 -I -m unittest                          # the fast suite, a few seconds
AGENT_BRIDGE_SLOW_TESTS=1 python3 -I -m unittest     # also an offline pip install into a temp venv
AGENT_BRIDGE_REAL_CLI_TESTS=1 python3 -I -m unittest # also the real claude/codex CLIs, pointed at temp config dirs
```

The install tests use fake `claude` and `codex` executables in a temporary HOME. No test touches your real tool configs or `~/.agent-bridge`.

Secrets in tests must be obvious fakes built at runtime, for example `"AKIA" + "FAKE" * 4`, so the source never holds a key-shaped string.

## Changes to the database schema

Bump `SCHEMA_VERSION` in `store.py` and add a migration step in `Bridge._migrate`. An older copy refuses to open a newer database rather than corrupting it.

## Releasing

1. Update `__version__` in `agent_bridge/__init__.py` and `version` in `pyproject.toml`. A test keeps the two in step.
2. Add an entry to `CHANGELOG.md`.
3. Run the full suite, including the slow tests.
