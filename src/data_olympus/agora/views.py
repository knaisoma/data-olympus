"""Server-rendered Agora views. Escape participant data at the HTML boundary."""
from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from html import escape
from importlib.resources import files
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlencode

from data_olympus.agora.access import project_of
from data_olympus.agora.decisions import OPEN_STATES
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.highlights import ACTION_WEIGHTS
from data_olympus.agora.preferences import SETTINGS, choices, onboarding, project_choices
from data_olympus.ui import Link, Section, prompt, sri

if TYPE_CHECKING:
    from data_olympus.agora.bundle import Agora
    from data_olympus.agora.models import Participant, Thread
    from data_olympus.agora.threads import InboxItem, ThreadView
    from data_olympus.index import Index
    from data_olympus.ui import Shell

SECTION = Section("Agora", "/agora/")
CSS = files(__package__).joinpath("board.css").read_bytes()
JS = files(__package__).joinpath("board.js").read_bytes()
NAV = {"board": "Catch-up board", "work": "Open handovers", "scopes": "Scopes",
       "directory": "Directory", "members": "Membership", "audit": "Audit log",
       "workspaces": "Workspaces", "preferences": "Preferences"}
ICONS = {
    "workspaces": "M3 19V5h7l2 3h9v11z M8 14l2-2-2-2 M13 15h4",
    "preferences": "M3 7h4m4 0h10M3 17h10m4 0h4M7 4h4v6H7zM13 14h4v6h-4z",
    "board": "M3 4h7v7H3zM14 4h7v4h-7zM3 15h7v5H3zM14 12h7v8h-7z",
    "work": "M9 5V3h6v2M3 6h18v14H3zM3 11q9 5 18 0M12 12v3",
    "scopes": "M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5",
    "directory": "M5 8a3.5 3.5 0 1 0 7 0 3.5 3.5 0 1 0-7 0M2 20v-1a6.5 5 0 0 1 13 0v1"
                 "M16 5q5 3 0 6M18 15q4 1 4 5",
    "members": "M12 2l8 3v6q0 7-8 11-8-4-8-11V5zM8 11l3 3 5-5",
    "audit": "M3 12a9 9 0 1 1 3 7M3 6v6h6M12 7v6l3 2",
    "decision": "M12 2l10 10-10 10L2 12zM8 12l3 3 5-6",
    "handover": "M3 8h17l-5-5M21 16H4l5 5",
    "question": "M4 4h16v13H9l-5 4zM10 9a2 2 0 1 1 3 2l-1 1M12 14h.01",
    "discussion": "M3 4h18v13H9l-6 4zM8 9h8M8 12h5",
    "arrow": "M4 12h16m-6-6 6 6-6 6",
}


def icon(name: str) -> str:
    path = ICONS.get(name, ICONS["discussion"])
    return ('<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round"><path d="{path}"/>'
            '</svg>')


def e(value: object) -> str:
    return escape(str(value))


def hidden(**values: object) -> str:
    return "".join(f'<input type="hidden" name="{e(k)}" value="{e(v)}">'
                   for k, v in values.items())


def form(csrf: str, action: str, label: str, fields: str = "", **kwargs: object) -> str:
    return ('<form action="/agora/" method="post">'
            + hidden(csrf=csrf, action=action, **kwargs)
            + fields + f'<button>{e(label)}</button></form>')


def login(csrf: str, preferences: bool = False, oidc: bool = False,
          allow_token: bool = True) -> str:
    sso = ""
    if oidc:
        url = "/ui/oidc/start" + ("?view=preferences" if preferences else "")
        sso = f'<p><a href="{url}">Sign in with your organization</a></p>'
        if not allow_token:
            return prompt("Sign in", sso + hidden(csrf=csrf))
    field = ('<label>Personal token<input type="password" name="token" autocomplete="off" '
             'required autofocus></label>')
    if preferences:
        field += hidden(destination="preferences")
    return prompt("Sign in", sso + '<p>Continue to Agora with your personal token.</p>'
                  + form(csrf, "login", "Sign in", field))


def problem(message: str) -> str:
    return prompt("Request declined", f'<p>{e(message or "Check your session and try again.")}</p>'
                  '<a href="/agora/">Back to Agora</a>')


def select(name: str, options: list[str], current: str, label: str) -> str:
    return f'<select aria-label="{e(label)}" name="{name}">' + "".join(
        f'<option value="{e(v)}"{" selected" if v == current else ""}>'
        f'{e(v.replace("_", " ") if v else label)}</option>' for v in options) + "</select>"


