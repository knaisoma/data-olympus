"""Event writes, replay and visibility."""
from __future__ import annotations

import inspect
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from data_olympus.agora import models
from data_olympus.agora.access import Access
from data_olympus.agora.models import Contact, Membership, Profile
from data_olympus.agora.sqlite_store import SQLiteAgoraStore
from data_olympus.principals import PrincipalRegistry
from tests.agora_world import PRINCIPALS, World, make_ctx, participant
from tests.test_agora_store import _hl, _msg, _store, _thread


def test_every_store_write_requires_an_event_spec():
    for name in ("create_thread", "commit_event", "add_message", "put_vote", "put_contact",
                 "put_subscription", "delete_subscription", "update_highlight",
                 "claim_project", "create_owned_scope", "update_membership", "put_membership"):
        param = inspect.signature(getattr(SQLiteAgoraStore, name)).parameters["event"]
        assert param.default is inspect.Parameter.empty, name


def test_events_follow_commits_only_and_record_the_session(tmp_path):
    store = _store(tmp_path)
    event = models.EventSpec("thread_opened", "ana", addressed=("ben", "ben"))
    t = _thread("th_1")
    store.create_thread(t, replace(_msg("msg", t.id, "hi"), session="ses_1"),
                        highlight=_hl("hl"), event=event)
    assert store.get_message("msg").session == "ses_1"
    assert store.max_event_seq() == 1
    assert not store.commit_event(thread=t, expected_version=1, event=event).ok
    assert not store.add_message(_msg("m2", t.id, "hi"), refuse_states=("open",), event=event)
    assert store.max_event_seq() == 1
    assert store.list_events(after_seq=0, limit=10, scopes={"universal"}, direct_for={"ben"}) == [
        models.Event(1, "thread_opened", "", "universal", t.id, "msg", "hl", "ana",
                     ("ben",), False, 1.0)]
    with closing(sqlite3.connect(tmp_path / "agora.db")) as conn:
        conn.execute("CREATE TRIGGER reject BEFORE INSERT ON events "
                     "BEGIN SELECT RAISE(ABORT, 'rejected'); END")
    with pytest.raises(sqlite3.IntegrityError, match="rejected"):
        store.add_message(_msg("m3", t.id, "gone"), event=models.EventSpec("message", "ana"))
    assert store.get_message("m3") is None
    assert store.get_thread(t.id) == t


def test_visibility_before_limit_and_on_send(tmp_path):
    from data_olympus.agora.events import EventService

    ctx = make_ctx(tmp_path)
    store = ctx.store
    events = EventService(ctx, Access(ctx))
    ana, ben, carol, admin = map(participant, ("ana", "ben", "carol", "admin"))
    store.put_contact(Contact("ana-claude", "ben", "requested", "", 0),
                      event=models.EventSpec("contact", "ben", private=True,
                                             addressed=("ana-claude", "ben")))
    direct = replace(_thread("direct", audience=("participant", "ben")),
                     payload={"_source": ana.source, "_recipient": ben.source})
    store.create_thread(direct, None,
                        event=models.EventSpec("thread_opened", "ana", addressed=("ben",)))
    store.create_thread(_thread("public"), None,
                        event=models.EventSpec("thread_opened", "ana"))
    assert [e.seq for e in events.list_for(carol, limit=1)] == [3]
    assert [e.seq for e in events.list_for(admin, limit=1)] == [3]
    assert [e.seq for e in events.list_for(ana, needs_me=True)] == [1]
    assert [e.seq for e in events.list_for(ben, needs_me=True, after_seq=1)] == [2]
    assert [e.seq for e in events.list_for(ben, scope="universal")] == [2, 3]
    assert [e.seq for e in events.list_for(ben, types=("contact",))] == [1]
    buffered = events.list_for(ben)
    store.put_membership(Membership("*", "ben", "member", "blocked", "admin", 3),
                         event=models.EventSpec("membership", "admin"))
    assert not any(events.visible(ben, e) for e in buffered)
    assert events.list_for(ben) == []


def test_revocation_during_page_read_keeps_next_visible_row(tmp_path, monkeypatch):
    w = World(tmp_path)
    cursor = w.store.max_event_seq()
    w.pool_handover()
    w.store.create_thread(_thread("public"), None, event=models.EventSpec("thread_opened", "ana"))
    read = w.store.list_events

    def read_then_revoke(**kwargs):
        page = read(**kwargs)
        monkeypatch.setattr(w.store, "list_events", read)
        w.remove_member("project:alpha", "ben")
        return page

    monkeypatch.setattr(w.store, "list_events", read_then_revoke)
    result = w.events.list_for(w.ben, after_seq=cursor, limit=1)
    assert [e.thread_id for e in result] == ["public"]


