"""Upgrade real phase 1 tables, including existing accepted hand-overs."""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from data_olympus.agora.sqlite_store import SQLiteAgoraStore

V1_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS participants (
    name TEXT PRIMARY KEY, kind TEXT NOT NULL, owner TEXT,
    verified INTEGER NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles (
    name TEXT PRIMARY KEY, description TEXT NOT NULL, skills TEXT NOT NULL,
    tool TEXT NOT NULL, availability TEXT NOT NULL, updated_at REAL NOT NULL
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
    version INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS threads_due ON threads(kind, state, timeout_at);
CREATE INDEX IF NOT EXISTS threads_scope ON threads(scope, updated_at);
CREATE INDEX IF NOT EXISTS threads_updated ON threads(updated_at);
CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
    thread_id TEXT NOT NULL, author TEXT NOT NULL, via TEXT NOT NULL,
    body TEXT NOT NULL, refs TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_thread ON messages(thread_id, seq);
CREATE TABLE IF NOT EXISTS votes (
    thread_id TEXT NOT NULL, voter TEXT NOT NULL, voter_kind TEXT NOT NULL,
    option_id TEXT NOT NULL, rationale TEXT NOT NULL, confidence REAL,
    status TEXT NOT NULL, reviewed_by TEXT, updated_at REAL NOT NULL,
    PRIMARY KEY (thread_id, voter)
);
CREATE TABLE IF NOT EXISTS seen (
    participant TEXT NOT NULL, thread_id TEXT NOT NULL, ts REAL NOT NULL,
    PRIMARY KEY (participant, thread_id)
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
"""


def build_v1_database(tmp_path, version=1):
    path = tmp_path / "agora.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(V1_SCHEMA)
        conn.execute("INSERT INTO schema_version VALUES (?)", (version,))
        for state in ("offered", "accepted"):
            conn.execute(
                "INSERT INTO threads VALUES (?, 'project:alpha', 'participant', 'ben', "
                "'handover', 'work', 'ana', ?, '[]', ?, 10, 90, NULL, '[]', 3)",
                ("th_" + state, state, '{"accepted_by":"ben"}' if state == "accepted" else "{}"),
            )
        for action, ts in (("handover_offered", 10), ("handover_accepted", 50)):
            conn.execute(
                "INSERT INTO highlights VALUES(NULL, ?, 'project:alpha', 'th_accepted', "
                "NULL, ?, 'text', 'ben', '[]', 60, NULL, ?)", (action, action, ts))
        conn.commit()
    return path


def version_of(path):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT version FROM schema_version").fetchone()[0]


def test_new_database_is_version_3(tmp_path):
    path = tmp_path / "new.db"
    SQLiteAgoraStore(str(path)).initialize()
    assert version_of(path) == 3


def test_migrate_v1_to_v3_is_idempotent(tmp_path):
    path = build_v1_database(tmp_path)
    for _ in range(2):
        store = SQLiteAgoraStore(str(path))
        store.initialize()
        assert version_of(path) == 3
        t = store.get_thread("th_accepted")
        assert (t.state, t.holder, t.renewed_at, t.holding_session) == (
            "in_progress", "ben", 50, None)
        assert t.payload == {"offered_at": 10, "started_at": 50}
        assert store.get_thread("th_offered").payload == {"offered_at": 10}
        assert [h.action for h in store.list_highlights(
            after_seq=0, upto_seq=99, scopes={"project:alpha"}
        )] == ["handover_offered", "handover_started"]


def test_missing_headline_uses_updated_at(tmp_path):
    path = build_v1_database(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("DELETE FROM highlights")
        conn.commit()
    store = SQLiteAgoraStore(str(path))
    store.initialize()
    assert store.get_thread("th_accepted").renewed_at == 90


def test_failed_migration_rolls_back_schema_and_data(tmp_path):
    path = build_v1_database(tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TRIGGER reject BEFORE UPDATE ON highlights "
                     "BEGIN SELECT RAISE(ABORT, 'rejected'); END")
    with pytest.raises(sqlite3.IntegrityError, match="rejected"):
        SQLiteAgoraStore(str(path)).initialize()
    assert version_of(path) == 1
    with closing(sqlite3.connect(path)) as conn:
        assert "holder" not in {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
        assert conn.execute("SELECT state FROM threads WHERE id='th_accepted'").fetchone() == (
            "accepted",)


def test_newer_schema_is_still_refused(tmp_path):
    path = build_v1_database(tmp_path, version=4)
    with pytest.raises(RuntimeError, match="newer than this server"):
        SQLiteAgoraStore(str(path)).initialize()
    assert version_of(path) == 4


def test_migrate_v2_recovers_progress_action_from_events(tmp_path):
    path = tmp_path / "v2.db"
    store = SQLiteAgoraStore(str(path))
    store.initialize()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE messages DROP COLUMN handover_action")
        conn.execute("UPDATE schema_version SET version = 2")
        for mid in ("note", "chat"):
            conn.execute(
                "INSERT INTO messages (id, thread_id, author, via, body, refs, created_at) "
                "VALUES (?, 'th_1', 'ben', '', 'A message', '[]', 80)", (mid,))
        conn.execute(
            "INSERT INTO events (type, reason, scope, thread_id, message_id, actor, created_at) "
            "VALUES ('progress', '', 'project:alpha', 'th_1', 'note', 'ben', 80)")
        conn.commit()
    store.initialize()
    assert store.get_message("note").handover_action == "progress"
    assert store.get_message("chat").handover_action is None
