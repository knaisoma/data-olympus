"""Server-side project settings. Local paths and credentials stay with the client."""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, Any

from data_olympus.agora.access import Access, project_of
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.scopes import SEGMENT_PATTERN, valid_origin
from data_olympus.git_ops import normalize_remote_url

if TYPE_CHECKING:
    from data_olympus.agora.bundle import Agora
    from data_olympus.agora.context import AgoraContext
    from data_olympus.agora.models import Participant, Thread

ACTIONS = {"claim_project", "visibility", "repository", "participation", "routing"}
PERMISSIONS = ("discuss", "review", "implement")
MODES = ("manual", "notify", "join", "reply")
FUTURE = ("ask", "include", "exclude")


def catalogue_id(scopes: set[str], eligible: set[str], revision: str) -> str:
    """Version the choices rendered on the form, including membership eligibility."""
    rows = (("+" if s in eligible else "-") + s for s in sorted(scopes))
    return hashlib.sha256("\n".join([revision, *rows]).encode()).hexdigest()


def inheritable(agora: Agora, actor: Participant, scopes: set[str]) -> set[str]:
    """An unjoined open project needs an individual choice, even for alerts."""
    if not agora.ctx.settings.auth_on:
        return scopes
    members = agora.access.effective_projects(actor.name)
    return {s for s in scopes if not project_of(s) or project_of(s) in members}


def configure(agora: Agora, actor: Participant, data: dict[str, str]) -> None:
    from data_olympus.agora.preferences import disabled

    ctx, access, store = agora.ctx, agora.access, agora.ctx.store
    action = data["action"]
    with store.audited():
        access.require(
            actor.kind == "person" and ctx.can_post(actor.name) and not disabled(agora, actor),
            "Sign in as an active person.",
        )
        if action in ("participation", "routing"):
            agent = data.get("agent", "")
            access.require(
                agent in ctx.agents_of(actor.name) or (agent == "*" and action == "participation"),
                "Choose one of your agents.",
            )
            if action == "participation" or "catalogue" in data:
                categories = ctx.categories(required=True)
                known = {s.id for s in agora.core.scopes(actor, categories=categories)}
                eligible = inheritable(agora, actor, known)
                revision = store.notification_revision(actor.name, actor.name)
                if "catalogue" in data and data["catalogue"] != catalogue_id(
                    known, eligible, revision
                ):
                    raise AgoraError("conflict", "Settings changed. Refresh your selection.")
            value: dict[str, Any] | None = None
            if data.get("reset") != "1":
                if action == "routing":
                    group, permission = data.get("group", ""), data.get("permission", "")
                    if not SEGMENT_PATTERN.fullmatch(group) or permission not in PERMISSIONS:
                        raise AgoraError("invalid", "Choose a group and workspace permission.")
                    value = {"group": group, "permission": permission}
                else:
                    mode, future = data.get("mode", ""), data.get("future", "")
                    if mode not in MODES or future not in FUTURE:
                        raise AgoraError("invalid", "Choose participation and new scope defaults.")
                    selection = data.get("selection", "").strip()
                    if selection == "*":
                        ids = known = eligible
                    else:
                        ids = set(selection.replace(",", " ").split())
                    if not ids <= known:
                        raise AgoraError("invalid", "Choose only accessible scopes.")
                    unjoined = ids - eligible
                    if "alert_picks" in data and set(data["alert_picks"].split()) != unjoined:
                        raise AgoraError("conflict", "Membership changed. Refresh your selection.")
                    value = {
                        "known": sorted(known),
                        "unjoined": sorted(unjoined),
                        "selected": sorted(ids),
                        "mode": mode,
                        "future": future,
                    }
            store.set_policy(action, actor.name, agent, value)
            ctx.record(action, actor, target=agent, reset=value is None)
            return
        scope = data.get("scope" if action == "repository" else "project", "").strip()
        pid = project_of(scope)
        if not pid or (action != "repository" and pid != scope):
            raise AgoraError("invalid", "Choose a project.")
        if action == "claim_project":
            # Never enumerate inaccessible projects to find one that can be claimed.
            try:
                record = access.resolve_scope(actor, pid, claim=True)
            except AgoraError as exc:
                if exc.code != "not_found":
                    raise
                raise AgoraError("forbidden", "Project unavailable.") from None
            access.require(record.owner == actor.name or actor.admin, "Project unavailable.")
            return
        access.require(access.is_project_owner(actor, pid), "Only project owners can configure it.")
        access.resolve_scope(actor, scope, claim=False)
        project = store.get_scope(pid)
        founder = project is not None and project.owner == actor.name
        if action == "visibility":
            mode = data.get("visibility", "")
            if mode not in ("open", "restricted"):
                raise AgoraError("invalid", "Choose open or restricted.")
            if mode == store.policies("visibility", "").get(pid):
                return
            if mode == "open" and (not founder or store.has_history(pid)):
                raise AgoraError("conflict", "Keep private history restricted. Use a new project.")
            if mode == "open" and any(
                project_of(s.id) == pid and s.remote_url and not valid_origin(s.remote_url)
                for s in store.list_scopes()
            ):
                raise AgoraError(
                    "conflict", "Keep legacy repository details private. Use a new project."
                )
            if mode == "restricted":
                store.clear_open_alerts(project=pid)
            store.set_policy("visibility", "", pid, mode)
            ctx.record(action, actor, scope=pid, visibility=mode)
        elif action == "repository":
            alias, remote = data.get("alias", "").strip(), data.get("remote", "").strip()
            if not SEGMENT_PATTERN.fullmatch(alias):
                raise AgoraError("invalid", "Choose a repository ID.")
            repos = store.policies("repositories", scope)
            if data.get("remove") == "1":
                repos.pop(alias, None)
            else:
                if not valid_origin(remote):
                    raise AgoraError("invalid", "Enter an SSH or HTTPS origin without credentials.")
                repos[alias] = remote
                if len(repos) > 16 or len({normalize_remote_url(u) for u in repos.values()}) != len(
                    repos
                ):
                    raise AgoraError("invalid", "Use up to 16 distinct repositories per scope.")
            store.set_policy("repositories", scope, alias, repos.get(alias))
            ctx.record(action, actor, scope=scope, repository=alias, removed=alias not in repos)
        if not founder and action in ("visibility", "repository"):
            # Retain this fact even after removal or a later ownership claim. The audit
            # trail remains, but no repository name, origin or identity is needed here.
            store.set_policy("history", pid, "other_editor", True)


