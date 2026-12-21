"""Regression cases for historical access, decisions and reliable resumption."""
# ruff: noqa: F811
import pytest

from data_olympus.agora.errors import AgoraError
from data_olympus.agora.threads import DecisionInput
from tests.agora_world import world  # noqa: F401

SCOPE = "project:alpha"


@pytest.mark.parametrize("agent", ["ben-claude", "ana-claude"])
def test_direct_history_survives_only_for_original_parties(world, agent):
    t = world.handover("ben-claude", by=world.ana_claude)
    old = world.ctx.participant_for(agent)
    assert world.threads.get(old, t.id)
    world.reassign_owner(agent, "carol")
    for reader in (world.ana, world.ben):
        assert world.threads.get(reader, t.id)
        assert world.threads.list(reader, scope=SCOPE, limit=1) == [t]
        assert world.threads.search(reader, "Test", limit=1)
        assert world.store.count_open_work(SCOPE, world.access.direct_for(reader)) == 1
        with pytest.raises(AgoraError, match="new thread"):
            world.threads.reply(reader, t.id, "continue")
    with pytest.raises(AgoraError, match="new thread"):
        world.lifecycle.withdraw(world.ana, t.id)
    for reader in (old, world.ctx.participant_for(agent), world.carol, world.admin):
        with pytest.raises(AgoraError):
            world.threads.get(reader, t.id)
        assert not world.threads.list(reader, scope=SCOPE)
        assert not world.threads.search(reader, "Test")
        assert world.store.count_open_work(SCOPE, world.access.direct_for(reader)) == 0
        assert not any(e.thread_id == t.id for e in world.events.list_for(reader))
    for reader in (world.ana, world.ben, world.carol):
        assert not any(i.thread_id == t.id for i in world.threads.inbox(reader))


def decision(world):
    return world.threads.post(world.ana_claude, scope=SCOPE, kind="decision",
                              audience="everyone", title="Choose",
                              decision=DecisionInput(question="Choose?", timeout_sec=3600))


def test_unavailable_default_decider(world, monkeypatch):
    monkeypatch.setattr(type(world.ctx), "can_post", lambda _self, name: name != "ana")
    with pytest.raises(AgoraError, match="available"):
        decision(world)


def test_decision_listing_expires_before_state_filter(world):
    t = decision(world)
    world.clock.advance(3601)
    assert not world.threads.list(world.ana, scope=SCOPE, states=["open"])
    assert world.threads.list(world.ana, scope=SCOPE, states=["unresolved_advisory"])[0].id == t.id


def test_removed_member_and_linked_agent_get_private_refresh(world):
    from data_olympus.agora.views import notifications

    t = world.handover("ben-claude")
    for actor in (world.ben, world.ben_claude):
        assert t.id in notifications(world.agora, actor, "csrf", activity_id="browser")
    cursor = world.store.max_event_seq()
    world.remove_member(SCOPE, "ben")
    for actor in (world.ben, world.ben_claude):
        [refresh] = world.events.list_for(actor, after_seq=cursor)
        assert refresh.private and not refresh.scope and not refresh.thread_id
        assert t.id not in notifications(world.agora, actor, "csrf", activity_id="browser")
    assert not any(e.private for e in world.events.list_for(world.carol, after_seq=cursor))