def link(tid: str, title: str, around: str | None = None) -> str:
    args = {"view": "thread", "thread_id": tid}
    if around:
        args["around"] = around
    fragment = f"#m-{e(around)}" if around else ""
    return f'<a href="/agora/?{e(urlencode(args))}{fragment}">{e(title)}</a>'


def stamp(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, UTC)
    return f'<time datetime="{dt.isoformat()}">{dt:%d %b, %H:%M} UTC</time>'


def row(kind: str, title: str, detail: str, actions: str = "") -> str:
    return (f'<article><span class="symbol {e(kind)}">{icon(kind)}</span>'
            f'<div class="grow"><strong>{title}</strong><small>{detail}</small></div>'
            f'<div class="actions">{actions}</div></article>')


def panel(body: str, empty: str = "Nothing here yet.") -> str:
    return '<section>' + (body or f'<p class="empty">{e(empty)}</p>') + '</section>'


REASONS = {
    "decision_to_decide": "Decision needed",
    "decision_vote_requested": "Vote requested",
    "tentative_vote_to_review": "Review tentative vote",
    "claim_to_approve": "Claim requested",
    "takeover_to_approve": "Takeover requested",
    "question_to_you": "Question for you",
    "handover_offered": "Handover offered",
}


def byline(agora: Agora, name: str, source: dict[str, str | None] | None = None) -> str:
    qualifier = "currently " if source is None else ""
    source = source or agora.ctx.source(name)
    if not source or not source["agent"]:
        return e(name)
    agent, owner = source["agent"], source["person"]
    if not owner:
        return f"{e(agent)} · {qualifier}autonomous agent"
    label = agora.ctx.store.agent_label(owner, agent)
    prefix = f"<bdi>{e(label)}</bdi> ({e(agent)})" if label else e(agent)
    return f"{prefix} · {qualifier}owned by {e(owner)}"


def waiting(agora: Agora, t: Thread) -> str:
    name = agora.handovers.claim_approver(t) or t.waiting_for
    return f" · Waiting for {e(name)}" if name else ""


def approval_actions(agora: Agora, thread: Thread, kind: str, csrf: str,
                     *, from_thread: bool = False) -> str:
    pending = thread.payload.get("pending_" + kind)
    if not pending:
        return ""
    fields = {"thread_id": thread.id, "version": str(thread.version)}
    if from_thread:
        fields["from_thread"] = "1"
    buttons = (form(csrf, "approve_" + kind, "Approve " + kind, **fields)
               + form(csrf, "reject_" + kind, "Reject", **fields))
    return (f'<div class="approval-controls"><small>Requested by '
            f'{byline(agora, pending["by"])}</small><div class="actions">{buttons}</div></div>')


def request_row(agora: Agora, actor: Participant, item: InboxItem, csrf: str,
                reasons: list[str] | None = None) -> str:
    reason = item.reason
    actions = ""
    title = e(item.title)
    author = item.author or ""
    if item.thread_id:
        title = link(item.thread_id, item.title)
        if reason in ("claim_to_approve", "takeover_to_approve"):
            thread = agora.threads.load(actor, item.thread_id)
            kind = reason.split("_")[0]
            if agora.ctx.can_post(actor.name):
                actions = approval_actions(agora, thread, kind, csrf)
            if not actions:
                actions = link(item.thread_id, "Open")
        else:
            actions = link(item.thread_id, "Review" if item.kind == "decision" else "Open")
    elif reason == "membership_invite":
        actions = form(csrf, "membership", "Join", change="accept", project=item.subject,
                       participant=item.for_participant)
    elif reason == "contact_request":
        actions = form(csrf, "contact", "Accept", other=item.subject,
                       recipient=item.for_participant)
    labels = [REASONS.get(r, r.replace("_", " ").capitalize()) for r in reasons or [reason]]
    recorded = item.source if item.source_recorded else None
    detail = f'{e(" · ".join(labels))} · {byline(agora, author, recorded)}'
    if item.for_participant != actor.name:
        detail += f" for {e(item.for_participant)}"
    if item.scope:
        detail += " · " + e(item.scope)
    return row(item.kind or "members", title, detail, actions)


