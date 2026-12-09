"""SQLite storage for agent-bridge.

One database per user (default ~/.agent-bridge/bridge.db) shared by every
assistant process. WAL mode plus short IMMEDIATE transactions make it safe
for several processes at once. Everything except machine-wide resource claims
is scoped to a room, which is normally the project's git root.
"""

import os
import re
import sqlite3
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from agent_bridge.guard import find_secret_in

BROADCAST = "all"
OWNER = "owner"
ALL_ROOMS = object()  # sentinel: query every room

MESSAGE_RETENTION = 7 * 86400
NOTE_RETENTION = 90 * 86400
DECISION_RETENTION = 90 * 86400
PRESENCE_RETENTION = 7 * 86400

MAX_TEXT = 4000
MAX_TITLE = 200
MAX_CLAIM_MINUTES = 8 * 60
DEFAULT_CLAIM_MINUTES = 30

NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
TOPIC_RE = re.compile(r"^[A-Za-z0-9 ._:/+#-]{1,64}$")
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._:/+-]{0,31}$")
RESOURCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+=-]{0,199}$")

# Claims on these resource kinds only matter inside one project. Everything
# else (devices, emulators, ports, memory, ...) is shared by the whole machine.
ROOM_SCOPED_KINDS = ("file", "path", "dir", "branch", "task", "area", "module")
MACHINE_SCOPE = "*"

STANCES = ("agree", "disagree", "comment")
FINAL_STATUSES = ("accepted-by-human", "rejected-by-human")

SCHEMA_VERSION = 2  # v2 adds the workers table
SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room        TEXT    NOT NULL,
    created_at  REAL    NOT NULL,
    sender      TEXT    NOT NULL,
    recipient   TEXT    NOT NULL,
    kind        TEXT    NOT NULL DEFAULT 'message',
    topic       TEXT,
    body        TEXT    NOT NULL,
    reply_to    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_messages_room ON messages(room, recipient, id);
