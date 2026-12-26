"""Visible events in the store's commit order."""
from __future__ import annotations

from typing import TYPE_CHECKING

from data_olympus.agora.errors import AgoraError
from data_olympus.agora.identity import resolve_participant
from data_olympus.principals import CAP_AGORA_READ

if TYPE_CHECKING:
    from collections.abc import Sequence

    from data_olympus.agora.access import Access
    from data_olympus.agora.context import AgoraContext
    from data_olympus.agora.models import Event, Participant

EVENT_TYPES = frozenset({
    "thread_opened", "thread_state", "message", "progress", "claim_requested",
    "claim_approved", "claim_rejected", "claim_cancelled", "claim_lapsed",
    "status_requested", "takeover_requested", "takeover_approved", "takeover_rejected",
    "takeover_escalated", "takeover_cancelled", "handover_moved", "stalled", "decision_timeout",
    "membership",
    "vote", "vote_review", "option", "recommendation", "contact", "subscription",
    "pin", "unpin",
})
EVENT_REASONS = frozenset({
    "holder_back", "takeover_cancelled:holder_back", "claim_cancelled:withdrawn",
    "takeover_cancelled:done", "takeover_cancelled:returned", "takeover_cancelled:offered",
})


class EventService:
    def __init__(self, ctx: AgoraContext, access: Access) -> None:
        self.ctx = ctx
        self.access = access

    def _identities(self, actor: Participant) -> set[str]:
        names = {actor.name}
        if actor.kind == "person":
            names.update(self.ctx.agents_of(actor.name))
        return names

    def _reader(self, actor: Participant) -> Participant | None:
        if self.access.excluded(actor):
            return None
        if not self.ctx.settings.auth_on:
            return actor
        principal = self.ctx.principal_lookup(actor.name)
        if not principal or not principal.authenticated or not principal.has(CAP_AGORA_READ):
            return None
        return resolve_participant(principal, agent_identity="", auth_on=True,
                                   local_person=self.ctx.settings.local_person)

    def addressed(self, actor: Participant, event: Event) -> bool:
        return not self._identities(actor).isdisjoint(event.addressed)

    def visible(self, actor: Participant, event: Event) -> bool:
        """Check again immediately before sending a buffered event."""
        current = self._reader(actor)
        if current is None:
            return False
        actor = current
        if event.private:
            if not self.addressed(actor, event):
                return False
            if not event.scope:
                return self.access.can_read_scope(actor, self.access.scope_record("universal"))
        if event.thread_id:
            thread = self.ctx.store.get_thread(event.thread_id)
            return thread is not None and self.access.can_read_thread(actor, thread)
        try:
            scope = self.access.scope_record(event.scope)
        except AgoraError:
            return False
        return self.access.can_read_scope(actor, scope)

    def list_for(self, actor: Participant, *, after_seq: int = 0, limit: int = 200,
                 scope: str | None = None, types: Sequence[str] = (),
                 needs_me: bool = False) -> list[Event]:
        # Refill after revocations for callers that expect a full visible page.
        with self.ctx.store.read_batch():
            bound = self.ctx.store.max_event_seq()
            out: list[Event] = []
            while len(out) < limit:
                page, scanned = self.stream_page(
                    actor, after_seq=after_seq, limit=limit - len(out),
                    scope=scope, types=types, needs_me=needs_me)
                out.extend(page)
                if scanned is None or scanned >= bound:
                    break
                after_seq = scanned
            return out

    def stream_page(self, actor: Participant, *, after_seq: int, limit: int,
                    scope: str | None, types: Sequence[str],
                    needs_me: bool) -> tuple[list[Event], int | None]:
        """Read at most one page. A full scan advances even if no row survives."""
        with self.ctx.store.read_batch():
            return self._page(actor, after_seq, limit, scope, types, needs_me)

    def _page(self, actor: Participant, after_seq: int, limit: int, scope: str | None,
              types: Sequence[str], needs_me: bool) -> tuple[list[Event], int | None]:
        current = self._reader(actor)
        if current is None:
            return [], None
        actor = current
        if not EVENT_TYPES.issuperset(types):
            raise AgoraError("invalid", "unknown event type")
        if scope is not None:
            record = self.access.resolve_scope(actor, scope, claim=False)
            self.access.require(self.access.can_read_scope(actor, record),
                                "you cannot read this scope")
            scopes = {record.id}
        else:
            scopes = self.access.readable_stored_ids(actor)
            if "universal" in scopes:
                scopes.add("")  # contacts have no scope
        direct_for = self.access.direct_for(actor)
        names = self._identities(actor)
        page = self.ctx.store.list_events(
            after_seq=after_seq, limit=limit, scopes=scopes, types=types or None,
            direct_for=direct_for, private_for=names,
            addressed_to=names if needs_me else None)
        scanned = page[-1].seq if page and len(page) == limit else None
        return [event for event in page if self.visible(actor, event)], scanned
