"""Command line interface: `agent-bridge <command>` (or `python3 bridge.py <command>`)."""

import argparse
import os
import re
import sys
import time
from datetime import datetime
from typing import Any, List, Optional

from agent_bridge import __version__
from agent_bridge.store import ALL_ROOMS, OWNER, Bridge, BridgeError, resolve_room, room_label


def parse_age(text: str) -> float:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*$", text or "")
    if not m:
        raise BridgeError("age must look like 7d, 12h, 30m or 0")
    return float(m.group(1)) * {"": 86400, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]


def _ts(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")


def _indent(text: Optional[str], prefix: str = "    ") -> str:
    return "\n".join(prefix + l for l in (text or "").splitlines() or [""])


def _scope_args(p: argparse.ArgumentParser) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--room", help="project folder or room name (default: git root of the current folder)")
    g.add_argument("--all-projects", action="store_true", help="show every project")


def _room_arg(args: argparse.Namespace) -> Any:
    return ALL_ROOMS if getattr(args, "all_projects", False) else None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-bridge",
        description="Let AI coding assistants on this machine message each other, claim shared resources, "
        "agree on decisions and share notes. Works with any MCP client. Local only.",
    )
    parser.add_argument("--version", action="version", version="agent-bridge %s" % __version__)
    parser.add_argument("--db", help="database path (default ~/.agent-bridge/bridge.db, or $AGENT_BRIDGE_DB)")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser("serve", help="run the MCP server on stdio (what the assistants start)")
    p.add_argument("--as", dest="as_name", help="identity: any short lowercase name, such as frontend or tests (or $AGENT_BRIDGE_NAME)")
    p.add_argument("--room", help="room override (default: git root of the folder the server starts in)")

    for name, text in (("install", "register the server with tools that have their own MCP command (see --only); "
                        "for any other client use mcp-config"),
                       ("uninstall", "undo install")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--yes", "-y", action="store_true", help="do not ask for confirmation")
        p.add_argument("--dry-run", action="store_true", help="show what would change and stop")
        p.add_argument("--only", choices=["claude", "codex"], help="only this tool (default: every supported tool that is found)")
        if name == "uninstall":
            p.add_argument("--purge", action="store_true", help="also delete the message database")

    p = sub.add_parser("doctor", help="check registration, database and tool versions")
    p.add_argument("--project", help="project folder to check (default: current)")

    p = sub.add_parser("mcp-config", help="print an MCP config snippet for any other client (Cursor, Gemini CLI, ...)")
    p.add_argument("--as", dest="as_name", required=True, help="the name this client will use, e.g. gemini or cursor")
    p.add_argument("--format", choices=["json", "toml"], default="json",
                   help="json: the common mcpServers shape (default); toml: for clients configured in TOML")
    p.add_argument("--room", help="pin a room instead of following the git root the client starts in")

    p = sub.add_parser(
        "worker",
        help="answer the bridge without an open chat: start an agent headlessly, sandboxed, when it gets messages",
        description="Watch NAME's inbox in a project. When a new message or question arrives, start the agent "
        "non-interactively in the project folder, sandboxed, and let it read its inbox and reply. Replies and "
        "answers never wake it, so workers cannot loop. Use a custom agent with: --agent custom -- CMD ARGS "
        "(the prompt is sent on stdin; the agent must have the agent-bridge MCP server under the same name).",
    )
    p.add_argument("--as", dest="as_name", required=True, help="the name to answer as, e.g. codex")
    p.add_argument("--agent", choices=["claude", "codex", "custom"], required=True,
                   help="which agent to start (custom: give the command after --)")
    p.add_argument("--project", help="project folder (default: git root of the current folder)")
    p.add_argument("--room", help="room override (default: the project's git root)")
    p.add_argument("--write", action="store_true",
                   help="let the agent change files in the project (default: read-only sandbox)")
    p.add_argument("--allow-tool", dest="allow_tools", action="append", default=[], metavar="TOOL",
                   help="extra tool the claude agent may use, e.g. 'Bash(npm test)'; repeatable")
    p.add_argument("--interval", type=float, default=5, help="seconds between inbox checks (default 5)")
    p.add_argument("--idle-minutes", type=float, default=5,
                   help="while a chat uses the same name, wait until it has been idle this long (default 5; 0 = never wait)")
    p.add_argument("--max-runs-per-hour", type=int, default=12, help="rate limit (default 12)")
    p.add_argument("--timeout", type=float, default=900, help="seconds before a run is stopped (default 900)")
    p.add_argument("--once", action="store_true", help="check once, run if needed, then exit (for cron/launchd)")
    p.add_argument("--dry-run", action="store_true", help="print the command and prompt, start nothing")
    p.add_argument("custom", nargs="*", help=argparse.SUPPRESS)

    p = sub.add_parser("init", help="add a coordination section to this project's agent instruction files")
    p.add_argument("--project", help="project folder (default: git root of the current folder)")
    p.add_argument("--file", dest="files", action="append", metavar="PATH",
                   help="instruction file to manage, relative to the project; repeat for several "
                   "(default: CLAUDE.md and AGENTS.md). E.g. --file AGENTS.md --file GEMINI.md")
    p.add_argument("--yes", "-y", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--remove", action="store_true", help="remove the section instead")

    p = sub.add_parser("log", help="print recent messages")
    _scope_args(p)
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--topic")

    p = sub.add_parser("send", help="send a message (as 'owner' unless --as is given)")
    p.add_argument("--as", dest="as_name", help="sender name (default owner)")
    p.add_argument("--to", required=True, help="recipient: an assistant's name, or all")
    p.add_argument("--room", help="project folder or room name (default: current project)")
    p.add_argument("--topic")
    p.add_argument("text", nargs="+")

    p = sub.add_parser("who", help="who used the bridge recently")
    _scope_args(p)
    p.add_argument("--minutes", type=int, default=15)

    p = sub.add_parser("claims", help="list active resource claims")
    _scope_args(p)

    p = sub.add_parser("release", help="force-release a claim held by anyone (human override)")
    p.add_argument("resource")
    p.add_argument("--room", help="project for file:/branch: claims (default: current project)")

    p = sub.add_parser("decisions", help="show the decision log")
    _scope_args(p)
    p.add_argument("--status", choices=["all", "open", "agreed", "disputed", "final"], default="all")
    p.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("decide", help="settle a proposal as the human (overrides the assistants)")
    p.add_argument("proposal_id", type=int)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--accept", action="store_true")
    g.add_argument("--reject", action="store_true")
    p.add_argument("--note", help="optional note the assistants will see")

    p = sub.add_parser("notes", help="show the notes board")
    _scope_args(p)
    p.add_argument("--tag")
    p.add_argument("--limit", type=int, default=20)

    sub.add_parser("rooms", help="list projects that have bridge activity")

    p = sub.add_parser("clear", help="delete old messages")
    p.add_argument("--older-than", default="7d", help="e.g. 7d, 12h, 30m; 0 deletes everything")
    p.add_argument("--everything", action="store_true", help="also notes, decisions and claims")
    return parser


def _identity(value: Optional[str], default: Optional[str]) -> str:
    name = value or os.environ.get("AGENT_BRIDGE_NAME") or default
    if not name:
        raise BridgeError("say who this server is with --as NAME (for example --as frontend) or $AGENT_BRIDGE_NAME")
    return name


def _print_room_header(b: Bridge, room: Any) -> None:
    if room is ALL_ROOMS:
        print("All projects")
    else:
        print("Project: %s  (%s)" % (b.room_label, b.room))


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    if args.db:
        os.environ["AGENT_BRIDGE_DB"] = os.path.abspath(os.path.expanduser(args.db))

    try:
        if args.command == "serve":
            from agent_bridge.server import run

            return run(_identity(args.as_name, None), resolve_room(args.room))

        if args.command == "worker":
            from agent_bridge import worker

            return worker.main(
                args.as_name, args.agent, args.project, args.room,
                "workspace-write" if args.write else "read-only", args.custom, args.allow_tools,
                args.interval, args.idle_minutes, args.max_runs_per_hour, args.timeout, args.once, args.dry_run,
            )

        if args.command in ("install", "uninstall", "doctor", "init", "mcp-config"):
            from agent_bridge import integrations as ig

            if args.command == "install":
                return ig.install(args.yes, args.dry_run, args.only)
            if args.command == "uninstall":
                return ig.uninstall(args.yes, args.dry_run, args.purge, args.only)
            if args.command == "doctor":
                return ig.doctor(args.project)
            if args.command == "mcp-config":
                return ig.mcp_config(args.as_name, args.format, args.room)
            return ig.init(args.project, args.yes, args.dry_run, args.remove, args.files)

        if args.command == "send":
            b = Bridge(_identity(args.as_name, OWNER), resolve_room(args.room))
            mid = b.send(args.to, " ".join(args.text), args.topic)
            print("Sent message #%d from %s to %s in %s." % (mid, b.me, args.to.strip().lower(), b.room_label))
            return 0

        room_value = getattr(args, "room", None)
        b = Bridge(OWNER, resolve_room(room_value))
        scope = _room_arg(args)

        if args.command == "log":
            _print_room_header(b, scope)
            rows = b.recent(topic=args.topic, limit=args.limit, room=scope)
            if not rows:
                print("No messages.")
            for r in rows:
                head = "#%d  %s  %s -> %s" % (r["id"], _ts(r["created_at"]), r["sender"], r["recipient"])
                if r["kind"] != "message":
                    head += "  %s" % r["kind"].upper()
                if r["topic"]:
                    head += "  [%s]" % r["topic"]
                if r["reply_to"]:
                    head += "  (re #%d)" % r["reply_to"]
                if scope is ALL_ROOMS:
                    head += "  @%s" % room_label(r["room"])
                print(head)
                print(_indent(r["body"]))
            return 0

        if args.command == "who":
            _print_room_header(b, scope)
            rows = b.who(args.minutes, room=scope)
            if not rows:
                print("Nobody in the last %d minutes." % args.minutes)
            now = time.time()
            for r in rows:
                where = "  @%s" % room_label(r["room"]) if scope is ALL_ROOMS else ""
                print("%-12s last seen %ds ago%s" % (r["name"], int(now - r["last_seen"]), where))
            for w in b.workers(room=scope):
                where = "  @%s" % room_label(w["room"]) if scope is ALL_ROOMS else ""
                print("%-12s headless worker (%s, %s, pid %d)%s" % (w["name"], w["agent"], w["mode"], w["pid"], where))
            return 0

        if args.command == "claims":
            _print_room_header(b, scope)
            rows = b.claims(room=scope)
            if not rows:
                print("No active claims.")
            for r in rows:
                where = "machine-wide" if r["scope"] == "*" else "project %s" % room_label(r["scope"])
                print("%-32s %-8s until %s (%s)" % (r["resource"], r["holder"],
                                                     datetime.fromtimestamp(r["expires_at"]).strftime("%H:%M"), where))
                if r["reason"]:
                    print(_indent(r["reason"]))
            return 0

        if args.command == "release":
            row = b.release(args.resource, force=True)
            print("Released %s (was held by %s)." % (row["resource"], row["holder"]))
            return 0

        if args.command == "decisions":
            _print_room_header(b, scope)
            rows = b.decisions(status=args.status, limit=args.limit, room=scope)
            if not rows:
                print("No proposals.")
            for d in rows:
                stances = ", ".join("%s: %s" % kv for kv in sorted(b.stances(d).items()))
                where = "  @%s" % room_label(d["room"]) if scope is ALL_ROOMS else ""
                print("#%d  [%s]  by %s  %s  (%s)%s" % (d["id"], d["status"], d["proposer"], _ts(d["created_at"]), stances, where))
                print(_indent(d["title"]))
                if d["details"]:
                    print(_indent(d["details"], "      "))
                for r in b.responses(d["id"]):
                    print("    -> %s %s%s" % (r["responder"], r["stance"], (": " + r["body"].splitlines()[0]) if r["body"] else ""))
                if d["human_note"]:
                    print("    human note: %s" % d["human_note"])
            return 0

        if args.command == "decide":
            d = b.settle(args.proposal_id, accept=bool(args.accept), note=args.note)
            print("Proposal #%d is now %s." % (d["id"], d["status"]))
            notice = Bridge(OWNER, d["room"])
            notice.send("all", "Proposal #%d (%s) was %s by the human from the CLI."
                        % (d["id"], d["title"][:80], "accepted" if args.accept else "rejected"), "decisions")
            notice.close()
            return 0

        if args.command == "notes":
            _print_room_header(b, scope)
            rows = b.notes(tag=args.tag, limit=args.limit, room=scope)
            if not rows:
                print("No notes.")
            for n in rows:
                where = "  @%s" % room_label(n["room"]) if scope is ALL_ROOMS else ""
                tags = "  [%s]" % n["tags"] if n["tags"] else ""
                print("#%d  %s  by %s%s%s" % (n["id"], _ts(n["created_at"]), n["author"], tags, where))
                print(_indent(n["body"]))
            return 0

        if args.command == "rooms":
            rows = b.rooms()
            if not rows:
                print("No activity yet.")
            for r in rows:
                print("%-24s %4d messages  last %s  %s" % (room_label(r["room"]), r["messages"],
                                                          _ts(r["last"]) if r["last"] else "-", r["room"]))
            return 0

        if args.command == "clear":
            counts = b.clear(parse_age(args.older_than), everything=args.everything)
            print("Deleted " + ", ".join("%d %s" % (n, k) for k, n in counts.items()) + ".")
            return 0
    except BridgeError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
