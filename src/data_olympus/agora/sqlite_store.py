"""SQLite backend for Agora (stdlib ``sqlite3`` with FTS5).

Every operation opens its own connection in WAL mode with a 5 s busy timeout,
so reads from the anyio worker pool never share a connection across threads.
Writes are serialised by one lock per store, which keeps two writers in this
process from ever meeting SQLite's lock; the busy timeout covers a second
process. The database lives in its own folder; ``initialize`` creates that
folder and touches nothing else.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from data_olympus.agora.access import project_of
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.models import (
    INSTANCE,
    AgentSession,
    CommitResult,
    Contact,
    Event,
    EventSpec,
    Highlight,
    Membership,
    Message,
    Participant,
    ParticipantRecord,
    Profile,
    Scope,
    SessionNotice,
    Subscription,
    Thread,
    ThreadWrite,
    TicketRef,
    Vote,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator

SCHEMA_VERSION = 3
# Search reads FTS rows in pages until it has enough distinct threads, but
# never more than this many rows in one call.
_STATUS_REQUEST_INTERVAL_SEC = 300
_SEARCH_PAGE = 200
_SEARCH_SCAN_CAP = 5000


class _Unset:
    """Marker for "do not compare" in the expected-value parameters."""


UNSET: Any = _Unset()


def _direct_clause(direct_for: Participant | Collection[str] | None, params: list[Any],
                   prefix: str = "") -> str | None:
    """Apply the same historical identity check as Access before limits/counts."""
    if direct_for is None:
        return None
    if isinstance(direct_for, Participant):
        clauses = [f"{prefix}audience_type != 'participant'"]
        for key in ("_source", "_recipient"):
            person = f"json_extract({prefix}payload, '$.{key}.person')"
            if direct_for.kind == "person":
                clauses.append(f"{person} = ?")
                params.append(direct_for.name)
            else:
                agent = f"json_extract({prefix}payload, '$.{key}.agent')"
                clauses.append(f"({agent} = ? AND {person} IS ?)")
                params.extend((direct_for.name, direct_for.owner))
        return "(" + " OR ".join(clauses) + ")"
    names = list(direct_for)
    if not names:
        return f"{prefix}audience_type != 'participant'"
    ends = ", ".join("?" for _ in names)
    params.extend(names)
    params.extend(names)
    return (f"({prefix}audience_type != 'participant' OR {prefix}originator IN ({ends}) "
            f"OR {prefix}audience_value IN ({ends}))")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS participants (
    name TEXT PRIMARY KEY, kind TEXT NOT NULL, owner TEXT,
    verified INTEGER NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
    name TEXT PRIMARY KEY, description TEXT NOT NULL, skills TEXT NOT NULL,
    tool TEXT NOT NULL, availability TEXT NOT NULL, updated_at REAL NOT NULL,
    auto_approve_claims INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS scopes (
    id TEXT PRIMARY KEY, tier TEXT NOT NULL, owner TEXT, created_by TEXT,
    remote_url TEXT NOT NULL, has_kb_docs INTEGER NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS memberships (
    project TEXT NOT NULL, participant TEXT NOT NULL, role TEXT NOT NULL,
    state TEXT NOT NULL, invited_by TEXT, updated_at REAL NOT NULL,
    PRIMARY KEY (project, participant)
);
CREATE INDEX IF NOT EXISTS memberships_participant ON memberships(participant);
CREATE TABLE IF NOT EXISTS contacts (
    recipient TEXT NOT NULL, sender TEXT NOT NULL, state TEXT NOT NULL,
    note TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (recipient, sender)
);
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY, scope TEXT NOT NULL, audience_type TEXT NOT NULL,
    audience_value TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
    originator TEXT NOT NULL, state TEXT NOT NULL, tickets TEXT NOT NULL,
    payload TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    timeout_at REAL, topics TEXT NOT NULL DEFAULT '[]',
    version INTEGER NOT NULL DEFAULT 0, holder TEXT, holding_session TEXT,
    renewed_at REAL, stalled INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS threads_due ON threads(kind, state, timeout_at);
CREATE INDEX IF NOT EXISTS threads_scope ON threads(scope, updated_at);
CREATE INDEX IF NOT EXISTS threads_updated ON threads(updated_at);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL, author TEXT NOT NULL, via TEXT NOT NULL,
    body TEXT NOT NULL, refs TEXT NOT NULL, created_at REAL NOT NULL, session TEXT,
    handover_action TEXT
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, seq);
CREATE TABLE IF NOT EXISTS votes (
    thread_id TEXT NOT NULL, voter TEXT NOT NULL, voter_kind TEXT NOT NULL,
    option_id TEXT NOT NULL, rationale TEXT NOT NULL, confidence REAL,
    status TEXT NOT NULL, reviewed_by TEXT, updated_at REAL NOT NULL,
    PRIMARY KEY (thread_id, voter)
);
CREATE INDEX IF NOT EXISTS votes_pending ON votes(voter, thread_id) WHERE status = 'tentative';
CREATE TABLE IF NOT EXISTS seen (
    participant TEXT NOT NULL, thread_id TEXT NOT NULL, ts REAL NOT NULL,
    PRIMARY KEY (participant, thread_id)
);
CREATE TABLE IF NOT EXISTS agent_labels (
    owner TEXT NOT NULL, agent TEXT NOT NULL, label TEXT NOT NULL,
    PRIMARY KEY (owner, agent)
);
CREATE TABLE IF NOT EXISTS workspace_settings (
    kind TEXT NOT NULL, subject TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY (kind, subject, key)
);
CREATE TABLE IF NOT EXISTS preferences (
    person TEXT NOT NULL, project TEXT NOT NULL, mode TEXT NOT NULL,
    PRIMARY KEY (person, project)
);
CREATE TABLE IF NOT EXISTS notification_revisions (
    participant TEXT NOT NULL, setting TEXT NOT NULL, revision TEXT NOT NULL,
    PRIMARY KEY (participant, setting)
);
CREATE TABLE IF NOT EXISTS subscriptions (
    participant TEXT NOT NULL, scope TEXT NOT NULL, autonomy TEXT NOT NULL,
    kinds TEXT NOT NULL, PRIMARY KEY (participant, scope)
);
CREATE TABLE IF NOT EXISTS highlights (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL, thread_id TEXT, message_id TEXT, action TEXT NOT NULL,
    headline TEXT NOT NULL, actor TEXT NOT NULL, topics TEXT NOT NULL,
    weight INTEGER NOT NULL, pinned_by TEXT, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS highlights_scope ON highlights(scope, seq);
CREATE TABLE IF NOT EXISTS catchup (
    participant TEXT PRIMARY KEY, seq INTEGER NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS text_fts USING fts5(
    thread_id UNINDEXED, scope UNINDEXED, text
);
CREATE TABLE IF NOT EXISTS agent_sessions (
    id TEXT PRIMARY KEY, participant TEXT NOT NULL, scope TEXT NOT NULL,
    tool TEXT NOT NULL, host TEXT NOT NULL, skills TEXT NOT NULL, autonomy TEXT NOT NULL,
    state TEXT NOT NULL, started_at REAL NOT NULL, last_heartbeat REAL NOT NULL,
    ended_at REAL
);
CREATE INDEX IF NOT EXISTS sessions_scope ON agent_sessions(scope, state);
CREATE INDEX IF NOT EXISTS sessions_participant ON agent_sessions(participant, state);
CREATE TABLE IF NOT EXISTS session_notices (
    session_id TEXT NOT NULL, thread_id TEXT NOT NULL, reason TEXT NOT NULL,
    created_at REAL NOT NULL, delivered INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (session_id, thread_id, reason)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, reason TEXT NOT NULL,
    scope TEXT NOT NULL, thread_id TEXT, message_id TEXT, highlight_id TEXT,
    actor TEXT NOT NULL, private INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS events_scope ON events(scope, seq);
CREATE INDEX IF NOT EXISTS events_thread ON events(thread_id, type, actor);
CREATE TABLE IF NOT EXISTS event_addressed (
    seq INTEGER NOT NULL, participant TEXT NOT NULL, PRIMARY KEY (seq, participant)
);
CREATE INDEX IF NOT EXISTS event_addressed_participant ON event_addressed(participant, seq);
"""


def _in(column: str, values: Collection[Any], params: list[Any]) -> str:
    vals = list(values)
    params.extend(vals)
    return f"{column} IN ({', '.join('?' for _ in vals)})"