def selection(ctx: AgoraContext, actor: Participant) -> dict[str, Any]:
    if not actor.owner:
        return {}
    policies = ctx.store.policies("participation", actor.accountable)
    policy = dict(policies.get(actor.name, policies.get("*", {})))
    if policy:
        policy.update(
            known=set(policy["known"]),
            selected=set(policy["selected"]),
            unjoined=set(policy.get("unjoined", [])),
        )
    return policy


def preference(policy: dict[str, Any], scope: str) -> str:
    if policy.get("paused"):
        return "manual"
    if scope in policy["selected"]:
        return str(policy["mode"])
    if scope in policy["known"]:
        return "manual"
    return {"include": str(policy["mode"]), "exclude": "manual", "ask": "ask"}[policy["future"]]


def followed(ctx: AgoraContext, actor: Participant, scopes: set[str]) -> set[str] | None:
    policy = selection(ctx, actor)
    if not policy:
        return None
    members = Access(ctx).effective_projects(actor.name) if ctx.settings.auth_on else None
    prefs = ctx.store.preferences(actor.accountable)
    return {
        s
        for s in scopes
        if (
            s in policy["unjoined"]
            or members is None
            or not project_of(s)
            or project_of(s) in members
        )
        and prefs.get(project_of(s) or "__", preference(policy, s)) in ("notify", "join", "reply")
    }


def route(ctx: AgoraContext, name: str) -> dict[str, str]:
    rec = ctx.known(name)
    if not rec or not rec.owner:
        return {}
    return dict(ctx.store.policies("routing", rec.owner).get(name, {}))


def check_route(ctx: AgoraContext, sender: str, receiver: str, intent: str) -> None:
    origin = ctx.known(sender)
    if not origin:
        raise AgoraError("forbidden", "Unknown sender.")
    source = route(ctx, sender)
    if origin.kind == "agent" and (
        not origin.owner
        or not source
        or not source.get("group")
        or PERMISSIONS.index(source["permission"]) < PERMISSIONS.index(intent)
    ):
        raise AgoraError("forbidden", "The sender needs permission for this operation.")
    if not receiver:
        return  # Pool offers check the recipient when a session claims the work.
    target = ctx.known(receiver)
    dest = route(ctx, receiver)
    if (
        not target
        or not dest
        or target.owner != (origin.owner or sender)
        or (origin.kind == "agent" and source["group"] != dest["group"])
    ):
        raise AgoraError("forbidden", "Choose a linked peer in the same delegation group.")
    if PERMISSIONS.index(dest["permission"]) < PERMISSIONS.index(intent):
        raise AgoraError("forbidden", "The owner must enable this workspace operation.")


