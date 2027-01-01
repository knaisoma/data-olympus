# ruff: noqa: F811 - imported pytest fixture
"""Recovery and races on stalled work."""
import pytest

from data_olympus.agora.errors import AgoraError
from tests.agora_world import last_event, race, stalled_item, start, started, world  # noqa: F401


def test_takeover_needs_stalled(world):
    t = started(world, world.ben)
    with pytest.raises(AgoraError, match="conflict"):
        world.lifecycle.takeover(world.ana, t.id, "request")


def test_holder_owner_approves(world):
    t = stalled_item(world, world.ben_claude)
    world.lifecycle.takeover(world.carol, t.id, "request")
    after = world.lifecycle.takeover(world.ben, t.id, "approve")
    assert after.holder == "carol" and after.payload["started_at"] == t.payload["started_at"]
    assert world.sessions.notices(t.holding_session)[0].reason == "taken_over"


def test_originator_or_project_owner_only_after_grace(world):
    t = stalled_item(world, world.ben_claude)
    world.lifecycle.takeover(world.carol, t.id, "request")
    with pytest.raises(AgoraError, match="forbidden"):
        world.lifecycle.takeover(world.ana, t.id, "approve")
    assert "takeover_to_approve" not in [i.reason for i in world.threads.inbox(world.ana)]
    world.clock.advance(14401)
    assert "takeover_to_approve" in [i.reason for i in world.threads.inbox(world.ana)]
    assert world.lifecycle.takeover(world.ana, t.id, "approve").holder == "carol"


def test_owner_requesting_is_approved_at_once(world):
    t = stalled_item(world, world.ben_claude)
    assert world.lifecycle.takeover(world.ben, t.id, "request").holder == "ben"


def test_heartbeat_before_approval_cancels(world):
    t = stalled_item(world, world.ben_claude)
    world.lifecycle.takeover(world.carol, t.id, "request")
    world.sessions.heartbeat(world.ben_claude, t.holding_session)
    event = last_event(world, t.id)
    assert event.type == "takeover_cancelled" and event.reason == "holder_back"
    with pytest.raises(AgoraError, match="conflict"):
        world.lifecycle.takeover(world.ben, t.id, "approve")


def test_progress_racing_takeover_one_wins(world):
    t = stalled_item(world, world.ben_claude)
    world.lifecycle.takeover(world.carol, t.id, "request")
    results = race(lambda: world.lifecycle.takeover(world.ben, t.id, "approve"),
                   lambda: world.lifecycle.respond(world.ben_claude, t.id, "progress", note="back"))
    assert sorted(type(r).__name__ for r in results) == ["AgoraError", "Thread"]
    if world.store.get_thread(t.id).holder == "carol":
        with pytest.raises(AgoraError, match="forbidden"):
            world.lifecycle.respond(world.ben_claude, t.id, "progress", note="again")


def test_takeover_requests_are_rate_limited(world):
    t = stalled_item(world, world.ben_claude, with_session=False)
    world.lifecycle.takeover(world.carol, t.id, "request")
    world.lifecycle.takeover(world.ben, t.id, "reject")
    with pytest.raises(AgoraError, match="rate_limited") as refusal:
        world.lifecycle.takeover(world.carol, t.id, "request")
    assert refusal.value.retry_after == 3600


@pytest.mark.parametrize("action", ["done", "release"])
def test_holder_finishing_cancels_pending_takeover(world, action):
    t = stalled_item(world, world.ben_claude)
    world.lifecycle.takeover(world.carol, t.id, "request")
    world.lifecycle.respond(world.ben_claude, t.id, action, outcome="wrapped up")
    event = last_event(world, t.id)
    assert world.store.get_thread(t.id).payload["pending_takeover"] is None
    assert "carol" in event.addressed and event.reason.startswith("takeover_cancelled:")


def test_same_agent_can_recover_in_another_session(world):
    t = stalled_item(world, world.ben_claude)
    new = start(world, world.ben_claude)
    world.lifecycle.takeover(world.ben_claude, t.id, "request", session=new.id)
    after = world.lifecycle.takeover(world.ben, t.id, "approve")
    assert after.holding_session == new.id
    with pytest.raises(AgoraError, match="forbidden|conflict"):
        world.lifecycle.respond(world.ben_claude, t.id, "progress", note="old",
                                session=t.holding_session)