def test_live_inbox_open_and_removal():
    import shutil
    import subprocess

    from data_olympus.agora.views import JS

    if not shutil.which("node"):
        pytest.skip("requires Node")
    script = """
    const assert = require("node:assert/strict");
    const code = require("node:fs").readFileSync(0, "utf8");
    let stream, notices = 0, keys = ["previous", "new"];
    const panel = ids => ({
      dataset: {session:"a"}, contains: () => false,
      querySelectorAll: () => ids.map(request => ({dataset:{request}})),
      replaceWith(next) { nodes.requests = next; }
    });
    const nodes = {requests: panel(["previous"]), refresh:{}, inbox:{dataset:{session:"a"}}};
    nodes["empty-activity"] = {textContent:"You’re up to date."};
    nodes.refresh.hidden = true;
    const status = {dataset:{after:"42"}, classList:{add(){},remove(){}}};
    class EventSource {
      constructor(url) { assert.equal(url, "/agora/events?after=42"); stream = this; }
    }
    class Notification { static permission = "granted"; constructor() { notices++; } }
    const document = {hidden:true, currentScript:{dataset:{alerts:"a"}},
      querySelector: () => status, getElementById: id => nodes[id], addEventListener(){}};
    const window = {EventSource, Notification, addEventListener(){}};
    class DOMParser { parseFromString(){ return {getElementById: () => panel(keys)}; } }
    const fetch = async () => ({ok:true, text:async () => ""});
    require("node:vm").runInNewContext(code, {window, EventSource, Notification,
      document, fetch, DOMParser, clearTimeout, setTimeout, localStorage:{},
      sessionStorage:{getItem:()=> "a"}});
    (async () => {
      stream.onopen();
      await new Promise(setImmediate);
      assert.equal(notices, 1);
      assert.equal(nodes.inbox.textContent, "Needs you (2)");
      stream.onopen();
      await new Promise(setImmediate);
      assert.equal(notices, 1);
      keys = [];
      stream.onmessage({data:"refresh"});
      await new Promise(setImmediate);
      assert.equal(nodes.inbox.textContent, "Needs you (0)");
      assert.equal(nodes["empty-activity"].textContent, "Refresh to check for new activity.");
      assert.equal(nodes.refresh.hidden, false);
      stream.onopen();
      assert.equal(status.textContent, "Updates available");
      assert.equal(nodes.requests.querySelectorAll().length, 0);
      assert.equal(notices, 1);
    })().catch(e => { console.error(e); process.exitCode = 1; });
    """
    subprocess.run(["node", "-e", script], input=JS, check=True, timeout=10)


def test_restarting_after_owner_changes_keeps_history_read_only(world):
    from data_olympus.agora.bundle import wire_agora

    t = world.handover("ben-claude")
    world.reassign_owner("ben-claude", "carol")
    changed = wire_agora(world.ctx)
    assert not changed.threads.list(world.ben, scope=SCOPE, open_work=True)
    assert not changed.core.audit_for(world.carol, who="ben-claude")
    assert not any(i.thread_id == t.id for i in changed.core.audit_for(world.carol))
    world.reassign_owner("ben-claude", "ben")
    restored = wire_agora(world.ctx)
    archived = restored.threads.get(world.ben, t.id).thread
    assert archived.state == "archived" and archived.payload["_prior_state"] == "offered"
    assert sum(e["event"] == "agora.thread.archive" and e.get("thread") == t.id
               for e in world.ctx.audit.iter_filtered()) == 1
    with pytest.raises(AgoraError, match="new thread"):
        restored.threads.reply(world.ben, t.id, "continue")
    assert restored.threads.reply(world.ben, world.handover("ben-claude").id, "new conversation")


def test_notice_receipt_only_confirms_first_page(world):
    from data_olympus.agora.models import SessionNotice

    for number in range(101):
        world.store.add_notice(SessionNotice("session", f"t{number}", "ended", world.clock()))
    batch, receipt, more, _ = world.store.notice_batch("session")
    assert len(batch) == 100 and more and receipt
    world.store.notice_batch("session", ack=receipt)
    [last], newer, more, _ = world.store.notice_batch("session")
    assert not more and newer != receipt and last.thread_id == "t100"
    world.store.notice_batch("session", ack=receipt)
    assert world.store.take_notices("session") == [last]


def test_missing_identity_is_read_only_without_permanent_archive(world, monkeypatch):
    from data_olympus.agora.bundle import wire_agora

    t = world.handover("ben-claude")
    lookup = world.ctx.principal_lookup
    monkeypatch.setattr(world.ctx, "principal_lookup",
                        lambda who: None if who == "ben-claude" else lookup(who))
    changed = wire_agora(world.ctx)
    assert changed.threads.get(world.ben, t.id).thread == t
    with pytest.raises(AgoraError, match="new thread"):
        changed.threads.reply(world.ben, t.id, "continue")


