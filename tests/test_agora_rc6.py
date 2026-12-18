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
    assert restored.threads.get(world.ben, t.id).thread.state == "archived"
    with pytest.raises(AgoraError, match="new thread"):
        restored.threads.reply(world.ben, t.id, "continue")
    assert restored.threads.reply(world.ben, world.handover("ben-claude").id, "new conversation")
