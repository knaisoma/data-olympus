"""Hand-over state transitions, session leases and stalled work recovery."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from data_olympus.agora.access import project_of
from data_olympus.agora.context import audited, body_fields
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.highlights import fit_headline
from data_olympus.agora.models import (
    EventSpec,
    Message,
    SessionNotice,
    Thread,
    ThreadWrite,
    new_id,
)
from data_olympus.agora.safety import validate_text
from data_olympus.agora.service import NOTE_MAX_CHARS, short_text
from data_olympus.agora.sessions import HeldItem
from data_olympus.agora.threads import REF_PATTERN

if TYPE_CHECKING:
    from collections.abc import Callable

    from data_olympus.agora.access import Access
    from data_olympus.agora.context import AgoraContext
    from data_olympus.agora.highlights import HighlightService
    from data_olympus.agora.models import AgentSession, Event, Participant
    from data_olympus.agora.sessions import SessionService
    from data_olympus.agora.threads import CheckpointInput


logger = logging.getLogger(__name__)
TAKEOVER_REQUEST_INTERVAL_SEC = 3600

_OFFERED = frozenset({"offered"})
_PENDING = frozenset({"claim_pending"})
_HELD = frozenset({"in_progress"})
TRANSITIONS: dict[str, tuple[frozenset[str], str]] = {
    "accept": (_OFFERED, "in_progress"),
    "claim": (_OFFERED, "claim_pending"),
    "decline": (_OFFERED, "declined"),
    "withdraw": (_OFFERED | _PENDING, "withdrawn"),
    "approve_claim": (_PENDING, "in_progress"),
    "reject_claim": (_PENDING, "offered"),
    "cancel_claim": (_PENDING, "offered"),
    "done": (_HELD, "done"),
    "return": (_HELD, "returned"),
    "release": (_HELD, "offered"),
    "progress": (_HELD, "in_progress"),
    "move": (_HELD, "in_progress"),
}


@dataclass(frozen=True, slots=True)
class HandoverStatus:
    thread: Thread
    holder: str | None
    session: AgentSession | None
    last_progress_at: float | None
    last_note: Message | None
    stalled: bool


@dataclass(frozen=True, slots=True)
class TimerReport:
    sessions_changed: int
    claims_lapsed: int
    stalled: int


def _history(thread: Thread, now: float) -> list[dict[str, Any]]:
    previous = thread.payload.get("previous_holders") or []
    return [*previous[-19:], {"holder": thread.holder, "session": thread.holding_session,
                              "until": now}]


def _addressed(*names: str | None) -> tuple[str, ...]:
    return tuple(dict.fromkeys(n for n in names if n))


class HandoverService:
    def __init__(self, ctx: AgoraContext, access: Access, sessions: SessionService,
                 highlights: HighlightService) -> None:
        self.ctx = ctx
        self.access = access
        self.sessions = sessions
        self.highlights = highlights
        self.store = ctx.store

    def load(self, actor: Participant, thread_id: str) -> Thread:
        thread = self.store.get_thread(thread_id)
        if not thread:
            raise AgoraError("not_found", "no such thread")
        self.access.require(self.access.can_read_thread(actor, thread),
                            "you cannot read this thread")
        self.access.require_current_parties(thread)
        if thread.kind != "handover":
            raise AgoraError("invalid", "not a hand-over")
        return thread

    def _owner(self, name: str) -> str | None:
        rec = self.ctx.known(name)
        return rec.owner if rec else None

    def acts_for(self, actor: Participant, name: str) -> bool:
        return actor.name == name or actor.name == self._owner(name)

    def claim_approver(self, thread: Thread) -> str | None:
        if thread.kind == "handover" and thread.state == "claim_pending":
            pending = thread.payload.get("pending_claim")
            return self._owner(pending["by"]) if pending else None
        return None

    def browser_offer(self, actor: Participant, thread: Thread) -> tuple[str, str]:
        """Name the available action or explain why it needs a different caller."""
        if not self.access.current_parties(thread):
            return "", "This conversation is read-only."
        if not self.ctx.can_post(actor.name):
            return "", "This account has read-only Agora access."
        if thread.audience_type == "participant":
            if not self.acts_for(actor, thread.audience_value):
                return "", "Only the recipient or their owner can accept this handover."
            action = "accept"
        else:
            try:
                self._require_candidate(actor.name, thread, None)
            except AgoraError as exc:
                return "", exc.message.capitalize() + "."
            action = "claim"
        if thread.payload.get("workspace"):
            return "", "Use the receiving agent’s Agora session to verify its checkout and accept."
        return action, ""

    def _available(self, name: str, thread: Thread) -> bool:
        candidate = self.ctx.participant_for(name)
        return bool(candidate and self.ctx.can_post(name)
                    and self.store.preferences(candidate.accountable).get("") != "off"
                    and self.access.can_read_thread(candidate, thread))

    def _require_candidate(self, name: str, thread: Thread, session_id: str | None,
                           *, takeover: bool = False) -> None:
        self.access.require(self._available(name, thread), "the candidate is unavailable")
        if session_id:
            attending = self.store.get_session(session_id)
            self.access.require(attending is not None and attending.participant == name
                                and project_of(attending.scope) == project_of(thread.scope),
                                "the session must attend this project")
        if thread.audience_type == "participant":
            if not takeover:
                raise AgoraError("invalid", "accept this named hand-over instead")
            self.access.require(name in (thread.audience_value, self._owner(thread.audience_value)),
                                "this hand-over is addressed to someone else")
        else:
            self.access.require(name != thread.originator,
                                "you cannot claim your own hand-over")
        if thread.audience_type == "capability":
            profile = self.store.get_profile(name)
            session = self.store.get_session(session_id) if session_id else None
            self.access.require(
                bool(profile and thread.audience_value in profile.skills)
                or bool(session and session.participant == name
                        and thread.audience_value in session.skills),
                "your profile or session must list the required skill")

    def _transition(self, actor: Participant, before: Thread, after: Thread, *,
                    event: EventSpec, action: str | None = None, headline: str | None = None,
                    note: str = "", session: str | None = None,
                    message_action: str,
                    notices: tuple[SessionNotice, ...] = ()) -> Thread:
        """Commit state, cancellation, message, headline and notices together."""
        for kind in ("claim", "takeover"):
            key = f"pending_{kind}"
            pending = before.payload.get(key)
            if pending and after.payload.get(key) and (
                    before.state != after.state or (before.stalled and not after.stalled)):
                reason = after.state if before.state != after.state else "holder_back"
                event = replace(event, reason=f"{kind}_cancelled:{reason}",
                                addressed=_addressed(*event.addressed, pending["by"]))
                after = replace(after, payload={**after.payload, key: None})
        if action == "handover_started" and not headline:
            headline = fit_headline(before.title, f": started by {after.holder}")
        body = note or headline
        message = Message(new_id("msg"), before.id, actor.name, actor.via, body, (),
                          after.updated_at, session, message_action) if body else None
        highlight = (self.highlights.make(actor, after, action, headline, message_id=message.id)
                     if action and headline and message else None)

        def decide(current: Thread) -> ThreadWrite | None:
            if current.version != before.version:
                return None
            self.access.require(self.access.can_read_thread(actor, current),
                                "you cannot read this hand-over")
            if (current.state == "claim_pending" and current.timeout_at is not None
                    and current.timeout_at <= self.ctx.clock()):
                return None
            if event.type == "progress" and current.holding_session:
                lease = self.store.get_session(current.holding_session)
                if not lease or lease.state == "ended":
                    raise AgoraError("conflict", "move work off the ended session first")
            if event.type == "takeover_approved" and current.holding_session:
                old = self.store.get_session(current.holding_session)
                if old and old.state == "active":
                    return None  # heartbeat committed before on_session_back ran
            if after.holder and (current.holder != after.holder
                                 or current.holding_session != after.holding_session):
                from data_olympus.agora.workspaces import check_holder

                check_holder(self.ctx, current, after.holder, after.holding_session)
            if after.holding_session and after.holding_session != current.holding_session:
                dest = self.store.get_session(after.holding_session)
                if not dest or dest.participant != after.holder or dest.state != "active":
                    return None
                self.access.require(project_of(dest.scope) == project_of(current.scope),
                                    "the session must attend this project")
            if after.holder and (current.holder != after.holder
                                 or event.type in ("takeover_approved", "handover_moved")):
                self.access.require(self._available(after.holder, current),
                                    "the new holder is unavailable")
            return ThreadWrite(after, message, highlight, event, notices)

        result = self.store.update_thread_if(before.id, decide)
        if result is None:
            raise AgoraError("conflict", "the hand-over changed meanwhile")
        return result

    def _checkpoint(self, cp: CheckpointInput, actor: Participant, now: float) -> dict[str, Any]:
        if cp.commit and not re.fullmatch(r"[0-9a-f]{7,40}", cp.commit):
            raise AgoraError("invalid", "commit must be 7 to 40 lower-case hex characters")
        if cp.branch and not REF_PATTERN.fullmatch(cp.branch):
            raise AgoraError("invalid", "invalid branch")
        return {
            "done": validate_text(cp.done, field="done", max_bytes=self.ctx.settings.max_body_bytes,
                                  required=False),
            "left": validate_text(cp.left, field="left", max_bytes=self.ctx.settings.max_body_bytes,
                                  required=False),
            "branch": short_text(cp.branch, field="branch", max_chars=200),
            "commit": cp.commit, "at": now, "by": actor.name,
        }

    def withdraw(self, actor: Participant, thread_id: str, outcome: str = "",
                 *, session: str | None = None) -> Thread:
        return self._respond(actor, thread_id, "withdraw", session=session, outcome=outcome)

    def respond(self, actor: Participant, thread_id: str, action: str, *,
                note: str = "", outcome: str = "", session: str | None = None,
                checkpoint: CheckpointInput | None = None, to_session: str | None = None,
                expected_version: int | None = None) -> Thread:
        if action == "withdraw" or action not in TRANSITIONS:
            raise AgoraError("invalid", "unknown hand-over action")
        return self._respond(actor, thread_id, action, note=note, outcome=outcome, session=session,
                             checkpoint=checkpoint, to_session=to_session,
                             expected_version=expected_version)

    @audited
    def _respond(self, actor: Participant, thread_id: str, action: str, *,
                 note: str = "", outcome: str = "", session: str | None = None,
                 checkpoint: CheckpointInput | None = None,
                 to_session: str | None = None,
                 expected_version: int | None = None) -> Thread:
        if session is not None:
            self.sessions.require(actor, session)
        if action in ("claim", "approve_claim", "cancel_claim", "reject_claim", "withdraw", "move"):
            self.run_timers()
        thread = self.load(actor, thread_id)
        if note or outcome or checkpoint:
            self.access.require_direct_write(actor, thread)
        if expected_version is not None and thread.version != expected_version:
            raise AgoraError("conflict", "This request changed. Refresh before approving.")
        allowed, target = TRANSITIONS[action]
        if thread.state not in allowed:
            raise AgoraError("conflict", f"the hand-over is {thread.state}")
        note = short_text(note, field="note", max_chars=NOTE_MAX_CHARS * 8,
                          required=action == "progress")
        outcome = short_text(outcome, field="outcome", max_chars=200,
                             required=action in ("return", "done", "release"))
        if "\n" in outcome or "\r" in outcome:
            raise AgoraError("invalid", "an outcome is a single line")
        now = self.ctx.clock()
        payload = dict(thread.payload)
        after = replace(thread, state=target, updated_at=now, payload=payload, timeout_at=None)
        event = EventSpec("thread_state", actor.name, addressed=_addressed(
            thread.originator, thread.audience_value if thread.audience_type == "participant"
            else thread.holder))
        headline_action = None
        notices: tuple[SessionNotice, ...] = ()
        automatic = False
        approver = None

        if action == "withdraw":
            self.access.require(self.acts_for(actor, thread.originator),
                                "only the originator or its owner may withdraw")
            headline_action = "withdrawn"
            outcome = outcome or fit_headline(thread.title, ": withdrawn")
        elif action == "decline":
            if thread.audience_type == "participant":
                self.access.require(self.acts_for(actor, thread.audience_value),
                                    "only the addressee or its owner may decline")
            else:
                self._require_candidate(actor.name, thread, session)
                payload["declined_by"] = list(dict.fromkeys(
                    [*payload.get("declined_by", []), actor.name]))
                after = replace(after, state="offered")
        elif thread.state in _HELD:
            self.access.require(self.acts_for(actor, thread.holder or ""),
                                "only the holder or its owner can update this hand-over")
            if (session and actor.name == thread.holder and thread.holding_session
                    and session != thread.holding_session
                    and not (action == "move" and session == to_session)):
                raise AgoraError("conflict", "this session does not hold the hand-over")
            after = replace(after, stalled=False, renewed_at=now)
            if (action in ("release", "return", "done") and thread.holding_session
                    and thread.holding_session != session):
                notices = (SessionNotice(thread.holding_session, thread.id,
                                         "released" if action == "release" else "ended", now),)
            if action == "progress":
                payload["last_progress_at"] = now
                if checkpoint:
                    payload["checkpoint"] = self._checkpoint(checkpoint, actor, now)
                event = replace(event, type="progress")
            elif action == "move":
                dest = self.store.get_session(to_session) if to_session else None
                if (not dest or dest.state != "active" or dest.participant != thread.holder
                        or dest.id == thread.holding_session):
                    raise AgoraError("invalid", "move needs another active session of the holder")
                after = replace(after, holding_session=dest.id)
                event = replace(event, type="handover_moved")
                if thread.holding_session:
                    notices = (SessionNotice(thread.holding_session, thread.id, "moved", now),)
            elif action == "release":
                payload.update(previous_holders=_history(thread, now), checkpoint=None,
                               started_at=None, last_progress_at=None, claimed_at=None,
                               approved_by=None, approved_auto=False, offered_at=now)
                after = replace(after, holder=None, holding_session=None, renewed_at=None)
                headline_action = "handover_released"
            else:
                payload["finished_at"] = now
                headline_action = "handover_done" if action == "done" else "handover_returned"
        else:
            holder = None
            holding_session = session
            if action == "accept":
                if thread.audience_type != "participant":
                    raise AgoraError("invalid", "claim this hand-over instead")
                self.access.require(self.acts_for(actor, thread.audience_value),
                                    "only the addressee or its owner may accept")
                holder = thread.audience_value
                if actor.name != holder:
                    holding_session = None
            elif action == "claim":
                from data_olympus.agora.workspaces import check_holder

                self._require_candidate(actor.name, thread, session)
                check_holder(self.ctx, thread, actor.name, session)
                owner = self._owner(actor.name)
                profile = self.store.get_profile(owner) if owner else None
                payload["claimed_at"] = now
                if owner and not (profile and profile.auto_approve_claims
                                  and self.ctx.can_post(owner)
                                  and self.store.preferences(owner).get("") != "off"):
                    payload["pending_claim"] = {"by": actor.name, "session": session, "at": now}
                    deadline = now + self.ctx.settings.agora_claim_approval_sec
                    after = replace(after, timeout_at=deadline)
                    event = EventSpec("claim_requested", actor.name, addressed=(owner,))
                else:
                    holder = actor.name
                    approver = owner
                    automatic = owner is not None
                    event = EventSpec("claim_approved", owner or actor.name,
                                      addressed=_addressed(actor.name, thread.originator))
            else:
                pending = payload["pending_claim"]
                name = pending["by"]
                self.access.require(actor.name == self.claim_approver(thread) or
                                    (action == "cancel_claim" and actor.name == name),
                                    "this claim needs its current owner")
                payload["pending_claim"] = None
                kind = {"approve_claim": "claim_approved", "reject_claim": "claim_rejected",
                        "cancel_claim": "claim_cancelled"}[action]
                event = EventSpec(kind, actor.name, addressed=(name,))
                if action == "approve_claim":
                    holder = name
                    holding_session = pending["session"]
                    self._require_candidate(name, thread, holding_session)
                    approver = actor.name
            if holder:
                payload.update(approved_by=approver, approved_auto=automatic, started_at=now)
                after = replace(after, state="in_progress", holder=holder,
                                holding_session=holding_session, renewed_at=now)
                headline_action = "handover_started"

        result = self._transition(actor, thread, after, event=event, action=headline_action,
                                  headline=outcome or None, note=note, session=session,
                                  message_action=action, notices=notices)
        self.ctx.record(f"handover.{action}", actor, thread=thread.id, session=session,
                        **(body_fields(note) if note else {}))
        if approver:
            self.ctx.record("handover.claim_approve", self.ctx.participant_for(approver),
                            thread=thread.id, automatic=automatic)
        return result

    def _lapse(self, thread: Thread) -> ThreadWrite | None:
        now = self.ctx.clock()
        if (thread.state != "claim_pending" or thread.timeout_at is None
                or thread.timeout_at > now):
            return None
        name = thread.payload["pending_claim"]["by"]
        after = replace(thread, payload={**thread.payload, "pending_claim": None},
                        timeout_at=None, state="offered", updated_at=now)
        event = EventSpec("claim_lapsed", "system", addressed=_addressed(name, self._owner(name)))
        return ThreadWrite(after, None, None, event)

    def _stall(self, thread: Thread) -> ThreadWrite | None:
        if thread.state != "in_progress" or thread.stalled or not thread.holder:
            return None
        now = self.ctx.clock()
        if thread.holding_session:
            session = self.store.get_session(thread.holding_session)
            if session and session.state == "active":
                return None
        elif (thread.renewed_at is None or
              thread.renewed_at > now - self.ctx.settings.agora_handover_idle_sec):
            return None
        after = replace(thread, updated_at=now, stalled=True)
        line = fit_headline(thread.title, f": stalled, {thread.holder} has gone quiet")
        message = Message(new_id("msg"), thread.id, "system", "", line, (), now)
        highlight = self.highlights.make(None, after, "handover_stalled", line,
                                         message_id=message.id)
        event = EventSpec("stalled", "system", addressed=_addressed(
            thread.holder, self._owner(thread.holder), thread.originator))
        return ThreadWrite(after, message, highlight, event)

    def _escalate(self, thread: Thread) -> ThreadWrite | None:
        """Wake additional approvers once, rechecking the request under the write lock."""
        pending = thread.payload.get("pending_takeover")
        now = self.ctx.clock()
        if (thread.state != "in_progress" or not thread.stalled or not pending
                or pending["grace_at"] > now or "escalated_at" in pending):
            return None
        primary = self._primary_approver(thread)
        recipients = tuple(
            name for name in self.ctx.all_names()
            if name != primary and (actor := self.ctx.participant_for(name)) is not None
            and self._can_approve(actor, thread) and self.access.can_read_thread(actor, thread)
        )
        payload = {**thread.payload, "pending_takeover": {**pending, "escalated_at": now}}
        after = replace(thread, payload=payload, updated_at=now)
        event = EventSpec("takeover_escalated", "system", addressed=recipients, private=True)
        return ThreadWrite(after, None, None, event)

    @audited
    def _apply_due(self, ids: list[str], decide: Callable[[Thread], ThreadWrite | None],
                   action: str) -> int:
        def transition(thread: Thread) -> ThreadWrite | None:
            return decide(thread) if self.access.current_parties(thread) else None

        count = 0
        for thread_id in ids:
            try:
                if self.store.update_thread_if(thread_id, transition):
                    count += 1
                    self.ctx.record(action, None, thread=thread_id)
            except OSError:
                raise
            except Exception:
                logger.error("Could not apply Agora timer action %s", action)
        return count

    def run_timers(self) -> TimerReport:
        changed = self.sessions.refresh()
        now = self.ctx.clock()
        lapsed = self._apply_due(self.store.list_lapsed_claims(now), self._lapse,
                                 "handover.claim_lapse")
        candidates = self.store.list_stall_candidates(
            now, self.ctx.settings.agora_handover_idle_sec)
        stalled = self._apply_due(candidates, self._stall, "handover.stall")
        self._apply_due(self.store.list_due_escalations(now), self._escalate,
                        "handover.escalate")
        return TimerReport(len(changed), lapsed, stalled)

    def held_items(self, session_id: str) -> list[HeldItem]:
        return [HeldItem(t, t.payload.get("checkpoint")) for t in self.store.list_held(session_id)]

    @audited
    def on_session_back(self, actor: Participant, session: AgentSession) -> None:
        def restore(thread: Thread) -> ThreadWrite | None:
            if (thread.state != "in_progress" or thread.holding_session != session.id
                    or not thread.stalled or not self.access.current_parties(thread)):
                return None
            fresh = self.store.get_session(session.id)
            if (not fresh or fresh.state != "active" or fresh.participant != thread.holder
                    or project_of(fresh.scope) != project_of(thread.scope)):
                return None
            if actor.name != fresh.participant or not self._available(actor.name, thread):
                return None
            pending = thread.payload.get("pending_takeover")
            after = replace(thread, updated_at=self.ctx.clock(), stalled=False,
                            renewed_at=fresh.last_heartbeat,
                            payload={**thread.payload, "pending_takeover": None})
            event = EventSpec("takeover_cancelled" if pending else "thread_state",
                              session.participant, reason="holder_back",
                              addressed=(pending["by"],) if pending else (thread.originator,))
            return ThreadWrite(after, None, None, event)

        for thread in self.store.list_held(session.id, stalled_only=True):
            if self.store.update_thread_if(thread.id, restore):
                pending = thread.payload.get("pending_takeover")
                self.ctx.record("handover.resume", actor, thread=thread.id, session=session.id,
                                cancelled_takeover=pending["by"] if pending else None)

    def _latest(self, thread: Thread, kind: str) -> Event | None:
        events = self.store.list_events(after_seq=0, limit=1, scopes={thread.scope},
                                        direct_for=None, thread_id=thread.id, types=(kind,),
                                        newest_first=True)
        return events[0] if events else None

    @audited
    def status(self, actor: Participant, thread_id: str, *,
               session: str | None = None) -> HandoverStatus:
        if session is not None:
            self.sessions.require(actor, session)
        self.run_timers()
        for _ in range(3):
            thread = self.load(actor, thread_id)
            sid = thread.holding_session
            holding = self.store.get_session(sid) if sid else None
            if holding and (holding.participant != thread.holder
                            or project_of(holding.scope) != project_of(thread.scope)
                            or not self.access.can_read_scope(
                                actor, self.access.scope_record(holding.scope))):
                holding = None
                thread = replace(thread, holding_session=None)
            progress_at = thread.payload.get("last_progress_at")
            progress = self._latest(thread, "progress") if progress_at is not None else None
            last = (self.store.get_message(progress.message_id)
                    if progress and progress.message_id else None)
            if thread.state == "in_progress" and holding and holding.state == "active":
                event = EventSpec("status_requested", actor.name, addressed=(holding.participant,))
                if not self.store.append_event(event, thread_id=thread_id, now=self.ctx.clock(),
                                               expected_version=thread.version):
                    continue
                thread = self.load(actor, thread_id)
                self.ctx.record("handover.status", actor, thread=thread.id)
            return HandoverStatus(thread, thread.holder, holding, progress_at, last, thread.stalled)
        raise AgoraError("conflict", "the hand-over changed meanwhile")

    def _primary_approver(self, thread: Thread) -> str | None:
        holder = self.ctx.known(thread.holder or "")
        if not holder:
            return None
        return holder.owner if holder.kind == "agent" else holder.name

    def _can_approve(self, actor: Participant, thread: Thread) -> bool:
        pending = thread.payload.get("pending_takeover")
        if not pending:
            return False
        if self._primary_approver(thread) == actor.name:
            return True
        if self.ctx.clock() < pending["grace_at"]:
            return False
        project = project_of(thread.scope)
        return self.acts_for(actor, thread.originator) or (
            project is not None and self.access.is_project_owner(actor, project))

    def pending_status(self, actor: Participant, thread: Thread) -> float | None:
        if (thread.state != "in_progress" or not thread.holder
                or not self.acts_for(actor, thread.holder)):
            return None
        request = self._latest(thread, "status_requested")
        since = thread.payload.get("last_progress_at") or thread.payload.get("started_at") or 0
        if request and request.created_at > since and thread.holder in request.addressed:
            return request.created_at
        return None

    def session_status_requests(self, actor: Participant, session: str) -> list[dict[str, Any]]:
        requests = []
        for thread in self.store.list_held(session):
            if (thread.holder == actor.name and self.access.current_parties(thread)
                    and self.access.can_read_thread(actor, thread)
                    and (requested_at := self.pending_status(actor, thread)) is not None):
                requests.append({"thread_id": thread.id, "requested_at": requested_at})
        return requests

    def inbox_reasons(self, actor: Participant, thread: Thread) -> list[tuple[str, float]]:
        """Keep status requests actionable until progress, including later unread activity."""
        if actor.name == self.claim_approver(thread):
            return [("claim_to_approve", thread.updated_at)]
        if thread.state != "in_progress":
            return []
        reasons = []
        if self._can_approve(actor, thread):
            reasons.append(("takeover_to_approve", thread.updated_at))
        if actor.name == thread.holder:
            if thread.stalled:
                reasons.append(("stalled_held", thread.updated_at))
            at = self.pending_status(actor, thread)
            if at is not None:
                reasons.append(("status_requested", max(at, thread.updated_at)))
        return reasons

    @audited
    def takeover(self, actor: Participant, thread_id: str,
                 action: Literal["request", "approve", "reject"], *,
                 note: str = "", session: str | None = None,
                 expected_version: int | None = None) -> Thread:
        if session is not None:
            self.sessions.require(actor, session)
        self.run_timers()
        thread = self.load(actor, thread_id)
        if expected_version is not None and thread.version != expected_version:
            raise AgoraError("conflict", "This request changed. Refresh before approving.")
        if thread.state != "in_progress" or not thread.stalled or not thread.holder:
            raise AgoraError("conflict", "only stalled work can be taken over")
        if note:
            self.access.require_direct_write(actor, thread)
        note = short_text(note, field="note", max_chars=NOTE_MAX_CHARS)
        now = self.ctx.clock()
        pending = thread.payload.get("pending_takeover")
        primary = self._primary_approver(thread)
        if action == "request":
            from data_olympus.agora.workspaces import check_holder

            self._require_candidate(actor.name, thread, session, takeover=True)
            check_holder(self.ctx, thread, actor.name, session)
            if actor.name == thread.holder and (not session or session == thread.holding_session):
                raise AgoraError("invalid", "the holder must use a different session")
            last = self.store.last_event_at("takeover_requested", thread_id, actor.name)
            if last is not None and now - last < TAKEOVER_REQUEST_INTERVAL_SEC:
                raise AgoraError("rate_limited", "takeover already requested")
            if pending:
                raise AgoraError("conflict", "a takeover is already pending")
            pending = {"by": actor.name, "session": session, "at": now,
                       "grace_at": now + self.ctx.settings.agora_takeover_grace_sec}
        elif action in ("approve", "reject"):
            if not pending:
                raise AgoraError("conflict", "there is no pending takeover")
            self.access.require(self._can_approve(actor, thread),
                                "only a current approver can resolve this request")
        else:
            raise AgoraError("invalid", "unknown takeover action")

        payload = {**thread.payload, "pending_takeover": None}
        after = replace(thread, payload=payload, updated_at=now)
        notices: tuple[SessionNotice, ...] = ()
        headline = None
        kind = None
        name = pending["by"]
        if action == "reject":
            event = EventSpec("takeover_rejected", actor.name, addressed=(name,))
        elif action == "request" and actor.name != self._owner(thread.holder):
            payload["pending_takeover"] = pending
            event = EventSpec("takeover_requested", actor.name, addressed=_addressed(primary))
        else:
            self._require_candidate(name, thread, pending["session"], takeover=True)
            payload["previous_holders"] = _history(thread, now)
            after = replace(after, holder=name, holding_session=pending["session"],
                            stalled=False, renewed_at=now)
            if thread.holding_session:
                notices = (SessionNotice(thread.holding_session, thread_id, "taken_over", now),)
            headline = fit_headline(thread.title, f": taken over by {name}")
            kind = "handover_taken_over"
            event = EventSpec("takeover_approved", actor.name, addressed=_addressed(
                thread.holder, name, thread.originator))
        result = self._transition(actor, thread, after, event=event, action=kind,
                                  headline=headline, session=session, note=note,
                                  message_action=f"takeover_{action}", notices=notices)
        self.ctx.record(f"handover.takeover_{action}", actor, thread=thread.id,
                        **(body_fields(note) if note else {}))
        return result