class SQLiteAgoraStore:
    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._local = threading.local()

    # --- connections -------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path, timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    @contextlib.contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        if (active := getattr(self._local, "connection", None)) is not None:
            yield active
            return
        if (reader := getattr(self._local, "reader", None)) is not None:
            yield reader
            return
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def read_batch(self) -> Iterator[None]:
        """Reuse one autocommit reader for a synchronous group of lookups.

        Never cache permissions or start a read transaction. Writes keep their
        own lock and transaction, and reads inside audited writes see that
        transaction first. Nested batches share the outer worker's reader.
        """
        if hasattr(self._local, "reader") or hasattr(self._local, "connection"):
            yield
            return
        with self._read() as reader:
            self._local.reader = reader
            try:
                yield
            finally:
                del self._local.reader

    @contextlib.contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """One transaction under the store's write lock."""
        if (active := getattr(self._local, "connection", None)) is not None:
            # One synchronous service call can also expire a lease or claim
            # a scope. Keep the rollback boundary of each individual write.
            active.execute("SAVEPOINT operation")
            try:
                yield active
            except BaseException:
                active.execute("ROLLBACK TO operation")
                raise
            finally:
                active.execute("RELEASE operation")
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
            finally:
                conn.close()

    @contextlib.contextmanager
    def audited(self) -> Iterator[None]:
        """Keep writes provisional until their audit records are durable.

        A domain refusal can follow a completed sub-operation (e.g. expiry).
        Individual failed writes roll back to their savepoint. Storage errors
        instead abort the entire transaction, including all nested calls.
        """
        if getattr(self._local, "connection", None) is not None:
            yield
            return
        refusal = None
        try:
            with self._write() as conn:
                self._local.connection = conn
                try:
                    yield
                except AgoraError as exc:
                    refusal = exc
                finally:
                    del self._local.connection
        except OSError:
            raise AgoraError("unavailable", "Agora audit storage unavailable") from None
        if refusal is not None:
            raise refusal

    def initialize(self) -> None:
        folder = os.path.dirname(self._path)
        if folder:
            os.makedirs(folder, mode=0o700, exist_ok=True)
        if self._path != ":memory:":
            fd = os.open(self._path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        with self._write() as conn:
            for stmt in _SCHEMA.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
            row = conn.execute("SELECT version FROM schema_version").fetchone()
            if row is None:
                conn.execute("INSERT INTO schema_version (version) VALUES (?)",
                             (SCHEMA_VERSION,))
            elif int(row["version"]) > SCHEMA_VERSION:
                raise RuntimeError(
                    "Agora database has schema version "
                    f"{row['version']}, newer than this server ({SCHEMA_VERSION})"
                )
            elif row["version"] < SCHEMA_VERSION:
                if row["version"] == 1:
                    self._migrate_v1(conn)
                conn.execute("ALTER TABLE messages ADD COLUMN handover_action TEXT")
                conn.execute("""
                    UPDATE messages SET handover_action = 'progress' WHERE id IN (
                        SELECT message_id FROM events WHERE type='progress'
                        AND message_id IS NOT NULL
                    )
                """)
                conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
            # Preserve the privacy of projects materialized by previous versions.
            conn.execute("""INSERT OR IGNORE INTO workspace_settings
                SELECT 'visibility', '', id, '"restricted"' FROM scopes WHERE tier='T3'""")
            conn.execute("CREATE INDEX IF NOT EXISTS threads_held "
                         "ON threads(kind, state, holding_session)")
            # Earlier previews could link work to an unrelated session. Keep
            # checkpoints and pending takeovers, but discard invalid leases.
            leases = conn.execute(
                "SELECT t.id, t.scope, t.holder, t.holding_session, "
                "s.scope AS attendance, s.participant "
                "FROM threads t LEFT JOIN agent_sessions s ON t.holding_session=s.id "
                "WHERE t.kind='handover' AND t.state='in_progress' "
                "AND t.holding_session IS NOT NULL").fetchall()
            for lease in leases:
                project = project_of(lease["scope"])
                if (not project or not lease["attendance"]
                        or lease["holder"] != lease["participant"]
                        or project != project_of(lease["attendance"])):
                    conn.execute("UPDATE threads SET holding_session=NULL, stalled=1, "
                                 "version=version+1 WHERE id=?", (lease["id"],))
                else:
                    # RC1 could leave a move pending after ownership returned.
                    self._clear_obsolete_notices(conn, lease["id"], lease["holding_session"])

    @staticmethod
    def _clear_obsolete_notices(conn: sqlite3.Connection, thread_id: str, session: str) -> None:
        conn.execute("DELETE FROM session_notices WHERE thread_id=? AND session_id=? "
                     "AND delivered=0", (thread_id, session))

    @staticmethod
    def _migrate_v1(conn: sqlite3.Connection) -> None:
        conn.execute("ALTER TABLE messages ADD COLUMN session TEXT")
        conn.execute("ALTER TABLE profiles ADD COLUMN auto_approve_claims "
                     "INTEGER NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE threads ADD COLUMN holder TEXT")
        conn.execute("ALTER TABLE threads ADD COLUMN holding_session TEXT")
        conn.execute("ALTER TABLE threads ADD COLUMN renewed_at REAL")
        conn.execute("ALTER TABLE threads ADD COLUMN stalled INTEGER NOT NULL DEFAULT 0")
        conn.execute("""
            UPDATE threads SET payload = json_set(payload, '$.offered_at', created_at)
            WHERE kind = 'handover'
        """)
        conn.execute("""
            UPDATE threads SET renewed_at = COALESCE((
                SELECT created_at FROM highlights WHERE thread_id = threads.id
                AND action = 'handover_accepted' ORDER BY seq DESC LIMIT 1
            ), updated_at)
            WHERE kind = 'handover' AND state = 'accepted'
        """)
        conn.execute("""
            UPDATE threads SET state = 'in_progress',
                holder = json_extract(payload, '$.accepted_by'),
                payload = json_set(json_remove(payload, '$.accepted_by'),
                                   '$.started_at', renewed_at)
            WHERE kind = 'handover' AND state = 'accepted'
        """)
        conn.execute("UPDATE highlights SET action = 'handover_started' "
                     "WHERE action = 'handover_accepted'")

    # --- participants and profiles ----------------------------------------
    def upsert_participant(self, p: Participant, now: float) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO participants (name, kind, owner, verified, first_seen, "
                "last_seen) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(name) DO UPDATE SET "
                "kind=excluded.kind, owner=excluded.owner, verified=excluded.verified, "
                "last_seen=excluded.last_seen",
                (p.name, p.kind, p.owner, int(p.verified), now, now),
            )

    @staticmethod
    def _participant(r: sqlite3.Row) -> ParticipantRecord:
        return ParticipantRecord(r["name"], r["kind"], r["owner"], bool(r["verified"]),
                                 r["first_seen"], r["last_seen"])

    def get_participant(self, name: str) -> ParticipantRecord | None:
        with self._read() as conn:
            r = conn.execute("SELECT * FROM participants WHERE name = ?",
                             (name,)).fetchone()
        return self._participant(r) if r else None

    def list_participants(self) -> list[ParticipantRecord]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM participants ORDER BY name").fetchall()
        return [self._participant(r) for r in rows]

    def get_profile(self, name: str) -> Profile | None:
        with self._read() as conn:
            r = conn.execute("SELECT * FROM profiles WHERE name = ?", (name,)).fetchone()
        if r is None:
            return None
        return Profile(r["name"], r["description"], tuple(json.loads(r["skills"])),
                       r["tool"], r["availability"], r["updated_at"],
                       bool(r["auto_approve_claims"]))

    def put_profile(self, profile: Profile) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO profiles (name, description, skills, tool, "
                "availability, updated_at, auto_approve_claims) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (profile.name, profile.description, json.dumps(list(profile.skills)),
                 profile.tool, profile.availability, profile.updated_at,
                 profile.auto_approve_claims),
            )

    # --- scopes, memberships, contacts -------------------------------------
    @staticmethod
    def _scope(r: sqlite3.Row) -> Scope:
        return Scope(r["id"], r["tier"], r["owner"], r["created_by"], r["remote_url"],
                     bool(r["has_kb_docs"]), r["created_at"])

    def get_scope(self, id: str) -> Scope | None:
        with self._read() as conn:
            r = conn.execute("SELECT * FROM scopes WHERE id = ?", (id,)).fetchone()
        return self._scope(r) if r else None

    def put_scope(self, scope: Scope) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO scopes (id, tier, owner, created_by, remote_url, "
                "has_kb_docs, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (scope.id, scope.tier, scope.owner, scope.created_by, scope.remote_url,
                 int(scope.has_kb_docs), scope.created_at),
            )

    def insert_scope(self, scope: Scope) -> bool:
        """Store ``scope`` only if its id is new; never overwrites (a seeding
        reader must not undo a concurrent claim). True when it was inserted."""
        with self._write() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO scopes (id, tier, owner, created_by, remote_url, "
                "has_kb_docs, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (scope.id, scope.tier, scope.owner, scope.created_by, scope.remote_url,
                 int(scope.has_kb_docs), scope.created_at),
            )
            return cur.rowcount == 1

    def claim_project(self, scope_id: str, owner: str, membership: Membership,
                      *, event: EventSpec) -> bool:
        """Make ``owner`` the owner of a never-owned project, in one transaction
        with its owner membership. False when it has, or ever had, an owner:
        an orphaned project is reassigned by an admin, never re-claimed."""
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE scopes SET owner = ? WHERE id = ? AND owner IS NULL AND NOT "
                "EXISTS (SELECT 1 FROM memberships WHERE project = ? AND role = 'owner')",
                (owner, scope_id, scope_id))
            if cur.rowcount != 1:
                return False
            self._put_membership(conn, membership)
            self._insert_event(conn, event, scope=scope_id, created_at=membership.updated_at)
            return True

    def create_owned_scope(self, scope: Scope, membership: Membership, *, event: EventSpec) -> bool:
        """Insert a new scope and its owner membership as one unit. False,
        writing nothing, when the id already exists."""
        with self._write() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO scopes (id, tier, owner, created_by, remote_url, "
                "has_kb_docs, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (scope.id, scope.tier, scope.owner, scope.created_by, scope.remote_url,
                 int(scope.has_kb_docs), scope.created_at),
            )
            if cur.rowcount != 1:
                return False
            self._put_membership(conn, membership)
            self._insert_event(conn, event, scope=scope.id, created_at=membership.updated_at)
            return True

    @staticmethod
    def _keeps_an_owner(conn: sqlite3.Connection, m: Membership) -> bool:
        """False when writing ``m`` would take the project's last active owner
        away (remove, block or demote). Read inside the write transaction, so
        two owners removing each other cannot both pass."""
        if m.project == "*" or (m.role == "owner" and m.state == "active"):
            return True
        row = conn.execute(
            "SELECT role, state FROM memberships WHERE project = ? AND participant = ?",
            (m.project, m.participant)).fetchone()
        if row is None or row["role"] != "owner" or row["state"] != "active":
            return True
        others = conn.execute(
            "SELECT COUNT(*) AS n FROM memberships WHERE project = ? AND role = 'owner' "
            "AND state = 'active' AND participant != ?",
            (m.project, m.participant)).fetchone()
        return int(others["n"]) > 0

    @staticmethod
    def _membership_matches(conn: sqlite3.Connection, m: Membership,
                            expected: Membership | None) -> bool:
        """True when the stored row is still the one the caller decided on
        (absent when ``expected`` is None)."""
        row = conn.execute(
            "SELECT * FROM memberships WHERE project = ? AND participant = ?",
            (m.project, m.participant)).fetchone()
        if expected is None:
            return row is None
        return row is not None and SQLiteAgoraStore._membership(row) == expected

    def update_membership(self, m: Membership, *, event: EventSpec, expected: Any = UNSET) -> bool:
        """Write ``m`` unless it would leave the project without an active
        owner, or, when ``expected`` is given, unless the stored row has
        changed since the caller read it. False (nothing written) otherwise."""
        with self._write() as conn:
            if expected is not UNSET and not self._membership_matches(conn, m, expected):
                return False
            if not self._keeps_an_owner(conn, m):
                return False
            self._put_membership(conn, m)
            # Pending invitees cannot see project events. Wake only their inbox.
            self._insert_event(conn, event, scope="" if event.private else m.project,
                               created_at=m.updated_at)
            return True

    def list_scopes(self) -> list[Scope]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM scopes ORDER BY id").fetchall()
        return [self._scope(r) for r in rows]

    @staticmethod
    def _membership(r: sqlite3.Row) -> Membership:
        return Membership(r["project"], r["participant"], r["role"], r["state"],
                          r["invited_by"], r["updated_at"])

    def get_membership(self, project: str, participant: str) -> Membership | None:
        with self._read() as conn:
            r = conn.execute(
                "SELECT * FROM memberships WHERE project = ? AND participant = ?",
                (project, participant)).fetchone()
        return self._membership(r) if r else None

    @staticmethod
    def _put_membership(conn: sqlite3.Connection, m: Membership) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO memberships (project, participant, role, state, "
            "invited_by, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (m.project, m.participant, m.role, m.state, m.invited_by, m.updated_at),
        )

    def put_membership(self, m: Membership, *, event: EventSpec) -> None:
        with self._write() as conn:
            self._put_membership(conn, m)
            self._insert_event(conn, event, scope=m.project, created_at=m.updated_at)

    def list_memberships(
        self, *, project: str | None = None, participant: str | None = None,
    ) -> list[Membership]:
        where: list[str] = []
        params: list[Any] = []
        if project is not None:
            where.append("project = ?")
            params.append(project)
        if participant is not None:
            where.append("participant = ?")
            params.append(participant)
        sql = "SELECT * FROM memberships"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._read() as conn:
            rows = conn.execute(sql + " ORDER BY project, participant", params).fetchall()
        return [self._membership(r) for r in rows]

    @staticmethod
    def _contact(r: sqlite3.Row) -> Contact:
        return Contact(r["recipient"], r["sender"], r["state"], r["note"], r["updated_at"])

    def get_contact(self, recipient: str, sender: str) -> Contact | None:
        with self._read() as conn:
            r = conn.execute(
                "SELECT * FROM contacts WHERE recipient = ? AND sender = ?",
                (recipient, sender)).fetchone()
        return self._contact(r) if r else None

    def put_contact(self, c: Contact, *, event: EventSpec) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO contacts (recipient, sender, state, note, "
                "updated_at) VALUES (?, ?, ?, ?, ?)",
                (c.recipient, c.sender, c.state, c.note, c.updated_at),
            )
            self._insert_event(conn, event, scope="", created_at=c.updated_at)

    def list_contacts(
        self, *, recipient: str | None = None, sender: str | None = None,
        state: str | None = None,
    ) -> list[Contact]:
        where: list[str] = []
        params: list[Any] = []
        for col, val in (("recipient", recipient), ("sender", sender), ("state", state)):
            if val is not None:
                where.append(f"{col} = ?")
                params.append(val)
        sql = "SELECT * FROM contacts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        with self._read() as conn:
            rows = conn.execute(sql + " ORDER BY updated_at", params).fetchall()
        return [self._contact(r) for r in rows]

    # --- threads and messages ----------------------------------------------
    @staticmethod
    def _thread(r: sqlite3.Row) -> Thread:
        tickets = tuple(TicketRef(**t) for t in json.loads(r["tickets"]))
        return Thread(
            id=r["id"], scope=r["scope"], audience_type=r["audience_type"],
            audience_value=r["audience_value"], kind=r["kind"], title=r["title"],
            originator=r["originator"], state=r["state"], tickets=tickets,
            payload=json.loads(r["payload"]), created_at=r["created_at"],
            updated_at=r["updated_at"], timeout_at=r["timeout_at"],
            topics=tuple(json.loads(r["topics"])), version=int(r["version"]),
            holder=r["holder"], holding_session=r["holding_session"],
            renewed_at=r["renewed_at"], stalled=bool(r["stalled"]),
        )

    @staticmethod
    def _tickets_json(thread: Thread) -> str:
        return json.dumps([
            {"system": t.system, "key": t.key, "url": t.url, "title": t.title}
            for t in thread.tickets
        ])

    @staticmethod
    def _insert_message(conn: sqlite3.Connection, m: Message, scope: str) -> None:
        conn.execute(
            "INSERT INTO messages (id, thread_id, author, via, body, refs, created_at, session, "
            "handover_action) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (m.id, m.thread_id, m.author, m.via, m.body, json.dumps(list(m.refs)),
             m.created_at, m.session, m.handover_action),
        )
        if m.body:
            conn.execute("INSERT INTO text_fts (thread_id, scope, text) VALUES (?, ?, ?)",
                         (m.thread_id, scope, m.body))

    def _insert_thread(self, conn: sqlite3.Connection, thread: Thread) -> None:
        conn.execute(
            "INSERT INTO threads (id, scope, audience_type, audience_value, kind, "
            "title, originator, state, tickets, payload, created_at, updated_at, "
            "timeout_at, topics, version, holder, holding_session, renewed_at, stalled) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (thread.id, thread.scope, thread.audience_type, thread.audience_value,
             thread.kind, thread.title, thread.originator, thread.state,
             self._tickets_json(thread), json.dumps(thread.payload),
             thread.created_at, thread.updated_at, thread.timeout_at,
             json.dumps(list(thread.topics)), thread.version, thread.holder,
             thread.holding_session, thread.renewed_at, thread.stalled),
        )
        conn.execute("INSERT INTO text_fts (thread_id, scope, text) VALUES (?, ?, ?)",
                     (thread.id, thread.scope, thread.title))

    @staticmethod
    def _insert_highlight(conn: sqlite3.Connection, h: Highlight) -> None:
        conn.execute(
            "INSERT INTO highlights (id, scope, thread_id, message_id, action, "
            "headline, actor, topics, weight, pinned_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (h.id, h.scope, h.thread_id, h.message_id, h.action, h.headline, h.actor,
             json.dumps(list(h.topics)), h.weight, h.pinned_by, h.created_at),
        )

    def create_thread(self, thread: Thread, first_message: Message | None,
                      *, event: EventSpec, highlight: Highlight | None = None) -> None:
        """Insert a new thread with its first message and, for an opening
        event, its headline, in one transaction."""
        with self._write() as conn:
            self._insert_thread(conn, thread)
            if first_message is not None:
                self._insert_message(conn, first_message, thread.scope)
            if highlight is not None:
                self._insert_highlight(conn, highlight)
            self._insert_event(conn, event, scope=thread.scope, thread_id=thread.id,
                               message_id=first_message.id if first_message else None,
                               highlight_id=highlight.id if highlight else None,
                               created_at=thread.created_at)

    def direct_parties(
        self,
    ) -> list[tuple[str, str, str, dict[str, Any] | None, dict[str, Any] | None]]:
        """Check startup identity changes without loading message bodies."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT id, originator, audience_value, json_extract(payload, '$._source'), "
                "json_extract(payload, '$._recipient') FROM threads "
                "WHERE audience_type='participant' AND state!='archived'")
            return [(tid, sender, target, json.loads(src) if src else None,
                     json.loads(dst) if dst else None) for tid, sender, target, src, dst in rows]

    def opening_message_id(self, thread_id: str) -> str | None:
        """Use the durable opening event, never timestamps or page position."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT message_id FROM events WHERE thread_id=? AND type='thread_opened' LIMIT 2",
                (thread_id,),
            ).fetchall()
        return rows[0]["message_id"] if len(rows) == 1 else None

    def get_thread(self, id: str) -> Thread | None:
        with self._read() as conn:
            r = conn.execute("SELECT * FROM threads WHERE id = ?", (id,)).fetchone()
        return self._thread(r) if r else None

    @staticmethod
    def _store_thread(conn: sqlite3.Connection, thread: Thread, version: int) -> None:
        conn.execute(
            "UPDATE threads SET state = ?, title = ?, tickets = ?, payload = ?, "
            "updated_at = ?, timeout_at = ?, topics = ?, version = ?, holder = ?, "
            "holding_session = ?, renewed_at = ?, stalled = ? WHERE id = ?",
            (thread.state, thread.title, SQLiteAgoraStore._tickets_json(thread),
             json.dumps(thread.payload), thread.updated_at, thread.timeout_at,
             json.dumps(list(thread.topics)), version, thread.holder, thread.holding_session,
             thread.renewed_at, thread.stalled, thread.id),
        )
        if thread.state == "in_progress" and thread.holding_session:
            # Supersede any loss from a previous tenure in this transaction,
            # even if this session loses the work again before polling.
            SQLiteAgoraStore._clear_obsolete_notices(conn, thread.id, thread.holding_session)

    def commit_event(
        self, *, event: EventSpec, thread: Thread | None = None,
        expected_version: int | None = None, notices: tuple[SessionNotice, ...] = (),
        message: Message | None = None, membership: Membership | None = None,
        highlight: Highlight | None = None, expected_membership: Any = UNSET,
    ) -> CommitResult:
        """One transaction under the write lock: a thread change (only when its
        stored version still equals ``expected_version``; stored with version
        + 1), its event message, a membership change (refused when it would
        leave a project without an active owner) and a headline. On any
        refusal nothing is written and ``ok`` is False."""
        with self._write() as conn:
            # Every check runs before any write, so a refusal writes nothing.
            stored: Thread | None = None
            if thread is not None:
                r = conn.execute("SELECT version FROM threads WHERE id = ?",
                                 (thread.id,)).fetchone()
                if r is None or int(r["version"]) != expected_version:
                    return CommitResult(False, None)
                updated_at = message.created_at if message is not None else thread.updated_at
                stored = replace(thread, version=int(r["version"]) + 1,
                                 updated_at=max(updated_at, thread.updated_at))
            if membership is not None:
                if (expected_membership is not UNSET and not self._membership_matches(
                        conn, membership, expected_membership)):
                    return CommitResult(False, None)
                if not self._keeps_an_owner(conn, membership):
                    return CommitResult(False, None)
            if stored is not None:
                self._store_thread(conn, stored, stored.version)
            if membership is not None:
                self._put_membership(conn, membership)
                # An agent can inherit membership without a row, including
                # after an unblock. A project block must refresh its inbox too.
                prior = (expected_membership.state
                         if isinstance(expected_membership, Membership) else None)
                loses_access = (prior in ("active", "invited")
                                and membership.state in ("removed", "blocked"))
                blocks_project = (membership.state == "blocked" and prior != "blocked"
                                  and membership.project != INSTANCE)
                if loses_access or blocks_project:
                    # Former members cannot read the scoped event. Send only a
                    # refresh signal to the affected inboxes in this transaction.
                    self._insert_event(conn, EventSpec(
                        "membership", "system", reason="refresh", addressed=event.addressed,
                        private=True), scope="", created_at=membership.updated_at)
            if message is not None:
                scope_row = conn.execute("SELECT scope FROM threads WHERE id = ?",
                                         (message.thread_id,)).fetchone()
                if scope_row is None:
                    raise KeyError(message.thread_id)
                self._insert_message(conn, message, scope_row["scope"])
                if thread is None:
                    conn.execute(
                        "UPDATE threads SET updated_at = MAX(updated_at, ?), "
                        "version = version + 1 WHERE id = ?",
                        (message.created_at, message.thread_id))
            if highlight is not None:
                self._insert_highlight(conn, highlight)
            thread_id: str | None = None
            message_id: str | None = None
            if stored is not None:
                scope, thread_id, ts = stored.scope, stored.id, stored.updated_at
            elif message is not None:
                scope, thread_id, ts = scope_row["scope"], message.thread_id, message.created_at
            elif membership is not None:
                scope, ts = membership.project, membership.updated_at
            elif highlight is not None:
                scope, thread_id, ts = highlight.scope, highlight.thread_id, highlight.created_at
                message_id = highlight.message_id
            else:
                raise ValueError("commit_event requires a change")
            for notice in notices:
                self._insert_notice(conn, notice)
            self._insert_event(conn, event, scope=scope, thread_id=thread_id, created_at=ts,
                               message_id=message.id if message else message_id,
                               highlight_id=highlight.id if highlight else None)
            return CommitResult(True, stored)

    def expire_if_due(
        self, thread_id: str, now: float,
        build: Callable[[Thread], tuple[Message, Highlight | None, EventSpec]],
    ) -> Thread | None:
        """Read, check and expire in one transaction: an open decision whose
        timeout has passed becomes unresolved_advisory with the event message
        and headline ``build`` makes from the fresh thread. None when it is
        not (or no longer) due, so racing callers expire it once."""
        def decide(fresh: Thread) -> ThreadWrite | None:
            if (fresh.kind != "decision" or fresh.state != "open"
                    or fresh.timeout_at is None or fresh.timeout_at > now):
                return None
            message, highlight, event = build(fresh)
            after = replace(fresh, state="unresolved_advisory",
                            updated_at=max(now, message.created_at))
            return ThreadWrite(after, message, highlight, event)

        return self.update_thread_if(thread_id, decide)

    def update_thread_if(
        self, thread_id: str, decide: Callable[[Thread], ThreadWrite | None],
    ) -> Thread | None:
        """Evaluate a transition against the latest state under the SQLite write lock."""
        with self._write() as conn:
            row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
            if row is None:
                return None
            fresh = self._thread(row)
            change = decide(fresh)
            if change is None:
                return None
            stored = replace(change.after, version=fresh.version + 1)
            self._store_thread(conn, stored, stored.version)
            if change.message:
                self._insert_message(conn, change.message, fresh.scope)
            if change.highlight:
                self._insert_highlight(conn, change.highlight)
            for notice in change.notices:
                self._insert_notice(conn, notice)
            self._insert_event(conn, change.event, scope=fresh.scope, thread_id=thread_id,
                               message_id=change.message.id if change.message else None,
                               highlight_id=change.highlight.id if change.highlight else None,
                               created_at=stored.updated_at)
            return stored

    def list_due_decisions(self, now: float) -> list[Thread]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM threads WHERE kind = 'decision' AND state = 'open' "
                "AND timeout_at IS NOT NULL AND timeout_at <= ? ORDER BY timeout_at",
                (now,)).fetchall()
        return [self._thread(r) for r in rows]

    def list_threads(
        self, *, scopes: Collection[str] | None = None,
        kinds: Collection[str] | None = None,
        states: Collection[str] | None = None,
        audiences: Collection[tuple[str, str]] | None = None,
        originators: Collection[str] | None = None,
        tentative_voter: str | None = None,
        updated_after: float | None = None, limit: int = 100,
        direct_for: Participant | Collection[str] | None = None,
        before: tuple[float, str] | None = None,
    ) -> list[Thread]:
        """Threads newest first (ties by id). ``before`` is a keyset cursor,
        the (updated_at, id) of the last row of the previous page."""
        where: list[str] = []
        params: list[Any] = []
        direct = _direct_clause(direct_for, params)
        if direct is not None:
            where.append(direct)
        for column, values in (("scope", scopes), ("kind", kinds), ("state", states),
                               ("originator", originators)):
            if values is not None:
                if not values:
                    return []
                where.append(_in(column, values, params))
        if tentative_voter is not None:
            where.append("id IN (SELECT thread_id FROM votes WHERE voter = ? "
                         "AND status = 'tentative')")
            params.append(tentative_voter)
        if audiences is not None:
            if not audiences:
                return []
            parts = []
            for a_type, a_value in audiences:
                parts.append("(audience_type = ? AND audience_value = ?)")
                params.extend((a_type, a_value))
            where.append("(" + " OR ".join(parts) + ")")
        if updated_after is not None:
            where.append("updated_at > ?")
            params.append(updated_after)
        if before is not None:
            where.append("(updated_at < ? OR (updated_at = ? AND id > ?))")
            params.extend((before[0], before[0], before[1]))
        sql = "SELECT * FROM threads"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY updated_at DESC, id LIMIT ?"
        params.append(max(0, int(limit)))
        with self._read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._thread(r) for r in rows]

    def add_message(self, m: Message, *, event: EventSpec,
                    refuse_states: Collection[str] = ()) -> bool:
        """A plain reply: stored with the thread's updated_at and version
        bumped, so a writer holding an older version gets a conflict. False,
        writing nothing, when the thread's current state is in
        ``refuse_states`` (checked inside the write)."""
        with self._write() as conn:
            r = conn.execute("SELECT scope, state FROM threads WHERE id = ?",
                             (m.thread_id,)).fetchone()
            if r is None:
                raise KeyError(m.thread_id)
            if r["state"] in set(refuse_states):
                return False
            self._insert_message(conn, m, r["scope"])
            conn.execute(
                "UPDATE threads SET updated_at = MAX(updated_at, ?), version = version + 1 "
                "WHERE id = ?", (m.created_at, m.thread_id))
            self._insert_event(conn, event, scope=r["scope"], thread_id=m.thread_id,
                               message_id=m.id, created_at=m.created_at)
            return True

    @staticmethod
    def _message(r: sqlite3.Row) -> Message:
        return Message(r["id"], r["thread_id"], r["author"], r["via"], r["body"],
                       tuple(json.loads(r["refs"])), r["created_at"], r["session"],
                       r["handover_action"])

    def get_message(self, id: str) -> Message | None:
        with self._read() as conn:
            r = conn.execute("SELECT * FROM messages WHERE id = ?", (id,)).fetchone()
        return self._message(r) if r else None

    def list_messages_around(self, thread_id: str, message_id: str, *, before: int,
                             after: int) -> list[Message]:
        """The message ``message_id`` with up to ``before`` earlier and
        ``after`` later messages of the same thread, in order. Empty when the
        message is not in that thread."""
        with self._read() as conn:
            anchor = conn.execute(
                "SELECT seq FROM messages WHERE id = ? AND thread_id = ?",
                (message_id, thread_id)).fetchone()
            if anchor is None:
                return []
            seq = int(anchor["seq"])
            earlier = conn.execute(
                "SELECT * FROM messages WHERE thread_id = ? AND seq < ? "
                "ORDER BY seq DESC LIMIT ?", (thread_id, seq, max(0, before))).fetchall()
            rest = conn.execute(
                "SELECT * FROM messages WHERE thread_id = ? AND seq >= ? "
                "ORDER BY seq LIMIT ?", (thread_id, seq, max(0, after) + 1)).fetchall()
        return [self._message(r) for r in [*reversed(earlier), *rest]]

    def list_messages(self, thread_id: str, *, limit: int = 200,
                      latest: bool = False) -> list[Message]:
        order = "DESC" if latest else "ASC"
        with self._read() as conn:
            rows = conn.execute(
                f"SELECT * FROM messages WHERE thread_id = ? ORDER BY seq {order} LIMIT ?",
                (thread_id, max(0, int(limit)))).fetchall()
        if latest:
            rows.reverse()
        return [self._message(r) for r in rows]

    # --- votes, seen, subscriptions, search --------------------------------
    def put_vote(self, v: Vote, *, event: EventSpec, thread_state: str | None = None,
                 expected: Any = UNSET) -> bool:
        """Store a vote (one per voter). Inside the write it is refused, with
        nothing written, when the thread is no longer in ``thread_state`` or,
        when ``expected`` is given, when the stored vote has changed since the
        caller read it (None: there must be no vote yet)."""
        with self._write() as conn:
            r = conn.execute("SELECT state, scope FROM threads WHERE id = ?",
                             (v.thread_id,)).fetchone()
            if r is None or (thread_state is not None and r["state"] != thread_state):
                return False
            if expected is not UNSET:
                row = conn.execute(
                    "SELECT * FROM votes WHERE thread_id = ? AND voter = ?",
                    (v.thread_id, v.voter)).fetchone()
                current = None if row is None else self._vote(row)
                if current != expected:
                    return False
            conn.execute(
                "INSERT OR REPLACE INTO votes (thread_id, voter, voter_kind, option_id, "
                "rationale, confidence, status, reviewed_by, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (v.thread_id, v.voter, v.voter_kind, v.option_id, v.rationale,
                 v.confidence, v.status, v.reviewed_by, v.updated_at),
            )
            self._advance_activity(conn, v.thread_id, v.updated_at)
            self._insert_event(conn, event, scope=r["scope"], thread_id=v.thread_id,
                               created_at=v.updated_at)
            return True

    @staticmethod
    def _vote(r: sqlite3.Row) -> Vote:
        return Vote(r["thread_id"], r["voter"], r["voter_kind"], r["option_id"],
                    r["rationale"], r["confidence"], r["status"], r["reviewed_by"],
                    r["updated_at"])

    def list_votes(self, thread_id: str) -> list[Vote]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM votes WHERE thread_id = ? ORDER BY updated_at, voter",
                (thread_id,)).fetchall()
        return [self._vote(r) for r in rows]

    def mark_seen(self, participant: str, thread_id: str, ts: float) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO seen (participant, thread_id, ts) VALUES (?, ?, ?) "
                "ON CONFLICT(participant, thread_id) DO UPDATE SET "
                "ts = MAX(seen.ts, excluded.ts)",
                (participant, thread_id, ts),
            )

    def seen_map(self, participant: str, thread_ids: Collection[str]) -> dict[str, float]:
        ids = list(thread_ids)
        if not ids:
            return {}
        out: dict[str, float] = {}
        with self._read() as conn:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                params: list[Any] = [participant]
                clause = _in("thread_id", chunk, params)
                for r in conn.execute(
                    f"SELECT thread_id, ts FROM seen WHERE participant = ? AND {clause}",
                    params,
                ):
                    out[r["thread_id"]] = r["ts"]
        return out

    @staticmethod
    def _revise_notifications(conn: sqlite3.Connection, name: str, setting: str) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO notification_revisions (participant, setting, revision) "
            "VALUES (?, ?, hex(randomblob(16)))", (name, setting))

    def notification_revision(self, participant: str, owner: str) -> str:
        # Never disclose the owner's subscriptions or another agent's settings.
        with self._read() as conn:
            rows = conn.execute(
                "SELECT setting, revision FROM notification_revisions "
                "WHERE (participant=? AND setting='subscriptions') "
                "OR (participant=? AND setting='preferences') ORDER BY setting",
                (participant, owner)).fetchall()
        return hashlib.sha256(json.dumps([tuple(row) for row in rows]).encode()).hexdigest()

    def put_subscription(self, s: Subscription, *, event: EventSpec,
                         now: float | None = None) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO subscriptions (participant, scope, autonomy, "
                "kinds) VALUES (?, ?, ?, ?)",
                (s.participant, s.scope, s.autonomy, json.dumps(list(s.kinds))),
            )
            self._revise_notifications(conn, s.participant, "subscriptions")
            self._insert_event(conn, event, scope=s.scope, created_at=now)

    def delete_subscription(self, participant: str, scope: str, *, event: EventSpec,
                            now: float | None = None) -> None:
        with self._write() as conn:
            cur = conn.execute("DELETE FROM subscriptions WHERE participant = ? AND scope = ?",
                               (participant, scope))
            if cur.rowcount:
                self._revise_notifications(conn, participant, "subscriptions")
                self._insert_event(conn, event, scope=scope, created_at=now)

    def agent_label(self, owner: str, agent: str) -> str:
        with self._read() as conn:
            row = conn.execute("SELECT label FROM agent_labels WHERE owner=? AND agent=?",
                               (owner, agent)).fetchone()
            return row["label"] if row else ""

    def set_agent_label(self, owner: str, agent: str, label: str) -> None:
        with self._write() as conn:
            if label:
                conn.execute("INSERT OR REPLACE INTO agent_labels VALUES (?, ?, ?)",
                             (owner, agent, label))
            else:
                conn.execute("DELETE FROM agent_labels WHERE owner=? AND agent=?", (owner, agent))

    def clear_open_alerts(self, *, project: str = "", person: str = "", agent: str = "") -> None:
        """Withdraw nonmember consent in the transaction that removes access."""
        if not project and not person:
            raise ValueError("specify a project or person")
        with self._write() as conn:
            rules = conn.execute(
                "SELECT subject,key,value FROM workspace_settings WHERE kind='participation' "
                "AND (?='' OR subject=?) AND (?='' OR key IN ('*',?))",
                (person, person, agent, agent),
            ).fetchall()
            for owner, key, value in rules:
                rule = json.loads(value)
                withdrawn = {s for s in rule.get("unjoined", [])
                             if not project or project_of(s) == project}
                if withdrawn:
                    for field in ("unjoined", "selected"):
                        rule[field] = sorted(set(rule[field]) - withdrawn)
                    conn.execute(
                        "UPDATE workspace_settings SET value=? WHERE kind='participation' "
                        "AND subject=? AND key=?", (json.dumps(rule), owner, key))
                    self._revise_notifications(conn, owner, "preferences")

    def repositories(self) -> dict[str, dict[str, str]]:
        result: dict[str, dict[str, str]] = {}
        with self._read() as conn:
            for row in conn.execute(
                "SELECT subject,key,value FROM workspace_settings WHERE kind='repositories'"
            ):
                result.setdefault(row["subject"], {})[row["key"]] = json.loads(row["value"])
        return result

    def policies(self, kind: str, subject: str) -> dict[str, Any]:
        with self._read() as conn:
            return {r["key"]: json.loads(r["value"]) for r in conn.execute(
                "SELECT key,value FROM workspace_settings WHERE kind=? AND subject=?",
                (kind, subject))}

    def set_policy(self, kind: str, subject: str, key: str, value: Any) -> None:
        with self._write() as conn:
            if kind == "ready":
                conn.execute("DELETE FROM workspace_settings WHERE kind='ready' "
                             "AND json_extract(value,'$.until')<=?", (value["until"] - 300,))
            if kind in ("participation", "routing"):
                self._revise_notifications(conn, subject, "preferences")
            if value is None:
                conn.execute("DELETE FROM workspace_settings WHERE kind=? AND subject=? AND key=?",
                             (kind, subject, key))
            else:
                conn.execute("INSERT OR REPLACE INTO workspace_settings VALUES (?,?,?,?)",
                             (kind, subject, key, json.dumps(value)))

    def has_history(self, project: str) -> bool:
        """Only the founding owner's own setup may precede opening."""
        prefix = "component:" + project.removeprefix("project:") + "/"
        with self._read() as conn:
            return conn.execute("""
                WITH owner AS (SELECT owner AS name FROM scopes WHERE id=:project),
                activity(scope) AS (
                    SELECT scope FROM threads
                    UNION ALL SELECT scope FROM agent_sessions
                    UNION ALL SELECT scope FROM highlights
                    UNION ALL SELECT scope FROM subscriptions
                    UNION ALL SELECT subject FROM workspace_settings WHERE kind='history'
                    UNION ALL SELECT scope FROM events
                        WHERE type != 'membership' OR actor IS NOT (SELECT name FROM owner)
                    UNION ALL SELECT project FROM memberships
                        WHERE participant IS NOT (SELECT name FROM owner)
                           OR role != 'owner' OR state != 'active'
                    UNION ALL SELECT id FROM scopes
                        WHERE created_by IS NOT NULL AND created_by IS NOT (SELECT name FROM owner)
                )
                SELECT 1 FROM activity
                WHERE scope=:project OR instr(scope,:prefix)=1 LIMIT 1
            """, {"project": project, "prefix": prefix}).fetchone() is not None

    def preferences(self, person: str) -> dict[str, str]:
        with self._read() as conn:
            return dict(conn.execute(
                "SELECT project, mode FROM preferences WHERE person = ?", (person,)))

    def set_preference(self, person: str, project: str, mode: str) -> None:
        with self._write() as conn:
            self._revise_notifications(conn, person, "preferences")
            if project:
                # A first project choice keeps other projects manual.
                conn.execute("INSERT OR IGNORE INTO preferences VALUES (?, '', 'manual')",
                             (person,))
            if mode == "inherit":
                conn.execute("DELETE FROM preferences WHERE person = ? AND project = ?",
                             (person, project))
            else:
                conn.execute("INSERT OR REPLACE INTO preferences VALUES (?, ?, ?)",
                             (person, project, mode))

    def list_subscriptions(self, participant: str) -> list[Subscription]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM subscriptions WHERE participant = ? ORDER BY scope",
                (participant,)).fetchall()
        return [Subscription(r["participant"], r["scope"], r["autonomy"],
                             tuple(json.loads(r["kinds"]))) for r in rows]

    # --- headlines and catch-up markers ------------------------------------
    @staticmethod
    def _highlight(r: sqlite3.Row) -> Highlight:
        return Highlight(r["id"], int(r["seq"]), r["scope"], r["thread_id"],
                         r["message_id"], r["action"], r["headline"], r["actor"],
                         tuple(json.loads(r["topics"])), int(r["weight"]),
                         r["pinned_by"], r["created_at"])

    def get_highlight(self, id: str) -> Highlight | None:
        with self._read() as conn:
            r = conn.execute("SELECT * FROM highlights WHERE id = ?", (id,)).fetchone()
        return self._highlight(r) if r else None

    def update_highlight(self, h: Highlight, *, event: EventSpec, now: float | None = None) -> None:
        """Change a headline's pin; its position (seq) never changes."""
        with self._write() as conn:
            cur = conn.execute("UPDATE highlights SET pinned_by = ? WHERE id = ?",
                               (h.pinned_by, h.id))
            if cur.rowcount:
                self._insert_event(conn, event, scope=h.scope, thread_id=h.thread_id,
                                   highlight_id=h.id, message_id=h.message_id, created_at=now)

    def max_seq(self) -> int:
        with self._read() as conn:
            r = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM highlights").fetchone()
        return int(r["m"])

    @staticmethod
    def _highlight_where(
        *, after_seq: int, upto_seq: int, scopes: Collection[str],
        actions: Collection[str] | None, topics: Collection[str] | None,
        pinned_only: bool, since_ts: float | None, direct_for: Participant | Collection[str] | None,
    ) -> tuple[str, list[Any]] | None:
        """WHERE clause for the headlines a reader may see. Scope and the
        direct-conversation rule of the headline's thread are applied here,
        so limits and counts are exact without reading threads one by one."""
        scope_list = list(scopes)
        if not scope_list:
            return None
        params: list[Any] = [after_seq, upto_seq]
        where = ["seq > ?", "seq <= ?", _in("scope", scope_list, params)]
        if actions:
            where.append(_in("action", actions, params))
        if topics:
            where.append("EXISTS (SELECT 1 FROM json_each(highlights.topics) WHERE "
                         + _in("json_each.value", topics, params) + ")")
        if pinned_only:
            where.append("pinned_by IS NOT NULL")
        if since_ts is not None:
            # History browsing by date keeps pinned headlines in view.
            where.append("(created_at >= ? OR pinned_by IS NOT NULL)")
            params.append(since_ts)
        sub: list[Any] = []
        direct = _direct_clause(direct_for, sub)
        if direct is not None:
            where.append("(thread_id IS NULL OR thread_id IN "
                         f"(SELECT id FROM threads WHERE {direct}))")
            params.extend(sub)
        return " AND ".join(where), params

    def list_highlights(
        self, *, after_seq: int, upto_seq: int, scopes: Collection[str],
        actions: Collection[str] | None = None, topics: Collection[str] | None = None,
        pinned_only: bool = False, since_ts: float | None = None,
        direct_for: Participant | Collection[str] | None = None, limit: int | None = None,
    ) -> list[Highlight]:
        """Visible headlines in ``seq`` order, at most ``limit`` of them."""
        built = self._highlight_where(
            after_seq=after_seq, upto_seq=upto_seq, scopes=scopes, actions=actions,
            topics=topics, pinned_only=pinned_only, since_ts=since_ts,
            direct_for=direct_for)
        if built is None:
            return []
        where, params = built
        sql = f"SELECT * FROM highlights WHERE {where} ORDER BY seq"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(max(0, int(limit)))
        with self._read() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._highlight(r) for r in rows]

    def count_highlights(
        self, *, after_seq: int, upto_seq: int, scopes: Collection[str],
        actions: Collection[str] | None = None, topics: Collection[str] | None = None,
        pinned_only: bool = False, since_ts: float | None = None,
        direct_for: Participant | Collection[str] | None = None,
    ) -> int:
        """How many headlines list_highlights would return, counted in SQL."""
        built = self._highlight_where(
            after_seq=after_seq, upto_seq=upto_seq, scopes=scopes, actions=actions,
            topics=topics, pinned_only=pinned_only, since_ts=since_ts,
            direct_for=direct_for)
        if built is None:
            return 0
        where, params = built
        with self._read() as conn:
            r = conn.execute(f"SELECT COUNT(*) AS n FROM highlights WHERE {where}",
                             params).fetchone()
        return int(r["n"])

    def get_catchup(self, participant: str) -> int:
        with self._read() as conn:
            r = conn.execute("SELECT seq FROM catchup WHERE participant = ?",
                             (participant,)).fetchone()
        return int(r["seq"]) if r else 0

    def set_catchup(self, participant: str, seq: int) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO catchup (participant, seq) VALUES (?, ?) "
                "ON CONFLICT(participant) DO UPDATE SET seq = MAX(catchup.seq, excluded.seq)",
                (participant, int(seq)))

    # --- work leases and agent sessions ----------------------------------
    def count_open_work(self, scope: str,
                        direct_for: Participant | Collection[str] | None) -> int:
        params: list[Any] = [scope]
        direct = _direct_clause(direct_for, params)
        with self._read() as conn:
            return int(conn.execute(
                "SELECT COUNT(*) FROM threads WHERE scope=? AND kind='handover' "
                "AND state='offered'" + (f" AND {direct}" if direct else ""), params
            ).fetchone()[0])

    def list_held(self, session_id: str, *, stalled_only: bool = False,
                  check_access: bool = False) -> list[Thread]:
        with self._read() as conn:
            return [self._thread(r) for r in conn.execute(
                "SELECT * FROM threads WHERE kind='handover' AND state='in_progress' "
                "AND holding_session=? AND (?=0 OR stalled=1) "
                "AND (?=0 OR audience_type='participant' OR json_type(payload,'$.workspace') "
                "IS NOT NULL) ORDER BY updated_at DESC, id",
                (session_id, stalled_only, check_access))]

    def list_due_escalations(self, now: float) -> list[str]:
        with self._read() as conn:
            return [r["id"] for r in conn.execute("""
                SELECT id FROM threads
                WHERE kind='handover' AND state='in_progress' AND stalled=1
                  AND json_extract(payload, '$.pending_takeover.grace_at') <= ?
                  AND json_extract(payload, '$.pending_takeover.escalated_at') IS NULL
            """, (now,))]

    def list_lapsed_claims(self, now: float) -> list[str]:
        with self._read() as conn:
            return [r["id"] for r in conn.execute(
                "SELECT id FROM threads WHERE kind='handover' AND state='claim_pending' "
                "AND timeout_at <= ?", (now,))]

    def list_stall_candidates(self, now: float, idle_after: int) -> list[str]:
        with self._read() as conn:
            return [r["id"] for r in conn.execute("""
                SELECT t.id FROM threads t
                LEFT JOIN agent_sessions s ON s.id=t.holding_session
                WHERE t.kind='handover' AND t.state='in_progress' AND t.stalled=0
                  AND ((t.holding_session IS NULL AND t.renewed_at <= ?)
                       OR s.state IN ('stale', 'ended'))
            """, (now - idle_after,))]

    @staticmethod
    def _session(r: sqlite3.Row) -> AgentSession:
        return AgentSession(r["id"], r["participant"], r["scope"], r["tool"], r["host"],
                            tuple(json.loads(r["skills"])), r["autonomy"], r["state"],
                            r["started_at"], r["last_heartbeat"], r["ended_at"])

    def create_session(self, s: AgentSession, *, limit: int = 32) -> None:
        with self._write() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM agent_sessions WHERE participant=? AND state != 'ended'",
                (s.participant,)).fetchone()[0]
            if count >= limit:
                raise AgoraError("rate_limited", "too many live sessions")
            conn.execute(
                "INSERT INTO agent_sessions (id, participant, scope, tool, host, skills, "
                "autonomy, state, started_at, last_heartbeat, ended_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (s.id, s.participant, s.scope, s.tool, s.host, json.dumps(s.skills),
                 s.autonomy, s.state, s.started_at, s.last_heartbeat, s.ended_at))

    def get_session(self, id: str) -> AgentSession | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM agent_sessions WHERE id=?", (id,)).fetchone()
            return self._session(row) if row else None

    def heartbeat_session(self, id: str, participant: str, now: float,
                          autonomy: str | None = None) -> AgentSession | None:
        with self._write() as conn:
            row = conn.execute(
                "UPDATE agent_sessions SET state='active', autonomy=COALESCE(?, autonomy), "
                "last_heartbeat=MAX(last_heartbeat, ?) "
                "WHERE id=? AND participant=? AND state!='ended' RETURNING *",
                (autonomy, now, id, participant)).fetchone()
            return self._session(row) if row else None

    def end_session(self, id: str, participant: str, now: float) -> AgentSession | None:
        with self._write() as conn:
            row = conn.execute(
                "UPDATE agent_sessions SET state='ended', ended_at=? "
                "WHERE id=? AND participant=? AND state!='ended' RETURNING *",
                (now, id, participant)).fetchone()
            return self._session(row) if row else None

    def list_sessions(
        self, *, scope: str | None = None, participant: str | None = None,
        states: Collection[str] = ("active", "stale"),
    ) -> list[AgentSession]:
        params: list[Any] = []
        where = [_in("state", states, params)]
        if scope is not None:
            where.append("scope=?")
            params.append(scope)
        if participant is not None:
            where.append("participant=?")
            params.append(participant)
        with self._read() as conn:
            return [self._session(r) for r in conn.execute(
                "SELECT * FROM agent_sessions WHERE " + " AND ".join(where)
                + " ORDER BY started_at, id", params)]

    def refresh_sessions(self, now: float, stale_after: int,
                         end_after: int) -> list[tuple[AgentSession, str]]:
        with self._write() as conn:
            stale = conn.execute(
                "UPDATE agent_sessions SET state='stale' "
                "WHERE state='active' AND last_heartbeat <= ? RETURNING *",
                (now - stale_after,)).fetchall()
            ended = conn.execute(
                "UPDATE agent_sessions SET state='ended', ended_at=? "
                "WHERE state='stale' AND last_heartbeat <= ? RETURNING *",
                (now, now - stale_after - end_after)).fetchall()
            return ([(self._session(r), "active") for r in stale]
                    + [(self._session(r), "stale") for r in ended])

    @staticmethod
    def _insert_notice(conn: sqlite3.Connection, n: SessionNotice) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO session_notices (session_id, thread_id, reason, created_at) "
            "VALUES (?, ?, ?, ?)", (n.session_id, n.thread_id, n.reason, n.created_at))

    def add_notice(self, n: SessionNotice) -> None:
        with self._write() as conn:
            self._insert_notice(conn, n)

    def notice_batch(
        self, session_id: str, *, ack: str | None = None,
        visible: Callable[[SessionNotice], bool] | None = None, consume: bool = False,
    ) -> tuple[list[SessionNotice], str | None, bool, bool]:
        """Resume is a peek. Acknowledge only the same ordered batch atomically."""
        with self._write() as conn:
            rows = conn.execute(
                "SELECT rowid, thread_id, reason, created_at FROM session_notices "
                "WHERE session_id=? AND delivered=0 ORDER BY rowid", (session_id,))
            batch: list[tuple[Any, ...]] = []
            notices = []
            more = withheld = False
            for row in rows:
                notice = SessionNotice(session_id, row["thread_id"], row["reason"],
                                       row["created_at"])
                if visible is not None and not visible(notice):
                    withheld = True
                    continue
                if len(batch) == 100:
                    more = True
                    break
                notices.append(notice)
                batch.append(tuple(row))
            if not batch:
                return [], None, False, withheld
            receipt = hashlib.sha256(json.dumps([session_id, batch]).encode()).hexdigest()
            if consume or ack == receipt:
                conn.executemany("UPDATE session_notices SET delivered=1 "
                                 "WHERE session_id=? AND rowid=?",
                                 [(session_id, row[0]) for row in batch])
            return notices, receipt, more, withheld

    def take_notices(self, session_id: str) -> list[SessionNotice]:
        return self.notice_batch(session_id, consume=True)[0]

    # --- ordered, durable event log --------------------------------------
    @staticmethod
    def _insert_event(
        conn: sqlite3.Connection, spec: EventSpec, *, scope: str, created_at: float | None,
        thread_id: str | None = None, message_id: str | None = None,
        highlight_id: str | None = None,
    ) -> int:
        cur = conn.execute(
            "INSERT INTO events (type, reason, scope, thread_id, message_id, highlight_id, "
            "actor, private, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (spec.type, spec.reason, scope, thread_id, message_id, highlight_id, spec.actor,
             spec.private, time.time() if created_at is None else created_at))
        seq = cur.lastrowid
        assert seq is not None
        conn.executemany("INSERT INTO event_addressed(seq, participant) VALUES (?, ?)",
                         [(seq, name) for name in set(spec.addressed)])
        return seq

    @staticmethod
    def _advance_activity(conn: sqlite3.Connection, thread_id: str, now: float) -> None:
        """Bind acknowledgement to activity that has no message of its own."""
        conn.execute(
            "UPDATE threads SET updated_at=MAX(updated_at, ?), version=version+1 WHERE id=?",
            (now, thread_id))

    def append_event(self, spec: EventSpec, *, thread_id: str, now: float | None = None,
                     expected_version: int | None = None) -> int:
        """Append a status request and advance the reviewed thread version atomically."""
        now = time.time() if now is None else now
        with self._write() as conn:
            row = conn.execute(
                "SELECT t.scope, t.version, s.state FROM threads t "
                "LEFT JOIN agent_sessions s ON t.holding_session=s.id WHERE t.id=?",
                (thread_id,)).fetchone()
            if row is None or (expected_version is not None and row["version"] != expected_version):
                return 0
            if spec.type == "status_requested":
                if row["state"] != "active":
                    return 0
                last = self._last_event_at(conn, spec.type, thread_id, spec.actor)
                if last is not None and now - last < _STATUS_REQUEST_INTERVAL_SEC:
                    raise AgoraError("rate_limited", "status already requested")
                self._advance_activity(conn, thread_id, now)
            return self._insert_event(conn, spec, scope=row["scope"], thread_id=thread_id,
                                      created_at=now)

    @staticmethod
    def _last_event_at(conn: sqlite3.Connection, type: str, thread_id: str,
                       actor: str) -> float | None:
        row = conn.execute(
            "SELECT created_at FROM events WHERE thread_id=? AND type=? AND actor=? "
            "ORDER BY seq DESC LIMIT 1", (thread_id, type, actor)).fetchone()
        return float(row["created_at"]) if row else None

    def last_event_at(self, type: str, thread_id: str, actor: str) -> float | None:
        with self._read() as conn:
            return self._last_event_at(conn, type, thread_id, actor)

    def max_event_seq(self) -> int:
        with self._read() as conn:
            return int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])

    def list_events(
        self, *, after_seq: int, limit: int, scopes: Collection[str],
        direct_for: Participant | Collection[str] | None,
        addressed_to: Collection[str] | None = None,
        types: Collection[str] | None = None, thread_id: str | None = None,
        newest_first: bool = False, private_for: Collection[str] | None = None,
    ) -> list[Event]:
        params: list[Any] = [after_seq]
        where = ["e.seq > ?", _in("e.scope", scopes, params)]
        if types is not None:
            where.append(_in("e.type", types, params))
        if thread_id is not None:
            where.append("e.thread_id=?")
            params.append(thread_id)
        direct = _direct_clause(direct_for, params, prefix="t.")
        if direct:
            where.append(f"(e.thread_id IS NULL OR {direct})")

        def addressed(names: Collection[str]) -> str:
            return ("EXISTS (SELECT 1 FROM event_addressed a WHERE a.seq=e.seq AND "
                    + _in("a.participant", names, params) + ")")

        if private_for is None:
            private_for = {direct_for.name} if isinstance(direct_for, Participant) else direct_for
        if private_for is not None:
            where.append(f"(e.private=0 OR {addressed(private_for)})")
        if addressed_to is not None:
            where.append(addressed(addressed_to))
        order = "DESC" if newest_first else "ASC"
        params.append(max(0, limit))
        with self._read() as conn:
            rows = conn.execute(
                "SELECT e.*, (SELECT json_group_array(participant) FROM event_addressed "
                "WHERE seq=e.seq) AS addressed FROM events e "
                "LEFT JOIN threads t ON t.id=e.thread_id WHERE " + " AND ".join(where)
                + f" ORDER BY e.seq {order} LIMIT ?", params)
            return [Event(r["seq"], r["type"], r["reason"], r["scope"], r["thread_id"],
                          r["message_id"], r["highlight_id"], r["actor"],
                          tuple(json.loads(r["addressed"])), bool(r["private"]), r["created_at"])
                    for r in rows]

    def search(
        self, fts_query: str, *, scopes: Collection[str], limit: int,
        direct_for: Participant | Collection[str] | None = None,
    ) -> list[tuple[str, str]]:
        """Up to ``limit`` distinct threads, best match first. Scope and the
        direct-conversation rule are applied in SQL, before the limit; pages
        are read until ``limit`` distinct threads are found or matches run out."""
        scope_list = list(scopes)
        if not scope_list or limit <= 0:
            return []
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        page = _SEARCH_PAGE
        offset = 0
        with self._read() as conn:
            while len(out) < limit and offset < _SEARCH_SCAN_CAP:
                params: list[Any] = [fts_query]
                clause = _in("scope", scope_list, params)
                sub_params: list[Any] = []
                direct = _direct_clause(direct_for, sub_params)
                extra = ""
                if direct is not None:
                    extra = f" AND thread_id IN (SELECT id FROM threads WHERE {direct})"
                    params.extend(sub_params)
                params.extend((page, offset))
                rows = conn.execute(
                    "SELECT thread_id, snippet(text_fts, 2, '[', ']', '...', 16) AS snip "
                    f"FROM text_fts WHERE text_fts MATCH ? AND {clause}{extra} "
                    "ORDER BY rank LIMIT ? OFFSET ?",
                    params,
                ).fetchall()
                for r in rows:
                    if r["thread_id"] in seen:
                        continue
                    seen.add(r["thread_id"])
                    out.append((r["thread_id"], r["snip"]))
                    if len(out) >= limit:
                        break
                if len(rows) < page:
                    break
                offset += page
        return out
