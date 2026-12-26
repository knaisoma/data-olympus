"""Agora threads: discussions, questions, hand-overs (and decisions through
DecisionService), the inbox and search.

Every call returns at once; nothing waits on another participant. Visibility
is checked with ``Access.can_read_thread`` before any limit is applied.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, get_args

from data_olympus.agora.context import audited, body_fields
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.models import EventSpec, Message, Thread, TicketRef, TicketSystem, new_id
from data_olympus.agora.safety import fts_query, validate_text
from data_olympus.agora.scopes import parse_scope
from data_olympus.agora.service import (
    SHORT_TEXT_MAX_CHARS,
    TAG_PATTERN,
    THREAD_KINDS,
    short_text,
)

if TYPE_CHECKING:
    import builtins
    from collections.abc import Iterable, Sequence

    from data_olympus.agora.access import Access
    from data_olympus.agora.context import AgoraContext
    from data_olympus.agora.lifecycle import HandoverService
    from data_olympus.agora.models import Event, Participant, Vote
    from data_olympus.agora.service import AgoraService

TITLE_MAX_CHARS = 200
MAX_REFS = 20
REF_MAX_CHARS = 500
MAX_TICKETS = 10
TICKET_SYSTEMS = get_args(TicketSystem)
# Ticket keys, URLs and refs are returned as plain values, so they are held to
# formats that cannot carry prose: no whitespace and no fence characters.
TICKET_KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/#:@-]{0,99}")
REF_PATTERN = re.compile(r"[A-Za-z0-9._/#:@?=&%+~,-]{1,500}")
URL_PATTERN = re.compile(r"https?://[A-Za-z0-9._/#:@?=&%+~,!$'()*;-]{1,490}")
MAX_MESSAGES = 200
_FETCH = 200
_FETCH_CAP = 5000
_PAGE = 500
# Upper bound on actionable rows one inbox query reads, so one call has a
# bounded cost. A busy scope can reach it within days (300 writes an hour is
# about 33 hours to 10000), so reaching it is always reported (``truncated``
# on agora_inbox, ``needs_you_truncated`` on agora_catch_up), never silent.
_ACTION_SCAN_CAP = 10000

INBOX_PRIORITY = (
    "decision_to_decide",
    "claim_to_approve",
    "takeover_to_approve",
    "tentative_vote_to_review",
    "handover_offered",
    "stalled_held",
    "question_to_you",
    "status_requested",
    "decision_vote_requested",
    "contact_request",
    "membership_invite",
    "activity",
)
_ACTION_REASONS = frozenset(INBOX_PRIORITY) - {"activity"}
_ACTIONABLE_STATES = frozenset({"open", "offered", "unresolved_advisory",
                                "claim_pending", "in_progress"})
_ACTIONABLE_KINDS = frozenset({"question", "handover", "decision"})
_DECISION_OPEN_STATES = frozenset({"open", "unresolved_advisory"})


@dataclass(frozen=True, slots=True)
class HandoverInput:
    summary: str
    done: str = ""
    left: str = ""
    verify: str = ""
    repo: str = ""
    branch: str = ""
    intent: str = ""
    revisions: dict[str, str] | None = None


@dataclass(frozen=True, slots=True)
class CheckpointInput:
    done: str = ""
    left: str = ""
    branch: str = ""
    commit: str = ""


@dataclass(frozen=True, slots=True)
class OptionInput:
    title: str
    description: str = ""
    pros: str = ""
    cons: str = ""


@dataclass(frozen=True, slots=True)
class RecommendationInput:
    option_index: int
    rationale: str


@dataclass(frozen=True, slots=True)
class DecisionInput:
    question: str
    context: str = ""
    options: Sequence[OptionInput] = ()
    recommendation: RecommendationInput | None = None
    voting: bool = True
    agent_votes: bool | None = None
    timeout_sec: int | None = None
    approver: str | None = None


@dataclass(frozen=True, slots=True)
class ThreadView:
    thread: Thread
    messages: list[Message]
    votes: list[Vote] = field(default_factory=list)
    older: str | None = None
    newer: str | None = None


@dataclass(frozen=True, slots=True)
class InboxItem:
    reason: str
    thread_id: str | None
    kind: str | None
    scope: str | None
    title: str
    state: str | None
    updated_at: float
    unseen: bool
    for_participant: str
    subject: str | None = None
    # Who wrote the title (the thread's originator; the sender of a contact
    # request; whoever sent an invite), so it can be quoted with an author.
    author: str | None = None
    source: dict[str, str | None] | None = None
    source_recorded: bool = False
    version: int | None = None

    @property
    def source_basis(self) -> str | None:
        if self.source is None:
            return None
        return "recorded" if self.source_recorded else "current_directory"


@dataclass(frozen=True, slots=True)
class SearchResult:
    thread_id: str
    scope: str
    title: str
    kind: str
    state: str
    snippet: str


def parse_audience(raw: str) -> tuple[Literal["everyone", "capability", "participant"], str]:
    from data_olympus.agora.identity import valid_name

    if raw == "everyone":
        return "everyone", ""
    kind, sep, value = (raw or "").partition(":")
    if sep and kind == "capability" and TAG_PATTERN.fullmatch(value):
        return "capability", value
    if sep and kind == "participant" and valid_name(value):
        return "participant", value
    raise AgoraError("invalid", "audience must be everyone, capability:<tag> or "
                     "participant:<name>")


def _tickets(tickets: Sequence[TicketRef | dict[str, Any]]) -> tuple[TicketRef, ...]:
    if len(tickets) > MAX_TICKETS:
        raise AgoraError("invalid", f"at most {MAX_TICKETS} tickets")
    out = []
    for t in tickets:
        data = (t if isinstance(t, dict) else
                {"system": t.system, "key": t.key, "url": t.url, "title": t.title})
        system = str(data.get("system", ""))
        if system not in TICKET_SYSTEMS:
            raise AgoraError("invalid", f"ticket system must be one of "
                             f"{', '.join(TICKET_SYSTEMS)}")
        key = str(data.get("key", "")).strip()
        if not TICKET_KEY_PATTERN.fullmatch(key):
            raise AgoraError("invalid", "a ticket key is an id such as PROJ-123 or "
                             "owner/repo#45, without spaces")
        url = str(data.get("url", "")).strip()
        if url and not URL_PATTERN.fullmatch(url):
            raise AgoraError("invalid", "a ticket url must be an http(s) URL without "
                             "spaces")
        out.append(TicketRef(
            system,  # type: ignore[arg-type]
            short_text(key, field="ticket key", max_chars=100, required=True),
            short_text(url, field="ticket url", max_chars=REF_MAX_CHARS),
            short_text(str(data.get("title", "")), field="ticket title",
                       max_chars=SHORT_TEXT_MAX_CHARS),
        ))
    return tuple(out)


def _refs(refs: Sequence[str]) -> tuple[str, ...]:
    if isinstance(refs, str) or len(refs) > MAX_REFS:
        raise AgoraError("invalid", f"refs must be a list of at most {MAX_REFS}")
    out = []
    for raw in refs:
        ref = str(raw).strip()
        if not REF_PATTERN.fullmatch(ref):
            raise AgoraError("invalid", "a ref is a KB id, ticket ref, repo-relative "
                             "path or URL, without spaces")
        out.append(short_text(ref, field="ref", max_chars=REF_MAX_CHARS, required=True))
    return tuple(out)


class ThreadService:
    def __init__(self, ctx: AgoraContext, access: Access, core: AgoraService,
                 decisions: Any = None, highlights: Any = None, *,
                 handovers: HandoverService) -> None:
        self.handovers = handovers
        self.ctx = ctx
        self.access = access
        self.core = core
        self.decisions = decisions
        self.highlights = highlights

    # --- helpers ------------------------------------------------------------
    def _body(self, text: str, *, required: bool, field: str = "body") -> str:
        return validate_text(text, field=field,
                             max_bytes=self.ctx.settings.max_body_bytes, required=required)

    def load(self, actor: Participant, thread_id: str) -> Thread:
        """The thread, after any due timeout, if ``actor`` may read it."""
        thread = self.ctx.store.get_thread(thread_id) if isinstance(thread_id, str) else None
        if thread is None:
            raise AgoraError("not_found", "no such thread")
        if self.decisions is not None:
            thread = self.decisions.apply_timeout(thread)
        self.access.require(self.access.can_read_thread(actor, thread),
                            "you cannot read this thread")
        return thread

    def _message(self, actor: Participant | None, thread_id: str, body: str,
                 refs: tuple[str, ...] = ()) -> Message:
        return Message(new_id("msg"), thread_id, actor.name if actor else "system",
                       actor.via if actor else "", body, refs, self.ctx.clock())

    def _commit(self, actor: Participant | None, before: Thread, after: Thread, *,
                message: Message | None = None, action: str | None = None,
                headline: str | None = None) -> Thread:
        """Store a thread change with its event message (and, from Task 9, its
        headline) as one unit."""
        event = EventSpec("thread_state", actor.name if actor else "system",
                          addressed=self._recipients(before))
        if self.highlights is not None:
            result: Thread = self.highlights.commit_thread_event(
                actor, before, after, message=message, action=action, headline=headline,
                event=event)
            return result
        res = self.ctx.store.commit_event(thread=after, expected_version=before.version,
                                          message=message, event=event)
        if not res.ok or res.thread is None:
            raise AgoraError("conflict", "the thread changed meanwhile; read it again "
                             "and retry")
        return res.thread

    @staticmethod
    def _recipients(thread: Thread) -> tuple[str, ...]:
        if thread.audience_type == "participant":
            return thread.originator, thread.audience_value
        return (thread.originator,)

    def _addressed_to(self, thread: Thread, name: str, skills: Iterable[str]) -> bool:
        if thread.audience_type == "participant":
            return thread.audience_value == name
        if thread.audience_type == "capability":
            return thread.audience_value in set(skills)
        return False

    def _skills(self, name: str) -> tuple[str, ...]:
        profile = self.ctx.store.get_profile(name)
        return profile.skills if profile else ()

    def _visible(self, actor: Participant, limit: int, **query: Any) -> builtins.list[Thread]:
        """Threads matching ``query`` that ``actor`` may read, newest first;
        visibility is applied before the limit."""
        fetch = max(_FETCH, limit * 4)
        while True:
            rows = self.ctx.store.list_threads(
                limit=fetch, direct_for=self.access.direct_for(actor), **query)
            visible = [t for t in rows if self.access.can_read_thread(actor, t)]
            if len(visible) >= limit or len(rows) < fetch or fetch >= _FETCH_CAP:
                return visible[:limit]
            fetch = min(fetch * 4, _FETCH_CAP)

    # --- posting ----------------------------------------------------------
    @audited
    def post(
        self, actor: Participant, *, scope: str, audience: str, kind: str, title: str,
        body: str = "", refs: Sequence[str] = (),
        tickets: Sequence[TicketRef | dict[str, Any]] = (),
        decision: DecisionInput | None = None, handover: HandoverInput | None = None,
        topics: Sequence[str] = (), session: str | None = None,
    ) -> Thread:
        if session is not None:
            self.handovers.sessions.require(actor, session)
        if kind not in THREAD_KINDS:
            raise AgoraError("invalid", f"kind must be one of {', '.join(THREAD_KINDS)}")
        audience_type, audience_value = parse_audience(audience)
        clean_title = short_text(title, field="title", max_chars=TITLE_MAX_CHARS,
                                 required=True)
        text = self._body(body, required=kind in ("discussion", "question"))
        clean_refs = _refs(refs)
        clean_tickets = _tickets(tickets)
        clean_topics = self._topics(topics)
        record = self.access.resolve_scope(actor, scope, claim=True, posting=True)
        self.access.require(self.access.can_read_scope(actor, record),
                            "you cannot post in this scope")
        recipient = None
        if audience_type == "participant":
            recipient = self.ctx.participant_for(audience_value)
            if recipient is None:
                raise AgoraError("not_found", f"no participant {audience_value!r}")
            if not self.core.contact_ok(actor, audience_value):
                raise AgoraError("contact_required",
                                 f"{audience_value} has not accepted you as a contact; "
                                 "send a contact request first")
            # An accepted contact grants no project membership. Check the
            # linked person's opt-out and the recipient's current access.
            if (not self.access.can_read_scope(recipient, record)
                    or self.ctx.store.preferences(recipient.accountable).get("") == "off"
                    or (kind in ("question", "handover")
                        and not self.ctx.can_post(recipient.name))):
                raise AgoraError("forbidden", "The recipient is unavailable for this request.")
        now = self.ctx.clock()
        payload: dict[str, Any] = {}
        timeout_at: float | None = None
        state = "open"
        if kind == "handover":
            if handover is None:
                raise AgoraError("invalid", "a hand-over needs its summary")
            if audience_type == "everyone" and record.tier not in ("T3", "T4"):
                raise AgoraError("invalid", "the open pool needs a project or component")
            from data_olympus.agora.workspaces import task

            payload = self._handover_payload(handover, now)
            peer = audience_value if audience_type == "participant" else ""
            if handover.intent or handover.revisions:
                payload["workspace"] = task(self.ctx, actor, scope, peer, handover.intent,
                                            handover.revisions or {})
            state = "offered"
        elif kind == "decision":
            if self.decisions is None or decision is None:
                raise AgoraError("invalid", "a decision request needs its question")
            payload, timeout_at = self.decisions.build_payload(actor, decision, now)
            if decision.approver is None:
                decider = self.ctx.participant_for(actor.accountable)
                if decider is None or not self.access.can_read_scope(decider, record):
                    raise AgoraError("forbidden", "The default decider is unavailable.")
                if recipient and not self.core.contact_ok(decider, recipient.name):
                    raise AgoraError("contact_required",
                                     "The recipient must accept the default decider as a contact.")
            if decision.approver is not None:
                target = self.ctx.participant_for(audience_value)
                if (audience_type != "participant" or audience_value != decision.approver
                        or not target or target.kind != "person"
                        or not self.ctx.can_post(audience_value)):
                    raise AgoraError("invalid", "Address the decision to an available person.")
                if not decision.options:
                    raise AgoraError("invalid", "Provide options for the approver.")
                payload.update(approver=decision.approver, close_policy="approver")
        payload["_source"] = actor.source
        if recipient is not None:
            self.access.require(bool(self.access.direct_for(actor)), "Reconnect before posting.")
            payload["_recipient"] = recipient.source
        thread = Thread(
            id=new_id("th"), scope=record.id, audience_type=audience_type,
            audience_value=audience_value, kind=kind,  # type: ignore[arg-type]
            title=clean_title, originator=actor.name, state=state,
            tickets=clean_tickets, payload=payload, created_at=now, updated_at=now,
            timeout_at=timeout_at, topics=clean_topics,
        )
        first = Message(new_id("msg"), thread.id, actor.name, actor.via, text,
                        clean_refs, now, session) if text else None
        if session and not first:
            first = self._message(actor, thread.id, thread.title)
            first = replace(first, session=session)
        addressed = (audience_value,) if audience_type == "participant" else ()
        event = EventSpec("thread_opened", actor.name, addressed=addressed)
        if self.highlights is not None:
            thread = self.highlights.commit_new_thread(actor, thread, first, event=event)
        else:
            self.ctx.store.create_thread(thread, first, event=event)
        self.ctx.store.mark_seen(actor.name, thread.id, self.ctx.clock())
        self.ctx.record("thread.post", actor, thread=thread.id, scope=record.id,
                        kind=kind, audience=audience, **body_fields(text))
        return thread

    def _topics(self, topics: Sequence[str]) -> tuple[str, ...]:
        from data_olympus.agora.service import validate_tags

        return validate_tags(topics, field="topics", limit=5)

    def _handover_payload(self, h: HandoverInput, now: float) -> dict[str, Any]:
        def part(value: str, name: str, required: bool = False) -> str:
            return self._body(value, required=required, field=name)

        return {
            "summary": part(h.summary, "summary", required=True),
            "done": part(h.done, "done"),
            "left": part(h.left, "left"),
            "verify": part(h.verify, "verify"),
            "repo": short_text(h.repo, field="repo", max_chars=REF_MAX_CHARS),
            "branch": short_text(h.branch, field="branch", max_chars=SHORT_TEXT_MAX_CHARS),
            "offered_at": now,
            "pending_claim": None,
            "claimed_at": None,
            "approved_by": None,
            "approved_auto": False,
            "started_at": None,
            "last_progress_at": None,
            "finished_at": None,
            "checkpoint": None,
            "pending_takeover": None,
            "previous_holders": [],
            "declined_by": [],
        }

    @audited
    def reply(self, actor: Participant, thread_id: str, body: str,
              refs: Sequence[str] = (), *, session: str | None = None,
              answer: bool = False) -> Message:
        if session is not None:
            self.handovers.sessions.require(actor, session)
        text = self._body(body, required=True)
        clean_refs = _refs(refs)
        thread = self.load(actor, thread_id)
        if thread.state in ("closed", "withdrawn"):
            raise AgoraError("conflict", f"the thread is {thread.state}")
        self.access.require_direct_write(actor, thread)
        msg = Message(new_id("msg"), thread.id, actor.name, actor.via, text, clean_refs,
                      self.ctx.clock(), session)
        if answer:
            self.access.require(thread.kind == "question" and actor.kind == "person"
                                and thread.audience_type == "participant"
                                and actor.name == thread.audience_value,
                                "Only the addressed person can submit this answer.")
            if thread.state != "open":
                raise AgoraError("conflict", "This question is no longer open.")
            after = replace(thread, state="answered", updated_at=msg.created_at)
            self._commit(actor, thread, after,
                         message=msg, action="answered", headline=f"Answered by {actor.name}")
            self.ctx.record("thread.answer", actor, thread=thread.id, message=msg.id,
                            **body_fields(text))
            return msg
        # The state is checked again inside the write, so a reply racing a
        # close or a withdrawal is refused rather than stored after it.
        if not self.ctx.store.add_message(
                msg, refuse_states=("closed", "withdrawn", "archived"),
                event=EventSpec("message", actor.name, addressed=self._recipients(thread))):
            raise AgoraError("conflict", "the thread was closed meanwhile")
        # A reply can come from an earlier window or race another reply.
        # Only advance an already up-to-date marker past our own message.
        seen = self.ctx.store.seen_map(actor.name, [thread.id])
        activity = max(thread.updated_at, self.handovers.pending_status(actor, thread) or 0.0)
        if seen.get(thread.id, 0.0) >= activity:
            self.ctx.store.mark_seen(actor.name, thread.id, msg.created_at)
        self.ctx.record("thread.reply", actor, thread=thread.id, message=msg.id,
                        **body_fields(text))
        return msg

    def _can_manage(self, actor: Participant, thread: Thread) -> bool:
        """The originator, the originator's owner, or the project owner."""
        if actor.name == thread.originator:
            return True
        rec = self.ctx.known(thread.originator)
        if rec is not None and rec.owner == actor.name:
            return True
        from data_olympus.agora.access import project_of

        project = project_of(thread.scope)
        if project is not None:
            return self.access.is_project_owner(actor, project)
        return actor.admin

    def _outcome(self, outcome: str, *, required: bool) -> str:
        return short_text(outcome, field="outcome", max_chars=TITLE_MAX_CHARS,
                          required=required)

    @audited
    def set_state(self, actor: Participant, thread_id: str,
                  state: Literal["answered", "closed"], outcome: str = "") -> Thread:
        if state not in ("answered", "closed"):
            raise AgoraError("invalid", "state must be answered or closed")
        line = self._outcome(outcome, required=self.highlights is not None)
        thread = self.load(actor, thread_id)
        self.access.require_direct_write(actor, thread)
        if thread.kind == "decision":
            raise AgoraError("invalid", "Use agora_withdraw to cancel your decision request "
                             "or agora_decide to record a choice.")
        if thread.kind not in ("discussion", "question"):
            raise AgoraError("invalid", "only discussions and questions change state here")
        if thread.kind == "discussion" and state == "answered":
            raise AgoraError("invalid", "a discussion is closed, not answered")
        self.access.require(self._can_manage(actor, thread),
                            "only the originator, its owner or the project owner may "
                            "change the state")
        allowed = {"answered": ("open",), "closed": ("open", "answered")}[state]
        if thread.state not in allowed:
            raise AgoraError("conflict", f"the thread is {thread.state}")
        after = replace(thread, state=state, updated_at=self.ctx.clock())
        msg = self._message(actor, thread.id, line) if line else None
        result = self._commit(actor, thread, after, message=msg, action=state,
                              headline=line)
        self.ctx.record("thread.state", actor, thread=thread.id, state=state)
        return result

    def handover_respond(
        self, actor: Participant, thread_id: str, action: str, note: str = "",
        outcome: str = "", *, session: str | None = None,
        checkpoint: CheckpointInput | None = None, to_session: str | None = None,
    ) -> Thread:
        return self.handovers.respond(actor, thread_id, action, note=note, outcome=outcome,
                                      session=session, checkpoint=checkpoint,
                                      to_session=to_session)

    # --- reading ------------------------------------------------------------
    def get(self, actor: Participant, thread_id: str, *, around: str | None = None,
            before: int = 10, after: int = 10, mark_seen: bool = True) -> ThreadView:
        read_at = self.ctx.clock()
        thread = self.load(actor, thread_id)
        store = self.ctx.store
        older = newer = None
        if around is not None:
            before, after = max(0, min(int(before), 100)), max(0, min(int(after), 100))
            messages = store.list_messages_around(
                thread.id, around, before=before + 1, after=after + 1)
            if not messages:
                raise AgoraError("not_found", "no such message in this thread")
            anchor = next(i for i, m in enumerate(messages) if m.id == around)
            if len(messages) - anchor - 1 > after:
                newer = messages.pop().id
            if anchor > before:
                older = messages.pop(0).id
        else:
            messages = store.list_messages(thread.id, limit=MAX_MESSAGES + 1, latest=True)
            if len(messages) > MAX_MESSAGES:
                older = messages.pop(0).id
        votes = store.list_votes(thread.id)
        if mark_seen and newer is None:
            store.mark_seen(actor.name, thread.id, read_at)
        return ThreadView(thread, messages, votes, older, newer)

    def list(self, actor: Participant, *, scope: str, kinds: Sequence[str] | None = None,
             states: Sequence[str] | None = None, limit: int = 50,
             open_work: bool = False) -> builtins.list[Thread]:
        if self.decisions is not None and (not kinds or "decision" in kinds):
            self.decisions.expire_due()
        if open_work:
            self.handovers.run_timers()
            kinds, states = ("handover",), ("offered",)
        record = self.access.resolve_scope(actor, scope, claim=False)
        self.access.require(self.access.can_read_scope(actor, record),
                            "you cannot read this scope")
        limit = max(1, min(int(limit), 200))
        return self._visible(actor, limit, scopes={record.id},
                             kinds=set(kinds) if kinds else None,
                             states=set(states) if states else None)

    def search(self, actor: Participant, query: str, *, scope: str | None = None,
               limit: int = 20) -> builtins.list[SearchResult]:
        q = fts_query(query)
        limit = max(1, min(int(limit), 100))
        if scope is not None:
            record = self.access.resolve_scope(actor, scope, claim=False)
            self.access.require(self.access.can_read_scope(actor, record),
                                "you cannot read this scope")
            scopes = {record.id}
        else:
            scopes = {s.id for s in self.core.scopes(actor)}
        out: builtins.list[SearchResult] = []
        for thread_id, snippet in self.ctx.store.search(
                q, scopes=scopes, limit=limit, direct_for=self.access.direct_for(actor)):
            thread = self.ctx.store.get_thread(thread_id)
            if thread is None or not self.access.can_read_thread(actor, thread):
                continue
            out.append(SearchResult(thread.id, thread.scope, thread.title, thread.kind,
                                    thread.state, snippet))
            if len(out) >= limit:
                break
        return out

    @audited
    def mark_seen(self, actor: Participant, thread_ids: Sequence[str], *,
                  expected_version: int | None = None) -> int:
        if expected_version is not None and len(thread_ids) != 1:
            raise AgoraError("invalid", "expected_version applies to a single thread")
        count = 0
        for tid in list(thread_ids)[:200]:
            thread = self.ctx.store.get_thread(tid) if isinstance(tid, str) else None
            if thread is None or not self.access.can_read_thread(actor, thread):
                continue
            if expected_version is not None and thread.version != expected_version:
                raise AgoraError("conflict", "This thread changed. Read the latest messages.")
            self.ctx.store.mark_seen(actor.name, thread.id, self.ctx.clock())
            count += 1
        return count

    # --- inbox --------------------------------------------------------------
    def inbox(self, actor: Participant, *, limit: int = 50) -> builtins.list[InboxItem]:
        return self.inbox_page(actor, limit=limit)[0]

    def invitations(self, actor: Participant, *,
                    scope: str | None = None) -> builtins.list[InboxItem]:
        """Invitations need no subscription or existing project membership."""
        self.access.require_active(actor)
        items = [InboxItem("membership_invite", None, None, m.project,
                           f"invitation to {m.project}", m.state, m.updated_at, True,
                           actor.name, subject=m.project, author=m.invited_by,
                           source=self.ctx.source(m.invited_by or ""))
                 for m in self.ctx.store.list_memberships(participant=actor.name)
                 if m.state == "invited" and (scope is None or m.project == scope)]
        return sorted(items, key=lambda i: (-i.updated_at, i.subject or ""))

    def inbox_page(self, actor: Participant, *, limit: int = 50, offset: int = 0,
                   scope: str | None = None,
                   invitations_only: bool = False) -> tuple[builtins.list[InboxItem], bool]:
        """Report both page overflow and scan bounds. Offsets refer to a live view."""
        self.access.require_active(actor)
        if offset < 0:
            raise AgoraError("invalid", "offset must be non-negative")
        limit = max(1, min(int(limit), 200))
        end = offset + limit
        if invitations_only:
            if scope is not None:
                parse_scope(scope)
            invites = self.invitations(actor, scope=scope)
            return invites[offset:end], len(invites) > end
        if scope is not None:
            record = self.access.resolve_scope(actor, scope, claim=False)
            self.access.require(self.access.can_read_scope(actor, record),
                                "you cannot read this scope")
        self.handovers.run_timers()
        with self.ctx.store.read_batch():
            return self._collect_inbox(actor, offset, end, scope)

    def _inbox_participants(self, actor: Participant) -> Iterable[Participant]:
        names = [actor.name]
        if actor.kind == "person":
            names += [n for n in self.ctx.agents_of(actor.name) if n != actor.name]
        for name in names:
            who = actor if name == actor.name else self.ctx.participant_for(name)
            if who is None or self.access.excluded(who):
                continue
            yield who

    def _followed(self, who: Participant, readable: set[str], subs: set[str]) -> set[str]:
        from data_olympus.agora.workspaces import followed as chosen_scopes

        selected = chosen_scopes(self.ctx, who, readable)
        if selected is None:
            selected = self.core.implicit_scopes(who.name, within=readable)
        return (selected | subs) & readable

    def _actions(
        self, actor: Participant, who: Participant, t: Thread,
        skills: tuple[str, ...], followed: set[str] | None = None,
    ) -> Iterable[tuple[str, str, float]]:
        """Classify one readable thread for inbox pages and read-only event delivery."""
        name = who.name
        addressed = self._addressed_to(t, name, skills)
        if t.kind == "handover":
            for reason, at in self.handovers.inbox_reasons(who, t):
                yield reason, name, at
            if (t.state == "offered" and addressed and t.originator != name
                    and name not in (t.payload.get("declined_by") or [])):
                yield "handover_offered", name, t.updated_at
        elif t.kind == "question" and t.state == "open" and addressed and t.originator != name:
            yield "question_to_you", name, t.updated_at
        elif t.kind == "decision" and self.decisions is not None:
            person = actor.name if actor.kind == "person" else None
            for _, reason, target in self.decisions.inbox_reasons({name}, person, [t]):
                if reason == "decision_vote_requested":
                    # An agent's vote request never goes to the owner. A broadcast
                    # only requests votes in scopes the voter actually follows.
                    if name != actor.name:
                        continue
                    if not addressed:
                        if t.audience_type != "everyone":
                            continue
                        if followed is None:
                            subs = {s.scope for s in self.ctx.store.list_subscriptions(name)}
                            followed = self._followed(who, {t.scope}, subs)
                        if t.scope not in followed:
                            continue
                if target in (name, person):
                    yield reason, target, t.updated_at

    def actionable(self, actor: Participant, event: Event, thread: Thread | None) -> bool:
        """Check one visible event against current work without sweeping timers or paging."""
        store = self.ctx.store
        if thread is None:
            if not event.private or event.scope:
                return False
            if event.type == "membership" and actor.name in event.addressed:
                # Private invitations deliberately omit their project from the event.
                return any(m.state == "invited" and m.invited_by == event.actor
                           and m.updated_at == event.created_at
                           for m in store.list_memberships(participant=actor.name))
            if event.type == "contact":
                for who in self._inbox_participants(actor):
                    if who.name in event.addressed and who.name != event.actor:
                        c = store.get_contact(who.name, event.actor)
                        if c and c.state == "requested" and c.updated_at == event.created_at:
                            return True
            return False
        if (thread.kind not in _ACTIONABLE_KINDS or thread.state not in _ACTIONABLE_STATES
                or not self.access.current_parties(thread)):
            return False
        if thread.timeout_at is not None and thread.timeout_at <= self.ctx.clock():
            if thread.state == "claim_pending":
                return False
            if thread.kind == "decision" and thread.state == "open":
                thread = replace(thread, state="unresolved_advisory")
        for who in self._inbox_participants(actor):
            if not self.access.can_read_thread(who, thread):
                continue
            if any(self._actions(actor, who, thread, self._skills(who.name))):
                return True
        return False

    def _collect_inbox(self, actor: Participant, offset: int,
                       end: int, scope: str | None) -> tuple[builtins.list[InboxItem], bool]:
        # One item per (thread or subject, participant, reason): a thread can
        # need a person for two reasons (decide it, review an agent's vote).
        found: dict[tuple[str, str, str], InboxItem] = {}
        person = actor.name if actor.kind == "person" else None
        truncated = False
        for who in self._inbox_participants(actor):
            part, cut = self._inbox_for(actor, who, person, scope)
            truncated = truncated or cut
            for item in part:
                key = (item.thread_id or str(item.subject), item.for_participant,
                       item.reason)
                found.setdefault(key, item)
        acted = {(i.thread_id, i.for_participant) for i in found.values()
                 if i.reason in _ACTION_REASONS and i.thread_id is not None}
        items = [i for i in found.values()
                 if i.reason != "activity" or (i.thread_id, i.for_participant) not in acted]
        items.extend(self.invitations(actor, scope=scope))
        items.sort(key=lambda i: (INBOX_PRIORITY.index(i.reason), -i.updated_at,
                                  i.thread_id or i.subject or "", i.for_participant))
        return items[offset:end], truncated or len(items) > end

    def _inbox_for(self, actor: Participant, who: Participant,
                   person: str | None, scope: str | None) -> tuple[builtins.list[InboxItem], bool]:
        store = self.ctx.store
        name = who.name
        skills = self._skills(name)
        threads: dict[str, Thread] = {}
        direct_for = self.access.direct_for(actor)
        subs = {s.scope: s for s in store.list_subscriptions(name)}
        # Only scopes both the participant and the reader can read right now:
        # a subscription to a scope whose access was revoked, or traffic in
        # it, can never crowd readable work out of the inbox.
        readable = {s.id for s in self.core.scopes(who)}
        if who.name != actor.name:
            readable &= {s.id for s in self.core.scopes(actor)}
        if scope is not None:
            readable &= {scope}
        followed = self._followed(who, readable, set(subs))
        addressed_queries: builtins.list[dict[str, Any]] = [
            {"audiences": {("participant", name)}}]
        if skills:
            addressed_queries.append({"audiences": {("capability", s) for s in skills}})
        # Action items: only kinds and states that can still need someone, read
        # page by page up to the action scan limit, before the newest-first
        # activity window, so routine traffic cannot hide outstanding work.
        action_queries: builtins.list[dict[str, Any]] = [
            {**q, "kinds": _ACTIONABLE_KINDS, "states": _ACTIONABLE_STATES}
            for q in addressed_queries]
        action_queries.append({"originators": {name}, "kinds": {"decision"},
                               "states": _DECISION_OPEN_STATES})
        action_queries.append({"kinds": {"handover"}, "states": {"claim_pending", "in_progress"}})
        if person is not None and who.owner == person:
            # Reviewing one's agent is actionable even on an unfollowed stack.
            action_queries.append({"tentative_voter": name, "kinds": {"decision"},
                                   "states": {"open"}})
        activity_queries: builtins.list[dict[str, Any]] = [
            *addressed_queries, {"originators": {name}}]
        if followed:
            action_queries.append({"scopes": followed, "audiences": {("everyone", "")},
                                   "kinds": {"decision"}, "states": {"open"}})
            activity_queries.append({"scopes": followed,
                                     "audiences": {("everyone", "")}})
        if not readable:
            action_queries, activity_queries = [], []
        truncated = False
        for q in action_queries:
            query = {"scopes": readable, **q}  # a query's own scopes are readable
            cursor: tuple[float, str] | None = None
            read = 0
            while True:
                page = store.list_threads(direct_for=direct_for, limit=_PAGE,
                                          before=cursor, **query)
                for t in page:
                    threads.setdefault(t.id, t)
                read += len(page)
                if len(page) < _PAGE:
                    break
                if read >= _ACTION_SCAN_CAP:
                    truncated = True
                    break
                cursor = (page[-1].updated_at, page[-1].id)
        for q in activity_queries:
            query = {"scopes": readable, **q}
            # A row just beyond the activity window may already be included
            # as an action. Probe one more before signalling possible omissions.
            recent = store.list_threads(limit=_FETCH + 2, direct_for=direct_for, **query)
            if len(recent) > _FETCH + 1 or any(t.id not in threads for t in recent[_FETCH:]):
                truncated = True
            for t in recent[:_FETCH]:
                threads.setdefault(t.id, t)
        if name != actor.name:
            # Keep the original scan bounds, but skip general activity that
            # can never create an action for a linked agent or its owner.
            threads = {tid: t for tid, t in threads.items()
                       if t.kind in ("decision", "handover")
                       or (t.kind == "question" and t.state == "open"
                           and self._addressed_to(t, name, skills))}
        if self.decisions is not None:
            threads = {tid: self.decisions.apply_timeout(t) for tid, t in threads.items()}
        visible = [t for t in threads.values()
                   if self.access.can_read_thread(who, t)
                   and self.access.can_read_thread(actor, t)
                   and self.access.current_parties(t)]
        # A linked agent can surface work here, but cannot acknowledge it for its owner.
        seen = store.seen_map(actor.name, [t.id for t in visible])
        out: builtins.list[InboxItem] = []

        def item(t: Thread, reason: str, for_participant: str | None = None,
                 *, at: float | None = None) -> InboxItem:
            updated = t.updated_at if at is None else at
            return InboxItem(reason, t.id, t.kind, t.scope, t.title, t.state, updated,
                             updated > seen.get(t.id, 0.0), for_participant or name,
                             author=t.originator, source=t.source or self.ctx.source(t.originator),
                             source_recorded=t.source is not None, version=t.version)

        action_ids: set[str] = set()
        for t in visible:
            for reason, target, at in self._actions(actor, who, t, skills, followed):
                out.append(item(t, reason, target, at=at))
                action_ids.add(t.id)
        # A person's inbox carries their agents' action items, not their
        # agents' general activity, which the person already sees as their own.
        for t in visible:
            if t.id in action_ids or name != actor.name:
                continue
            if t.kind == "handover" and t.state == "offered" and t.audience_type == "everyone":
                continue
            kinds = subs[t.scope].kinds if t.scope in subs else ()
            if kinds and t.kind not in kinds and t.originator != name:
                continue
            if t.updated_at > seen.get(t.id, 0.0):
                out.append(item(t, "activity"))
        if scope is not None:
            return out, truncated  # Contacts are account-wide.
        for c in store.list_contacts(recipient=name, state="requested"):
            out.append(InboxItem("contact_request", None, None, None,
                                 f"contact request from {c.sender}", c.state,
                                 c.updated_at, True, name, subject=c.sender,
                                 author=c.sender, source=self.ctx.source(c.sender)))
        return out, truncated