def test_pre_upgrade_direct_activity_does_not_inherit_opening_owner(world, tmp_path):
    import json
    from dataclasses import replace

    from data_olympus.agora.bundle import wire_agora
    from data_olympus.agora.models import EventSpec, ThreadWrite
    from data_olympus.agora.render import render_highlight
    from data_olympus.agora.rest import _frame
    from data_olympus.agora.sqlite_store import SQLiteAgoraStore
    from data_olympus.agora.views import board, thread

    agent = world.ana_claude
    world.core.contact(agent, action="request", other="ben")
    world.core.contact(world.ben, action="accept", other=agent.name)
    t = world.threads.post(agent, scope=SCOPE, kind="question",
                           audience="participant:ben", title="Question", body="First")
    # Earlier previews recorded only the opener. Their store could receive
    # more messages and a close from the same agent under a different owner.
    world.reassign_owner(agent.name, "carol")
    other = world.ctx.participant_for(agent.name)
    reply = world.threads._message(other, t.id, "After transfer")
    assert world.store.add_message(reply, event=EventSpec("message", other.name))
    close = world.threads._message(other, t.id, "Resolved")
    h = world.highlights.make(other, t, "closed", "Resolved", message_id=close.id)
    world.store.update_thread_if(t.id, lambda current: ThreadWrite(
        replace(current, state="closed", payload={"_source": agent.source}), close, h,
        EventSpec("thread_state", other.name)))

    world.ctx.store = SQLiteAgoraStore(str(tmp_path / "agora" / "agora.db"))
    changed = wire_agora(world.ctx)
    events = [e for e in changed.events.list_for(world.ana)
              if e.thread_id == t.id and e.actor == agent.name]
    frames = [json.loads(_frame(changed, world.ana, e, set()).split(b"data: ")[1])
              for e in events]
    assert len(frames) == 3
    assert frames[0]["sender"] == agent.source and frames[0]["sender_basis"] == "recorded"
    for later in frames[1:]:
        assert later["source"] == agent.source
        assert later["sender"] == other.source and later["sender_basis"] == "current_directory"
    item = render_highlight(changed.ctx.store.get_highlight(h.id), "test", changed.ctx)
    assert item["sender"] == other.source and item["sender_basis"] == "current_directory"
    page = thread(changed, world.ana, "test", {"thread_id": t.id}, None)
    assert "<strong>ana-claude · owned by ana</strong>" in page
    assert page.count("<strong>ana-claude · currently owned by carol</strong>") == 2
    feed = board(changed, world.ana, "test", {}, SCOPE, activity_id="browser")
    assert "ana-claude · currently owned by carol" in feed
    with pytest.raises(AgoraError):
        changed.threads.get(world.carol, t.id)


def test_private_event_addressed_only_to_agent_reaches_its_owner(world):
    from data_olympus.agora.models import Contact, EventSpec

    agent = world.ben_claude
    cursor = world.store.max_event_seq()
    world.store.put_contact(
        Contact(agent.name, "ana", "requested", "", world.clock()),
        event=EventSpec("contact", "ana", addressed=(agent.name,), private=True),
    )
    for needs_me in (False, True):
        for reader in (world.ben, agent):
            [event] = world.events.list_for(reader, after_seq=cursor, limit=1, needs_me=needs_me)
            assert event.private and event.type == "contact"
            assert world.events.visible(reader, event)
        assert not world.events.list_for(world.carol, after_seq=cursor, needs_me=needs_me)
        assert not world.events.visible(world.carol, event)