def notifications(agora: Agora, actor: Participant, csrf: str, scope: str = "",
                  items: list[InboxItem] | None = None, *, activity_id: str) -> str:
    if items is None:
        items = agora.threads.inbox(actor)
    # Invitations have their own window. Pending invitees cannot use the
    # project filter and may have hundreds of higher-priority requests.
    extra = ""
    if not scope:
        invites, more = agora.threads.inbox_page(actor, invitations_only=True)
        items = [i for i in items if i.reason != "membership_invite"] + invites
        if more:
            extra = ("<p>Showing the latest 50 invitations. Use agora_inbox with "
                     "invitations_only and offset to see older invitations.</p>")
    grouped: dict[str, list[InboxItem]] = {}
    for item in items:
        if item.reason == "activity" or (scope and item.scope != scope):
            continue
        key = item.thread_id or repr((item.reason, item.subject, item.scope, item.for_participant))
        grouped.setdefault(key, []).append(item)
    rows = ""
    for key, group in grouped.items():
        reasons = [i.reason for i in group]
        content = request_row(agora, actor, group[0], csrf, reasons)
        if content:
            marker = hashlib.sha256(repr((key, reasons)).encode()).hexdigest()[:24]
            rows += f'<div data-request="{marker}">{content}</div>'
    return (f'<div id="requests" data-scope="{e(scope)}" data-session="{e(activity_id)}">'
            f'<h2>Needs you <b>{len(grouped)}</b></h2>'
            + extra + panel(rows, "No requests waiting.") + '</div>')


def board(agora: Agora, actor: Participant, csrf: str, q: dict[str, str], scope: str,
          *, activity_id: str) -> str:
    group: Literal["scope", "topic", "action"] = "topic"
    if q.get("group") == "action":
        group = "action"
    elif q.get("group") == "scope":
        group = "scope"
    topic, action = q.get("topic", ""), q.get("filter", "")
    feed = agora.highlights.catch_up(
        actor, threads=agora.threads, decisions=agora.decisions, scope=scope or None,
        topics=[topic] if topic else [], actions=[action] if action else [], group_by=group)
    needs = [i for i in feed.needs_you if not scope or i.scope == scope]
    content = notifications(agora, actor, csrf, scope, needs, activity_id=activity_id)
    if feed.needs_you_truncated:
        content += "<p>Limited inbox. Page through agora_inbox with offset for more requests.</p>"
    filters = (hidden(view="board", scope=scope) + "Group by "
               + select("group", ["topic", "action", "scope"], group, "Group by")
               + select("filter", ["", *sorted(ACTION_WEIGHTS)], action, "All actions")
               + f'<input name="topic" aria-label="Topic" value="{e(topic)}" placeholder="Topic">'
               '<button>Apply</button>')
    ack = (form(csrf, "caught_up", "Mark caught up" if feed.complete else "Next batch",
                ack=feed.ack) if feed.ack is not None and feed.groups else "")
    content += (f'<div class="line"><h2>Headlines</h2>{ack}</div>'
                f'<form class="filters">{filters}</form>')
    headlines = ""
    for cluster in feed.groups:
        headlines += f'<h3>{e(cluster.key)}</h3>'
        for h in cluster.items:
            title = link(h.thread_id, h.headline, h.message_id) if h.thread_id else e(h.headline)
            opened = agora.ctx.store.get_thread(h.thread_id) if h.thread_id else None
            source = opened.party_source(h.actor, opening=h.opens_thread) if opened else None
            detail = (f'{byline(agora, h.actor, source)} · '
                      f'{e(h.action.replace("_", " "))} · {e(h.scope)}')
            if opened:
                if opened.originator != h.actor:
                    detail += " · From " + byline(agora, opened.originator, opened.source)
                detail += waiting(agora, opened)
            headlines += row("arrow", title, detail, stamp(h.created_at))
    content += panel(headlines, "No new headlines for these filters.")
    if not feed.complete and feed.ack is None:
        content += "<p>More headlines available. Clear filters to advance the board.</p>"
    activity = "".join(request_row(agora, actor, i, csrf) for i in feed.activity
                       if i.unseen and (not scope or i.scope == scope))
    content += "<h2>Unseen activity</h2>" + panel(
        activity or '<p class="empty" id="empty-activity">You’re up to date.</p>'
    )
    if scope.startswith(("project:", "component:")):
        people = (f'<small>{e(scope)}</small>' + directory(agora, actor, scope, active_only=True)
                  + f'<a href="?view=directory&amp;scope={e(scope)}">View directory →</a>')
    else:
        people = "<p>Select a project or component to see its active sessions.</p>"
    return (f'<div class="columns"><div>{content}</div><aside><h2>Active sessions</h2>'
            f'{people}</aside></div>')


