"""Who may see what in Agora.

Rules (design 6.3):

- universal and stack scopes are open to every participant unless an admin
  has blocked them, or an owned agent's owner, instance-wide;
- restricted project and component scopes are for effective members of the project;
- open projects also admit participants without a membership, subject to blocks;
- an owned agent's access depends only on its owner: it is a member exactly
  when its owner is, and it loses access the moment its owner is removed or
  blocked, in the project or instance-wide. Its own membership grants nothing,
  though blocking the agent itself still cuts it;
- a direct conversation is visible to its two original ends and their original owners;
- with auth off (one trusted local user) membership is not checked.
"""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from data_olympus.agora.context import audited
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.models import (
    INSTANCE,
    EventSpec,
    Membership,
    Participant,
    Scope,
    SessionNotice,
    ThreadWrite,
)
from data_olympus.agora.scopes import ScopeRef, parse_scope

if TYPE_CHECKING:
    from data_olympus.agora.context import AgoraContext
    from data_olympus.agora.models import Thread
    from data_olympus.rate_limit import SlidingWindowLimiter


def check_write_budget(limiter: SlidingWindowLimiter | None, actor: Participant) -> None:
    """One per-participant budget shared by MCP, HTTP and browser writes."""
    if limiter is not None:
        allowed, retry = limiter.admit(remote_addr="agora", agent_identity=actor.name)
        if not allowed:
            raise AgoraError("rate_limited", "too many Agora writes; retry later",
                             retry_after=retry)


def project_of(scope_id: str) -> str | None:
    ref = parse_scope(scope_id)
    return f"project:{ref.project}" if ref.project else None