@pytest.mark.parametrize("kind", ["question", "discussion"])
def test_public_thread_reassignment_separates_request_from_later_actions(world, kind):
    import json

    from data_olympus.agora.bundle import wire_agora
    from data_olympus.agora.render import render_highlight
    from data_olympus.agora.rest import _frame
    from data_olympus.agora.views import board, thread

    original = world.ana_claude
    t = world.threads.post(original, scope="universal", audience="everyone",
                           kind=kind, title="Question", body="Original")
    world.threads.reply(original, t.id, "Before")
    world.reassign_owner(original.name, "carol")
    changed = wire_agora(world.ctx)
    current = world.ctx.participant_for(original.name)
    changed.threads.reply(current, t.id, "After")
    changed.threads.set_state(current, t.id, "closed", "Resolved")
    events = [e for e in changed.events.list_for(world.ben) if e.thread_id == t.id]
    frames = [json.loads(_frame(changed, world.ben, e, set()).split(b"data: ")[1])
              for e in events]
    # Both kinds open with an event and message. Only decisions and
    # handovers create an additional opening highlight.
    assert events[0].type == "thread_opened" and events[0].highlight_id is None
    assert len(frames) == 4
    assert all(f["source"] == original.source for f in frames)
    assert frames[0]["sender"] == original.source
    assert frames[-1]["sender"] == current.source
    assert frames[0]["sender_basis"] == "recorded"
    for f in frames[1:]:
        assert f["sender"] == current.source and f["sender_basis"] == "current_directory"
    h = render_highlight(world.store.get_highlight(events[-1].highlight_id), "nonce", world.ctx)
    assert h["sender"] == current.source and h["sender_basis"] == "current_directory"
    assert h["source"] == original.source
    page = thread(changed, world.ben, "test", {"thread_id": t.id}, None)
    assert "<strong>ana-claude · owned by ana</strong>" in page
    assert page.count("<strong>ana-claude · currently owned by carol</strong>") == 3
    feed = board(changed, world.ben, "test", {}, "universal", activity_id="browser")
    assert "ana-claude · currently owned by carol" in feed


def test_inbox_reports_basis_for_current_and_recorded_owners(world):
    from data_olympus.agora.render import render_inbox
    from data_olympus.agora.views import request_row

    world.core.contact(world.ana_claude, action="request", other="ben")
    world.threads.post(world.ana_claude, scope=SCOPE, audience="everyone",
                       kind="question", title="Question", body="Hello")
    world.reassign_owner("ana-claude", "carol")
    items = world.threads.inbox(world.ben)
    request = next(i for i in items if i.reason == "contact_request")
    activity = next(i for i in items if i.reason == "activity")
    assert "currently owned by carol" in request_row(world.agora, world.ben, request, "test")
    assert "owned by ana" in request_row(world.agora, world.ben, activity, "test")
    contact, public = render_inbox([request, activity], "test")
    assert contact["source"]["person"] == "carol" and contact["source_basis"] == "current_directory"
    assert public["source"]["person"] == "ana" and public["source_basis"] == "recorded"
    scope = "project:trial"
    world.core.scope_create(world.ana, scope)
    world.core.membership(world.ana, action="invite", participant="ben", project=scope)
    [invite] = render_inbox(world.threads.invitations(world.ben), "test")
    assert invite["source_basis"] == "current_directory"


def test_browser_byline_uses_original_recipient(world):
    from data_olympus.agora.views import board, thread
    from tests.agora_world import start

    t = world.handover("ben-claude")
    world.threads.reply(world.ben_claude, t.id, "received")
    sid = start(world, world.ben_claude).id
    world.lifecycle.respond(world.ben_claude, t.id, "accept", session=sid)
    world.reassign_owner("ben-claude", "carol")
    page = thread(world.agora, world.ana, "csrf", {"thread_id": t.id}, None)
    assert "<strong>ben-claude · owned by ben</strong>" in page
    feed = board(world.agora, world.ana, "csrf", {}, SCOPE, activity_id="browser")
    assert "ben-claude · owned by ben" in feed
    assert "ben-claude · currently owned by carol" not in feed


def test_local_legacy_direct_cannot_infer_recipient(tmp_path):
    from dataclasses import replace

    from data_olympus.agora.bundle import wire_agora
    from data_olympus.agora.models import EventSpec
    from tests.agora_world import local, make_ctx
    from tests.test_agora_store import _thread

    ctx = make_ctx(tmp_path, auth_on=False)
    sender, target = local(), local("agent")
    original = replace(_thread("old", originator=sender.name,
                               audience=("participant", target.name)),
                       payload={"_source": sender.source})
    ctx.store.create_thread(original, None, event=EventSpec("thread_opened", sender.name))
    service = wire_agora(ctx)
    assert not service.access.can_read_thread(target, original)
    with pytest.raises(AgoraError, match="new thread"):
        service.threads.reply(sender, original.id, "continue")