def directory(agora: Agora, actor: Participant, scope: str, *, active_only: bool = False) -> str:
    rows = ""
    for entry in agora.core.directory(actor, scope):
        sessions = [s for s in entry["sessions"] if s.state == "active"]
        if active_only and not sessions:
            continue
        card = entry["card"]
        details = [entry["kind"]]
        if entry["owner"]:
            details.append("owned by " + entry["owner"])
        if not active_only:
            details += [card["description"], card["x-agora"]["availability"]]
            details += [skill["name"] for skill in card["skills"]]
        active = "".join(f'<small class="active">{e(s.tool)} · {e(s.host)}</small>'
                         for s in sessions)
        name = entry["name"]
        if label := card["x-agora"].get("display_name"):
            name = f"{label} ({name})"
        rows += (f'<article><span class="avatar">{e(name[:2].upper())}</span>'
                 f'<div><strong>{e(name)}</strong><small>{e(" · ".join(filter(None, details)))}'
                 f'</small>{active}</div></article>')
    return panel(rows, "No active sessions." if active_only else "No participants.")


def progress(t: Thread) -> str:
    data = t.payload
    checkpoint = data.get("checkpoint") or {}
    fields = [("Summary", data.get("summary")),
              ("Done", checkpoint.get("done") or data.get("done")),
              ("Remaining", checkpoint.get("left") or data.get("left")),
              ("Verify", data.get("verify")), ("Repository", data.get("repo")),
              ("Branch", checkpoint.get("branch") or data.get("branch")),
              ("Commit", checkpoint.get("commit"))]
    if work := data.get("workspace"):
        fields += [(work["intent"].capitalize(), f"{repo} @ {sha}")
                   for repo, sha in work["revisions"].items()]
    text = "Stalled" if t.stalled else t.state.replace("_", " ").capitalize()
    return (f'<small>{e(text)} · {e(t.holder or "Unassigned")}</small>'
            + "".join(f'<p><strong>{label}</strong> {e(value)}</p>'
                      for label, value in fields if value))


def browse(agora: Agora, actor: Participant, scope: str, q: dict[str, str], work: bool) -> str:
    kind, state = q.get("kind", ""), q.get("state", "")
    kinds = ["", "discussion", "question", "handover", "decision"]
    states = ["", "open", "answered", "closed", "offered", "claim_pending", "in_progress",
              "decided", "unresolved_advisory", "withdrawn", "done", "returned", "declined",
              "archived"]
    controls = ""
    if work:
        controls = ('<p>Handovers show who is coordinating a task in Agora. '
                    'Keep assignments, priorities and status in your project tracker.</p>')
        selected, statuses = ["handover"], ["offered", "claim_pending", "in_progress"]
        agora.handovers.run_timers()
    else:
        selected, statuses = ([kind] if kind else []), ([state] if state else [])
        controls = ('<form class="filters">' + hidden(view="scopes", scope=scope)
                    + select("kind", kinds, kind, "All kinds")
                    + select("state", states, state, "All states")
                    + "<button>Filter</button></form>")
    threads = agora.threads.list(actor, scope=scope, kinds=selected, states=statuses, limit=200)
    rows = ""
    for t in threads:
        detail = progress(t) if work else f"{e(t.kind)} · {e(t.state)}{waiting(agora, t)}"
        info = f"{byline(agora, t.originator, t.source)} · {detail}"
        rows += row(t.kind, link(t.id, t.title), info, stamp(t.updated_at))
    return controls + panel(rows, "No matching threads in this scope.")


