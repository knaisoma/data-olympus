# ruff: noqa: F811 - imported fixtures
"""Hand-over transitions, checkpoints and stored status."""
import pytest

from data_olympus.agora.errors import AgoraError
from data_olympus.agora.threads import CheckpointInput, DecisionInput, HandoverInput, OptionInput
from tests.agora_world import (  # noqa: F401
    access,
    ana,
    core,
    ctx,
    ds,
    headline_actions,
    hs,
    last_event,
    start,
    started,
    svc,
    ts,
    world,
)


def test_open_work_and_scope_limits(ts, ana):  # noqa: F811
    def offer(scope):
        return ts.post(ana, scope=scope, kind="handover", audience="everyone",
                       title="Run tests", handover=HandoverInput(summary="Run tests"))
    with pytest.raises(AgoraError, match="invalid"):
        offer("stack:python")
    pool = offer("project:alpha")
    assert ts.list(ana, scope=pool.scope, open_work=True) == [pool]


def test_pool_offers_only_in_open_work(world):
    t = world.pool_handover()
    cap = world.post_handover(world.ana, audience="capability:python")
    started(world, world.ben)
    assert [i.id for i in world.threads.list(world.carol, scope=t.scope, open_work=True)] == [
        cap.id, t.id]
    assert all(i.thread_id != t.id for i in world.threads.inbox(world.carol))
    with pytest.raises(AgoraError, match="invalid"):
        world.lifecycle.respond(world.ben, t.id, "accept")
    with pytest.raises(AgoraError, match="forbidden"):
        world.lifecycle.respond(world.ana, t.id, "claim")


def test_accept_by_name_with_session(world):
    t = started(world, world.ana_claude, with_session=True)
    assert t.state == "in_progress" and t.holder == "ana-claude" and t.holding_session
    assert t.payload["started_at"] and t.payload["approved_by"] is None


@pytest.mark.parametrize("action", ["done", "release", "move", "progress", "return"])
def test_holder_permissions(world, action):
    t = world.lifecycle.respond(world.ben, world.pool_handover().id, "claim")
    for actor in (world.ana, world.ana_claude, world.carol):
        with pytest.raises(AgoraError, match="forbidden"):
            world.lifecycle.respond(actor, t.id, action, note="x", outcome="ready")


def test_progress_records_checkpoint_and_renews_lease(world):
    t = started(world, world.ana_claude, with_session=True)
    world.clock.advance(100)
    cp = CheckpointInput(done="store", left="tools", branch="feature/x", commit="abc1234")
    after = world.lifecycle.respond(world.ana_claude, t.id, "progress", note="tests pass",
                                    session=t.holding_session, checkpoint=cp)
    assert after.payload["checkpoint"]["commit"] == "abc1234" and after.renewed_at > t.renewed_at
    assert headline_actions(world, t.id) == ["handover_offered", "handover_started"]
    event = last_event(world, t.id)
    assert event.type == "progress"
    assert world.store.get_message(event.message_id).session == t.holding_session


@pytest.mark.parametrize("checkpoint", [
    CheckpointInput(commit="abcdef"), CheckpointInput(done="key ghp_" + "a" * 36),
    CheckpointInput(branch="x" * 201), CheckpointInput(branch="bad branch")])
def test_bad_checkpoint_is_refused(world, checkpoint):
    t = started(world, world.ben)
    with pytest.raises(AgoraError, match="secret_detected|invalid|too_large"):
        world.lifecycle.respond(world.ben, t.id, "progress", note="hi", checkpoint=checkpoint)


@pytest.mark.parametrize("action,state", [
    ("done", "done"), ("return", "returned"), ("release", "offered")])
def test_owner_can_finish_only_with_outcome(world, action, state):
    t = started(world, world.ana_claude)
    world.lifecycle.respond(world.ana, t.id, "progress", note="ok")
    with pytest.raises(AgoraError, match="invalid"):
        world.lifecycle.respond(world.ana, t.id, action)
    after = world.lifecycle.respond(world.ana, t.id, action, outcome="Tested")
    assert after.state == state
    if action == "release":
        assert after.holder is after.holding_session is after.payload["started_at"] is None
        assert after.payload["previous_holders"][-1]["holder"] == "ana-claude"
    else:
        assert after.payload["finished_at"]
    assert world.threads.get(world.ana, t.id).messages[-1].body == "Tested"


def test_move_to_own_active_session_only(world):
    t = started(world, world.ana_claude, with_session=True)
    with pytest.raises(AgoraError, match="invalid"):
        world.lifecycle.respond(world.ana, t.id, "move",
                                to_session=start(world, world.ben_claude).id)
    dest = start(world, world.ana_claude)
    moved = world.lifecycle.respond(world.ana, t.id, "move", to_session=dest.id)
    assert moved.holding_session == dest.id
    assert world.sessions.notices(t.holding_session)[0].reason == "moved"