def test_confirming_visible_batch_preserves_hidden_notice(world):
    from tests.agora_world import start

    agent = world.ben_claude
    sid = start(world, agent).id
    t = world.handover(agent.name)
    world.lifecycle.respond(agent, t.id, "accept", session=sid)
    world.lifecycle.respond(world.ben, t.id, "done", outcome="Done")
    public = world.pool_handover()
    world.lifecycle.respond(agent, public.id, "claim", session=sid)
    world.lifecycle.respond(world.ben, public.id, "approve_claim")
    world.lifecycle.respond(world.ben, public.id, "release", outcome="Stop")
    args = dict(scope=SCOPE, host="local", tool="codex", resume=sid)
    full = world.sessions.start(agent, **args)
    assert {n.thread_id for n in full.notices} == {t.id, public.id}
    world.reassign_owner(agent.name, "carol")
    moved = world.ctx.participant_for(agent.name)
    batch = world.sessions.start(moved, **args, compact=True)
    assert [n.thread_id for n in batch.notices] == [public.id]
    assert batch.pause_required
    assert batch.notice_receipt and batch.notice_receipt != full.notice_receipt
    stale = world.sessions.acknowledge(moved, sid, full.notice_receipt)
    assert not stale.acknowledged and stale.pause_required
    ack = world.sessions.acknowledge(moved, sid, batch.notice_receipt)
    assert ack.acknowledged and ack.pause_required and not ack.more_notices
    hidden = world.sessions.start(moved, **args, compact=True)
    assert hidden.notice_receipt is None and not hidden.notices and hidden.pause_required
    assert world.sessions.deliver(sid) == ([], True)
    world.reassign_owner(agent.name, "ben")
    assert [n.thread_id for n in world.sessions.start(agent, **args).notices] == [t.id]


@pytest.mark.parametrize("legacy", [False, True])
def test_read_only_direct_cannot_unpin(world, legacy):
    from dataclasses import replace

    from data_olympus.agora.bundle import wire_agora
    from data_olympus.agora.models import EventSpec, ThreadWrite

    t = world.handover("ben-claude")
    msg = world.threads.reply(world.ana, t.id, "Remember")
    pin = world.highlights.pin(world.ana, message_id=msg.id, headline="A reminder")
    if legacy:
        data = {k: v for k, v in t.payload.items() if k != "_recipient"}
        world.store.update_thread_if(t.id, lambda fresh: ThreadWrite(
            replace(fresh, payload=data), None, None, EventSpec("thread_state", "system")))
    else:
        world.reassign_owner("ben-claude", "carol")
    reopened = wire_agora(world.ctx)
    with pytest.raises(AgoraError, match="new thread"):
        reopened.highlights.pin(world.ana, message_id=msg.id, headline="Another reminder")
    with pytest.raises(AgoraError, match="new thread"):
        reopened.highlights.unpin(world.ana, pin.id)
    assert world.store.get_highlight(pin.id).pinned_by == "ana"


def test_admin_originator_must_honor_contact_revocation(world):
    t = world.handover("ben", by=world.admin)
    world.core.contact(world.ben, action="revoke", other="admin")
    with pytest.raises(AgoraError, match="contact_required"):
        world.threads.reply(world.admin, t.id, "continue")


def test_admin_agent_cannot_assign_decision_to_owner_outside_project(world):
    from dataclasses import replace

    scope = "project:private"
    world.core.scope_create(world.ben, scope)
    admin_agent = replace(world.ana_claude, admin=True)
    with pytest.raises(AgoraError, match="available"):
        world.threads.post(admin_agent, scope=scope, kind="decision",
                           audience="everyone", title="Choose",
                           decision=DecisionInput(question="Choose?"))


def test_direct_decision_owner_must_have_contact(world):
    world.handover("ben", by=world.ana_claude)
    args = dict(scope=SCOPE, kind="decision", title="Choose", audience="participant:ben",
                decision=DecisionInput(question="Choose?"))
    with pytest.raises(AgoraError, match="contact_required"):
        world.threads.post(world.ana_claude, **args)
    world.handover("ben", by=world.ana)
    assert world.threads.post(world.ana_claude, **args).state == "open"


