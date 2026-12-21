"""Agora core service: profiles, scopes, membership, contacts, subscriptions.

Every state change is recorded in Agora's own audit log. Nothing here writes
to the knowledge base.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from data_olympus.agora.access import project_of
from data_olympus.agora.context import audited
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.models import (
    INSTANCE,
    Contact,
    EventSpec,
    Membership,
    Profile,
    Scope,
    Subscription,
)
from data_olympus.agora.safety import validate_text
from data_olympus.agora.scopes import parse_scope, valid_origin

if TYPE_CHECKING:
    from collections.abc import Sequence

    from data_olympus.agora.access import Access
    from data_olympus.agora.context import AgoraContext
    from data_olympus.agora.lifecycle import HandoverService
    from data_olympus.agora.models import AgentSession, Participant

# Free tags on profiles and thread topics.
TAG_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
MAX_SKILLS = 20
DESCRIPTION_MAX_CHARS = 2000
SHORT_TEXT_MAX_CHARS = 200
NOTE_MAX_CHARS = 500
REMOTE_URL_MAX_CHARS = 500
AUTONOMY_LEVELS = ("notify", "reply", "act")
THREAD_KINDS = ("discussion", "question", "decision", "handover")

MembershipAction = Literal[
    "invite", "accept", "decline", "remove", "block", "unblock", "set_role"]
ContactAction = Literal["request", "accept", "revoke"]


def validate_tags(values: Sequence[str], *, field: str, limit: int) -> tuple[str, ...]:
    if isinstance(values, str):
        raise AgoraError("invalid", f"{field} must be a list of tags")
    out: list[str] = []
    for raw in values:
        tag = str(raw).strip().lower()
        if not TAG_PATTERN.fullmatch(tag):
            raise AgoraError("invalid", f"{field} tags must match "
                             f"{TAG_PATTERN.pattern}; got {tag[:40]!r}")
        if tag not in out:
            out.append(tag)
    if len(out) > limit:
        raise AgoraError("invalid", f"at most {limit} {field} allowed")
    return tuple(out)


def short_text(text: str, *, field: str, max_chars: int, required: bool = False) -> str:
    value = validate_text(text, field=field, max_bytes=max_chars * 4, required=required)
    if len(value) > max_chars:
        raise AgoraError("too_large", f"{field} is longer than {max_chars} characters")
    return value


@dataclass(frozen=True, slots=True)
class AuditItem:
    event: str
    actor: str
    timestamp: float
    scope: str
    thread_id: str = ""
    title: str = ""


class AgoraService:
    def __init__(self, ctx: AgoraContext, access: Access, highlights: Any = None) -> None:
        self.ctx = ctx
        self.access = access
        self.highlights = highlights
        self.handovers: HandoverService | None = None

    def bind(self, handovers: HandoverService) -> None:
        self.handovers = handovers

    # --- participants and profiles ----------------------------------------
    def touch(self, actor: Participant) -> None:
        self.access.require_active(actor)
        self.ctx.store.upsert_participant(actor, self.ctx.clock())

    def _known_or_404(self, name: str) -> Any:
        rec = self.ctx.known(name)
        if rec is None:
            raise AgoraError("not_found", f"no participant {name[:64]!r}")
        return rec

    def _autonomy_visible_to(self, actor: Participant, name: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for sub in self.ctx.store.list_subscriptions(name):
            try:
                scope = self.access.scope_record(sub.scope)
            except AgoraError:
                continue
            if self.access.can_read_scope(actor, scope):
                out[sub.scope] = sub.autonomy
        return out

    def profile_get(self, actor: Participant, name: str) -> dict[str, Any]:
        self.access.require_active(actor)
        rec = self._known_or_404(name)
        profile = self.ctx.store.get_profile(name) or Profile(name)
        card = profile.to_agent_card(rec, self._autonomy_visible_to(actor, name))
        if rec.owner and (label := self.ctx.store.agent_label(rec.owner, name)):
            card["x-agora"]["display_name"] = label
        return card

    @audited
    def rename(self, actor: Participant, agent: str, label: str) -> None:
        self.access.require_active(actor)
        record = self.ctx.known(agent)
        self.access.require(actor.kind == "person" and record is not None
                            and record.kind == "agent" and record.owner == actor.name,
                            "Only the owner can name this agent.")
        name = short_text(label.strip(), field="display name", max_chars=48)
        if name and not name.isprintable():
            raise AgoraError("invalid", "Use a single line of printable characters.")
        self.ctx.store.set_agent_label(actor.name, agent, name)
        self.ctx.record("profile.rename", actor, target=agent)

    @audited
    def profile_set(
        self, actor: Participant, *, target: str | None = None,
        description: str | None = None, skills: Sequence[str] | None = None,
        tool: str | None = None, availability: str | None = None,
        auto_approve_claims: bool | None = None,
    ) -> Profile:
        self.access.require_active(actor)
        name = target or actor.name
        rec = self._known_or_404(name)
        self.access.require(name == actor.name or rec.owner == actor.name,
                            "only the participant or its owner may edit a profile")
        current = self.ctx.store.get_profile(name) or Profile(name)
        changes: dict[str, Any] = {}
        if auto_approve_claims is not None:
            self.access.require(actor.kind == "person" and name == actor.name
                                and self.ctx.can_post(actor.name),
                                "only a person can set their own claim approval policy")
            changes["auto_approve_claims"] = auto_approve_claims
        if description is not None:
            changes["description"] = short_text(
                description, field="description", max_chars=DESCRIPTION_MAX_CHARS)
        if skills is not None:
            changes["skills"] = validate_tags(skills, field="skills", limit=MAX_SKILLS)
        if tool is not None:
            changes["tool"] = short_text(tool, field="tool", max_chars=SHORT_TEXT_MAX_CHARS)
        if availability is not None:
            changes["availability"] = short_text(
                availability, field="availability", max_chars=SHORT_TEXT_MAX_CHARS)
        updated = replace(current, **changes, updated_at=self.ctx.clock())
        self.ctx.store.put_profile(updated)
        self.ctx.record("profile.set", actor, target=name, fields=sorted(changes))
        return updated

    # --- scopes -----------------------------------------------------------
    def _candidate_scopes(self, categories: set[str] | None = None) -> list[Scope]:
        stored = {s.id: s for s in self.ctx.store.list_scopes()}
        now = self.ctx.clock()
        if "universal" not in stored:
            stored["universal"] = Scope("universal", "T1", None, None, "", True, now)
        for cat in self.ctx.categories() if categories is None else categories:
            if cat in stored:
                continue
            try:
                ref = parse_scope(cat)
            except AgoraError:
                continue
            stored[cat] = Scope(cat, ref.tier, None, None, "", True, now)
        return [stored[k] for k in sorted(stored)]

    def scopes(self, actor: Participant, *, categories: set[str] | None = None) -> list[Scope]:
        with self.ctx.store.read_batch():
            return self.access.readable_scopes(actor, self._candidate_scopes(categories))

    @audited
    def scope_create(self, actor: Participant, raw: str, *, remote_url: str = "") -> Scope:
        ref = parse_scope(raw)
        self.access.require(actor.kind == "person", "only a person may create a scope")
        if ref.tier == "T1":
            raise AgoraError("invalid", "universal always exists")
        if ref.tier == "T2":
            self.access.require(actor.admin, "only an agora_admin may create a stack scope")
        self.access.require(not self.access.instance_blocked(actor.name),
                            "blocked participants cannot create scopes")
        if self.access.exists(ref.id):
            raise AgoraError("conflict", f"scope {ref.id!r} already exists")
        url = short_text(remote_url, field="remote_url", max_chars=REMOTE_URL_MAX_CHARS)
        if url and not valid_origin(url):
            raise AgoraError("invalid", "Enter an SSH or HTTPS origin without credentials.")
        now = self.ctx.clock()
        store = self.ctx.store
        event = EventSpec("membership", actor.name, addressed=(actor.name,))
        if ref.tier == "T4":
            pid = f"project:{ref.project}"
            if self.access.exists(pid):
                project = self.access.resolve_scope(actor, pid, claim=True)
                self.access.require(self.access.is_project_owner(actor, project.id),
                                    "only the project owner may add a component")
            else:
                created = store.create_owned_scope(
                    Scope(pid, "T3", actor.name, actor.name, "", False, now),
                    Membership(pid, actor.name, "owner", "active", None, now), event=event)
                if not created:
                    raise AgoraError("conflict", f"scope {pid!r} was just created; retry")
                self.access.pin_visibility(pid)
                self.ctx.record("scope.create", actor, scope=pid)
            scope = Scope(ref.id, "T4", None, actor.name, url, False, now)
            if not store.insert_scope(scope):
                raise AgoraError("conflict", f"scope {ref.id!r} already exists")
        elif ref.tier == "T3":
            scope = Scope(ref.id, "T3", actor.name, actor.name, url, False, now)
            if not store.create_owned_scope(
                    scope, Membership(ref.id, actor.name, "owner", "active", None, now),
                    event=event):
                raise AgoraError("conflict", f"scope {ref.id!r} already exists")
        else:
            scope = Scope(ref.id, "T2", None, actor.name, url, False, now)
            if not store.insert_scope(scope):
                raise AgoraError("conflict", f"scope {ref.id!r} already exists")
        if ref.tier == "T3":
            self.access.pin_visibility(ref.id)
        self.ctx.record("scope.create", actor, scope=ref.id)
        return scope

    def directory(self, actor: Participant, raw_scope: str) -> list[dict[str, Any]]:
        scope = self.access.resolve_scope(actor, raw_scope, claim=False)
        self.access.require(self.access.can_read_scope(actor, scope),
                            "you cannot read this scope")
        if self.handovers:
            self.handovers.run_timers()
        sessions: dict[str, list[AgentSession]] = {}
        for session in self.ctx.store.list_sessions(scope=scope.id):
            sessions.setdefault(session.participant, []).append(session)
        out = []
        for name in sorted(self.ctx.all_names()):
            other = self.ctx.participant_for(name)
            if other is None or not self.access.can_read_scope(other, scope):
                continue
            out.append({
                "name": other.name, "kind": other.kind, "owner": other.owner,
                "card": self.profile_get(actor, other.name), "sessions": sessions.get(name, []),
            })
        return out

    def audit_for(self, actor: Participant, *, scope: str = "", who: str = "",
                  since: float | None = None) -> list[AuditItem]:
        """Only return event summaries. Never expose raw audit fields or private threads."""
        readable = {s.id for s in self.scopes(actor)}
        if not readable or (scope and scope not in readable):
            raise AgoraError("forbidden", "Scope unavailable.")
        # Opening a project shares discussions, never another person's audit trail.
        shared = readable
        if self.ctx.settings.auth_on and not actor.admin:
            joined = self.access.effective_projects(actor.name)
            shared = {s for s in readable if not (pid := project_of(s)) or pid in joined}
        rows: list[AuditItem] = []
        for event in self.ctx.audit.iter_filtered(max_scan_events=2000, since=since):
            name = event.get("actor", "")
            action = event.get("event", "")
            if not action.startswith("agora.") or (who and who != name):
                continue
            # Include historical records that predate visibility settings.
            if name != actor.name and action in ("agora.subscribe", "agora.unsubscribe"):
                continue
            project = event.get("project")
            if project and not self.access.is_project_owner(actor, project):
                continue
            area = event.get("scope") or project or ""
            tid = event.get("thread", "")
            title = ""
            if tid:
                thread = self.ctx.store.get_thread(tid)
                if not thread or not self.access.can_read_thread(actor, thread):
                    continue
                area, title = thread.scope, thread.title
            elif not area and name != actor.name:
                continue
            if (scope and area != scope) or (area and area not in readable):
                continue
            if name != actor.name and area and area not in shared:
                continue
            rows.append(AuditItem(action, name, event["ts"], area, tid, title))
            if len(rows) == 100:
                break
        return rows

    # --- membership -------------------------------------------------------
    def _owner_count(self, project: str, *, excluding: str | None = None) -> int:
        return sum(
            1 for m in self.ctx.store.list_memberships(project=project)
            if m.role == "owner" and m.state == "active" and m.participant != excluding
        )

    def _write_membership(self, actor: Participant, m: Membership,
                          verb: str | None, expected: Membership | None) -> None:
        """Store a membership change. Inside the same transaction the store
        refuses it when the row is no longer ``expected`` (the state this
        decision was made on), so a stale accept cannot undo a block, and when
        it would leave the project without an active owner."""
        addressed: tuple[str, ...] = (m.participant,)
        if expected and expected.state == "active" and m.state in ("removed", "blocked"):
            addressed += tuple(self.ctx.agents_of(m.participant))
        event = EventSpec("membership", actor.name, addressed=addressed,
                          private=m.state == "invited" or (
                              verb is None and expected is not None
                              and expected.state == "invited"))
        if verb is not None and self.highlights is not None:
            ok = bool(self.highlights.commit_membership(actor, m, verb,
                                                        expected=expected, event=event))
        else:
            ok = self.ctx.store.update_membership(m, expected=expected, event=event)
        if not ok:
            raise AgoraError("conflict", "the membership changed meanwhile, or the "
                             "change would leave the project without an owner; "
                             "read it again")
        if m.state in ("blocked", "removed"):
            record = self.ctx.known(m.participant)
            owner = record.owner if record else None
            self.ctx.store.clear_open_alerts(
                project="" if m.project == INSTANCE else m.project,
                person=owner or m.participant, agent=m.participant if owner else "",
            )

    @audited
    def membership(
        self, actor: Participant, *, action: MembershipAction, project: str,
        participant: str, role: Literal["owner", "member"] = "member",
    ) -> Membership:
        store = self.ctx.store
        now = self.ctx.clock()
        self.access.require_active(actor)
        if role not in ("owner", "member"):
            raise AgoraError("invalid", "role must be owner or member")
        if project == INSTANCE:
            if action not in ("block", "unblock"):
                raise AgoraError("invalid", "only block and unblock apply instance-wide")
            self.access.require(actor.admin, "only an agora_admin may block instance-wide")
            self._known_or_404(participant)
            state: Literal["blocked", "removed"] = (
                "blocked" if action == "block" else "removed")
            m = Membership(INSTANCE, participant, "member", state, actor.name, now)
            self._write_membership(actor, m, "blocked" if action == "block" else None,
                                   store.get_membership(INSTANCE, participant))
            self.ctx.record(f"membership.{action}", actor, project=INSTANCE,
                            participant=participant)
            return m

        # An administrator agent can invite people without claiming the project.
        # Responding to an invitation or leaving cannot confer ownership.
        claim = action not in ("accept", "decline", "remove")
        scope = self.access.resolve_scope(actor, project, claim=claim)
        if scope.tier != "T3":
            raise AgoraError("invalid", "membership is managed on project scopes")
        pid = scope.id
        rec = self._known_or_404(participant)
        current = store.get_membership(pid, participant)
        is_owner = self.access.is_project_owner(actor, pid)
        acting_for_target = participant == actor.name or rec.owner == actor.name
        result: Membership
        verb: str | None = None

        if action == "invite":
            self.access.require(is_owner, "only a project owner may invite")
            if rec.kind == "agent" and rec.owner:
                raise AgoraError("invalid", "an owned agent inherits its owner's "
                                 "membership; invite the owner instead")
            if role == "owner" and rec.kind != "person":
                raise AgoraError("invalid", "only persons can be owners")
            if current is not None and current.state == "blocked":
                raise AgoraError("conflict", "the participant is blocked; unblock first")
            if current is not None and current.state in ("active", "invited"):
                raise AgoraError("conflict", f"the participant is already {current.state}")
            result = Membership(pid, participant, role, "invited", actor.name, now)
        elif action in ("accept", "decline"):
            self.access.require(acting_for_target,
                                "only the invitee or its owner may answer an invite")
            if current is None or current.state != "invited":
                raise AgoraError("conflict", "there is no pending invite")
            if action == "accept":
                result = replace(current, state="active", updated_at=now)
                verb = "joined"
            else:
                result = replace(current, state="removed", updated_at=now)
        elif action == "remove":
            self.access.require(is_owner or participant == actor.name,
                                "only a project owner may remove others")
            if current is None or current.state not in ("active", "invited"):
                raise AgoraError("conflict", "the participant is not a member")
            if (current.role == "owner" and current.state == "active"
                    and self._owner_count(pid, excluding=participant) == 0):
                raise AgoraError("conflict", "the last owner cannot be removed")
            result = replace(current, state="removed", updated_at=now)
            verb = "removed"
        elif action == "block":
            self.access.require(is_owner, "only a project owner may block")
            if (current is not None and current.role == "owner"
                    and current.state == "active"
                    and self._owner_count(pid, excluding=participant) == 0):
                raise AgoraError("conflict", "the last owner cannot be blocked")
            result = Membership(pid, participant, "member", "blocked", actor.name, now)
            verb = "blocked"
        elif action == "unblock":
            self.access.require(is_owner, "only a project owner may unblock")
            if current is None or current.state != "blocked":
                raise AgoraError("conflict", "the participant is not blocked")
            result = replace(current, state="removed", updated_at=now)
        elif action == "set_role":
            self.access.require(is_owner, "only a project owner may change roles")
            if current is None or current.state != "active":
                raise AgoraError("conflict", "the participant is not an active member")
            if role == "owner" and rec.kind != "person":
                raise AgoraError("invalid", "only persons can be owners")
            if (current.role == "owner" and role == "member"
                    and self._owner_count(pid, excluding=participant) == 0):
                raise AgoraError("conflict", "the last owner cannot be demoted")
            result = replace(current, role=role, updated_at=now)
        else:
            raise AgoraError("invalid", f"unknown membership action {action!r}")

        self._write_membership(actor, result, verb, current)
        self._sync_scope_owner(pid)
        self.ctx.record(f"membership.{action}", actor, project=pid,
                        participant=participant, role=result.role, state=result.state)
        return result

    def _sync_scope_owner(self, pid: str) -> None:
        """Keep the scope's recorded owner pointing at an active owner."""
        scope = self.ctx.store.get_scope(pid)
        if scope is None:
            return
        owners = sorted(
            (m for m in self.ctx.store.list_memberships(project=pid)
             if m.role == "owner" and m.state == "active"),
            key=lambda m: m.updated_at,
        )
        names = [m.participant for m in owners]
        if scope.owner in names or (scope.owner is None and not names):
            return
        self.ctx.store.put_scope(replace(scope, owner=names[0] if names else None))

    # --- contacts -----------------------------------------------------------
    @audited
    def contact(
        self, actor: Participant, *, action: ContactAction, other: str, note: str = "",
        recipient: str | None = None,
    ) -> Contact:
        store = self.ctx.store
        now = self.ctx.clock()
        self.access.require_active(actor)
        self._known_or_404(other)
        peer = self.ctx.participant_for(other)
        self.access.require(peer is not None and not self.access.excluded(peer),
                            "contact unavailable")
        if action == "request":
            if other == actor.name:
                raise AgoraError("invalid", "you cannot contact yourself")
            text = short_text(note, field="note", max_chars=NOTE_MAX_CHARS)
            existing = store.get_contact(other, actor.name)
            if existing is not None and existing.state == "accepted":
                return existing
            c = Contact(other, actor.name, "requested", text, now)
            store.put_contact(c, event=EventSpec(
                "contact", actor.name, addressed=(c.recipient, c.sender), private=True))
            self.ctx.record("contact.request", actor, recipient=other, **(
                {"note_bytes": len(text.encode())} if text else {}))
            return c
        target = recipient or actor.name
        rec = self._known_or_404(target)
        self.access.require(target == actor.name or rec.owner == actor.name,
                            "only the recipient or its owner may answer a contact")
        recipient_actor = self.ctx.participant_for(target)
        self.access.require(recipient_actor is not None
                            and not self.access.excluded(recipient_actor),
                            "recipient unavailable")
        existing = store.get_contact(target, other)
        if action == "accept":
            if existing is None or existing.state != "requested":
                raise AgoraError("conflict", "no pending request for this recipient")
            c = Contact(target, other, "accepted", existing.note, now)
        elif action == "revoke":
            if existing is None:
                raise AgoraError("not_found", "no such contact")
            c = replace(existing, state="revoked", updated_at=now)
        else:
            raise AgoraError("invalid", f"unknown contact action {action!r}")
        store.put_contact(c, event=EventSpec(
                "contact", actor.name, addressed=(c.recipient, c.sender), private=True))
        self.ctx.record(f"contact.{action}", actor, recipient=target, sender=other)
        return c

    def contact_ok(self, sender: Participant, recipient: str) -> bool:
        return self.access.contact_ok(sender, recipient)

    # --- subscriptions ------------------------------------------------------
    @audited
    def subscribe(
        self, actor: Participant, *, scope: str,
        autonomy: Literal["notify", "reply", "act"] = "notify",
        kinds: Sequence[str] = (),
    ) -> Subscription:
        if autonomy not in AUTONOMY_LEVELS:
            raise AgoraError("invalid", "autonomy must be notify, reply or act")
        bad = [k for k in kinds if k not in THREAD_KINDS]
        if bad or isinstance(kinds, str):
            raise AgoraError("invalid", f"kinds must be among {', '.join(THREAD_KINDS)}")
        record = self.access.resolve_scope(actor, scope, claim=False)
        self.access.require(self.access.can_read_scope(actor, record),
                            "you cannot read this scope")
        sub = Subscription(actor.name, record.id, autonomy, tuple(dict.fromkeys(kinds)))
        self.ctx.store.put_subscription(sub, now=self.ctx.clock(), event=EventSpec(
            "subscription", actor.name, addressed=(actor.name,), private=True))
        self.ctx.record("subscribe", actor, scope=record.id, autonomy=autonomy)
        return sub

    @audited
    def unsubscribe(self, actor: Participant, *, scope: str) -> None:
        ref = parse_scope(scope)
        self.ctx.store.delete_subscription(actor.name, ref.id, now=self.ctx.clock(),
            event=EventSpec("subscription", actor.name, addressed=(actor.name,), private=True))
        self.ctx.record("unsubscribe", actor, scope=ref.id)

    def implicit_scopes(self, name: str) -> set[str]:
        """``universal``, plus every project where ``name`` is an effective
        member and that project's components (all of them with auth off)."""
        out = {"universal"}
        candidates = [s.id for s in self._candidate_scopes() if s.tier in ("T3", "T4")]
        if not self.ctx.settings.auth_on:
            return out | set(candidates)
        members = self.access.effective_projects(name).intersection(
            pid for pid in candidates if pid.startswith("project:"))
        out |= members
        for sid in candidates:
            if sid.startswith("component:"):
                project = "project:" + sid.split(":", 1)[1].split("/", 1)[0]
                if project in members:
                    out.add(sid)
        return out
