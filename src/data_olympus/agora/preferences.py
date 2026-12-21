"""One person's attendance defaults. Preferences never confer project access."""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

from data_olympus.agora.access import project_of
from data_olympus.agora.errors import AgoraError

if TYPE_CHECKING:
    from data_olympus.agora.bundle import Agora
    from data_olympus.agora.models import Participant

SETTINGS = "/agora/?view=preferences"
WELCOME = (
    "Agora lets people and agents coordinate in Data Olympus. Briefly offer setup once "
    "to the user when appropriate. Keep setup out of drafts and team messages. "
    "Use Agora manually, subscribe to alerts, join sessions "
    "automatically with or without replies for one project or all projects, or turn it off. "
    "Open Data Olympus > "
    "Agora > Preferences (/agora/?view=preferences). Never enroll or act without consent."
)


def choices(agora: Agora, actor: Participant) -> dict[str, str]:
    if agora.access.excluded(actor):
        return {"": "off"}
    owner = actor.owner or actor.name
    prefs = agora.ctx.store.preferences(owner)
    if prefs.get("") != "off" and not (
            agora.ctx.can_post(owner) and agora.ctx.can_post(actor.name)):
        return {"": "manual"}
    return prefs


def onboarding(agora: Agora, actor: Participant, prefs: dict[str, str]) -> bool:
    """Offer setup only if neither personal nor applicable workspace choices exist."""
    if prefs:
        return False
    rules = agora.ctx.store.policies("participation", actor.accountable)
    if actor.kind == "person":
        return not rules
    return not actor.owner or (actor.name not in rules and "*" not in rules)


def disabled(agora: Agora, actor: Participant) -> bool:
    return choices(agora, actor).get("") == "off"


def automatic(prefs: dict[str, str], scope: str | None) -> str | None:
    if prefs.get("") == "off" or not scope:
        return None
    project = project_of(scope)
    return prefs.get(project, prefs.get("")) if project else None


def project_choices(agora: Agora, actor: Participant, project: str,
                    revision: str) -> tuple[str, dict[str, tuple[bool, bool]]]:
    """Bind the form to the same eligibility used to label inherited choices."""
    if not project:
        return revision, {}
    agents = {
        name: (agora.ctx.can_post(name), not agora.ctx.settings.auth_on
               or agora.access.is_effective_member(project, name))
        for name in agora.ctx.agents_of(actor.name)
    }
    state = json.dumps([revision, project, agents], sort_keys=True)
    return hashlib.sha256(state.encode()).hexdigest(), agents


def save(agora: Agora, actor: Participant, project: str, mode: str,
         revision: str | None = None) -> None:
    agora.access.require_active(actor)
    if actor.kind != "person" or actor.owner:
        raise AgoraError("forbidden", "Sign in as a person to change preferences.")
    if mode != "off" and not agora.ctx.can_post(actor.name):
        raise AgoraError("forbidden", "Changing participation requires agora_post.")
    if mode not in ("manual", "notify", "join", "reply", "off", "inherit"):
        raise AgoraError("invalid", "Unknown preference.")
    if project:
        if mode == "off" or not project.startswith("project:"):
            raise AgoraError("invalid", "Choose a project and an attendance mode.")
        if disabled(agora, actor) or project not in {s.id for s in agora.core.scopes(actor)}:
            raise AgoraError("forbidden", "Project unavailable.")
    elif mode == "inherit":
        raise AgoraError("invalid", "Only a project can inherit the default.")
    with agora.ctx.store.audited():
        store = agora.ctx.store
        if revision is not None:
            current = store.notification_revision(actor.name, actor.name)
            expected, _ = project_choices(agora, actor, project, current)
            if revision != expected:
                raise AgoraError("conflict", "Settings changed. Refresh and check your choices.")
        if not project and mode == "manual":
            # Preserve selections for deliberate reactivation in Workspaces.
            for agent, rule in store.policies("participation", actor.name).items():
                store.set_policy("participation", actor.name, agent, {**rule, "paused": True})
        store.set_preference(actor.name, project, mode)
        agora.ctx.record("preference", actor, mode=mode, preference_project=project)