def test_status_is_current_and_rate_limited(world):
    t = started(world, world.ana_claude, with_session=True)
    after = world.lifecycle.respond(world.ana_claude, t.id, "progress", note="half way")
    world.threads.reply(world.ana, t.id, "thank you")
    version = world.store.get_thread(t.id).version
    st = world.lifecycle.status(world.ana, t.id)
    assert st.holder == "ana-claude" and st.session.state == "active"
    assert st.last_note.body == "half way"
    assert st.last_progress_at == after.payload["last_progress_at"]
    assert world.store.get_thread(t.id).version == st.thread.version == version + 1
    for delta, remaining in [(0, 300), (20.1, 280), (2, 278)]:
        world.clock.advance(delta)
        with pytest.raises(AgoraError, match="rate_limited") as refusal:
            world.lifecycle.status(world.ana, t.id)
        assert refusal.value.retry_after == remaining
    with pytest.raises(AgoraError, match="forbidden"):
        world.lifecycle.status(world.carol, t.id)
    assert "status_requested" in [i.reason for i in world.threads.inbox(world.ana_claude)]
    world.lifecycle.respond(world.ana_claude, t.id, "progress", note="ready")
    assert "status_requested" not in [i.reason for i in world.threads.inbox(world.ana_claude)]


def test_status_is_unseen_when_request_is_newer_than_seen_thread(world):
    t = started(world, world.ben_claude, with_session=True)
    world.threads.mark_seen(world.ben_claude, [t.id])
    world.lifecycle.status(world.ana, t.id)
    [request] = [i for i in world.threads.inbox(world.ben_claude)
                 if i.reason == "status_requested"]
    assert request.unseen
    world.threads.mark_seen(world.ben_claude, [t.id])
    assert not world.threads.inbox(world.ben_claude)[0].unseen


def test_ended_session_cannot_renew_lease_by_progress(world):
    t = started(world, world.ben_claude, with_session=True)
    world.sessions.end(world.ben_claude, t.holding_session)
    world.lifecycle.run_timers()
    with pytest.raises(AgoraError, match="conflict"):
        world.lifecycle.respond(world.ben_claude, t.id, "progress", note="back")
    assert world.store.get_thread(t.id).stalled
    assert headline_actions(world, t.id).count("handover_stalled") == 1


def test_direct_decline_is_final_and_addressed(world):
    t = world.handover("ben-claude")
    with pytest.raises(AgoraError, match="forbidden"):
        world.lifecycle.respond(world.ana, t.id, "decline")
    assert world.lifecycle.respond(world.ben, t.id, "decline").state == "declined"
    with pytest.raises(AgoraError, match="conflict"):
        world.lifecycle.respond(world.ben_claude, t.id, "accept")


def test_open_work_and_progress_never_leak_direct_threads(world):
    t = world.handover("ben-claude")
    assert t not in world.threads.list(world.carol, scope=t.scope, open_work=True)
    with pytest.raises(AgoraError, match="forbidden"):
        world.lifecycle.respond(world.carol, t.id, "accept")
    with pytest.raises(AgoraError, match="forbidden"):
        world.decisions.withdraw(world.ben, t.id)
    sid = start(world, world.ben_claude).id
    with pytest.raises(AgoraError, match="not_found"):
        world.lifecycle.respond(world.ben, t.id, "accept", session=sid)


def test_restarted_agent_can_move_from_an_ended_session(world):
    t = started(world, world.ben_claude, with_session=True)
    world.sessions.end(world.ben_claude, t.holding_session)
    replacement = start(world, world.ben_claude)
    moved = world.lifecycle.respond(world.ben_claude, t.id, "move",
                                    session=replacement.id, to_session=replacement.id)
    assert moved.holding_session == replacement.id and not moved.stalled
    assert last_event(world, t.id).type == "handover_moved"


def test_claim_lapse_cannot_be_approved_on_stale_read(world, monkeypatch):
    t = world.pool_handover()
    world.lifecycle.respond(world.ben_claude, t.id, "claim")
    real = world.store.update_thread_if

    def delayed(thread_id, decide):
        world.clock.advance(86401)
        return real(thread_id, decide)

    monkeypatch.setattr(world.store, "update_thread_if", delayed)
    with pytest.raises(AgoraError, match="conflict"):
        world.lifecycle.respond(world.ben, t.id, "approve_claim")
    world.lifecycle.run_timers()
    assert world.store.get_thread(t.id).state == "offered"
    assert last_event(world, t.id).type == "claim_lapsed"