def test_legacy_direct_timers_are_read_only(world):
    from dataclasses import replace

    from data_olympus.agora.models import EventSpec, ThreadWrite

    offer = world.handover("ben")
    world.lifecycle.respond(world.ben, offer.id, "accept")
    poll = world.threads.post(world.ana, scope=SCOPE, title="Choose", kind="decision",
                              audience="participant:ben",
                              decision=DecisionInput(question="Choose?", timeout_sec=3600))

    def legacy(t):
        data = {k: v for k, v in t.payload.items() if k != "_recipient"}
        return ThreadWrite(replace(t, payload=data), None, None,
                           EventSpec("thread_state", "system"))

    before = [world.store.update_thread_if(t.id, legacy) for t in (offer, poll)]
    seq = world.store.max_event_seq()
    world.clock.advance(world.ctx.settings.agora_handover_idle_sec + 3601)
    world.lifecycle.run_timers()
    world.decisions.expire_due()
    world.threads.list(world.ana, scope=SCOPE)
    assert [world.threads.get(world.ana, t.id, mark_seen=False).thread for t in before] == before
    assert seq == world.store.max_event_seq()


def test_direct_opening_retains_sender_after_reassignment(world):
    import json

    from data_olympus.agora.render import render_highlight
    from data_olympus.agora.rest import _frame

    t = world.handover("ben", by=world.ana_claude)
    world.reassign_owner("ana-claude", "carol")
    event = next(e for e in world.events.list_for(world.ben) if e.thread_id == t.id)
    data = json.loads(_frame(world.agora, world.ben, event, set()).split(b"data: ")[1])
    assert data["sender"] == data["source"] == world.ana_claude.source
    h = world.store.get_highlight(event.highlight_id)
    assert render_highlight(h, "nonce", world.ctx)["sender"] == world.ana_claude.source


@pytest.mark.parametrize("finish", ["done", "return", None])
def test_archive_stops_only_active_lease_and_keeps_recipient_attribution(world, finish):
    import json

    from data_olympus.agora.bundle import wire_agora
    from data_olympus.agora.render import render_highlight
    from data_olympus.agora.rest import _frame
    from tests.agora_world import start

    agent = world.ben_claude
    sid = start(world, agent).id
    thread = world.handover(agent.name)
    cursor = world.store.max_event_seq()
    world.lifecycle.respond(agent, thread.id, "accept", session=sid)
    [accepted] = world.events.list_for(world.ana, after_seq=cursor)
    if finish:
        world.lifecycle.respond(agent, thread.id, finish, outcome="Finished", session=sid)
    assert not world.store.notice_batch(sid)[0]
    world.reassign_owner(agent.name, "carol")
    changed = wire_agora(world.ctx)
    data = json.loads(_frame(changed, world.ana, accepted, set()).split(b"data: ")[1])
    assert data["sender"] == agent.source and data["source"] == world.ana.source
    h = world.store.get_highlight(accepted.highlight_id)
    assert render_highlight(h, "nonce", world.ctx)["sender"] == agent.source
    assert changed.sessions.deliver(sid) == ([], finish is None)
    assert len(world.store.notice_batch(sid)[0]) == (1 if finish is None else 0)


@pytest.mark.parametrize("legacy", [True, False])
def test_unavailable_held_work_pauses_without_disclosing_thread(world, monkeypatch, legacy):
    from dataclasses import replace

    from data_olympus.agora.bundle import wire_agora
    from data_olympus.agora.models import EventSpec, ThreadWrite
    from tests.agora_world import start

    actor = world.ben_claude
    sid = start(world, actor).id
    thread = world.handover(actor.name, by=world.ana_claude)
    world.lifecycle.respond(actor, thread.id, "accept", session=sid)
    args = dict(scope=SCOPE, tool="codex", host="laptop", resume=sid)
    before = wire_agora(world.ctx).sessions.start(actor, **args)
    assert not before.pause_required and before.held[0].thread.id == thread.id
    lookup = world.ctx.principal_lookup
    if legacy:
        def drop_snapshot(t):
            data = {k: v for k, v in t.payload.items() if k != "_recipient"}
            return ThreadWrite(replace(t, payload=data), None, None,
                               EventSpec("thread_state", "system"))

        world.store.update_thread_if(thread.id, drop_snapshot)
    else:
        monkeypatch.setattr(world.ctx, "principal_lookup",
                            lambda who: None if who == "ana-claude" else lookup(who))
    sessions = wire_agora(world.ctx).sessions
    for compact in (True, False):
        batch = sessions.start(actor, compact=compact, **args)
        assert not batch.held and not batch.notices and batch.pause_required
        assert sessions.deliver(sid) == ([], True)
    if not legacy:
        monkeypatch.setattr(world.ctx, "principal_lookup", lookup)
        restored = wire_agora(world.ctx).sessions.start(actor, **args)
        assert not restored.pause_required and restored.held[0].thread.id == thread.id