def test_stream_page_advances_past_fully_filtered_rows(tmp_path, monkeypatch):
    w = World(tmp_path)
    cursor = w.store.max_event_seq()
    first = w.pool_handover()
    second = w.pool_handover()
    visible = w.events.visible
    monkeypatch.setattr(w.events, "visible", lambda actor, event:
                        event.thread_id != first.id and visible(actor, event))
    args = dict(limit=1, scope=None, types=(), needs_me=False)
    page, scanned = w.events.stream_page(w.ben, after_seq=cursor, **args)
    assert not page and scanned == cursor + 1
    page, scanned = w.events.stream_page(w.ben, after_seq=scanned, **args)
    assert [event.thread_id for event in page] == [second.id]
    assert scanned == cursor + 2


def test_profile_claim_preference_survives_reopen(tmp_path):
    store = _store(tmp_path)
    store.put_profile(Profile("ana", auto_approve_claims=True))
    assert _store(tmp_path).get_profile("ana").auto_approve_claims


def test_read_capability_revocation_hides_buffered_events(tmp_path):
    w = World(tmp_path)
    thread = w.pool_handover()
    event = w.events.list_for(w.ben)[-1]
    assert event.thread_id == thread.id
    registry = PrincipalRegistry(principals=PRINCIPALS, agora_implicit_caps=False)
    w.ctx.principal_lookup = registry.get
    w.ctx.principal_list = registry.principals
    assert not w.events.visible(w.ben, event)
    assert w.events.list_for(w.ben) == []


def test_phase_one_writes_emit_one_event_each(tmp_path):
    from data_olympus.agora.threads import OptionInput
    from tests.test_agora_decisions import _decision

    w = World(tmp_path)
    withdrawn, _, _ = _decision(w.threads, w.ana)
    _decision(w.threads, w.ana, timeout=3600)
    cursor = w.store.max_event_seq()
    t, opt, _ = _decision(w.threads, w.ana)
    msg = w.threads.reply(w.ana, t.id, "reply")
    w.decisions.vote(w.ana_claude, t.id, opt, rationale="unsure", confidence=.2)
    w.decisions.review_vote(w.ana, t.id, agent="ana-claude", action="confirm")
    w.decisions.add_option(w.ana, t.id, OptionInput("Other"))
    w.decisions.recommend(w.ana, t.id, opt, "simple")
    w.decisions.decide(w.ana, t.id, opt, "simple", outcome="Agreed")
    w.decisions.withdraw(w.ana, withdrawn.id)
    w.clock.advance(3601)
    w.decisions.expire_due()
    w.core.contact(w.ana, action="request", other="ben")
    w.core.subscribe(w.ana, scope="universal")
    w.core.unsubscribe(w.ana, scope="universal")
    w.remove_member("project:alpha", "ben")
    pin = w.highlights.pin(w.ana, message_id=msg.id, headline="Review")
    w.highlights.unpin(w.ana, pin.id)
    events = w.events.list_for(w.ana, after_seq=cursor)
    assert [e.type for e in events] == [
        "thread_opened", "message", "vote", "vote_review", "option", "recommendation",
        "thread_state", "thread_state", "decision_timeout", "contact", "subscription",
        "subscription", "membership", "pin", "unpin"]
    assert w.store.max_event_seq() == cursor + 16  # includes the private inbox refresh
    assert events[-1].highlight_id == events[-2].highlight_id == pin.id
    assert events[-1].message_id == events[1].message_id == msg.id


def test_transactional_lease_and_notice(tmp_path):
    store = _store(tmp_path)
    t = _thread("th_1", kind="handover", state="offered", audience=("participant", "ben"))
    store.create_thread(t, None, event=models.EventSpec("thread_opened", "ana"))
    assert store.count_open_work("universal", {"carol"}) == 0
    assert store.count_open_work("universal", {"ben"}) == 1
    assert store.update_thread_if(t.id, lambda _: None) is None
    assert store.max_event_seq() == 1
    event = models.EventSpec("thread_state", "ben")
    started = store.update_thread_if(t.id, lambda fresh: models.ThreadWrite(
        replace(fresh, holder="ben", state="in_progress", renewed_at=5), None, None, event))
    assert started.version == 1
    assert store.list_stall_candidates(14, 10) == []
    assert store.list_stall_candidates(15, 10) == [t.id]
    notice = models.SessionNotice("ses", t.id, "moved", 6)
    moved = replace(started, holding_session="next", updated_at=6)
    assert store.commit_event(thread=moved, event=event, expected_version=1, notices=(notice,)).ok
    assert store.list_held("next") == [replace(moved, version=2)]
    assert store.list_held("next", stalled_only=True) == []
    assert store.take_notices("ses") == [notice]
    assert store.take_notices("ses") == []
    assert store.last_event_at("thread_state", t.id, "ben") == 6
    assert store.max_event_seq() == 3
