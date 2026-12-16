"""Agent sessions retain ownership and expire independently of reads."""
from __future__ import annotations

import pytest

from data_olympus.agora.access import Access
from data_olympus.agora.errors import AgoraError
from tests.agora_world import World, make_ctx, participant, started


@pytest.fixture
def sessions(tmp_path):
    from data_olympus.agora.sessions import SessionService

    ctx = make_ctx(tmp_path)
    access = Access(ctx)
    access.resolve_scope(participant("ana"), "project:alpha", claim=True)
    return SessionService(ctx, access)


def start(sessions, who="ana-claude", **kwargs):
    args = {"scope": "project:alpha", "host": "laptop", "tool": "codex"}
    return sessions.start(participant(who), **(args | kwargs)).session


def test_distinct_sessions_and_resume(sessions):
    a = start(sessions, skills=["python"])
    b = start(sessions)
    assert a.id != b.id
    assert {s.id for s in sessions.ctx.store.list_sessions(participant="ana-claude")} == {
        a.id, b.id}
    with pytest.raises(AgoraError, match="not_found"):
        start(sessions, who="ana", resume=a.id)
    assert start(sessions, resume=a.id).id == a.id
    assert sessions.ctx.store.get_session(a.id).skills == ("python",)


def test_resume_honors_a_reduced_reply_preference(sessions):
    session = start(sessions, autonomy="reply")
    with pytest.raises(AgoraError, match="invalid"):
        start(sessions, resume=session.id, autonomy="unknown")
    assert start(sessions, resume=session.id).autonomy == "reply"
    assert start(sessions, resume=session.id, autonomy="notify").autonomy == "notify"
    assert sessions.heartbeat(participant("ana-claude"), session.id).autonomy == "notify"


@pytest.mark.parametrize("kwargs,code", [
    ({"scope": "stack:python"}, "invalid"),
    ({"scope": "universal"}, "invalid"),
    ({"who": "ben"}, "forbidden"),
    ({"host": "/Users/me"}, "invalid"),
    ({"host": "ghp_" + "a" * 36}, "secret_detected"),
    ({"tool": "unused"}, "invalid"),
    ({"autonomy": "unknown"}, "invalid"),
    ({"skills": [f"x{i}" for i in range(21)]}, "invalid"),
])
def test_session_validation(sessions, kwargs, code):
    with pytest.raises(AgoraError, match=code):
        start(sessions, **kwargs)
    assert sessions.ctx.store.list_sessions() == []


@pytest.mark.parametrize("expire", [False, True])
def test_heartbeat_on_ended_session_is_refused(sessions, expire):
    actor = participant("ana-claude")
    s = start(sessions)
    sessions.ctx.clock.now += 900
    sessions.refresh()
    assert sessions.ctx.store.get_session(s.id).state == "stale"
    assert sessions.heartbeat(actor, s.id).state == "active"
    if expire:
        sessions.ctx.clock.now += 900 + 604800
    else:
        sessions.end(actor, s.id)
    with pytest.raises(AgoraError, match="not_found"):
        sessions.heartbeat(actor, s.id)
    with pytest.raises(AgoraError, match="not_found"):
        start(sessions, resume=s.id)
    assert sessions.ctx.store.get_session(s.id).state == "ended"


def test_session_cap_excludes_ended_sessions(sessions):
    opened = [start(sessions) for _ in range(32)]
    with pytest.raises(AgoraError, match="rate_limited"):
        start(sessions)
    sessions.end(participant("ana-claude"), opened[0].id)
    assert start(sessions).state == "active"


def test_directory_and_scope_binding(tmp_path):
    w = World(tmp_path)
    w.core.scope_create(w.ana, "component:alpha/api")
    s = start(w.sessions)
    with pytest.raises(AgoraError, match="invalid"):
        start(w.sessions, scope="component:alpha/api", resume=s.id)
    w.clock.advance(901)
    active = start(w.sessions)
    ended = start(w.sessions)
    w.sessions.end(w.ana_claude, ended.id)
    directory = w.core.directory(w.ben, "project:alpha")
    rows = next(row["sessions"] for row in directory if row["name"] == "ana-claude")
    assert {row.id: row.state for row in rows} == {s.id: "stale", active.id: "active"}


def test_revoked_owner_cannot_renew_session(tmp_path):
    w = World(tmp_path)
    s = start(w.sessions, "ben-claude")
    w.remove_member("project:alpha", "ben")
    with pytest.raises(AgoraError, match="forbidden"):
        w.sessions.heartbeat(w.ben_claude, s.id)
    assert w.store.get_session(s.id).last_heartbeat == s.last_heartbeat


def test_resume_repairs_lease_after_interrupted_heartbeat(tmp_path):
    w = World(tmp_path)
    t = started(w, w.ben_claude, with_session=True)
    w.clock.advance(901)
    w.lifecycle.run_timers()
    assert w.store.get_thread(t.id).stalled
    # Simulate a process restart after persisting the heartbeat, before its
    # hand-over was updated. Resuming must still restore the lease.
    w.store.heartbeat_session(t.holding_session, "ben-claude", w.clock())
    start(w.sessions, "ben-claude", resume=t.holding_session)
    assert not w.store.get_thread(t.id).stalled