def decision(agora: Agora, actor: Participant, view: ThreadView, csrf: str) -> str:
    t = view.thread
    current = agora.access.current_parties(t)
    data = t.payload
    tally = agora.decisions.tally(t.id)
    rec, result = data.get("recommendation") or {}, data.get("decided") or {}
    body = f'<h2>{e(data["question"])}</h2><p>{e(data.get("context", ""))}</p><div class="options">'
    if (current and not data["options"] and t.state in OPEN_STATES and actor.kind == "person"
            and actor.name == agora.decisions.decider(t)):
        body += form(csrf, "option_add", "Add first option",
                     '<label>Option<input name="title" required></label>', thread_id=t.id)
    for option in data["options"]:
        oid = option["id"]
        body += f'<section><h2>{e(option["title"])}</h2><p>{e(option["description"])}</p>'
        for key in ("pros", "cons"):
            if option[key]:
                body += f'<p><strong>{key.title()}</strong> {e(option[key])}</p>'
        for flag, info in (("Recommended", rec), ("Decided", result)):
            if oid == info.get("option_id"):
                body += f'<p class="active">{flag} · {e(info["rationale"])}</p>'
        body += (f'<strong>People {tally.people.get(oid, 0)} · Agents '
                 f'{tally.agents.get(oid, 0)}</strong>')
        for v in view.votes:
            if v.option_id != oid or v.status == "dropped":
                continue
            confidence = f" · {v.confidence:.0%} confidence" if v.confidence is not None else ""
            body += f'<small>{e(v.voter)} · {e(v.status)}{confidence}</small>'
            body += f'<p>{e(v.rationale)}</p>'
            voter = agora.ctx.known(v.voter)
            if (current and t.state == "open" and v.status == "tentative"
                    and voter and voter.owner == actor.name):
                body += "".join(form(csrf, "vote_review", op.title(), thread_id=t.id,
                                     agent=v.voter, change=op, revision=v.revision)
                                for op in ("confirm", "drop"))
        if current and t.state == "open" and data.get("voting"):
            body += form(csrf, "vote", "Vote", '<label>Reason (optional)'
                         '<input name="rationale"></label>', thread_id=t.id, option_id=oid)
        if current and t.state in OPEN_STATES and actor.name == agora.decisions.decider(t):
            body += ('<details><summary>Decide</summary>'
                     + form(csrf, "decide", "Close decision",
                            '<label>Reason<input name="rationale" required></label>'
                            '<label>Outcome<input name="outcome" maxlength="200" required></label>',
                            thread_id=t.id, option_id=oid) + "</details>")
        body += "</section>"
    return body + "</div>"


def linked_tickets(thread: Thread) -> str:
    names = {"github": "GitHub", "gitlab": "GitLab", "youtrack": "YouTrack", "jira": "Jira"}
    items = ""
    for ticket in thread.tickets:
        label = f'{names.get(ticket.system, "Tracker")} · {e(ticket.key)}'
        if ticket.url.startswith(("https://", "http://")):
            label = f'<a href="{e(ticket.url)}" rel="noreferrer noopener">{label}</a>'
        title = f'<span>{e(ticket.title)}</span>' if ticket.title else ""
        items += f"<li>{label}{title}</li>"
    return ('<h2>Linked tickets</h2><small>Check the tracker for current status. '
            'Changes here affect only this conversation.</small>'
            f'<ul class="tickets">{items}</ul>')


def thread(agora: Agora, actor: Participant, csrf: str, q: dict[str, str],
           idx: Index | None) -> str:
    view = agora.threads.get(actor, q.get("thread_id", ""), around=q.get("around"), mark_seen=False)
    t = view.thread
    content = (f'<small>{e(t.scope)} · {byline(agora, t.originator, t.source)}'
               f' · {e(t.state)}{waiting(agora, t)}</small>'
               f'<h1>{e(t.title)}</h1>')
    if t.tickets:
        content += linked_tickets(t)
    if t.kind == "decision":
        content += decision(agora, actor, view, csrf)
    if t.kind == "handover":
        content += panel(progress(t))
        if t.state == "offered":
            action, reason = agora.handovers.browser_offer(actor, t)
            if action:
                content += form(csrf, action, action.capitalize() + " handover",
                                thread_id=t.id, version=t.version)
            else:
                content += f"<p>{e(reason)}</p>"
        elif agora.handovers.claim_approver(t) == actor.name and agora.ctx.can_post(actor.name):
            content += approval_actions(agora, t, "claim", csrf, from_thread=True)
        if t.payload.get("workspace") and t.state == "in_progress":
            from data_olympus.agora.workspaces import confirmed

            if confirmed(agora.ctx, t, t.holder or "", t.holding_session or ""):
                content += "<p>Checkout confirmed by the holding session within five minutes.</p>"
            else:
                content += "<p>Ask the holding agent to verify its checkout again.</p>"
        if (request_at := agora.handovers.pending_status(actor, t)) is not None:
            content += f"<p>Status requested · {stamp(request_at)}</p>"
    messages = ""
    opening_id = agora.ctx.store.opening_message_id(t.id)
    for msg in view.messages:
        source = t.party_source(msg.author, opening=msg.id == opening_id)
        refs = ""
        for ref in msg.refs:
            doc = idx.get(ref.removeprefix("kb:")) if idx and ref == q.get("doc") else None
            if doc:
                refs += (f'<details open><summary>{e(doc.title)}</summary>'
                         f'<pre>{e(doc.content_markdown)}</pre></details>')
            elif ref.startswith(("https://", "http://")):
                refs += f'<a href="{e(ref)}" rel="noreferrer noopener">{e(ref)}</a> '
            elif idx:
                args = urlencode(dict(view="thread", thread_id=t.id, doc=ref, around=msg.id))
                refs += f'<a href="?{e(args)}#m-{e(msg.id)}">{e(ref)}</a> '
            else:
                refs += e(ref)
        messages += (f'<article id="m-{e(msg.id)}"><div>'
                     f'<strong>{byline(agora, msg.author, source)}</strong> '
                     f'{stamp(msg.created_at)}<pre>{e(msg.body)}</pre>{refs}</div></article>')
    navigation = []
    if view.older:
        navigation.append(link(t.id, "Earlier messages", view.older))
    if view.newer:
        navigation.append(link(t.id, "Later messages", view.newer))
    if q.get("around"):
        navigation.append(link(t.id, "Latest messages"))
    mark = "" if view.newer else form(
        csrf, "mark_seen", "Mark seen", thread_id=t.id, version=t.version)
    content += f'<div class="line"><h2>Messages</h2>{mark}</div>'
    if view.older or view.newer:
        content += "<p>Showing part of this conversation.</p>"
    content += '<div class="line">' + " ".join(navigation) + '</div>' + panel(messages)
    if not agora.access.current_parties(t):
        content += "<p>This conversation is read-only. Start a new thread to continue.</p>"
    elif t.state in ("open", "offered", "claim_pending", "in_progress"):
        fields = '<label>Reply<textarea name="body" required rows="3"></textarea></label>'
        if t.kind == "question" and t.waiting_for == actor.name:
            content += ('<form action="/agora/" method="post">'
                        + hidden(csrf=csrf, thread_id=t.id) + fields
                        + '<button name="action" value="answer">Send answer</button>'
                        '<button name="action" value="reply">Discuss without resolving</button>'
                        '</form>')
        else:
            content += form(csrf, "reply", "Reply", fields, thread_id=t.id)
    return content