def task(
    ctx: AgoraContext,
    actor: Participant,
    scope: str,
    recipient: str,
    intent: str,
    revisions: dict[str, str],
) -> dict[str, Any]:
    if intent not in ("review", "implement") or not project_of(scope) or not revisions:
        raise AgoraError("invalid", "Choose a project, operation and pinned revisions.")
    repos = ctx.store.policies("repositories", scope)
    for alias, sha in revisions.items():
        if alias not in repos or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha):
            raise AgoraError("invalid", "Use a registered repository ID and full commit ID.")
    check_route(ctx, actor.name, recipient, intent)
    return {"intent": intent, "revisions": revisions, "origins": {k: repos[k] for k in revisions}}


def check_holder(
    ctx: AgoraContext, thread: Thread, name: str, session: str | None, *, reporting: bool = False
) -> None:
    work = thread.payload.get("workspace", {})
    if not work:
        return
    if thread.source != ctx.source(thread.originator):
        raise AgoraError("forbidden", "The sender changed. Request a new handover.")
    access = Access(ctx)
    for participant in (thread.originator, name):
        actor = ctx.participant_for(participant)
        if not actor or not ctx.can_post(participant) or not access.can_read_thread(actor, thread):
            raise AgoraError("forbidden", "Workspace participants must still have access.")
    check_route(ctx, thread.originator, name, work["intent"])
    attending = ctx.store.get_session(session) if session else None
    repos = ctx.store.policies("repositories", thread.scope)
    if (
        not attending
        or attending.scope != thread.scope
        or attending.participant != name
        or attending.state != "active"
        or any(repos.get(k) != v for k, v in work["origins"].items())
    ):
        raise AgoraError("forbidden", "Check the session, scope and repository settings.")
    if not reporting:
        ready = ctx.store.policies("ready", thread.id).get(attending.id, {})
        if (
            ready.get("source") != ctx.source(name)
            or ready.get("until", 0) <= ctx.clock()
            or ready.get("routing") != route(ctx, name)
        ):
            raise AgoraError("forbidden", "Verify the local checkout for this session first.")


def confirmed(ctx: AgoraContext, thread: Thread, name: str, session: str) -> bool:
    if not thread.payload.get("workspace") or thread.state not in (
        "offered",
        "claim_pending",
        "in_progress",
    ):
        return False
    try:
        check_holder(ctx, thread, name, session)
    except AgoraError:
        return False
    return True


def ready(
    agora: Agora, actor: Participant, thread_id: str, session: str, revisions: dict[str, str] | None
) -> dict[str, Any]:
    ctx = agora.ctx
    with ctx.store.audited():
        thread = agora.threads.load(actor, thread_id)
        work = thread.payload.get("workspace")
        if revisions is None:
            return {"ready": confirmed(ctx, thread, actor.name, session), "version": thread.version}
        if (
            not work
            or work["revisions"] != revisions
            or thread.kind != "handover"
            or thread.state not in ("offered", "claim_pending", "in_progress")
        ):
            raise AgoraError("invalid", "Refresh the handover and verify all requested revisions.")
        check_holder(ctx, thread, actor.name, session, reporting=True)
        ctx.store.set_policy(
            "ready",
            thread.id,
            session,
            {"source": actor.source, "until": ctx.clock() + 300, "routing": route(ctx, actor.name)},
        )
        ctx.record("workspace.ready", actor, thread=thread.id, session=session)
        return {"ready": True, "version": thread.version}


def catalogue(agora: Agora, actor: Participant) -> dict[str, Any]:
    from data_olympus.agora.render import render_scope

    ctx = agora.ctx
    access = ctx.store.policies("visibility", "")
    repos = ctx.store.repositories()
    return {
        "participant": actor.name,
        "owner": actor.owner,
        "routing": route(ctx, actor.name),
        "scopes": [
            {
                **render_scope(s),
                "visibility": access.get(pid, ctx.settings.project_visibility)
                if (pid := project_of(s.id))
                else "open",
                "repositories": repos.get(s.id, {}),
            }
            for s in agora.core.scopes(actor)
        ],
    }
