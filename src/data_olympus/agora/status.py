"""Visible, unseen reminders shared by session hooks and consultations."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from data_olympus.agora.access import project_of
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.identity import resolve_participant
from data_olympus.agora.preferences import automatic, choices, disabled, onboarding
from data_olympus.agora.render import render_subscription
from data_olympus.agora.scopes import valid_origin
from data_olympus.git_ops import normalize_remote_url
from data_olympus.principals import CAP_AGORA_READ

if TYPE_CHECKING:
    from data_olympus.agora.bundle import Agora
    from data_olympus.agora.models import Participant
    from data_olympus.index import Index
    from data_olympus.principals import Principal


def participant(agora: Agora, principal: Principal, identity: str) -> Participant:
    settings = agora.ctx.settings
    return resolve_participant(principal, agent_identity=identity, auth_on=settings.auth_on,
                               local_person=settings.local_person)


def counts(agora: Agora, actor: Participant) -> dict[str, Any]:
    items, truncated = agora.threads.inbox_page(actor, limit=200)
    return {
        "items": sum(item.unseen for item in items),
        "truncated": truncated,
        "stalled": sum(item.reason == "stalled_held" for item in items),
        "new_headlines": agora.highlights.count_since(actor, agora.decisions),
    }


def reminder(agora: Agora, principal: Principal, identity: str) -> dict[str, object] | None:
    if not principal.has(CAP_AGORA_READ):
        return None
    try:
        actor = participant(agora, principal, identity)
        if disabled(agora, actor):
            return None
        summary = counts(agora, actor)
    except Exception:
        # A failed reminder must never invalidate a KB consultation.
        logging.getLogger(__name__).warning("Agora reminder unavailable")
        return None
    unseen, headlines = summary["items"], summary["new_headlines"]
    if not (unseen or headlines or summary["truncated"]):
        return None
    message = f"Agora: {unseen} unseen items, {headlines} new headlines."
    if summary["truncated"]:
        message += " Partial count. Check agora_inbox."
    return {"kind": "agora", "message": message, "count": unseen,
            "new_headlines": headlines, "truncated": summary["truncated"]}


def status(agora: Agora, actor: Participant, idx: Index, remote_url: str,
           session: str | None) -> dict[str, Any]:
    from data_olympus.agora.workspaces import followed, preference, selection

    store = agora.ctx.store
    owner = actor.owner or actor.name
    revision = store.notification_revision(actor.name, owner)
    prefs = choices(agora, actor)
    if prefs.get("") == "off":
        return {"ok": True, "enabled": False}
    cursor = store.max_event_seq()
    summary = counts(agora, actor)
    scopes = {s.id: s for s in agora.core.scopes(actor)}
    matched: set[str] = set()
    remote = normalize_remote_url(remote_url)
    if remote:
        matched.update(s.id for s in scopes.values()
                       if valid_origin(s.remote_url)
                       and normalize_remote_url(s.remote_url) == remote)
        matched.update(s for s, repos in store.repositories().items()
                       if s in scopes and any(normalize_remote_url(url) == remote
                                              for url in repos.values()))
        for doc in idx.list_with_remote_url():
            if normalize_remote_url(doc["git_remote_url"]) != remote:
                continue
            parts = doc["path"].split("/")
            if len(parts) >= 4 and doc["tier"] == "T4":
                matched.add(f"component:{parts[1]}/{parts[3]}")
            elif len(parts) >= 2 and doc["tier"] == "T3":
                matched.add(f"project:{parts[1]}")
            elif len(parts) >= 2 and doc["tier"] == "T2" and parts[0] == "tech-stacks":
                matched.add("stack:" + parts[1].removesuffix(".md"))
    matched.intersection_update(scopes)
    # Third-party registrations must not displace a trusted match.
    if len(matched) > 1 and agora.ctx.settings.auth_on:
        memberships = agora.access.effective_projects(actor.name)
        trusted = {s for s in matched if project_of(s) in memberships}
        if trusted:
            # Drop only unjoined projects. A matching stack still requires a choice.
            matched = trusted | {s for s in matched if not project_of(s)}
    # Ambiguity must never silently attend the wrong project.
    scope = next(iter(matched)) if len(matched) == 1 else None
    attending = bool(scope and session and any(
        s.id == session for s in store.list_sessions(
            participant=actor.name, scope=scope, states=("active",))))
    offers = store.count_open_work(scope, agora.access.direct_for(actor)) if scope else 0
    subscriptions = [render_subscription(sub) for sub in store.list_subscriptions(actor.name)
                     if sub.scope in scopes]
    policy = selection(agora.ctx, actor)
    mode = automatic(prefs, scope)
    ask = False
    if policy and agora.ctx.can_post(owner) and agora.ctx.can_post(actor.name):
        selected = followed(agora.ctx, actor, set(scopes)) or set()
        explicit = {s["scope"]: s for s in subscriptions}
        subscriptions = [explicit.get(s, {"scope": s, "participant": actor.name,
                                          "autonomy": "notify", "kinds": []})
                         for s in sorted(selected | explicit.keys())]
        if scope:
            mode = prefs.get(project_of(scope) or "__", preference(policy, scope))
            ask = mode == "ask"
            if ask:
                mode = "manual"
    # Only projects and components support attendance sessions.
    if scope and not project_of(scope) and mode in ("join", "reply"):
        mode = "notify"
    # A third party can register a familiar origin in a different open project.
    # Only deliberate alert selections may start a listener without membership.
    if (scope and agora.ctx.settings.auth_on and (pid := project_of(scope))
            and not agora.access.is_effective_member(pid, actor.name)):
        if mode in ("notify", "join", "reply") and policy and scope in policy["selected"]:
            mode = "notify"
        else:
            ask = ask or mode in ("notify", "join", "reply")
            mode = "manual"
    if revision != store.notification_revision(actor.name, owner):
        raise AgoraError("conflict", "Notification settings changed. Retry status.")
    return {"ok": True, "enabled": True, "scope": scope, "attending": attending,
            "notification_revision": revision,
            "open_work": offers, "cursor": cursor, **summary,
            "onboarding": onboarding(agora, actor, prefs), "automatic": mode, "ask_scope": ask,
            "matches": sorted(matched),
            "subscriptions": subscriptions}