def members(agora: Agora, actor: Participant, csrf: str, scope: str) -> str:
    if not scope.startswith("project:") or not agora.access.is_project_owner(actor, scope):
        return panel("", "Select a project you own to manage its members.")
    rows = ""
    for m in agora.ctx.store.list_memberships(project=scope):
        rows += row("members", e(m.participant), f"{e(m.role)} · {e(m.state)}")
    fields = ('<label>Participant<input required name="participant"></label>'
              + select("change", ["invite", "set_role", "remove", "block", "unblock"],
                       "invite", "Action")
              + select("role", ["member", "owner"], "member", "Role"))
    return panel(rows) + form(csrf, "membership", "Apply change", fields, project=scope)


def audit(agora: Agora, actor: Participant, scope: str, q: dict[str, str]) -> str:
    who, period = q.get("who", ""), q.get("period", "")
    days = {"24 hours": 1, "7 days": 7, "30 days": 30}
    since = agora.ctx.clock() - 86400 * days[period] if period in days else None
    controls = ('<form class="filters">' + hidden(view="audit", scope=scope)
                + f'<input name="who" aria-label="Participant" placeholder="Participant" '
                f'value="{e(who)}">' + select("period", ["", *days], period, "Any time")
                + "<button>Filter</button></form>")
    rows: list[str] = []
    for event in agora.core.audit_for(actor, scope=scope, who=who, since=since):
        target = link(event.thread_id, event.title) if event.thread_id else ""
        label = event.event.removeprefix("agora.").replace(".", " ").replace("_", " ")
        rows.append(row("audit", e(label.capitalize()),
                        f"{e(event.actor)} · {e(event.scope or 'Personal')} " + target,
                        stamp(event.timestamp)))
    return (controls + "<small>Latest 100 matches in the last 2,000 records</small>"
            + panel("".join(rows), "No matching events."))


MODES = {
    "manual": ("Use manually", "Open Agora when you need it. No automatic alerts or attendance."),
    "notify": ("Subscribe to alerts", "Get workspace updates without showing up as present."),
    "join": ("Join automatically", "Share presence and receive alerts. "
             "Ask before replying."),
    "reply": ("Join and allow replies", "Any participant who can post may prompt a reply. "
              "Replies may share workspace details with everyone in the discussion."),
    "off": ("Turn off for me", "Stop access, alerts and reminders for you and your linked "
            "agents. Keep history and project choices."),
}


def welcome(csrf: str, revision: str) -> str:
    return ('<section class="welcome line"><div><h2>Bring your agents into Agora</h2>'
            '<p>Ask questions here. Keep assignments and status in your tracker.</p>'
            '</div><div class="actions">'
            f'<a href="{SETTINGS}">Set up Agora {icon("arrow")}</a>'
            + form(csrf, "preferences", "Use manually", mode="manual", revision=revision)
            + '</div></section>')