CREATE INDEX IF NOT EXISTS idx_messages_reply ON messages(reply_to);
CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at);
CREATE TABLE IF NOT EXISTS reads (
    message_id  INTEGER NOT NULL,
    reader      TEXT    NOT NULL,
    read_at     REAL    NOT NULL,
    PRIMARY KEY (message_id, reader)
);
CREATE TABLE IF NOT EXISTS presence (
    room        TEXT NOT NULL,
    name        TEXT NOT NULL,
    last_seen   REAL NOT NULL,
    PRIMARY KEY (room, name)
);
CREATE TABLE IF NOT EXISTS claims (
    scope       TEXT NOT NULL,
    resource    TEXT NOT NULL,
    holder      TEXT NOT NULL,
    room        TEXT NOT NULL,
    reason      TEXT,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL,
    PRIMARY KEY (scope, resource)
);
CREATE TABLE IF NOT EXISTS decisions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room        TEXT NOT NULL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    proposer    TEXT NOT NULL,
    title       TEXT NOT NULL,
    details     TEXT,
    status      TEXT NOT NULL DEFAULT 'open',
    human_note  TEXT
);
CREATE TABLE IF NOT EXISTS decision_responses (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id INTEGER NOT NULL,
    created_at  REAL NOT NULL,
    responder   TEXT NOT NULL,
    stance      TEXT NOT NULL,
    body        TEXT
);
CREATE INDEX IF NOT EXISTS idx_responses ON decision_responses(decision_id, id);
CREATE TABLE IF NOT EXISTS notes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    room        TEXT NOT NULL,
    created_at  REAL NOT NULL,
    author      TEXT NOT NULL,
    body        TEXT NOT NULL,
    tags        TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS workers (
    room        TEXT NOT NULL,
    name        TEXT NOT NULL,
    pid         INTEGER NOT NULL,
    agent       TEXT NOT NULL,
    mode        TEXT NOT NULL,
    started_at  REAL NOT NULL,
    last_poll   REAL NOT NULL,
    PRIMARY KEY (room, name)
);
"""


class BridgeError(Exception):
    """An error that is safe to show to the caller. It never contains a body."""


# ---------------------------------------------------------------------------
# Paths and rooms
# ---------------------------------------------------------------------------


def bridge_home() -> str:
    return os.environ.get("AGENT_BRIDGE_HOME") or os.path.join(os.path.expanduser("~"), ".agent-bridge")


def default_db_path() -> str:
    return os.environ.get("AGENT_BRIDGE_DB") or os.path.join(bridge_home(), "bridge.db")


def find_project_root(start: Optional[str] = None) -> str:
    """The nearest enclosing git root (a folder holding .git), else start itself."""
    here = os.path.realpath(start or os.getcwd())
    probe = here
    while True:
        if os.path.exists(os.path.join(probe, ".git")):
            return probe
        parent = os.path.dirname(probe)
        if parent == probe:
            return here
        probe = parent


def resolve_room(explicit: Optional[str] = None, cwd: Optional[str] = None) -> str:
    """Pick the room: --room, then $AGENT_BRIDGE_ROOM, then the git root of cwd.

    A room given as an existing folder is resolved to that folder's git root,
    so `--room .` works. Any other string is used as a plain room name.
    """
    value = explicit or os.environ.get("AGENT_BRIDGE_ROOM")
    if value:
        value = value.strip()
        expanded = os.path.expanduser(value)
        if os.path.isdir(expanded):
            return find_project_root(expanded)
        if not value or len(value) > 300 or "\n" in value:
            raise BridgeError("room must be a folder or a short name")
        return value
    return find_project_root(cwd)


def room_label(room: str) -> str:
    if room.startswith("/") or (len(room) > 2 and room[1] == ":"):
        return os.path.basename(room.rstrip("/\\")) or room
    return room


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def claim_scope(resource: str, room: str) -> str:
    kind = resource.split(":", 1)[0].lower() if ":" in resource else ""
    return room if kind in ROOM_SCOPED_KINDS else MACHINE_SCOPE


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def normalize_name(name: Any, field: str = "name") -> str:
    if not isinstance(name, str):
        raise BridgeError("%s must be a string" % field)
    n = name.strip().lower()
    if not NAME_RE.match(n):
        raise BridgeError(
            "%s %r is not valid: use lowercase letters, digits, '-' or '_' (max 32 chars)" % (field, name[:40])
        )
    return n


def _text(value: Any, field: str, limit: int = MAX_TEXT, required: bool = True) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise BridgeError("%s must be a non-empty string" % field)
        return None
    if not isinstance(value, str):
        raise BridgeError("%s must be a string" % field)
    if len(value) > limit:
        raise BridgeError("%s is too long (%d chars, max %d)" % (field, len(value), limit))
    return value


def _topic(value: Any) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if not isinstance(value, str) or not TOPIC_RE.match(value.strip()):
        raise BridgeError("topic must be up to 64 letters, digits, spaces or . _ : / + # -")
    return value.strip()


def _resource(value: Any) -> str:
    if not isinstance(value, str) or not RESOURCE_RE.match(value.strip()):
        raise BridgeError(
            "resource must be a short name without spaces, such as 'emulator', 'port:3000', "
            "'android-device:SERIAL', 'branch:feature-x' or 'file:src/app.py'"
        )
    return value.strip()


def _tags(value: Any) -> List[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        items = [t for t in re.split(r"[,\s]+", value) if t]
    elif isinstance(value, list) and all(isinstance(t, str) for t in value):
        items = value
    else:
        raise BridgeError("tags must be a list of strings or a comma-separated string")
    out = []
    for t in items:
        t = t.strip().lower().lstrip("#")
        if not TAG_RE.match(t):
            raise BridgeError("tag %r is not valid: lowercase letters, digits and . _ : / + - only" % t[:32])
        if t not in out:
            out.append(t)
    if len(out) > 10:
        raise BridgeError("at most 10 tags")
    return out


def guard(*fields: Optional[str]) -> None:
    kind = find_secret_in(fields)
    if kind:
        raise BridgeError(
            "Refused: this looks like it contains %s. Remove it and try again. Never pass secrets, "
            "keys, tokens or passwords through the bridge; refer to them by name only "
            "(for example 'the API key in .env')." % kind
        )


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class Bridge:
    """The store, seen by one identity in one room."""

    def __init__(self, me: str, room: Optional[str] = None, db_path: Optional[str] = None):
        self.me = normalize_name(me, "identity")
        if self.me == BROADCAST:
            raise BridgeError("'all' is reserved for broadcasts and cannot be an identity")
        self.room = room if room is not None else resolve_room()
        self.db_path = db_path or default_db_path()
        folder = os.path.dirname(os.path.abspath(self.db_path))
        if not os.path.isdir(folder):
            os.makedirs(folder, mode=0o700, exist_ok=True)
        old_umask = os.umask(0o077)
        try:
            self.conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None, check_same_thread=False)
        finally:
            os.umask(old_umask)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 10000")
        self._retry(lambda: self.conn.execute("PRAGMA journal_mode = WAL"))
        self.conn.execute("PRAGMA synchronous = NORMAL")
        self._retry(self._migrate)
        self.prune()

    @property
    def room_label(self) -> str:
        return room_label(self.room)

    # -- plumbing -------------------------------------------------------------

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise BridgeError(
                "the database at %s was written by a newer agent-bridge; upgrade this copy" % self.db_path
            )
        if version < SCHEMA_VERSION:
            self.conn.executescript(SCHEMA)
            self.conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)

    @staticmethod
    def _retry(fn: Callable[[], Any], attempts: int = 30) -> Any:
        for i in range(attempts):
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                text = str(exc)
                if "locked" not in text and "busy" not in text:
                    raise
                if i == attempts - 1:
                    raise
                time.sleep(0.05 * (i + 1))

    def _write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        def attempt():
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self.conn)
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")
            return result

        return self._retry(attempt)

    def _room_clause(self, room: Any, column: str = "room") -> Tuple[str, Tuple[Any, ...]]:
        if room is ALL_ROOMS:
            return "1 = 1", ()
        return "%s = ?" % column, (self.room if room is None else room,)

    def close(self) -> None:
        self.conn.close()

    # -- maintenance -----------------------------------------------------------

    def prune(self) -> None:
        now = time.time()

        def run(c):
            c.execute("DELETE FROM messages WHERE created_at < ?", (now - MESSAGE_RETENTION,))
            c.execute("DELETE FROM reads WHERE message_id NOT IN (SELECT id FROM messages)")
            c.execute("DELETE FROM presence WHERE last_seen < ?", (now - PRESENCE_RETENTION,))
            c.execute("DELETE FROM claims WHERE expires_at < ?", (now,))
            c.execute("DELETE FROM notes WHERE created_at < ?", (now - NOTE_RETENTION,))
            c.execute("DELETE FROM decisions WHERE updated_at < ?", (now - DECISION_RETENTION,))
            c.execute("DELETE FROM decision_responses WHERE decision_id NOT IN (SELECT id FROM decisions)")

        self._write(run)

    def clear(self, older_than_seconds: float, everything: bool = False) -> Dict[str, int]:
        cutoff = time.time() - older_than_seconds

        def run(c):
            out = {"messages": c.execute("DELETE FROM messages WHERE created_at <= ?", (cutoff,)).rowcount}
            c.execute("DELETE FROM reads WHERE message_id NOT IN (SELECT id FROM messages)")
            if everything:
                out["notes"] = c.execute("DELETE FROM notes WHERE created_at <= ?", (cutoff,)).rowcount
                out["decisions"] = c.execute("DELETE FROM decisions WHERE updated_at <= ?", (cutoff,)).rowcount
                c.execute("DELETE FROM decision_responses WHERE decision_id NOT IN (SELECT id FROM decisions)")
                out["claims"] = c.execute("DELETE FROM claims WHERE created_at <= ?", (cutoff,)).rowcount
            return out

        return self._write(run)

    def heartbeat(self) -> None:
        now = time.time()
        self._write(
            lambda c: c.execute(
                "INSERT INTO presence(room, name, last_seen) VALUES (?, ?, ?) "
                "ON CONFLICT(room, name) DO UPDATE SET last_seen = excluded.last_seen",
                (self.room, self.me, now),
            )
        )

    def who(self, minutes: float = 15, room: Any = None) -> List[sqlite3.Row]:
        where, args = self._room_clause(room)
        cutoff = time.time() - float(minutes) * 60
        return self.conn.execute(
            "SELECT room, name, last_seen FROM presence WHERE %s AND last_seen >= ? ORDER BY last_seen DESC" % where,
            args + (cutoff,),
        ).fetchall()

    def seen_here(self, name: str) -> bool:
        """Whether NAME has used the bridge in this room within the presence retention window."""
        return self.conn.execute(
            "SELECT 1 FROM presence WHERE room = ? AND name = ?", (self.room, name)
        ).fetchone() is not None

    def last_seen(self, name: Optional[str] = None) -> Optional[float]:
        row = self.conn.execute(
            "SELECT last_seen FROM presence WHERE room = ? AND name = ?", (self.room, name or self.me)
        ).fetchone()
        return None if row is None else float(row["last_seen"])

    # -- headless workers ------------------------------------------------------

    WORKER_STALE_S = 120  # a worker that has not polled for this long is treated as gone

    def register_worker(self, pid: int, agent: str, mode: str) -> Optional[sqlite3.Row]:
        """Record this process as the worker for (room, me). Returns the live worker
        that already holds the slot instead, if there is one."""
        now = time.time()

        def run(c):
            row = c.execute("SELECT * FROM workers WHERE room = ? AND name = ?", (self.room, self.me)).fetchone()
            if row is not None and row["pid"] != pid and now - row["last_poll"] < self.WORKER_STALE_S and _pid_alive(row["pid"]):
                return row
            c.execute(
                "INSERT INTO workers(room, name, pid, agent, mode, started_at, last_poll) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(room, name) DO UPDATE SET pid = excluded.pid, agent = excluded.agent, "
                "mode = excluded.mode, started_at = excluded.started_at, last_poll = excluded.last_poll",
                (self.room, self.me, pid, agent, mode, now, now),
            )
            return None

        return self._write(run)

    def worker_poll(self, pid: int) -> None:
        self._write(lambda c: c.execute(
            "UPDATE workers SET last_poll = ? WHERE room = ? AND name = ? AND pid = ?", (time.time(), self.room, self.me, pid)
        ))

    def unregister_worker(self, pid: int) -> None:
        self._write(lambda c: c.execute(
            "DELETE FROM workers WHERE room = ? AND name = ? AND pid = ?", (self.room, self.me, pid)
        ))

    def workers(self, room: Any = None) -> List[sqlite3.Row]:
        where, args = self._room_clause(room)
        return self.conn.execute(
            "SELECT * FROM workers WHERE %s AND last_poll >= ? ORDER BY name" % where,
            args + (time.time() - self.WORKER_STALE_S,),
        ).fetchall()

    def reachable(self, name: str) -> bool:
        """Seen in this room recently, or served by a running worker."""
        return self.seen_here(name) or self.conn.execute(
            "SELECT 1 FROM workers WHERE room = ? AND name = ? AND last_poll >= ?",
            (self.room, name, time.time() - self.WORKER_STALE_S),
        ).fetchone() is not None

    def wake_candidates(self, after_id: int = 0) -> List[sqlite3.Row]:
        """Unread messages that should wake a headless worker, without marking them read.

        New direct messages and questions (direct or to 'all') wake it. Replies and
        answers do not: two workers replying to each other would never stop.
        """
        return self.conn.execute(
            "SELECT m.* " + self._INBOX + self._UNREAD + "AND m.id > ? AND ("
            "(m.kind = 'question') OR (m.kind = 'message' AND m.recipient = ? AND m.reply_to IS NULL)"
            ") ORDER BY m.id ASC",
            (self.room, self.me, self.me, self.me, int(after_id), self.me),
        ).fetchall()

    def unread_ids(self, ids: List[int]) -> List[int]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        read = {r[0] for r in self.conn.execute(
            "SELECT message_id FROM reads WHERE reader = ? AND message_id IN (%s)" % marks, [self.me] + list(ids)
        )}
        return [i for i in ids if i not in read]

    def rooms(self) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT room, COUNT(*) AS messages, MAX(created_at) AS last FROM messages GROUP BY room "
            "UNION SELECT room, 0, MAX(last_seen) FROM presence WHERE room NOT IN (SELECT room FROM messages) "
            "GROUP BY room ORDER BY last DESC"
        ).fetchall()

    # -- messages ----------------------------------------------------------------

    def send(
        self,
        to: Any,
        text: Any,
        topic: Any = None,
        reply_to: Optional[int] = None,
        kind: str = "message",
    ) -> int:
        recipient = normalize_name(to, "to")
        if recipient == self.me:
            raise BridgeError("you are '%s'; a message to yourself would never reach your inbox" % self.me)
        body = _text(text, "text")
        topic = _topic(topic)
        guard(body, topic)
        now = time.time()
        msg_id = self._write(
            lambda c: c.execute(
                "INSERT INTO messages(room, created_at, sender, recipient, kind, topic, body, reply_to) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (self.room, now, self.me, recipient, kind, topic, body, reply_to),
            ).lastrowid
        )
        return int(msg_id)

    def ask(self, to: Any, question: Any, topic: Any = None) -> int:
        return self.send(to, question, topic, kind="question")

    def get_message(self, message_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()

    def _visible_message(self, message_id: Any) -> sqlite3.Row:
        try:
            mid = int(message_id)
        except (TypeError, ValueError):
            raise BridgeError("message_id must be a number")
        row = self.get_message(mid)
        if row is None or row["room"] != self.room:
            raise BridgeError("message #%d not found in this project (it may have been pruned)" % mid)
        if row["recipient"] not in (self.me, BROADCAST) and row["sender"] != self.me:
            raise BridgeError("message #%d was not sent to you" % mid)
        return row

    def reply(self, message_id: Any, text: Any) -> int:
        original = self._visible_message(message_id)
        to = original["recipient"] if original["sender"] == self.me else original["sender"]
        kind = "answer" if original["kind"] == "question" else "message"
        return self.send(to, text, original["topic"], reply_to=original["id"], kind=kind)

    def _mark_read(self, rows: List[sqlite3.Row]) -> None:
        if not rows:
            return
        now = time.time()
        items = [(r["id"], self.me, now) for r in rows]
        self._write(
            lambda c: c.executemany("INSERT OR IGNORE INTO reads(message_id, reader, read_at) VALUES (?, ?, ?)", items)
        )

    _INBOX = (
        "FROM messages m WHERE m.room = ? AND (m.recipient = ? OR m.recipient = 'all') AND m.sender != ? "
    )
    _UNREAD = "AND NOT EXISTS (SELECT 1 FROM reads r WHERE r.message_id = m.id AND r.reader = ?) "

    def inbox(self, unread_only: bool = True, limit: int = 20) -> List[sqlite3.Row]:
        limit = max(1, min(int(limit), 200))
        args = (self.room, self.me, self.me)
        if unread_only:
            rows = self.conn.execute(
                "SELECT m.* " + self._INBOX + self._UNREAD + "ORDER BY m.id ASC LIMIT ?", args + (self.me, limit)
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM (SELECT m.* " + self._INBOX + "ORDER BY m.id DESC LIMIT ?) ORDER BY id ASC",
                args + (limit,),
            ).fetchall()
        self._mark_read(rows)
        return rows

    def unread_count(self) -> int:
        return int(
            self.conn.execute(
                "SELECT COUNT(*) " + self._INBOX + self._UNREAD, (self.room, self.me, self.me, self.me)
            ).fetchone()[0]
        )

    def wait_for_reply(
        self,
        message_id: Any,
        timeout_s: float,
        should_stop: Optional[Callable[[], bool]] = None,
        poll_s: float = 0.25,
    ) -> Optional[sqlite3.Row]:
        """Block until someone else replies to message_id, or the timeout passes."""
        original = self._visible_message(message_id)
        deadline = time.time() + max(0.0, float(timeout_s))
        while True:
            row = self.conn.execute(
                "SELECT * FROM messages WHERE reply_to = ? AND sender != ? AND room = ? "
                "AND (recipient = ? OR recipient = 'all') ORDER BY id ASC LIMIT 1",
                (original["id"], self.me, self.room, self.me),
            ).fetchone()
            if row is not None:
                self._mark_read([row])
                return row
            if time.time() >= deadline or (should_stop is not None and should_stop()):
                return None
            time.sleep(poll_s)

    def recent(self, topic: Optional[str] = None, limit: int = 50, room: Any = None) -> List[sqlite3.Row]:
        limit = max(1, min(int(limit), 500))
        where, args = self._room_clause(room)
        if topic:
            where += " AND topic = ?"
            args = args + (topic,)
        return self.conn.execute(
            "SELECT * FROM (SELECT * FROM messages WHERE %s ORDER BY id DESC LIMIT ?) ORDER BY id ASC" % where,
            args + (limit,),
        ).fetchall()

    # -- claims ------------------------------------------------------------------

    def claim(self, resource: Any, minutes: Any = None, reason: Any = None) -> Dict[str, Any]:
        """Claim a resource. Returns {'ok': bool, 'claim': row, 'renewed': bool}."""
        resource = _resource(resource)
        try:
            minutes = DEFAULT_CLAIM_MINUTES if minutes is None else float(minutes)
        except (TypeError, ValueError):
            raise BridgeError("minutes must be a number")
        if not 1 <= minutes <= MAX_CLAIM_MINUTES:
            raise BridgeError("minutes must be between 1 and %d" % MAX_CLAIM_MINUTES)
        reason = _text(reason, "reason", 500, required=False)
        guard(resource, reason)
        scope = claim_scope(resource, self.room)
        now = time.time()

        def run(c):
            c.execute("DELETE FROM claims WHERE expires_at < ?", (now,))
            row = c.execute("SELECT * FROM claims WHERE scope = ? AND resource = ?", (scope, resource)).fetchone()
            if row is not None and row["holder"] != self.me:
                return {"ok": False, "claim": row, "renewed": False}
            c.execute(
                "INSERT INTO claims(scope, resource, holder, room, reason, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(scope, resource) DO UPDATE SET "
                "reason = excluded.reason, expires_at = excluded.expires_at, room = excluded.room",
                (scope, resource, self.me, self.room, reason, now, now + minutes * 60),
            )
            new = c.execute("SELECT * FROM claims WHERE scope = ? AND resource = ?", (scope, resource)).fetchone()
            return {"ok": True, "claim": new, "renewed": row is not None}

        return self._write(run)

    def release(self, resource: Any, force: bool = False) -> sqlite3.Row:
        resource = _resource(resource)
        scope = claim_scope(resource, self.room)

        def run(c):
            row = c.execute(
                "SELECT * FROM claims WHERE scope = ? AND resource = ? AND expires_at >= ?",
                (scope, resource, time.time()),
            ).fetchone()
            if row is None:
                raise BridgeError("nobody holds %s" % resource)
            if row["holder"] != self.me and not force:
                raise BridgeError(
                    "%s is held by %s; only they can release it (or a human with "
                    "`agent-bridge release %s`)" % (resource, row["holder"], resource)
                )
            c.execute("DELETE FROM claims WHERE scope = ? AND resource = ?", (scope, resource))
            return row

        return self._write(run)

    def claims(self, room: Any = None) -> List[sqlite3.Row]:
        now = time.time()
        if room is ALL_ROOMS:
            return self.conn.execute(
                "SELECT * FROM claims WHERE expires_at >= ? ORDER BY expires_at", (now,)
            ).fetchall()
        target = self.room if room is None else room
        return self.conn.execute(
            "SELECT * FROM claims WHERE expires_at >= ? AND (scope = ? OR scope = ?) ORDER BY expires_at",
            (now, MACHINE_SCOPE, target),
        ).fetchall()

    # -- decisions ---------------------------------------------------------------

    def propose(self, title: Any, details: Any = None) -> int:
        title = _text(title, "title", MAX_TITLE)
        details = _text(details, "details", MAX_TEXT, required=False)
        guard(title, details)
        now = time.time()
        return int(
            self._write(
                lambda c: c.execute(
                    "INSERT INTO decisions(room, created_at, updated_at, proposer, title, details) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (self.room, now, now, self.me, title, details),
                ).lastrowid
            )
        )

    def get_decision(self, decision_id: Any, any_room: bool = False) -> sqlite3.Row:
        try:
            did = int(decision_id)
        except (TypeError, ValueError):
            raise BridgeError("proposal_id must be a number")
        row = self.conn.execute("SELECT * FROM decisions WHERE id = ?", (did,)).fetchone()
        if row is None or (not any_room and row["room"] != self.room):
            raise BridgeError("proposal #%d not found in this project" % did)
        return row

    def responses(self, decision_id: int) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM decision_responses WHERE decision_id = ? ORDER BY id", (decision_id,)
        ).fetchall()

    def stances(self, decision: sqlite3.Row) -> Dict[str, str]:
        """Latest agree/disagree per participant; the proposer agrees by default."""
        out = {decision["proposer"]: "agree"}
        for r in self.responses(decision["id"]):
            if r["stance"] in ("agree", "disagree"):
                out[r["responder"]] = r["stance"]
        return out

    @staticmethod
    def status_from(stances: Dict[str, str]) -> str:
        if any(s == "disagree" for s in stances.values()):
            return "disputed"
        agreeing = [n for n, s in stances.items() if s == "agree" and n != OWNER]
        return "agreed" if len(agreeing) >= 2 else "open"

    def respond(self, decision_id: Any, stance: Any, text: Any = None) -> sqlite3.Row:
        if not isinstance(stance, str) or stance.strip().lower() not in STANCES:
            raise BridgeError("stance must be one of: agree, disagree, comment")
        stance = stance.strip().lower()
        body = _text(text, "text", MAX_TEXT, required=(stance == "comment"))
        guard(body)
        decision = self.get_decision(decision_id)
        now = time.time()

        def run(c):
            # Re-check inside the write transaction so a concurrent `agent-bridge decide`
            # can never be overwritten by a late response.
            current = c.execute("SELECT status FROM decisions WHERE id = ?", (decision["id"],)).fetchone()
            if current is None:
                raise BridgeError("proposal #%d not found in this project" % decision["id"])
            if current["status"] in FINAL_STATUSES:
                raise BridgeError("proposal #%d was already settled by the human (%s)" % (decision["id"], current["status"]))
            c.execute(
                "INSERT INTO decision_responses(decision_id, created_at, responder, stance, body) VALUES (?, ?, ?, ?, ?)",
                (decision["id"], now, self.me, stance, body),
            )
            status = self.status_from(self.stances(decision))
            c.execute("UPDATE decisions SET status = ?, updated_at = ? WHERE id = ?", (status, now, decision["id"]))

        self._write(run)
        return self.get_decision(decision["id"])

    def settle(self, decision_id: Any, accept: bool, note: Optional[str] = None) -> sqlite3.Row:
        """Human override from the CLI."""
        note = _text(note, "note", MAX_TEXT, required=False)
        guard(note)
        decision = self.get_decision(decision_id, any_room=True)
        status = "accepted-by-human" if accept else "rejected-by-human"
        self._write(
            lambda c: c.execute(
                "UPDATE decisions SET status = ?, human_note = ?, updated_at = ? WHERE id = ?",
                (status, note, time.time(), decision["id"]),
            )
        )
        return self.get_decision(decision["id"], any_room=True)

    def decisions(self, status: Optional[str] = None, limit: int = 20, room: Any = None) -> List[sqlite3.Row]:
        limit = max(1, min(int(limit), 200))
        where, args = self._room_clause(room)
        if status == "final":
            where += " AND status IN ('accepted-by-human', 'rejected-by-human')"
        elif status and status != "all":
            where += " AND status = ?"
            args = args + (status,)
        return self.conn.execute(
            "SELECT * FROM (SELECT * FROM decisions WHERE %s ORDER BY id DESC LIMIT ?) ORDER BY id ASC" % where,
            args + (limit,),
        ).fetchall()

    def awaiting_my_response(self) -> List[sqlite3.Row]:
        out = []
        for d in self.decisions(status="all", limit=200):
            if d["status"] in FINAL_STATUSES or d["proposer"] == self.me:
                continue
            if self.me not in self.stances(d):
                out.append(d)
        return out

    # -- notes ---------------------------------------------------------------------

    def share_note(self, text: Any, tags: Any = None) -> int:
        body = _text(text, "text")
        tag_list = _tags(tags)
        guard(body, " ".join(tag_list))
        now = time.time()
        return int(
            self._write(
                lambda c: c.execute(
                    "INSERT INTO notes(room, created_at, author, body, tags) VALUES (?, ?, ?, ?, ?)",
                    (self.room, now, self.me, body, ",".join(tag_list)),
                ).lastrowid
            )
        )

    def notes(self, tag: Optional[str] = None, limit: int = 20, room: Any = None) -> List[sqlite3.Row]:
        limit = max(1, min(int(limit), 200))
        where, args = self._room_clause(room)
        if tag:
            where += " AND (',' || tags || ',') LIKE ?"
            args = args + ("%," + tag.strip().lower().lstrip("#") + ",%",)
        return self.conn.execute(
            "SELECT * FROM (SELECT * FROM notes WHERE %s ORDER BY id DESC LIMIT ?) ORDER BY id ASC" % where,
            args + (limit,),
        ).fetchall()