class Access:
    def __init__(self, ctx: AgoraContext) -> None:
        self.ctx = ctx

    # --- scopes ---------------------------------------------------------------
    def exists(self, scope_id: str) -> bool:
        return (scope_id == "universal" or self.ctx.store.get_scope(scope_id) is not None
                or scope_id in self.ctx.categories())

    @audited
    def _ensure(self, ref: ScopeRef) -> Scope:
        store = self.ctx.store
        scope = store.get_scope(ref.id)
        if scope is not None:
            return scope
        cats = self.ctx.categories()
        if ref.id != "universal" and ref.id not in cats:
            raise AgoraError("not_found", f"no scope {ref.id!r}")
        now = self.ctx.clock()
        if ref.project and ref.component:
            pid = f"project:{ref.project}"
            if store.insert_scope(Scope(pid, "T3", None, None, "", pid in cats, now)):
                self.pin_visibility(pid)
        inserted = store.insert_scope(Scope(ref.id, ref.tier, None, None, "", True, now))
        if inserted and ref.tier == "T3":
            self.pin_visibility(ref.id)
        stored = store.get_scope(ref.id)
        assert stored is not None
        return stored

    @audited
    def resolve_scope(self, actor: Participant, raw: str, *, claim: bool,
                      posting: bool = False) -> Scope:
        """The scope ``raw`` names, seeding a KB scope on first sight.

        An eligible person can claim an unused unowned project. Only admins
        may claim one with history. Posting to an open project never claims it.
        """
        ref = parse_scope(raw)
        scope = self._ensure(ref)
        if (claim and self.ctx.settings.auth_on and actor.kind == "person"
                and ref.project is not None):
            pid = f"project:{ref.project}"
            project = scope if ref.id == pid else self._ensure(parse_scope(pid))
            if project.owner is None:
                visibility = self.ctx.store.policies("visibility", "").get(pid)
                if posting and (visibility == "open" or self.is_effective_member(pid, actor.name)):
                    return scope
                # A restriction must not re-enable first-poster claims on existing history.
                if not actor.admin and self.ctx.store.has_history(pid):
                    raise AgoraError("forbidden", "Project unavailable.")
            if (project.owner is None and not self.instance_blocked(actor.name)
                    and not self._blocked(pid, actor.name)):
                now = self.ctx.clock()
                won = self.ctx.store.claim_project(
                    pid, actor.name,
                    Membership(pid, actor.name, "owner", "active", None, now),
                    event=EventSpec("membership", actor.name, addressed=(actor.name,)),
                )
                if won:
                    self.ctx.record("scope.claim", actor, scope=pid)
                if ref.id == pid:
                    refreshed = self.ctx.store.get_scope(pid)
                    assert refreshed is not None
                    scope = refreshed
        return scope

    # --- membership -------------------------------------------------------
    def _membership(self, project: str, name: str) -> Membership | None:
        return self.ctx.store.get_membership(project, name)

    def _blocked(self, project: str, name: str) -> bool:
        m = self._membership(project, name)
        return m is not None and m.state == "blocked"

    def instance_blocked(self, name: str) -> bool:
        return self._blocked(INSTANCE, name)

    def excluded(self, actor: Participant) -> bool:
        """Check both ends of a linked identity before listing or reading any scope."""
        return self.ctx.settings.auth_on and (
            not self.ctx.eligible(actor.name) or self.instance_blocked(actor.name) or
            bool(actor.owner and self.instance_blocked(actor.owner)))

    def require_active(self, actor: Participant) -> None:
        self.require(not self.excluded(actor), "Agora access is blocked")

    def _membership_holder(self, name: str) -> str | None:
        """Whose active projects count for this participant, subject to local blocks."""
        rec = self.ctx.known(name)
        if rec is None or self.instance_blocked(name):
            return None
        if rec.kind == "agent" and rec.owner:
            owner = rec.owner
            if self.instance_blocked(owner):
                return None
            owner_rec = self.ctx.known(owner)
            if owner_rec is None or owner_rec.kind != "person":
                return None
            return owner
        return name

    def is_effective_member(self, project: str, name: str) -> bool:
        holder = self._membership_holder(name)
        if holder is None or (holder != name and self._blocked(project, name)):
            return False
        m = self._membership(project, holder)
        return m is not None and m.state == "active"

    def pin_visibility(self, project: str) -> None:
        self.ctx.store.set_policy("visibility", "", project, self.ctx.settings.project_visibility)

    def effective_projects(self, name: str) -> set[str]:
        """Bulk counterpart of is_effective_member for one scope listing."""
        holder = self._membership_holder(name)
        if holder is None:
            return set()
        memberships = self.ctx.store.list_memberships
        active = {m.project for m in memberships(participant=holder) if m.state == "active"}
        if holder != name:
            active.difference_update(m.project for m in memberships(participant=name)
                                     if m.state == "blocked")
        return active

    def is_project_owner(self, actor: Participant, project: str) -> bool:
        """An admin, or a person holding an active owner membership."""
        if actor.admin:
            return True
        if actor.kind != "person" or self.instance_blocked(actor.name):
            return False
        m = self._membership(project, actor.name)
        return m is not None and m.state == "active" and m.role == "owner"

    # --- visibility ---------------------------------------------------------
    def readable_scopes(self, actor: Participant, scopes: list[Scope]) -> list[Scope]:
        """Filter a listing in bulk. Thread reads still recheck current access."""
        if self.excluded(actor):
            return []
        if not self.ctx.settings.auth_on or actor.admin:
            return scopes
        holder = self._membership_holder(actor.name)
        if not holder:
            return [s for s in scopes if s.tier in ("T1", "T2")]
        rows = self.ctx.store.list_memberships
        states = {m.project: m.state for m in rows(participant=holder)}
        blocked = {m.project for m in rows(participant=actor.name)
                   if m.state == "blocked"} if holder != actor.name else set()
        visibility = self.ctx.store.policies("visibility", "")
        result = []
        for scope in scopes:
            pid = project_of(scope.id)
            if pid is None or (pid not in blocked and (
                    states.get(pid) == "active" or (
                        states.get(pid) in (None, "invited") and
                        visibility.get(pid, self.ctx.settings.project_visibility) == "open"))):
                result.append(scope)
        return result

    def readable_stored_ids(self, actor: Participant) -> set[str]:
        """Stored scopes for event and headline queries, including universal."""
        with self.ctx.store.read_batch():
            self.scope_record("universal")  # seed before listing on a new store
            return {s.id for s in self.readable_scopes(actor, self.ctx.store.list_scopes())}

    def can_read_scope(self, actor: Participant, scope: Scope) -> bool:
        if self.excluded(actor):
            return False
        if not self.ctx.settings.auth_on or actor.admin or scope.tier in ("T1", "T2"):
            return True
        project = project_of(scope.id)
        holder = self._membership_holder(actor.name)
        if not project or not holder or (
                holder != actor.name and self._blocked(project, actor.name)):
            return False
        member = self._membership(project, holder)
        if member and member.state != "invited":
            return member.state == "active"
        return bool(self.ctx.store.policies("visibility", "").get(
            project, self.ctx.settings.project_visibility) == "open")

    def scope_record(self, scope_id: str) -> Scope:
        scope = self.ctx.store.get_scope(scope_id)
        if scope is None:
            scope = self._ensure(parse_scope(scope_id))
        return scope

    def can_read_thread(self, actor: Participant, thread: Thread) -> bool:
        try:
            scope = self.scope_record(thread.scope)
        except AgoraError:
            return False
        if not self.can_read_scope(actor, scope):
            return False
        if thread.audience_type != "participant":
            return True
        reader = self.direct_for(actor)
        if not reader:
            return False
        for snapshot in (thread.source, thread.payload.get("_recipient")):
            if not isinstance(snapshot, dict):
                continue
            if (snapshot == reader.source
                    or (reader.kind == "person" and reader.name == snapshot.get("person"))):
                return True
        return False

    def current_parties(self, thread: Thread) -> bool:
        if thread.audience_type != "participant":
            return True
        # Older previews did not capture the recipient. Never infer historical
        # ownership from the live directory, even when a name still exists.
        recipient = thread.payload.get("_recipient")
        return bool(thread.state != "archived" and thread.source and recipient
                    and thread.source == self.ctx.source(thread.originator)
                    and recipient == self.ctx.source(thread.audience_value))

    def archive_reassigned(self) -> None:
        """The authenticated registry changes at restart. Never reopen on transfer back."""
        if not self.ctx.settings.auth_on:
            return

        def identity(name: str) -> dict[str, str | None] | None:
            # Temporarily removing a capability does not transfer ownership.
            p = self.ctx.principal_lookup(name)
            return Participant(p.name, p.kind, p.owner, True).source if p else None

        def archive(t: Thread) -> ThreadWrite | None:
            if t.state == "archived":
                return None
            now = self.ctx.clock()
            notices: tuple[SessionNotice, ...] = ()
            if t.state == "in_progress" and t.holding_session:
                notices = (SessionNotice(t.holding_session, t.id, "ended", now),)
            after = replace(t, state="archived", updated_at=now, holding_session=None,
                            payload={**t.payload, "_prior_state": t.state})
            return ThreadWrite(after, None, None, EventSpec("thread_state", "system"), notices)

        for tid, sender, target, source, recipient in self.ctx.store.direct_parties():
            # Missing records alone cannot prove a transfer. They block
            # further writes at access time without altering stored history.
            previous = ((source, identity(sender)), (recipient, identity(target)))
            if not any(old and new and old != new for old, new in previous):
                continue
            # A later failure must not undo an archive already in the durable log.
            with self.ctx.store.audited():
                if self.ctx.store.update_thread_if(tid, archive):
                    self.ctx.record("thread.archive", None, thread=tid)

    def require_current_parties(self, thread: Thread) -> None:
        self.require(self.current_parties(thread),
                     "Ownership changed or is unknown. Start a new thread.")

    def contact_ok(self, sender: Participant, recipient: str) -> bool:
        """True when auth is off, when both answer to the same person, or when
        the recipient has accepted the sender and not revoked it."""
        if not self.ctx.settings.auth_on:
            return True
        rec = self.ctx.known(recipient)
        if rec is None:
            return False
        if sender.accountable == (rec.owner or rec.name):
            return True
        c = self.ctx.store.get_contact(recipient, sender.name)
        return c is not None and c.state == "accepted"

    def require_direct_write(self, actor: Participant, thread: Thread) -> None:
        """In a direct conversation, the originator's side keeps writing only
        while the recipient's contact stands: revoking a contact stops new
        replies, options, recommendations and votes from that side. The
        recipient's side (the addressee or its owner) can always answer.
        Withdrawal and takeover recovery without new text stay available."""
        self.require_current_parties(thread)
        if thread.audience_type != "participant":
            return
        recipient = thread.audience_value
        rec = self.ctx.known(recipient)
        if actor.name == recipient or (rec is not None and rec.owner == actor.name):
            return
        if not self.contact_ok(actor, recipient):
            raise AgoraError("contact_required",
                             f"{recipient} no longer accepts you as a contact")

    def direct_for(self, actor: Participant) -> Participant | tuple[()]:
        """Recheck the reader before applying snapshot visibility in SQL."""
        if self.ctx.settings.auth_on:
            current = self.ctx.participant_for(actor.name)
            if current is None or current.source != actor.source:
                return ()
        return actor

    @staticmethod
    def require(cond: bool, message: str) -> None:
        if not cond:
            raise AgoraError("forbidden", message)
