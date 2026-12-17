# ruff: noqa: F811 - imported pytest fixture
"""Sweeper and lazy lease evaluation."""
import asyncio

import pytest

from data_olympus.agora.errors import AgoraError
from data_olympus.agora.threads import CheckpointInput
from data_olympus.agora.timers import agora_timer_loop
from tests.agora_world import headline_actions, last_event, started, world  # noqa: F401


def test_session_going_stale_stalls_once(world):
    t = started(world, world.ben_claude, with_session=True)
    world.clock.advance(901)
    assert world.lifecycle.run_timers().stalled == 1
    assert world.lifecycle.run_timers().stalled == 0
    assert world.store.get_thread(t.id).stalled
    assert headline_actions(world, t.id).count("handover_stalled") == 1
    for actor in (world.ben, world.ben_claude):
        assert "stalled_held" in [i.reason for i in world.threads.inbox(actor)]


def test_sessionless_holder_stalls_after_idle(world):
    t = started(world, world.ben)
    world.clock.advance(259199)
    assert not world.lifecycle.status(world.ben, t.id).stalled
    world.clock.advance(2)
    assert world.lifecycle.status(world.ben, t.id).stalled


def test_ended_session_leaves_items_stalled(world):
    t = started(world, world.ana_claude, with_session=True)
    world.sessions.end(world.ana_claude, t.holding_session)
    status = world.lifecycle.status(world.ana, t.id)
    assert status.stalled and status.thread.state == "in_progress"
    assert last_event(world, t.id).type == "stalled"


def test_resume_restores_lease_and_returns_held_items(world):
    t = started(world, world.ana_claude, with_session=True)
    world.lifecycle.respond(world.ana_claude, t.id, "progress", note="n",
                            checkpoint=CheckpointInput(commit="abc1234"))
    world.clock.advance(901)
    world.lifecycle.run_timers()
    res = world.sessions.start(world.ana_claude, scope="project:alpha", tool="codex",
                               host="h", resume=t.holding_session)
    assert [h.thread.id for h in res.held] == [t.id]
    assert res.held[0].checkpoint["commit"] == "abc1234"
    assert not world.store.get_thread(t.id).stalled


def test_claim_lapses_back_to_offered(world):
    t = world.pool_handover()
    world.lifecycle.respond(world.ben_claude, t.id, "claim")
    world.clock.advance(86401)
    assert world.threads.list(world.ben, scope=t.scope, open_work=True)[0].id == t.id
    assert last_event(world, t.id).type == "claim_lapsed"


def test_timers_run_without_any_read(world):
    t = started(world, world.ana_claude, with_session=True)
    world.clock.advance(901)

    async def run():
        task = asyncio.create_task(agora_timer_loop(world.agora))
        try:
            async with asyncio.timeout(5):
                while not world.store.get_thread(t.id).stalled:
                    await asyncio.sleep(.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert last_event(world, t.id).type == "stalled"


def test_sweeper_survives_a_bad_row(world, monkeypatch, caplog):
    bad = started(world, world.ben)
    good = started(world, world.ben)
    real = world.store.update_thread_if

    def broken(thread_id, decide):
        if thread_id == bad.id:
            raise ValueError("private-participant-data")
        return real(thread_id, decide)

    monkeypatch.setattr(world.store, "update_thread_if", broken)
    world.clock.advance(259201)
    world.lifecycle.run_timers()
    assert world.store.get_thread(good.id).stalled and caplog.records
    assert bad.id not in caplog.text and "private-participant-data" not in caplog.text


def test_removed_holder_cannot_progress_and_item_stalls(world):
    t = started(world, world.ben_claude, with_session=True)
    world.remove_member(t.scope, "ben-claude")
    for action in ("progress", "done", "release"):
        with pytest.raises(AgoraError, match="forbidden|not_found"):
            world.lifecycle.respond(world.ben_claude, t.id, action, note="x", outcome="ready")
    world.clock.advance(901)
    world.lifecycle.run_timers()
    assert world.store.get_thread(t.id).stalled