def test_foreground_notice_batch_pauses_until_caught_up(world):
    from data_olympus.agora.models import SessionNotice
    from tests.agora_world import start

    sid = start(world, world.ben_claude).id
    ids = [world.pool_handover().id for _ in range(101)]
    for tid in ids:
        world.store.add_notice(SessionNotice(sid, tid, "released", world.clock()))
    first, pause = world.sessions.deliver(sid)
    assert pause and [n.thread_id for n in first] == ids[:100]
    remaining, pause = world.sessions.deliver(sid)
    assert not pause and [n.thread_id for n in remaining] == ids[100:]
    assert world.sessions.deliver(sid) == ([], False)


def test_confirmation_reports_page_created_after_resume(world):
    from data_olympus.agora.models import SessionNotice
    from tests.agora_world import start

    actor = world.ben_claude
    sid = start(world, actor).id
    for _ in range(100):
        tid = world.pool_handover().id
        world.store.add_notice(SessionNotice(sid, tid, "released", world.clock()))
    args = dict(scope=SCOPE, host="local", tool="codex", resume=sid, compact=True)
    first = world.sessions.start(actor, **args)
    assert len(first.notices) == 100 and not first.more_notices and not first.pause_required
    last = SessionNotice(sid, world.pool_handover().id, "released", world.clock())
    world.store.add_notice(last)
    ack = world.sessions.acknowledge(actor, sid, first.notice_receipt)
    assert ack.acknowledged and ack.more_notices and ack.pause_required
    second = world.sessions.start(actor, **args)
    assert second.notices == [last]
    done = world.sessions.acknowledge(actor, sid, second.notice_receipt)
    assert done.acknowledged and not done.more_notices and not done.pause_required


def test_background_renewal_restores_lease_without_consuming_notice(world):
    from fastmcp import FastMCP

    from data_olympus.agora.models import SessionNotice
    from data_olympus.agora.tools import register_agora_tools
    from tests.agora_world import last_event, stalled_item

    actor = world.ben_claude
    thread = stalled_item(world, actor)
    assert thread.stalled
    pending = world.lifecycle.takeover(world.carol, thread.id, "request")
    assert pending.payload["pending_takeover"]
    sid = thread.holding_session
    notice = SessionNotice(sid, world.pool_handover().id, "ended", world.clock())
    world.store.add_notice(notice)
    operations = register_agora_tools(
        FastMCP("renewal"), world.agora, limiter=None,
        get_principal=lambda: world.ctx.principal_lookup(actor.name))
    renewal = operations["agora_session_heartbeat"](session=sid, renew_only=True)
    assert renewal["ok"] and not renewal["session_notices"] and "pause_required" not in renewal
    assert world.store.notice_batch(sid)[0] == [notice]
    after = world.store.get_thread(thread.id)
    event = last_event(world, thread.id)
    assert event.type == "takeover_cancelled" and event.reason == "holder_back"
    assert after.holder == actor.name and not after.stalled
    assert not after.payload["pending_takeover"]


def test_block_inherited_member_refreshes_agent_inbox(world):
    from data_olympus.agora.views import notifications

    t = world.handover("ben-claude")
    agent = world.ben_claude
    assert t.id in notifications(world.agora, agent, "csrf", activity_id="browser")
    for _ in range(2):
        cursor = world.store.max_event_seq()
        world.core.membership(world.ana, action="block", project=SCOPE, participant=agent.name)
        [signal] = world.events.list_for(agent, after_seq=cursor)
        assert signal.private and not signal.scope and not signal.thread_id
        assert signal.reason == "refresh"
        assert not any(e.private for e in world.events.list_for(world.carol, after_seq=cursor))
        assert t.id not in notifications(world.agora, agent, "csrf", activity_id="browser")
        world.core.membership(world.ana, action="unblock", project=SCOPE, participant=agent.name)
