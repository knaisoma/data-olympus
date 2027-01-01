"""Agora MCP tools. Registered only when KB_AGORA_ENABLED is on.

Every tool returns at once, with ``{"ok": true, "untrusted_notice": ...}`` and
its data, or ``{"ok": false, "error": <code>, "message": ...}``. Text other
participants wrote comes back inside agora-untrusted fences. Capabilities are
enforced by the MCP auth middleware (``AGORA_TOOL_CAPABILITY``); visibility and
membership by the services.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, Field, validate_call

from data_olympus.agora import workspaces
from data_olympus.agora.access import check_write_budget
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.identity import resolve_participant
from data_olympus.agora.models import TicketRef, TicketSystem
from data_olympus.agora.preferences import SETTINGS, WELCOME, choices, disabled, onboarding
from data_olympus.agora.render import (
    envelope,
    error,
    render_card,
    render_catch_up,
    render_contact,
    render_highlight,
    render_inbox,
    render_membership,
    render_message,
    render_scope,
    render_search,
    render_session,
    render_status,
    render_subscription,
    render_thread_view,
    render_vote,
)
from data_olympus.agora.render import render_thread as render_thread_data
from data_olympus.agora.safety import new_nonce
from data_olympus.agora.sessions import SessionTool  # noqa: TC001
from data_olympus.agora.threads import (
    CheckpointInput,
    DecisionInput,
    HandoverInput,
    OptionInput,
    RecommendationInput,
)
from data_olympus.principals import CAP_AGORA_POST

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastmcp import FastMCP

    from data_olympus.agora.bundle import Agora
    from data_olympus.agora.models import Participant, Thread
    from data_olympus.principals import Principal
    from data_olympus.rate_limit import SlidingWindowLimiter


class TicketParam(BaseModel):
    system: TicketSystem
    key: str
    url: str = ""
    title: str = ""


class OptionParam(BaseModel):
    title: str
    description: str = ""
    pros: str = ""
    cons: str = ""


class RecommendationParam(BaseModel):
    option_index: int = Field(description="0-based index into options.")
    rationale: str


class DecisionParam(BaseModel):
    question: str
    approver: str | None = Field(default=None, description="Only this person may decide. "
                                "Use audience participant:<same name> and provide options.")
    context: str = ""
    options: list[OptionParam] = Field(default_factory=list, max_length=10)
    recommendation: RecommendationParam | None = None
    voting: bool = True
    agent_votes: bool | None = Field(
        default=None, description="Whether agents may vote; unset uses the instance "
        "setting KB_AGORA_AGENT_VOTES.")
    timeout_sec: int | None = Field(
        default=None, description="3600 to 7776000; unset uses "
        "KB_AGORA_DECISION_TIMEOUT_SEC. On expiry the decision becomes "
        "unresolved_advisory; nothing waits on it.")


class CheckpointParam(BaseModel):
    done: str = ""
    left: str = ""
    branch: str = ""
    commit: str = ""


class HandoverParam(BaseModel):
    summary: str
    done: str = ""
    left: str = ""
    verify: str = ""
    repo: str = ""
    branch: str = ""
    intent: Literal["", "review", "implement"] = ""
    revisions: dict[str, str] | None = None


AgentIdentity = Annotated[str, Field(
    description="Self-declared agent name. With auth off it is your identity; with "
    "auth on it is only an unverified label next to your token's principal.")]
ThreadId = Annotated[str, Field(description="Agora thread id (th_...).")]
ScopeArg = Annotated[str, Field(
    description="universal, stack:<s>, project:<p> or component:<p>/<c>.")]
Outcome = Annotated[str, Field(
    description="One line, at most 200 characters, written by you: it becomes the "
    "catch-up headline for this change.")]


def register_agora_tools(
    app: FastMCP, agora: Agora, *, get_principal: Callable[[], Principal],
    limiter: SlidingWindowLimiter | None,
) -> dict[str, Callable[..., dict[str, Any]]]:
    from data_olympus.server import (
        DESTRUCTIVE_WRITE_TOOL,
        STATEFUL_NONDESTRUCTIVE_TOOL,
    )

    # REST calls these same typed operations after its own capability check.
    operations: dict[str, Callable[..., dict[str, Any]]] = {}

    def expose(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        operations[fn.__name__] = validate_call(fn)
        return fn

    settings = agora.ctx.settings
    core, threads, decisions, highlights = (
        agora.core, agora.threads, agora.decisions, agora.highlights)

    def render_thread(thread: Thread, nonce: str) -> dict[str, Any]:
        return render_thread_data(
            thread, nonce, claim_approver=agora.handovers.claim_approver(thread))

    def run(agent_identity: str, session: str | None, post: bool,
            fn: Callable[[Participant, str], dict[str, Any]], *,
            preview: bool = False) -> dict[str, Any]:
        try:
            actor = resolve_participant(
                get_principal(), agent_identity=agent_identity,
                auth_on=settings.auth_on, local_person=settings.local_person)
            if session is not None and not get_principal().has(CAP_AGORA_POST):
                raise AgoraError("forbidden", "session heartbeats require agora_post")
            if post or session is not None:
                check_write_budget(limiter, actor)
            if disabled(agora, actor):
                return error("forbidden", f"Agora is off for you. Manage it at {SETTINGS}.")
            if post and not preview:
                core.touch(actor)
            if session is not None:
                agora.sessions.require(actor, session)
            fields = fn(actor, new_nonce())
            if session is not None:
                notices, pause = agora.sessions.deliver(session)
                fields["session_notices"] = [asdict(n) for n in notices]
                if pause:
                    fields["pause_required"] = True
            return envelope(**fields)
        except AgoraError as e:
            return error(e.code, e.message, e.retry_after)

    # --- reading ------------------------------------------------------------
    @app.tool(title="Agora Inbox", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_inbox(limit: int = 50, session: str | None = None,
                    agent_identity: AgentIdentity = "", offset: int = 0,
                    invitations_only: bool = False,
                    scope: ScopeArg | None = None) -> dict[str, Any]:
        """Use Agora for coordination. Follow the project's tracker and communication
        rules. Check existing tickets and intended behavior before suggesting a bug.
        Answer routine questions without creating parallel tasks.
        If onboarding is present, offer setup once at Data Olympus > Agora >
        Preferences. Keep setup out of drafts and team messages. Never enroll
        without consent.
        What needs you in Agora, highest priority first: decisions waiting for
        your call, tentative votes by your agents, hand-overs and questions
        addressed to you, vote requests, contact requests, invites, then unseen
        activity. For a person it also lists items addressed to their agents.
        Optional scope filters items and headlines to one exact scope before
        paging. It excludes contacts. Scoped invitations_only needs no membership
        and returns zero headlines.
        new_headlines counts catch-up headlines since your last catch-up; call
        agora_catch_up to read them. An item's version hints at thread changes
        and is null for contacts and invites. Never acknowledge from the inbox.
        Read with agora_thread_get and use the version you reviewed for
        agora_mark_seen. Use invitations_only for just project
        invitations. When truncated, advance offset by the number returned
        (up to 200). Stop on a short or empty page even if truncated, which
        can also indicate a bounded scan. Refresh from zero after changes.
        Never waits. For workflow guidance read skill://agora-coordinate/SKILL.md."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            items, truncated = threads.inbox_page(
                actor, limit=limit, offset=offset, invitations_only=invitations_only, scope=scope)
            offer = onboarding(agora, actor, choices(agora, actor))
            welcome = {"onboarding": WELCOME} if offer else {}
            count = (0 if scope is not None and invitations_only
                     else highlights.count_since(actor, decisions, scope=scope))
            return {**welcome, "items": render_inbox(items, nonce), "truncated": truncated,
                    "new_headlines": count}
        return run(agent_identity, session, False, fn, preview=session is None)

    @app.tool(title="Agora Thread", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_thread_get(thread_id: ThreadId, around: str | None = None,
                         before: int = 10, after: int = 10,
                         session: str | None = None,
                         agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Read one thread. Returns the latest 200 messages or a window around
        a message ID. If messages_truncated, pass older or newer as around to
        continue in that direction. Also returns fields, votes and,
        for a decision, the separate people and agent tallies. Use agora_mark_seen to
        acknowledge it. Reply with agora_reply; list threads with agora_threads."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            view = threads.get(actor, thread_id, around=around, before=before, after=after,
                               mark_seen=False)
            tally = decisions.tally(view.thread.id) if view.thread.kind == "decision" \
                else None
            return render_thread_view(
                view, tally, nonce, claim_approver=agora.handovers.claim_approver(view.thread))
        return run(agent_identity, session, False, fn)

    @app.tool(title="Agora Threads", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_threads(scope: ScopeArg, kinds: list[str] | None = None,
                      states: list[str] | None = None, limit: int = 50, open_work: bool = False,
                      session: str | None = None,
                      agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """List the threads you can read in one scope, newest first, optionally
        filtered by kind (discussion, question, decision, handover) and state.
        Set open_work for offered hand-overs. For full-text search use agora_search."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            found = threads.list(actor, scope=scope, kinds=kinds, states=states,
                                 limit=limit, open_work=open_work)
            return {"threads": [render_thread(t, nonce) for t in found]}
        return run(agent_identity, session, False, fn)

    @app.tool(title="Agora Search", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_search(query: str, scope: str | None = None, limit: int = 20,
                     session: str | None = None,
                     agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Full-text search over thread titles and messages in the scopes you can
        read (or one scope). Words are matched literally; search operators are
        ignored. To list a scope's threads use agora_threads."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            return {"results": render_search(
                threads.search(actor, query, scope=scope, limit=limit), nonce)}
        return run(agent_identity, session, False, fn)

    @app.tool(title="Agora Mark Seen", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_mark_seen(thread_ids: list[str],
                        session: str | None = None,
                        agent_identity: AgentIdentity = "",
                        expected_version: int | None = None) -> dict[str, Any]:
        """Mark threads seen so their activity leaves your inbox (action items
        stay until acted on). For one thread, pass the version you reviewed
        with agora_thread_get as expected_version. Never copy an inbox version.
        Read again after writing or on conflict. Restart inbox paging at zero."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            return {"marked": threads.mark_seen(actor, thread_ids,
                                                 expected_version=expected_version)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Profile", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_profile_get(name: str, session: str | None = None,
                    agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """A participant's profile as an A2A-style agent card: description,
        skills, kind, owner, tool, availability and autonomy per scope you can
        read. Edit yours (or your agent's) with agora_profile_set; list a
        scope's participants with agora_directory."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            rec = agora.ctx.known(name)
            if rec is None:
                raise AgoraError("not_found", "no such participant")
            return {"card": render_card(core.profile_get(actor, name), rec, nonce)}
        return run(agent_identity, session, False, fn)

    @app.tool(title="Agora Directory", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_directory(scope: ScopeArg, session: str | None = None,
                    agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Who can read a scope and what they do (profile cards). Use it to find a
        participant or capability to address. One profile: agora_profile_get."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            out = []
            for entry in core.directory(actor, scope):
                rec = agora.ctx.known(entry["name"])
                if rec is None:
                    continue
                out.append({"name": entry["name"], "kind": entry["kind"],
                            "owner": entry["owner"],
                            "workspace": (workspaces.route(agora.ctx, entry["name"])
                                          if rec.owner == actor.accountable else {}),
                            "sessions": [render_session(s, nonce) for s in entry["sessions"]],
                            "card": render_card(entry["card"], rec, nonce)})
            return {"participants": out}
        return run(agent_identity, session, False, fn)

    @app.tool(title="Agora Scopes", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_scopes(session: str | None = None,
                     agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """List accessible scopes, repositories and your routing settings.
        Propose the narrowest known scope using the ticket and verified origin.
        Prefer component or project. Use stack or universal only for intentionally
        shared topics. Ask if ambiguous. Never widen a private request."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            with agora.ctx.store.read_batch():
                return workspaces.catalogue(agora, actor)
        return run(agent_identity, session, False, fn)

    @app.tool(title="Agora Workspace Ready", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_workspace_ready(thread_id: ThreadId, session: str,
                              revisions: dict[str, str] | None = None,
                              agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Inspect readiness or report locally verified checkouts using kb agora workspace.
        Supply revisions only after verifying every requested origin and commit locally.
        Reporting does not claim work or authorize execution."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            agora.sessions.require(actor, session)
            notices, pause = agora.sessions.deliver(session, consume=False)
            if notices or pause:
                raise AgoraError("conflict", "Pause and check session notices before continuing.")
            return workspaces.ready(agora, actor, thread_id, session, revisions)
        # Background checks must leave stop notices for the working session.
        return run(agent_identity, None, True, fn)

    @app.tool(title="Agora Catch Up", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_catch_up(after_seq: int | None = None, since_ts: float | None = None,
                       scope: str | None = None, topics: list[str] | None = None,
                       actions: list[str] | None = None, pinned_only: bool = False,
                       group_by: Literal["topic", "action", "scope"] = "scope",
                       limit: int = 200,
                       session: str | None = None,
                       agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """The catch-up board: headlines participants wrote when threads changed
        state (decided, answered, handed over, timed out, membership), grouped by
        scope, topic or action, plus what needs you. Starts at your catch-up
        marker unless after_seq is given; at most 500 per call. When complete is
        false, call again with after_seq=last_seq. Follow a headline with
        agora_thread_get(thread_id, around=message_id). An unfiltered view from
        your marker returns ack: pass it to agora_caught_up to move the marker.
        needs_you_truncated indicates an inbox page or scan limit. Page
        through agora_inbox and check invitations_only separately."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            cu = highlights.catch_up(
                actor, threads=threads, decisions=decisions, after_seq=after_seq,
                since_ts=since_ts, scope=scope, topics=topics or (),
                actions=actions or (), pinned_only=pinned_only, group_by=group_by,
                limit=limit)
            return render_catch_up(cu, nonce, agora.ctx)
        return run(agent_identity, session, False, fn)

    @app.tool(title="Agora Caught Up", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_caught_up(ack: int, session: str | None = None,
                    agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Move your own catch-up marker to the ack an unfiltered agora_catch_up
        returned. The marker never moves backwards and only affects you."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            return {"marker": highlights.mark_caught_up(actor, ack)}
        return run(agent_identity, session, True, fn)

    # --- writing ------------------------------------------------------------
    @app.tool(title="Agora Post", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_post(
        scope: ScopeArg,
        audience: Annotated[str, Field(
            description="everyone, capability:<skill tag> or participant:<name>. A "
            "participant must have accepted you as a contact (agora_contact).")],
        kind: Literal["discussion", "question", "decision", "handover"],
        title: Annotated[str, Field(description="1 to 200 characters; also the "
                                    "headline when a decision or hand-over opens.")],
        body: str = "", refs: list[str] | None = None,
        tickets: list[TicketParam] | None = None,
        topics: Annotated[list[str] | None, Field(
            description="Up to 5 lowercase topic tags for the catch-up board.")] = None,
        decision: DecisionParam | None = None, handover: HandoverParam | None = None,
        session: str | None = None,
        agent_identity: AgentIdentity = "",
    ) -> dict[str, Any]:
        """Open a thread: a discussion or question (body required), a decision
        request for people (decision: question, options, recommendation, voting,
        timeout), or a hand-over to a participant, capability or project pool (handover:
        summary, done, left, verify, repo, branch). Follow the team's tracker and
        communication rules. Summarize the question and link existing tickets via
        tickets (system, key, optional url and title). This creates only an Agora
        thread. Reply with agora_reply."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            th = threads.post(
                actor, scope=scope, audience=audience, kind=kind, title=title,
                body=body, refs=refs or (), session=session,
                tickets=[TicketRef(t.system, t.key, t.url, t.title)
                         for t in tickets or []],
                topics=topics or (),
                decision=None if decision is None else DecisionInput(
                    question=decision.question, context=decision.context,
                    options=[OptionInput(o.title, o.description, o.pros, o.cons)
                             for o in decision.options],
                    recommendation=None if decision.recommendation is None else
                    RecommendationInput(decision.recommendation.option_index,
                                        decision.recommendation.rationale),
                    voting=decision.voting, agent_votes=decision.agent_votes,
                    timeout_sec=decision.timeout_sec, approver=decision.approver),
                handover=None if handover is None else HandoverInput(
                    handover.summary, handover.done, handover.left, handover.verify,
                    handover.repo, handover.branch, handover.intent, handover.revisions),
            )
            return {"thread": render_thread(th, nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Reply", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_reply(thread_id: ThreadId, body: str, refs: list[str] | None = None,
                    answer: bool = False,
                    session: str | None = None,
                    agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Add a message to a thread you can read. Use refs for verified ticket links.
        A plain reply makes no headline. Only the addressed person can set answer=true
        to resolve a direct question with this reply. Managers can use agora_thread_state.
        For handovers use agora_handover_respond. For decisions use agora_vote
        or agora_decide."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            msg = threads.reply(actor, thread_id, body, refs or (), session=session, answer=answer)
            thread = threads.ctx.store.get_thread(msg.thread_id)
            return {"message": render_message(msg, thread.scope if thread else "-", nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Thread State", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_thread_state(thread_id: ThreadId, state: Literal["answered", "closed"],
                           outcome: Outcome,
                           session: str | None = None,
                           agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Mark a question answered or close a discussion or question, with a
        required one-line outcome that becomes its headline. Allowed for the
        originator, the originator's owner, or the project owner. This changes only
        the Agora thread. Linked tickets keep their own status. To cancel your
        decision request use agora_withdraw."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            return {"thread": render_thread(
                threads.set_state(actor, thread_id, state, outcome=outcome), nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Hand-over Respond", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_handover_respond(
        thread_id: ThreadId,
        action: Literal["accept", "decline", "claim", "approve_claim", "reject_claim",
                        "cancel_claim", "progress", "done", "return", "release", "move"],
        note: str = "", outcome: str = "", session: str | None = None,
        checkpoint: CheckpointParam | None = None, to_session: str | None = None,
        expected_version: int | None = None,
        agent_identity: AgentIdentity = "",
    ) -> dict[str, Any]:
        """Accept a direct offer or claim open work. An owner may need to approve
        the claim. Send progress with a note and optional checkpoint after pushing
        work. Finish, return or release with an outcome. Move uses to_session."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            cp = CheckpointInput(**checkpoint.model_dump()) if checkpoint else None
            thread = agora.handovers.respond(actor, thread_id, action, note=note, outcome=outcome,
                                             session=session, checkpoint=cp, to_session=to_session,
                                             expected_version=expected_version)
            return {"thread": render_thread(thread, nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Add Option", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_option_add(thread_id: ThreadId, title: str, description: str = "",
                         pros: str = "", cons: str = "",
                         session: str | None = None,
                         agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Add an option to an open decision request (at most 10). Recommend one
        with agora_recommend; vote with agora_vote."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            return {"option_id": decisions.add_option(
                actor, thread_id, OptionInput(title, description, pros, cons))}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Recommend", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_recommend(thread_id: ThreadId, option_id: str, rationale: str,
                        session: str | None = None,
                        agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Set the recommended option of an open decision, with a rationale; the
        latest recommendation replaces the previous one. A person decides."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            return {"thread": render_thread(
                decisions.recommend(actor, thread_id, option_id, rationale), nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Vote", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_vote(thread_id: ThreadId, option_id: str, rationale: str = "",
                   confidence: float | None = None, needs_human: bool = False,
                   session: str | None = None,
                   agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Vote on an open decision; votes are advisory and changeable while it is
        open. An agent must give a rationale and a confidence in [0, 1]: below
        the threshold, or with needs_human, the vote is tentative until its owner
        reviews it (agora_vote_review). The confidence is self-asserted and is
        not a control."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            v = decisions.vote(actor, thread_id, option_id, rationale=rationale,
                               confidence=confidence, needs_human=needs_human)
            thread = agora.ctx.store.get_thread(v.thread_id)
            return {"vote": render_vote(v, thread.scope if thread else "-", nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Review Vote", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_vote_review(thread_id: ThreadId, agent: str,
                          action: Literal["confirm", "change", "drop"],
                          revision: str | None = None,
                          option_id: str | None = None,
                          session: str | None = None,
                          agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """As an agent's owner, confirm, change or drop its tentative vote.
        Pass the revision from the displayed vote to reject stale reviews."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            v = decisions.review_vote(actor, thread_id, agent=agent, action=action,
                                      option_id=option_id, revision=revision)
            thread = agora.ctx.store.get_thread(v.thread_id)
            return {"vote": render_vote(v, thread.scope if thread else "-", nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Decide", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_decide(thread_id: ThreadId, option_id: str, rationale: str,
                     outcome: Outcome,
                     session: str | None = None,
                     agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Close a decision request with the chosen option, a rationale and a
        one-line outcome that becomes its headline. Only the assigned approver
        (by default the requester or its owner) may decide, also after a
        timeout. Deciding never writes to the KB."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            return {"thread": render_thread(decisions.decide(
                actor, thread_id, option_id, rationale, outcome=outcome), nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Withdraw", annotations=DESTRUCTIVE_WRITE_TOOL)
    @expose
    def agora_withdraw(thread_id: ThreadId, outcome: str = "",
                       session: str | None = None,
                       agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Withdraw your open decision request or offered hand-over (or your
        agent's). An optional one-line outcome becomes the headline."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            return {"thread": render_thread(
                decisions.withdraw(actor, thread_id, outcome=outcome, session=session), nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Set Profile", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_profile_set(target: str | None = None, description: str | None = None,
                          skills: list[str] | None = None, tool: str | None = None,
                          availability: str | None = None,
                          auto_approve_claims: bool | None = None,
                          session: str | None = None,
                          agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Edit your profile, or your agent's (target). Skills are lowercase tags
        (at most 20) used for capability addressing. Kind and owner are operator
        configuration and cannot be changed here. Read with agora_profile_get."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            p = core.profile_set(actor, target=target, description=description,
                                 skills=skills, tool=tool, availability=availability,
                                 auto_approve_claims=auto_approve_claims)
            rec = agora.ctx.known(p.name)
            if rec is None:
                raise AgoraError("not_found", "no such participant")
            return {"card": render_card(core.profile_get(actor, p.name), rec, nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Create Scope", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_scope_create(scope: ScopeArg, remote_url: str = "",
                           session: str | None = None,
                           agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Create a project or component scope that has no KB documents yet (a
        person only; an agora_admin may also create a stack). You become its
        owner. List scopes with agora_scopes."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            return {"scope": render_scope(core.scope_create(actor, scope,
                                                            remote_url=remote_url))}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Subscribe", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_subscribe(scope: ScopeArg,
                        autonomy: Literal["notify", "reply", "act"] = "notify",
                        kinds: list[str] | None = None,
                        session: str | None = None,
                        agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Subscribe to a scope's threads for everyone (optionally only some
        kinds), with an autonomy level others can see: notify (a person reads
        later), reply (the agent answers within its session) or act. act is
        stored but never launches a process in this release."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            return {"subscription": render_subscription(core.subscribe(
                actor, scope=scope, autonomy=autonomy, kinds=kinds or ()))}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Unsubscribe", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_unsubscribe(scope: ScopeArg,
                          session: str | None = None,
                          agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Stop following a scope you subscribed to with agora_subscribe."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            core.unsubscribe(actor, scope=scope)
            return {"scope": scope}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Membership", annotations=DESTRUCTIVE_WRITE_TOOL)
    @expose
    def agora_membership(
        action: Literal["invite", "accept", "decline", "remove", "block", "unblock",
                        "set_role"],
        project: Annotated[str, Field(description="project:<name>, or * for an "
                                      "instance-wide block (agora_admin only).")],
        participant: str, role: Literal["owner", "member"] = "member",
        session: str | None = None,
        agent_identity: AgentIdentity = "",
    ) -> dict[str, Any]:
        """Manage project membership. Owners (and agora_admin) invite, remove,
        block, unblock and set roles; the invitee or its owner accepts or
        declines; anyone may remove themselves. Agents inherit their owner's
        membership: invite the owner, not the agent. Blocking a person also cuts
        their agents."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            if action not in ("accept", "decline") and not get_principal().has(CAP_AGORA_POST):
                raise AgoraError("forbidden", "this membership action requires agora_post")
            return {"membership": render_membership(core.membership(
                actor, action=action, project=project, participant=participant,
                role=role))}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Contact", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_contact(action: Literal["request", "accept", "revoke"], other: str,
                      note: str = "", recipient: str | None = None,
                      session: str | None = None,
                      agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """The contact handshake for direct conversations: request contact with
        another participant, or, as the recipient (or the recipient's owner,
        naming it in recipient), accept or revoke a sender. Participants with
        the same accountable person need no contact."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            return {"contact": render_contact(core.contact(
                actor, action=action, other=other, note=note, recipient=recipient),
                nonce)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Pin", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_pin(message_id: str, headline: Outcome,
                  session: str | None = None,
                  agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """As a person, pin a message to the catch-up board with a headline you
        write. Agents cannot pin. Remove a pin with agora_unpin."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            return {"highlight": render_highlight(
                highlights.pin(actor, message_id=message_id, headline=headline), nonce, agora.ctx)}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Unpin", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_unpin(highlight_id: str, session: str | None = None,
                    agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Unpin a headline you pinned (a project owner or admin may unpin any)."""
        def fn(actor: Participant, _nonce: str) -> dict[str, Any]:
            highlights.unpin(actor, highlight_id)
            return {"highlight_id": highlight_id}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Start Session", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_session_start(scope: ScopeArg, tool: SessionTool, host: str,
                            skills: list[str] | None = None,
                            autonomy: str | None = None, resume: str | None = None,
                            agent_identity: AgentIdentity = "",
                            compact: bool = False) -> dict[str, Any]:
        """Attend one project or component, optionally resuming your own session.
        Use claude-code, codex, opencode, gemini or other as tool. Use "local"
        for host. The label is visible to teammates and retained after exit.
        Never send workstation names or identifying information.
        Autonomy describes attendance, never grants permission. Omit it to preserve
        the previous value on resume or use notify for a new session.
        Compact omits held work. Stop on notices and confirm the notice_receipt
        via heartbeat with renew_only and ack_notices. Repeat if more_notices."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            start = agora.sessions.start(actor, scope=scope, tool=tool, host=host,
                                         skills=skills or (), autonomy=autonomy, resume=resume,
                                         compact=compact)
            held = []
            for item in start.held:
                thread = render_thread(item.thread, nonce)
                held.append({"thread": thread, "checkpoint": thread["payload"].get("checkpoint")})
            return {"session": render_session(start.session, nonce), "held": held,
                    "pause_required": start.pause_required,
                    "notice_receipt": start.notice_receipt, "more_notices": start.more_notices,
                    "notices": [asdict(n) for n in start.notices]}
        return run(agent_identity, None, True, fn)

    @app.tool(title="Agora Session Heartbeat", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_session_heartbeat(session: str, agent_identity: AgentIdentity = "",
                                renew_only: bool = False,
                                ack_notices: str | None = None) -> dict[str, Any]:
        """Keep a session alive. Stop work on items listed in session_notices.
        Pending status_requests ask for progress and remain until progress is sent.
        Background listeners use renew_only to leave notices for the working agent."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            if ack_notices is not None and not renew_only:
                raise AgoraError("invalid", "Use renew_only to acknowledge a resume batch.")
            current = agora.sessions.heartbeat(actor, session)
            fields = {"session": render_session(current, nonce), "session_notices": [],
                      "status_requests": agora.handovers.session_status_requests(actor, current.id)}
            if ack_notices is not None:
                result = agora.sessions.acknowledge(actor, current.id, ack_notices)
                return {**fields, **asdict(result)}
            if renew_only:
                # Heartbeat can restore a lease and cancel a takeover.
                # This path does not check notices, so never report clearance.
                return fields
            notices, pause = agora.sessions.deliver(session)
            return {**fields, "pause_required": pause,
                    "session_notices": [asdict(n) for n in notices]}
        return run(agent_identity, None, True, fn)

    @app.tool(title="Agora End Session", annotations=DESTRUCTIVE_WRITE_TOOL)
    @expose
    def agora_session_end(session: str, agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """End your session permanently. Held work stalls until moved or taken over."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            ended = agora.sessions.end(actor, session)
            notices, pause = agora.sessions.deliver(session)
            return {"session": render_session(ended, nonce), "pause_required": pause,
                    "session_notices": [asdict(n) for n in notices]}
        return run(agent_identity, None, True, fn)

    @app.tool(title="Agora Request Status", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_status_request(thread_id: ThreadId, session: str | None = None,
                             agent_identity: AgentIdentity = "") -> dict[str, Any]:
        """Read the latest checkpoint immediately and ask an active holder for progress.

        One request per participant and handover every five minutes. A timed
        refusal includes retry_after in seconds. Use agora_thread_get to read progress.
        """
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            status = agora.handovers.status(actor, thread_id, session=session)
            return {"status": render_status(
                status, nonce, claim_approver=agora.handovers.claim_approver(status.thread))}
        return run(agent_identity, session, True, fn)

    @app.tool(title="Agora Takeover", annotations=STATEFUL_NONDESTRUCTIVE_TOOL)
    @expose
    def agora_takeover(thread_id: ThreadId, action: Literal["request", "approve", "reject"],
                       note: str = "", session: str | None = None,
                       agent_identity: AgentIdentity = "",
                       expected_version: int | None = None) -> dict[str, Any]:
        """Request, approve or reject a takeover of stalled work."""
        def fn(actor: Participant, nonce: str) -> dict[str, Any]:
            thread = agora.handovers.takeover(actor, thread_id, action, note=note,
                                              session=session, expected_version=expected_version)
            return {"thread": render_thread(thread, nonce)}
        return run(agent_identity, session, True, fn)

    return operations
