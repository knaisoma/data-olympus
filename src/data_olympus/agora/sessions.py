"""Session ownership, liveness and recovery for agent instances."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast, get_args

from data_olympus.agora.access import project_of
from data_olympus.agora.context import audited
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.models import AgentSession, Autonomy, new_id
from data_olympus.agora.safety import validate_text
from data_olympus.agora.scopes import parse_scope
from data_olympus.agora.service import validate_tags

if TYPE_CHECKING:
    from collections.abc import Sequence

    from data_olympus.agora.access import Access
    from data_olympus.agora.context import AgoraContext
    from data_olympus.agora.lifecycle import HandoverService
    from data_olympus.agora.models import Participant, SessionNotice, Thread

SessionTool = Literal["claude-code", "codex", "opencode", "gemini", "other"]
SESSION_TOOLS = get_args(SessionTool)
HOST_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MAX_SESSIONS_PER_PARTICIPANT = 32


@dataclass(frozen=True, slots=True)
class HeldItem:
    thread: Thread
    checkpoint: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class SessionStart:
    session: AgentSession
    held: list[HeldItem]
    notices: list[SessionNotice]
    notice_receipt: str | None
    more_notices: bool
    pause_required: bool


@dataclass(frozen=True, slots=True)
class NoticeConfirmation:
    acknowledged: bool
    more_notices: bool
    pause_required: bool


class SessionService:
    def __init__(self, ctx: AgoraContext, access: Access) -> None:
        self.ctx = ctx
        self.access = access
        self.handovers: HandoverService | None = None

    def bind(self, handovers: HandoverService) -> None:
        self.handovers = handovers

    @audited
    def start(self, actor: Participant, *, scope: str, tool: str, host: str,
              skills: Sequence[str] = (), autonomy: str | None = None,
              resume: str | None = None, compact: bool = False) -> SessionStart:
        if not parse_scope(scope).project:
            raise AgoraError("invalid", "a session attends a project or component")
        record = self.access.resolve_scope(actor, scope, claim=False)
        self.access.require(self.access.can_read_scope(actor, record), "cannot attend this scope")
        if tool not in SESSION_TOOLS:
            raise AgoraError("invalid", "tool must be one of " + ", ".join(SESSION_TOOLS))
        if not isinstance(host, str) or not HOST_PATTERN.fullmatch(host):
            raise AgoraError("invalid", "invalid session host label")
        validate_text(host, field="host", max_bytes=64, required=True)
        validate_text(tool, field="tool", max_bytes=64, required=True)
        tags = validate_tags(skills, field="skills", limit=20)
        if autonomy is not None and autonomy not in ("notify", "reply", "act"):
            raise AgoraError("invalid", "invalid autonomy")
        self.refresh()
        held: list[HeldItem] = []
        if resume is not None:
            old = self._owned(actor, resume)
            if old.scope != scope:
                raise AgoraError("invalid", "a session attends one scope; end it and start another")
            session = self._renew(actor, old, autonomy)
            if self.handovers and not compact:
                held = [item for item in self.handovers.held_items(session.id)
                        if item.thread.holder == actor.name
                        and project_of(item.thread.scope) == project_of(session.scope)
                        and self.access.can_read_thread(actor, item.thread)
                        and self.access.current_parties(item.thread)]
            self.ctx.record("session.resume", actor, session=session.id, scope=scope)
        else:
            now = self.ctx.clock()
            session = AgentSession(new_id("ses"), actor.name, scope, tool, host, tags,
                                   cast("Autonomy", autonomy or "notify"), "active", now, now)
            self.ctx.store.create_session(session, limit=MAX_SESSIONS_PER_PARTICIPANT)
            self.ctx.record("session.start", actor, session=session.id, scope=scope)
        batch, receipt, more, withheld = self.ctx.store.notice_batch(
            session.id, visible=lambda n: self._visible(actor, session, n))
        pause = more or withheld or (resume is not None and self._blocked_handover(actor, session))
        return SessionStart(session, held, batch, receipt, more, pause)

    def _blocked_handover(self, actor: Participant, session: AgentSession) -> bool:
        # A missing identity or legacy snapshot freezes the direct thread
        # without an archive event. Pause even compact clients without
        # revealing the thread ID or permanently ending a recoverable lease.
        from data_olympus.agora.workspaces import check_holder

        for t in self.ctx.store.list_held(session.id, check_access=True):
            if not self.access.current_parties(t) or not self.access.can_read_thread(actor, t):
                return True
            if t.payload.get("workspace"):
                try:
                    check_holder(self.ctx, t, actor.name, session.id, reporting=True)
                except AgoraError:
                    return True
        return False

    def _owned(self, actor: Participant, session_id: str) -> AgentSession:
        s = self.ctx.store.get_session(session_id)
        if s is None or s.participant != actor.name or s.state == "ended":
            raise AgoraError("not_found", "no such live session")
        return s

    @audited
    def _renew(self, actor: Participant, old: AgentSession,
               autonomy: str | None = None) -> AgentSession:
        self.access.require(self.access.can_read_scope(actor, self.access.scope_record(old.scope)),
                            "cannot attend this scope")
        s = self.ctx.store.heartbeat_session(old.id, actor.name, self.ctx.clock(), autonomy)
        if s is None:
            raise AgoraError("not_found", "no such live session")
        # A previous process may have persisted the heartbeat and stopped
        # before restoring the lease. Reconcile even if already active.
        if self.handovers:
            self.handovers.on_session_back(actor, s)
        return s

    def heartbeat(self, actor: Participant, session_id: str) -> AgentSession:
        self.refresh()
        return self._renew(actor, self._owned(actor, session_id))

    def require(self, actor: Participant, session_id: str) -> AgentSession:
        return self.heartbeat(actor, session_id)

    @audited
    def end(self, actor: Participant, session_id: str) -> AgentSession:
        self.refresh()
        s = self.ctx.store.end_session(session_id, actor.name, self.ctx.clock())
        if s is None:
            raise AgoraError("not_found", "no such live session")
        self.ctx.record("session.end", actor, session=s.id, scope=s.scope)
        return s

    @audited
    def refresh(self) -> list[tuple[AgentSession, str]]:
        settings = self.ctx.settings
        changes = self.ctx.store.refresh_sessions(
            self.ctx.clock(), settings.agora_session_stale_sec, settings.agora_session_expire_sec)
        for s, _ in changes:
            if s.state == "ended":
                self.ctx.record("session.expire", None, session=s.id, scope=s.scope)
        return changes

    @audited
    def acknowledge(self, actor: Participant, session_id: str,
                    receipt: str) -> NoticeConfirmation:
        session = self._owned(actor, session_id)
        # Another page may have arrived without changing the first 100
        # visible rows. Report the backlog from the acknowledgement transaction.
        batch, expected, more, withheld = self.ctx.store.notice_batch(
            session.id, ack=receipt, visible=lambda n: self._visible(actor, session, n))
        accepted = expected is not None and expected == receipt
        pending = more or (bool(batch) and not accepted)
        pause = not accepted or pending or withheld or self._blocked_handover(actor, session)
        return NoticeConfirmation(accepted, pending, pause)

    def notices(self, session_id: str) -> list[SessionNotice]:
        return self.deliver(session_id)[0]

    @audited
    def deliver(self, session_id: str, *, consume: bool = True) -> tuple[list[SessionNotice], bool]:
        session = self.ctx.store.get_session(session_id)
        if session is None:
            return [], False
        actor = self.ctx.participant_for(session.participant)
        if actor is None:
            return [], True
        batch, _, more, withheld = self.ctx.store.notice_batch(
            session.id, consume=consume, visible=lambda n: self._visible(actor, session, n))
        return batch, more or withheld or self._blocked_handover(actor, session)

    def _visible(self, actor: Participant, session: AgentSession, notice: SessionNotice) -> bool:
        thread = self.ctx.store.get_thread(notice.thread_id)
        return (thread is not None
                and not (thread.state == "in_progress" and thread.holding_session == session.id)
                and project_of(thread.scope) == project_of(session.scope)
                and self.access.can_read_thread(actor, thread))
