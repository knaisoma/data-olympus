# ruff: noqa: F811 - imported pytest fixture
"""Claim permissions, ownership and concurrent updates."""
import pytest

from data_olympus.agora.errors import AgoraError
from tests.agora_world import last_event, race, start, world  # noqa: F401


def test_owned_agent_claim_waits_for_owner(world):
    t = world.pool_handover()
    after = world.lifecycle.respond(world.ben_claude, t.id, "claim")
    assert after.state == "claim_pending"
    assert after.timeout_at == pytest.approx(world.clock.now + 86400, abs=1)
    assert after.payload["pending_claim"]["by"] == "ben-claude"
    assert last_event(world, t.id).type == "claim_requested"
    assert world.threads.inbox(world.ben)[0].reason == "claim_to_approve"
    with pytest.raises(AgoraError, match="conflict"):
        world.lifecycle.respond(world.carol, t.id, "claim")
    assert world.lifecycle.respond(world.ben, t.id, "approve_claim").holder == "ben-claude"


def test_withdraw_cancels_claim(world):
    t = world.pool_handover()
    world.lifecycle.respond(world.ben_claude, t.id, "claim")
    result = world.decisions.withdraw(world.ana, t.id)
    assert result.payload["pending_claim"] is result.timeout_at is None
    event = last_event(world, t.id)
    assert event.reason == "claim_cancelled:withdrawn" and "ben-claude" in event.addressed


def test_auto_approve_starts_at_once_and_is_audited(world):
    world.core.profile_set(world.ben, auto_approve_claims=True)
    t = world.lifecycle.respond(world.ben_claude, world.pool_handover().id, "claim")
    assert t.state == "in_progress" and t.payload["approved_by"] == "ben"
    assert t.payload["approved_auto"] and t.payload["claimed_at"]
    [record] = [e for e in world.ctx.audit.iter_filtered()
                if e["event"] == "agora.handover.claim_approve"]
    assert record["automatic"] and record["actor"] == "ben"


def test_only_persons_set_auto_approve_on_own_profile(world):
    for actor in (world.ben, world.ben_claude):
        with pytest.raises(AgoraError, match="forbidden"):
            world.core.profile_set(actor, target="ben-claude", auto_approve_claims=True)


def test_person_and_ownerless_agent_claim_directly(world):
    for holder in (world.ben, world.rogue):
        t = world.lifecycle.respond(holder, world.pool_handover().id, "claim")
        assert t.state == "in_progress" and t.holder == holder.name


def test_concurrent_claims(world):
    t = world.pool_handover()
    results = race(lambda: world.lifecycle.respond(world.ben, t.id, "claim"),
                   lambda: world.lifecycle.respond(world.carol, t.id, "claim"))
    assert [r.code for r in results if isinstance(r, AgoraError)] == ["conflict"]
    assert world.store.get_thread(t.id).holder in ("ben", "carol")


def test_claim_approval_uses_current_owner(world):
    t = world.pool_handover()
    world.lifecycle.respond(world.ben_claude, t.id, "claim")
    world.reassign_owner("ben-claude", "carol")
    with pytest.raises(AgoraError, match="forbidden"):
        world.lifecycle.respond(world.ben, t.id, "approve_claim")
    assert world.lifecycle.respond(world.carol, t.id, "approve_claim").state == "in_progress"


@pytest.mark.parametrize("action", ["cancel_claim", "reject_claim"])
def test_claim_cleared_only_by_authorized_party(world, action):
    t = world.pool_handover()
    world.lifecycle.respond(world.ben_claude, t.id, "claim")
    for actor in (world.ana, world.carol, world.ana_claude):
        with pytest.raises(AgoraError, match="forbidden"):
            world.lifecycle.respond(actor, t.id, action)
    actor = world.ben if action == "reject_claim" else world.ben_claude
    after = world.lifecycle.respond(actor, t.id, action)
    assert after.state == "offered" and after.timeout_at is None
    assert after.payload["pending_claim"] is None


def test_capability_claim_needs_profile_or_session_skill(world):
    t = world.post_handover(world.ana, audience="capability:python")
    with pytest.raises(AgoraError, match="forbidden"):
        world.lifecycle.respond(world.ben_claude, t.id, "claim")
    s = start(world, world.ben_claude, skills=["python"])
    world.lifecycle.respond(world.ben_claude, t.id, "claim", session=s.id)
    assert world.lifecycle.respond(world.ben, t.id, "approve_claim").holding_session == s.id


def test_auto_approval_suspended_when_owner_loses_post(world):
    from data_olympus.principals import PrincipalRegistry
    from tests.agora_world import PRINCIPALS

    world.core.profile_set(world.ben, auto_approve_claims=True)
    registry = PrincipalRegistry(principals=[
        {**p, "capabilities": ["agora_read"]} if p["name"] == "ben" else p
        for p in PRINCIPALS
    ], agora_implicit_caps=True)
    world.ctx.principal_lookup = registry.get
    world.ctx.principal_list = registry.principals
    t = world.lifecycle.respond(world.ben_claude, world.pool_handover().id, "claim")
    assert t.state == "claim_pending" and t.holder is None
    assert not t.payload.get("approved_auto")
    assert not any(e["event"] == "agora.handover.claim_approve"
                   for e in world.ctx.audit.iter_filtered())