def test_phase_one_writes_emit_one_event_each(world):
    def decision():
        return world.threads.post(world.ana, scope="project:alpha", audience="everyone",
                                  kind="decision", title="Pick", decision=DecisionInput(
                                      question="Which?", timeout_sec=3600,
                                      options=[OptionInput("A"), OptionInput("B")]))

    withdraw = decision()
    decision()  # left open until the timeout
    since = world.store.max_event_seq()
    t = decision()
    option = t.payload["options"][0]["id"]
    msg = world.threads.reply(world.ben, t.id, "I suggest A")
    ds = world.decisions
    ds.vote(world.ben_claude, t.id, option, confidence=0.1, rationale="simple")
    ds.review_vote(world.ben, t.id, agent="ben-claude", action="confirm")
    ds.add_option(world.ben, t.id, OptionInput("C"))
    ds.recommend(world.ben, t.id, option, "simple")
    ds.decide(world.ana, t.id, option, "approved", outcome="Selected A")
    ds.withdraw(world.ana, withdraw.id)
    world.clock.advance(3601)
    assert ds.expire_due() == 1
    world.core.contact(world.carol, action="request", other="ana")
    world.core.subscribe(world.ana, scope=t.scope)
    world.core.unsubscribe(world.ana, scope=t.scope)
    world.core.membership(world.ana, action="remove", project=t.scope, participant="rogue")
    pinned = world.highlights.pin(world.ana, message_id=msg.id, headline="Recommendation")
    world.highlights.unpin(world.ana, pinned.id)
    assert [e.type for e in world.events.list_for(world.ana, after_seq=since)] == [
        "thread_opened", "message", "vote", "vote_review", "option", "recommendation",
        "thread_state", "thread_state", "decision_timeout", "contact", "subscription",
        "subscription", "membership", "pin", "unpin"]


@pytest.mark.parametrize("action", ["release", "done", "return"])
def test_owner_ends_session_holding_once(world, action):
    agent = world.ana_claude
    session = start(world, agent)
    thread = world.pool_handover()
    respond = world.lifecycle.respond
    respond(agent, thread.id, "claim", session=session.id)
    respond(world.ana, thread.id, "approve_claim")
    respond(world.ana, thread.id, action, outcome="Stop work")
    if action == "release":
        assert respond(world.carol, thread.id, "claim").holder == world.carol.name
    world.sessions.heartbeat(agent, session.id)
    [notice] = world.sessions.notices(session.id)
    assert notice.thread_id == thread.id
    assert notice.reason == ("released" if action == "release" else "ended")
    assert not world.sessions.notices(session.id)


def test_return_to_original_session_cancels_stale_notice(world):
    agent = world.ana_claude
    t = started(world, agent, with_session=True)
    other = start(world, agent)
    for dest in [other.id, t.holding_session]:
        world.lifecycle.respond(world.ana, t.id, "move", to_session=dest)
    resumed = world.sessions.start(agent, scope=t.scope, tool="codex", host="laptop",
                                   resume=t.holding_session)
    assert [h.thread.id for h in resumed.held] == [t.id]
    assert not resumed.notices
    assert world.sessions.notices(other.id)[0].reason == "moved"


def test_restored_then_finished_before_heartbeat(world):
    agent = world.ana_claude
    t = started(world, agent, with_session=True)
    other = start(world, agent)
    for dest in [other.id, t.holding_session]:
        world.lifecycle.respond(world.ana, t.id, "move", to_session=dest)
    world.lifecycle.respond(world.ana, t.id, "done", outcome="Finished")
    world.sessions.heartbeat(agent, t.holding_session)
    assert [n.reason for n in world.sessions.notices(t.holding_session)] == ["ended"]
    assert [n.reason for n in world.sessions.notices(other.id)] == ["moved"]


def test_rc1_pending_notice_upgrade_before_first_heartbeat(world, tmp_path):
    import sqlite3

    from data_olympus.agora.models import SessionNotice

    agent = world.ana_claude
    t = started(world, agent, with_session=True)
    other = start(world, agent)
    for dest in [other.id, t.holding_session]:
        world.lifecycle.respond(world.ana, t.id, "move", to_session=dest)
    # RC1 retained A's obsolete move after A -> B -> A. Preserve the
    # delivered history and the legitimate pending notice for B.
    world.store.add_notice(SessionNotice(t.holding_session, t.id, "taken_over", 1))
    world.store.take_notices(t.holding_session)
    world.store.add_notice(SessionNotice(t.holding_session, t.id, "moved", 2))
    for _ in range(2):
        world.store.initialize()
    world.lifecycle.respond(world.ana, t.id, "done", outcome="Finished")
    world.sessions.heartbeat(agent, t.holding_session)
    assert [n.reason for n in world.sessions.notices(t.holding_session)] == ["ended"]
    assert [n.reason for n in world.sessions.notices(other.id)] == ["moved"]
    with sqlite3.connect(tmp_path / "agora/agora.db") as db:
        assert db.execute("SELECT delivered FROM session_notices WHERE session_id=? "
                          "AND thread_id=? AND reason='taken_over'",
                          (t.holding_session, t.id)).fetchone() == (1,)


def test_retry_after_clock_rollback_and_expiry():
    from data_olympus.agora.errors import check_interval
    for elapsed, delay in [(-7, 300), (290.2, 10), (299.99, 1)]:
        with pytest.raises(AgoraError) as refusal:
            check_interval(100, 100 + elapsed, 300, "status")
        assert refusal.value.retry_after == delay
    check_interval(100, 400, 300, "status")