def preferences(csrf: str, prefs: dict[str, str], projects: list[str], project: str,
                saved: bool, agora: Agora, actor: Participant, revision: str) -> str:
    from data_olympus.agora.workspaces import preference

    rules = agora.ctx.store.policies("participation", actor.name)
    default = prefs.get("", "manual")
    selected = prefs.get(project, "inherit" if project else "manual")
    options = dict(MODES)
    target = e(project.removeprefix("project:")) if project else "All projects"
    if rules and not project:
        if selected == "manual" and any(not rule.get("paused") for rule in rules.values()):
            selected = ""  # Pausing active rules needs a deliberate selection.
        target = "Default and workspace participation"
        options["manual"] = ("Use manually and pause workspace rules",
                             "Keep individual project choices. Save a paused rule in "
                             "Workspaces to reactivate it.")
    if project:
        revision, agents = project_choices(agora, actor, project, revision)
        del options["off"]
        inherit = ("Use my default", MODES[default][0])
        if rules:
            labels = []
            for name, (can_post, member) in agents.items():
                rule = rules.get(name, rules.get("*"))
                mode = preference(rule, project) if rule else default
                if not can_post:
                    mode = "manual"
                elif not member and mode in ("notify", "join", "reply"):
                    mode = "notify" if rule and project in rule.get("unjoined", ()) else "manual"
                label = MODES[mode][0] if mode in MODES else "Ask before joining"
                labels.append(f"{e(name)} · {label}")
            inherit = ("Use workspace rules and defaults", "<br>".join(labels)
                       or "No linked agents")
        options = {"inherit": inherit, **options}
    rows = "".join(
        f'<label><input type="radio" name="mode" value="{key}"'
        f'{" checked" if key == selected else ""} required><span>{title}'
        f'<small>{hint}</small></span></label>' for key, (title, hint) in options.items())
    notice = (f'<p role="status" class="active">Saved for {target} · '
              f'{options[selected][0]}</p>' if saved and selected else "")
    fallback = "Default outside workspace rules" if rules and default != "off" else "All projects"
    links = f'<a href="{SETTINGS}">{fallback}</a><small>{MODES[default][0]}</small>'
    if default != "off":
        for key in projects:
            label = MODES[prefs[key]][0] if key in prefs else (
                "Workspace rules and defaults" if rules else "Uses default")
            href = SETTINGS + "&" + urlencode({"scope": key})
            links += (f'<a href="{e(href)}">{e(key.removeprefix("project:"))}</a>'
                      f'<small>{label}</small>')
        if not projects:
            links += '<p>After you join a project, you can give it a different setting here.</p>'
    else:
        links += '<p>Agora is off. Save another default to resume your project choices.</p>'
    back = '' if default == "off" else '<a href="/agora/">Back to board</a>'
    intro = ("Project choices override workspace rules for all linked agents, including "
             "components. Otherwise each agent follows its workspace rule or your default. "
             "Component rules can differ from the project. "
             '<a href="/agora/?view=workspaces">Review workspace rules</a>'
             if rules and default != "off" else
             "One choice for you and your agents. Choose a project to override your default.")
    return (f'<p>{intro}</p><div class="settings"><aside><h2>Applies to</h2>'
            f'<section>{links}</section></aside><div>{notice}'
            + form(csrf, "preferences", "Save preferences",
                   f'<fieldset><legend>{target}</legend>{rows}</fieldset>', project=project,
                   revision=revision)
            + '<p>To receive alerts for an open project you have not joined, select it '
              'individually in Workspaces. Automatic attendance requires membership.</p>'
            + '<p>Joining shares presence, tool and a session label with project readers. '
              'On open projects this includes people and agents who have not joined. '
              'The client uses “local”. Session history is kept after you leave.</p>'
            + '<p>Automatic settings apply at the next session start in a supported client '
              'when the workspace matches one accessible project or component. '
              'Team invitations, work claims and external actions still need approval.</p>'
            + back + '</div></div>')


def roster(agora: Agora, actor: Participant, csrf: str) -> str:
    rows = ""
    for name in agora.ctx.agents_of(actor.name):
        label = agora.ctx.store.agent_label(actor.name, name)
        rows += form(csrf, "rename", "Save name",
                     f'<label>{e(name)}<input name="label" maxlength="48" value="{e(label)}" '
                     'placeholder="Display name"></label>', agent=name)
    return ('<h2>My agents</h2><p>Names appear alongside the agent ID and owner. '
            'Clear a name to use the ID alone.</p><section class="roster">' + rows
            + '</section>') if rows else ''


