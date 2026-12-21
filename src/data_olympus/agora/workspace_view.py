"""Person-only project setup and agent policies in the web shell."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from data_olympus.agora.access import project_of
from data_olympus.agora.views import e, form, hidden, select
from data_olympus.agora.workspaces import FUTURE, MODES, PERMISSIONS, catalogue_id, inheritable

if TYPE_CHECKING:
    from data_olympus.agora.bundle import Agora
    from data_olympus.agora.models import Participant


def participation(
    csrf: str,
    agent: str,
    scope: str,
    scopes: list[str],
    rule: dict[str, Any],
    inherit: set[str],
    catalogue: str,
) -> str:
    selected = set(rule.get("selected", [])) & inherit
    selected.update(rule.get("unjoined", []))
    if rule.get("future") == "include":
        selected.update(inherit - set(rule["known"]))
    items = "".join(
        f'<label><input type="checkbox" name="{"pick" if s in inherit else "alert"}" value="{e(s)}"'
        + (" checked" if s in selected else "")
        + f">{e(s)}</label>"
        for s in scopes
    )
    fields = (
        '<fieldset><legend>Scopes</legend><div class="scope-picks">'
        + items
        + "</div></fieldset><label>Participation"
        + select("mode", list(MODES), rule.get("mode", "manual"), "Participation")
        + "</label><label>New scopes"
        + select("future", list(FUTURE), rule.get("future", "ask"), "New scopes")
        + "</label>"
    )
    reset = (
        form(
            csrf,
            "participation",
            "Use defaults",
            agent=agent,
            scope=scope,
            reset="1",
            catalogue=catalogue,
        )
        if rule
        else ""
    )
    paused = (
        "<p>Paused. Saving this rule reactivates its participation settings.</p>"
        if rule.get("paused")
        else ""
    )
    return (
        paused
        + '<form action="/agora/" method="post">'
        + hidden(
            csrf=csrf,
            action="participation",
            agent=agent,
            scope=scope,
            catalogue=catalogue,
        )
        + fields
        + '<button name="save" value="selected">Save checked scopes</button>'
        + '<button name="save" value="all">Apply to my scopes</button></form>'
        + reset
    )


def workspace_view(
    agora: Agora, actor: Participant, csrf: str, scope: str, scopes: list[str], saved: bool
) -> str:
    ctx, store = agora.ctx, agora.ctx.store
    pid = project_of(scope)
    header = '<p class="active" role="status">Settings saved.</p>' if saved else ""
    header += (
        "<p>Choose a project or component above to manage its repositories. "
        "Joining a scope grants no access to files.</p>"
    )
    if actor.kind != "person" or not ctx.can_post(actor.name):
        return header + "<p>Sign in as a person with posting access to manage workspaces.</p>"
    project = ""
    if pid and scope in scopes:
        visibility = store.policies("visibility", "").get(pid, ctx.settings.project_visibility)
        project = f"<h2>{e(scope)}</h2><p>Project access <b>{e(visibility)}</b></p>"
        owner = agora.access.is_project_owner(actor, pid)
        if ctx.settings.auth_on and not agora.access.is_effective_member(pid, actor.name):
            project += (
                "<p>Open for manual participation. Ask the owner for membership "
                "to enable automatic attendance.</p>"
            )
        if owner and ctx.settings.auth_on:
            project += form(
                csrf,
                "visibility",
                "Save access",
                select("visibility", ["restricted", "open"], visibility, "Access"),
                project=pid,
            )
        for alias, url in store.policies("repositories", scope).items():
            project += f"<p><strong>{e(alias)}</strong> · {e(url)}</p>"
            if owner:
                project += form(
                    csrf, "repository", "Remove " + alias, scope=scope, alias=alias, remove="1"
                )
        if owner:
            project += form(
                csrf,
                "repository",
                "Save repository",
                '<label>Repository ID<input required name="alias" placeholder="app">'
                '</label><label>Git origin<input required name="remote" '
                'placeholder="https://git.example.org/team/app.git"></label>',
                scope=scope,
            )
        else:
            project += "<p>Only a project owner can edit repository settings.</p>"
    if ctx.settings.auth_on:
        project += (
            "<h2>Claim a project</h2><p>Enter the exact ID of an unclaimed project "
            "from the knowledge base to become its first owner.</p>"
            + form(
                csrf,
                "claim_project",
                "Claim project",
                "<label>Project ID<input "
                'name="project" placeholder="project:example" required></label>',
            )
        )
    revision = store.notification_revision(actor.name, actor.name)
    rules = store.policies("participation", actor.name)
    routes = store.policies("routing", actor.name)
    # Never turn an unjoined open project into explicit consent on a form resave.
    inherit = inheritable(agora, actor, set(scopes))
    catalogue = catalogue_id(set(scopes), inherit, revision)
    general = (
        "<h2>Subscriptions</h2><p>Apply to all linked agents. Individual settings "
        "override this list. Project choices in Preferences take priority. "
        "Notify sends alerts. Join also shares presence. Reply allows discussion "
        "from a running client. On open projects even nonmembers can see attendance "
        "and participants with posting access can prompt a reply. "
        "New scopes can ask, inherit or stay manual. "
        "Apply to my scopes replaces the selection with universal, stacks, "
        "joined projects and their components. "
        "To follow an open project you have not joined, check it individually "
        "and use Save checked scopes. Losing membership stops alerts selected "
        "as a member until you join again or select the project individually.</p>"
        + participation(csrf, "*", scope, scopes, rules.get("*", {}), inherit, catalogue)
    )
    rows = ""
    for name in ctx.agents_of(actor.name):
        route = routes.get(name, {})
        rule = rules.get(name, {})
        permission = route.get("permission", "discuss")
        label = store.agent_label(actor.name, name) or name
        fields = (
            '<label>Delegation group<input name="group" required placeholder="local" '
            f'value="{e(route.get("group", ""))}"></label><label>Workspace permission'
            + select("permission", list(PERMISSIONS), permission, "Permission")
            + "</label>"
        )
        rows += (
            f"<details><summary>{e(label)} · {e(route.get('group', 'No group'))} · "
            + e(permission.capitalize())
            + "</summary><small>"
            + e(name)
            + "</small>"
            + form(
                csrf,
                "routing",
                "Save routing",
                fields,
                agent=name,
                scope=scope,
                catalogue=catalogue,
            )
            + (
                form(
                    csrf,
                    "routing",
                    "Clear routing",
                    agent=name,
                    scope=scope,
                    reset="1",
                    catalogue=catalogue,
                )
                if route
                else ""
            )
            + "<h3>Participation</h3>"
            + ("<p>Using shared defaults.</p>" if not rule else "<p>Individual settings.</p>")
            + participation(csrf, name, scope, scopes, rule, inherit, catalogue)
            + "</details>"
        )
    return (
        header
        + '<div class="workspace-grid"><section>'
        + project
        + "</section><section>"
        + general
        + "</section></div><h2>My agents</h2><p>Keep peers in the same group. "
        "Review uses a pinned copy. Implementation uses a separate worktree. "
        "Verify a checkout locally with <code>kb agora workspace</code>.</p>"
        + '<section class="workspace-agents">'
        + rows
        + "</section>"
    )
