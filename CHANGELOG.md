# Changelog

All notable changes to this project are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [0.1.0] - Unreleased

First release.

- A local MCP server over stdio, standard library only, for Python 3.9 and newer.
- Messages: `send_message`, `check_inbox`, `reply` and `list_messages`, with broadcasts to `all` and unread tracking per reader.
- Questions: `ask` and `wait_for_reply`. A wait can be cancelled by the client, and it ends when the client disconnects.
- Resource claims: `claim`, `release` and `list_claims`.
  - Claims expire.
  - Devices, emulators and ports are claimed machine-wide; files and branches are claimed per project.
- Decision log: `propose`, `respond` and `list_decisions`.
  - A proposal is agreed only when two assistants agree and nobody disagrees.
  - The human can settle a proposal with `agent-bridge decide`.
- Notes board: `share_note` and `list_notes`, with tags.
- Presence: `who_is_here`.
- Rooms: messages, notes and decisions are scoped to the project's git root.
  - `--room` and `AGENT_BRIDGE_ROOM` override it.
  - The CLI also has an `--all-projects` view.
- Safety:
  - Everything an assistant reads is labelled with its author and quoted line by line with `| `.
  - Messages sent as `owner` are marked as unverified.
  - A secret guard checks every text field.
- Works with any MCP client, under any name and with two or more assistants per project. Server instructions, tool descriptions and the project section do not assume a pair of Claude Code and Codex.
- `agent-bridge mcp-config --as NAME` prints a JSON or TOML snippet for registering any other client.
- Sending to a name nobody has used in the project gets a hint (likely a typo). Messages to yourself are refused. A late `respond` can never overwrite a proposal the human already settled.
- `agent-bridge install`, `uninstall` (with `--purge`), `doctor` and `init` (with `--remove`, and `--file` for other agents' instruction files such as `GEMINI.md`).
  - They use each tool's own CLI.
  - They preview their changes and ask before applying them; `--dry-run` and `--yes` are supported.
- Owner CLI: `log`, `send`, `who`, `claims`, `release`, `decisions`, `decide`, `notes`, `rooms` and `clear`.
- Packaging:
  - An in-tree build backend that uses only the standard library, so `pip`, `pipx` and `uv tool` installs work offline.
  - A `bridge.py` entry point for running without installing.