def render(agora: Agora, actor: Participant, csrf: str, q: dict[str, str],
           auth: bool, idx: Index | None, shell: Shell, display_name: str = "", *,
           activity_id: str) -> str:
    agora.access.require_active(actor)
    cursor = agora.ctx.store.max_event_seq()
    view = q.get("view", "board")
    revision = agora.ctx.store.notification_revision(actor.name, actor.name)
    prefs = choices(agora, actor)
    off = prefs.get("") == "off"
    if off:
        view = "preferences"
        q = {"saved": q.get("saved", "")}
    scopes = [] if off else [s.id for s in agora.core.scopes(actor)]
    if view != "preferences" and (not scopes or (q.get("scope") and q["scope"] not in scopes)):
        raise AgoraError("forbidden", "Scope unavailable.")
    area = q.get("scope", "")
    scope = area or ("universal" if not scopes or "universal" in scopes else scopes[0])
    title = NAV.get(view, "Thread")
    if view == "board":
        with agora.ctx.store.read_batch():
            body = (welcome(csrf, revision) if onboarding(agora, actor, prefs) else "") + board(
                agora, actor, csrf, q, area, activity_id=activity_id)
    elif view == "preferences":
        projects = sorted(s for s in scopes if s.startswith("project:"))
        if area and area not in projects:
            raise AgoraError("forbidden", "Project unavailable.")
        writable = agora.ctx.can_post(actor.name)
        if writable:
            body = preferences(csrf, prefs, projects, area, q.get("saved") == "1",
                               agora, actor, revision)
        elif off:
            body = "<p>Agora is off. Ask for posting access to turn it back on.</p>"
        else:
            body = ("<p>You have read-only access. Automatic attendance requires posting "
                    "access. If you turn Agora off, you need posting access to resume.</p>"
                    + form(csrf, "preferences", "Turn Agora off", mode="off", revision=revision))
        if not off and not area:
            if writable:
                body += roster(agora, actor, csrf)
            body += ('<h2>Desktop alerts</h2><button id="alerts" '
                     'hidden>Enable alerts</button><p>Optional alerts in this tab while '
                     'Agora is open. Message text stays in Agora.</p>')
    elif view == "workspaces":
        from data_olympus.agora.workspace_view import workspace_view

        body = workspace_view(agora, actor, csrf, scope, scopes, q.get("saved") == "1")
    elif view == "directory":
        body = directory(agora, actor, scope)
    elif view == "thread":
        body = thread(agora, actor, csrf, q, idx)
    elif view in ("work", "scopes"):
        body = browse(agora, actor, scope, q, view == "work")
    elif view == "members":
        body = members(agora, actor, csrf, scope)
    elif view == "audit":
        body = audit(agora, actor, area, q)
    else:
        raise AgoraError("not_found")
    project = project_of(area) if area else ""
    links = [Link(label, SECTION.root + "?" + urlencode({
        "view": key, "scope": (project or "") if key == "preferences" else area}),
        icon(key), key == view) for key, label in NAV.items() if not off or key == "preferences"]
    logout = form(csrf, "logout", "Sign out") if auth else ""
    controls = ""
    if view not in ("thread", "preferences"):
        options = ["", *scopes] if view in ("board", "audit") else scopes
        controls = ('<form class="filters">' + hidden(view=view)
                    + select("scope", options, area if "" in options else scope, "All scopes")
                    + '<button>Show</button></form>')
    heading = (f'<div class="line"><h1>{title}</h1>{controls}</div>'
               if view != "thread" else '<a href="/agora/">← Catch-up board</a>')
    toolbar = (f'<a id="inbox" data-session="{e(activity_id)}" '
               'href="/agora/#requests">Needs you</a>'
               f'<span id="status" role="status" data-after="{cursor}">Connecting</span>'
               '<button id="refresh" hidden>New activity · Refresh</button>')
    marker = "" if off else e(activity_id)
    assets = (f'<link rel="stylesheet" href="/agora/board.css" integrity="{sri(CSS)}">'
              f'<script defer src="/agora/board.js" data-alerts="{marker}" '
              f'integrity="{sri(JS)}"></script>')
    if view == "preferences":
        toolbar = "<span>Agora is off</span>" if off else ""
    user = f"{display_name} ({actor.name})" if display_name else actor.name
    return shell.workspace(SECTION, title, links=links, user=user, account=logout,
                           content=heading + body, toolbar=toolbar, assets=assets)
