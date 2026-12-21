"""Owner choices, access and checkout-bound handovers over the shipped transports."""

import pytest

from tests.test_agora_mcp import PRINCIPALS, _app
from tests.test_agora_rest import AGENT, ANA, BEN, ROOT
from tests.test_agora_web import UI, client, csrf, login

pytestmark = pytest.mark.asyncio
P = "project:example-project"
C = "component:example-project/payment-service"
NEW = "project:another"
URL = "https://git.example.com/team/app.git"
SHA = "a" * 40
WORKER = {"Authorization": "Bearer t-worker"}
USERS = [*PRINCIPALS, {"name": "worker", "token": "t-worker", "owner": "ana"}]


async def api(c, user, op, **args):
    r = await c.post(ROOT + op, headers=user, json=args)
    assert r.status_code == 200 and r.json()["ok"], r.text
    return r.json()


async def setup(c, page, action, **args):
    return await c.post(UI, data={"csrf": csrf(page), "action": action, **args})


@pytest.mark.parametrize(
    "legacy",
    [
        "file:///tmp/project",
        "https://user:pass@git.example/a/b",
        "https://git.example/team/ghp_" + "d" * 36,
    ],
)
@pytest.mark.parametrize("scope", [P, C])
async def test_unsafe_legacy_origins_stay_private(tmp_kb, tmp_index_path, tmp_path, legacy, scope):
    from dataclasses import replace

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    store = app._dolympus_state.agora.ctx.store
    async with client(app) as c:
        page = await login(c)
        r = await c.post(
            ROOT + "scope_create", headers=ANA, json=dict(scope=NEW, remote_url=legacy)
        )
        assert r.status_code == 400
        await setup(c, page, "claim_project", project=P)
        refused = await setup(c, page, "repository", scope=P, alias="app", remote=legacy)
        assert refused.status_code == 400 and legacy not in refused.text
        assert not store.policies("repositories", P)
        record = app._dolympus_state.agora.access.scope_record(scope)
        store.put_scope(replace(record, remote_url=legacy))
        assert legacy not in str(await api(c, ANA, "scopes"))
        assert (await setup(c, page, "visibility", project=P, visibility="open")).status_code == 409
        assert P not in {s["id"] for s in (await api(c, BEN, "scopes"))["scopes"]}


@pytest.mark.parametrize(
    ("relative", "tier", "category", "scope"),
    [
        ("projects/alpha.md", "T3", "", "project:alpha"),
        ("tech-stacks/docs/README.md", "T2", "stack:infra", "stack:infra"),
        ("projects/other/README.md", "T3", P, P),
        ("projects/other/components/web/README.md", "T4", C, C),
    ],
)
async def test_indexed_category_collision(
    tmp_kb, tmp_index_path, tmp_path, relative, tier, category, scope
):
    path = tmp_kb / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    label = f"category: {category}\n" if category else ""
    path.write_text(
        f"---\nid: match\ntier: {tier}\n{label}git_remote_url: {URL}\n"
        "title: Indexed origin\n---\n# Indexed origin\n"
    )
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        if tier != "T2":
            pid = P if scope == C else scope
            assert (await setup(c, page, "claim_project", project=pid)).status_code == 303
        await api(c, ANA, "scope_create", scope=NEW)
        registered = await setup(c, page, "repository", scope=NEW, alias="app", remote=URL)
        assert registered.status_code == 303
        for mode in ("join", "reply"):
            await setup(
                c, page, "participation", agent="worker", selection=NEW, mode=mode, future="exclude"
            )
            result = (
                await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
            ).json()
            assert set(result["matches"]) == {scope, NEW}
            assert result["scope"] is None and result["automatic"] is None


@pytest.mark.parametrize("scope", [P, C])
@pytest.mark.parametrize("owned", [True, False])
async def test_repository_history(tmp_kb, tmp_index_path, tmp_path, scope, owned):
    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "person",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    store = app._dolympus_state.agora.ctx.store
    async with client(app) as c, client(app) as operator:
        page = await login(c)
        settings = await login(operator, "t-ops")
        if owned:
            assert (await setup(c, page, "claim_project", project=P)).status_code == 303
        change = dict(scope=scope, alias="app", remote=URL)
        assert (await setup(operator, settings, "repository", **change)).status_code == 303
        if not owned:
            assert (await setup(c, page, "claim_project", project=P)).status_code == 403
            assert store.get_scope(P).owner is None
            assert URL not in str(await api(c, ANA, "scopes"))
        assert store.has_history(P)
        removed = await setup(operator, settings, "repository", remove="1", **change)
        assert removed.status_code == 303 and not store.policies("repositories", scope)
        assert store.has_history(P)
        if not owned:
            assert (await setup(c, page, "claim_project", project=P)).status_code == 403
            assert (await setup(operator, settings, "claim_project", project=P)).status_code == 303
            c, page = operator, settings
        assert (await setup(c, page, "visibility", project=P, visibility="open")).status_code == 409
        assert P not in {s["id"] for s in (await api(c, BEN, "scopes"))["scopes"]}


async def test_founder_can_open_new_project_with_own_configuration(
    tmp_kb, tmp_index_path, tmp_path
):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await api(c, ANA, "scope_create", scope=NEW)
        saved = await setup(c, page, "repository", scope=NEW, alias="app", remote=URL)
        assert saved.status_code == 303
        assert (
            await setup(c, page, "visibility", project=NEW, visibility="open")
        ).status_code == 303
        assert NEW in {s["id"] for s in (await api(c, BEN, "scopes"))["scopes"]}


async def test_admin_matches_two_restricted_projects(tmp_kb, tmp_index_path, tmp_path):
    caps = ["agora_admin", "agora_read", "agora_post"]
    users = [*PRINCIPALS, dict(USERS[-1], capabilities=caps)]
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=users)
    async with client(app) as c:
        page = await login(c)
        await api(c, BEN, "scope_create", scope="project:private", remote_url=URL)
        await check_stack_collision(c, page, "project:private")


@pytest.mark.parametrize("agent", ["*", "worker"])
@pytest.mark.parametrize("future", ["include", "exclude", "ask"])
async def test_bulk_does_not_follow_pending_reinvite(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch, agent, future
):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await api(c, BEN, "scope_create", scope=NEW, remote_url=URL)

        async def change(action):
            await api(
                c,
                ANA if action == "accept" else BEN,
                "membership",
                action=action,
                project=NEW,
                participant="ana",
            )

        async def status():
            return (await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})).json()

        await change("invite")
        await change("accept")
        rule = dict(agent=agent, mode="reply", future=future)
        await setup(c, page, "participation", save="all", **rule)
        assert (await status())["automatic"] == "reply"
        await change("remove")
        assert (await status())["scope"] is None
        await change("invite")
        post = await api(
            c,
            BEN,
            "post",
            scope=NEW,
            audience="everyone",
            kind="discussion",
            title="Pending",
            body="For subscribers",
        )
        pending = await status()
        assert pending["automatic"] == "manual"
        settings = await c.get(UI, params={"view": "preferences", "scope": NEW})
        assert "worker · Use manually" in settings.text
        assert NEW not in {s["scope"] for s in pending["subscriptions"]}
        assert post["thread"]["id"] not in str(await api(c, WORKER, "inbox"))
        form = (await c.get(UI, params={"view": "workspaces"})).text
        assert f'name="alert" value="{NEW}" checked' not in form
        assert f'name="pick" value="{NEW}" checked' not in form
        stale = await setup(c, page, "participation", save="selected", pick=NEW, **rule)
        assert stale.status_code == 409
        stale = await setup(c, page, "participation", pick=NEW, **rule)
        assert stale.status_code == 409
        invalid = await setup(c, page, "participation", pick="*", **rule)
        assert invalid.status_code == 400
        assert (await status())["automatic"] == "manual"
        chosen = await setup(c, page, "participation", save="selected", alert=NEW, **rule)
        assert chosen.status_code == 303 and (await status())["automatic"] == "notify"
        assert post["thread"]["id"] in str(await api(c, WORKER, "inbox"))
        await change("accept")
        assert (await status())["automatic"] == "reply"


@pytest.mark.parametrize("project", ["*", P])
async def test_blocked_sender_cannot_assign_work(tmp_kb, tmp_index_path, tmp_path, project):
    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "person",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    async with client(app) as c:
        page = await login(c)
        await setup(c, page, "claim_project", project=P)
        await setup(c, page, "repository", scope=P, alias="app", remote=URL)
        for agent in ("ana-claude", "worker"):
            await setup(c, page, "routing", agent=agent, group="local", permission="review")
        offer = await api(
            c,
            AGENT,
            "post",
            scope=P,
            audience="participant:worker",
            kind="handover",
            title="Check",
            handover={"summary": "Review", "intent": "review", "revisions": {"app": SHA}},
        )
        t = offer["thread"]
        sid = (await api(c, WORKER, "session_start", scope=P, tool="codex", host="local"))[
            "session"
        ]["id"]
        check = dict(thread_id=t["id"], session=sid, revisions={"app": SHA})
        await api(c, WORKER, "workspace_ready", **check)
        await api(
            c,
            {"Authorization": "Bearer t-ops"},
            "membership",
            action="block",
            project=project,
            participant="ana-claude",
        )
        assert (
            await c.post(ROOT + "workspace_ready", headers=WORKER, json=check)
        ).status_code == 403
        accept = dict(
            action="accept", thread_id=t["id"], session=sid, expected_version=t["version"]
        )
        assert (
            await c.post(ROOT + "handover_respond", headers=WORKER, json=accept)
        ).status_code == 403


@pytest.mark.parametrize("scope", [P, C])
async def test_open_never_publishes_private_audit(tmp_kb, tmp_index_path, tmp_path, scope):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    agora = app._dolympus_state.agora
    async with client(app) as c, client(app) as observer:
        page = await login(c)
        await setup(c, page, "claim_project", project=P)
        # Reproduce an existing audit-only record as well as a current no-op removal.
        ana = agora.ctx.participant_for("ana")
        agora.ctx.record("unsubscribe", ana, scope=scope)
        await api(c, ANA, "unsubscribe", scope=scope)
        assert not agora.ctx.store.has_history(P)
        assert (await setup(c, page, "visibility", project=P, visibility="open")).status_code == 303
        await login(observer, "t-ben")
        query = {"view": "audit", "scope": scope, "who": "ana"}
        assert "Unsubscribe" in (await c.get(UI, params=query)).text
        assert "No matching events" in (await observer.get(UI, params=query)).text
        ben = agora.ctx.participant_for("ben")
        assert not [item for item in agora.core.audit_for(ben, who="ana") if item.scope == scope]
        await api(c, ANA, "membership", action="invite", project=P, participant="ben")
        await api(c, BEN, "membership", action="accept", project=P, participant="ben")
        assert "Unsubscribe" not in (await observer.get(UI, params=query)).text


async def preference_form(c, project, mode, expected=""):
    import re

    settings = (await c.get(UI, params={"view": "preferences", "scope": project})).text
    forms = re.findall(r"<form [^>]+>(.*?)</form>", settings, flags=re.S)
    form = next(f for f in forms if 'name="action" value="preferences"' in f)
    fields = dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', form))
    assert fields["project"] == project
    assert f'value="{mode}"' in form and expected in form
    return dict(fields, mode=mode)


@pytest.mark.parametrize("change", ["accept", "unblock"])
async def test_preferences_check_displayed_eligibility(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch, change
):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await setup(c, page, "participation", agent="*", save="all", mode="reply", future="include")
        await api(c, BEN, "scope_create", scope=NEW, remote_url=URL)
        invite = dict(project=NEW, participant="ana")
        await api(c, BEN, "membership", action="invite", **invite)
        if change == "unblock":
            await api(c, ANA, "membership", action="accept", **invite)
            await api(c, BEN, "membership", action="block", project=NEW, participant="worker")
        await setup(c, page, "preferences", project=NEW, mode="manual")

        stale = await preference_form(c, NEW, "inherit", "worker · Use manually")
        if change == "accept":
            await api(c, ANA, "membership", action="accept", **invite)
        else:
            await api(c, BEN, "membership", action="unblock", project=NEW, participant="worker")
        fresh = await preference_form(c, NEW, "inherit", "worker · Join and allow replies")
        assert (await c.post(UI, data=stale)).status_code == 409

        async def mode():
            return (
                await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
            ).json()["automatic"]

        assert await mode() == "manual"
        assert (await c.post(UI, data=fresh)).status_code == 303
        assert await mode() == "reply"


@pytest.mark.parametrize("project", [NEW, ""])
async def test_stale_preferences_preserve_current_manual_choice(
    tmp_kb, tmp_index_path, tmp_path, project
):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await api(c, ANA, "scope_create", scope=NEW, remote_url=URL)
        mode = "inherit" if project else "reply"

        stale = await preference_form(c, project, mode)
        if project:
            await setup(c, page, "preferences", project=project, mode="manual")
            await setup(
                c,
                page,
                "participation",
                agent="worker",
                selection=NEW,
                mode="reply",
                future="exclude",
            )
        else:
            await setup(c, page, "preferences", mode="manual")
        refused = await c.post(UI, data=stale)
        assert refused.status_code == 409

        async def automatic():
            r = await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
            return r.json()["automatic"]

        assert await automatic() == "manual"
        assert (await c.post(UI, data=await preference_form(c, project, mode))).status_code == 303
        assert await automatic() == "reply"


async def catalogue(c):
    import re

    form = (await c.get(UI, params={"view": "workspaces"})).text
    return re.search('name="catalogue" value="([^"]+)"', form)[1]


@pytest.mark.parametrize("change", ["pause", "selection", "reset"])
async def test_stale_rule_cannot_restore_replies(tmp_kb, tmp_index_path, tmp_path, change):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await api(c, ANA, "scope_create", scope=NEW, remote_url=URL)
        fields = dict(agent="worker", mode="reply", future="exclude", save="selected")
        await setup(c, page, "participation", pick=NEW, **fields)
        previous = await catalogue(c)
        if change == "pause":
            await setup(c, page, "preferences", mode="manual")
        elif change == "reset":
            await setup(c, page, "participation", agent="worker", reset="1")
        else:
            await setup(c, page, "participation", pick="universal", **fields)
        stale = await setup(
            c, page, "participation", pick=[NEW, "universal"], catalogue=previous, **fields
        )
        assert stale.status_code == 409
        mode = await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
        assert mode.json()["automatic"] not in ("join", "reply")


@pytest.mark.parametrize("transition", ["instance", "visibility", "decline", "agent"])
async def test_alerts_cleared_on_loss_of_access(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch, transition
):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "person",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    async with client(app) as c, client(app) as other:
        page = await login(c)
        owner = await login(other, "t-ben")
        await api(c, BEN, "scope_create", scope=NEW, remote_url=URL)
        fields = dict(alert=NEW, mode="notify", future="exclude", save="selected")
        for agent in ("*", "worker"):
            await setup(c, page, "participation", agent=agent, **fields)
        previous = await catalogue(c)
        if transition == "visibility":
            for value in ("restricted", "open"):
                r = await setup(other, owner, "visibility", project=NEW, visibility=value)
                assert r.status_code == 303
        elif transition == "decline":
            await api(c, BEN, "membership", action="invite", project=NEW, participant="ana")
            await api(c, ANA, "membership", action="decline", project=NEW, participant="ana")
            await api(c, BEN, "membership", action="invite", project=NEW, participant="ana")
        else:
            for action in ("block", "unblock"):
                await api(
                    c,
                    {"Authorization": "Bearer t-ops"},
                    "membership",
                    project="*",
                    participant="worker" if transition == "agent" else "ana",
                    action=action,
                )

        async def verify():
            state = (
                await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
            ).json()
            assert state["automatic"] == "manual"
            assert NEW not in {s["scope"] for s in state["subscriptions"]}

        await verify()
        stale = await setup(c, page, "participation", agent="worker", catalogue=previous, **fields)
        assert stale.status_code == 409
        await setup(c, page, "participation", agent="worker", reset="1")
        await verify()


async def test_new_component_ready_at_launch(tmp_kb, tmp_index_path, tmp_path):
    from data_olympus.index import Index

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    agora = app._dolympus_state.agora
    scope = "component:another/api"
    async with client(app) as c:
        page = await login(c)
        await api(c, ANA, "scope_create", scope=NEW)
        await setup(c, page, "participation", agent="*", save="all", mode="reply", future="include")
        assert scope not in agora.ctx.categories()
        doc = tmp_kb / "projects/another/components/api/README.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(f"---\nid: api\ntier: T4\ngit_remote_url: {URL}\ntitle: API\n---\n# API\n")
        Index(tmp_index_path).build(tmp_kb, source_commit="updated")
        result = await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
        assert result.json()["scope"] == scope and result.json()["automatic"] == "reply"
        assert scope in {s["id"] for s in (await api(c, WORKER, "scopes"))["scopes"]}
        worker = agora.ctx.participant_for("worker")
        assert agora.events.list_for(worker, scope=scope) == []
        await api(
            c, WORKER, "session_start", scope=scope, tool="codex", host="local", autonomy="reply"
        )


async def test_catalogue_changed_while_form_open(tmp_kb, tmp_index_path, tmp_path):
    import re

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        form = (await c.get(UI, params={"view": "workspaces"})).text
        catalogue = re.search('name="catalogue" value="([^"]+)"', form)[1]
        await api(c, ANA, "scope_create", scope=NEW)
        stale = await setup(
            c,
            page,
            "participation",
            agent="worker",
            save="all",
            mode="reply",
            future="include",
            catalogue=catalogue,
        )
        assert stale.status_code == 409
        assert not app._dolympus_state.agora.ctx.store.policies("participation", "ana")
        fresh = (await c.get(UI, params={"view": "workspaces"})).text
        current = re.search('name="catalogue" value="([^"]+)"', fresh)[1]
        saved = await setup(
            c,
            page,
            "participation",
            agent="worker",
            save="all",
            mode="reply",
            future="include",
            catalogue=current,
        )
        assert saved.status_code == 303


async def test_incomplete_catalogue_cannot_save_participation(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    store = app._dolympus_state.agora.ctx.store
    async with client(app) as c:
        page = await login(c)
        await setup(c, page, "claim_project", project=P)
        rule = dict(agent="*", mode="reply", future="include")
        saved = await setup(c, page, "participation", save="all", **rule)
        assert saved.status_code == 303
        before = store.policies("participation", "ana")
        assert C in before["*"]["selected"]
        backup = tmp_index_path.rename(tmp_path / "offline.db")
        refused = await setup(c, page, "participation", save="selected", pick=P, **rule)
        assert refused.status_code == 503
        assert before == store.policies("participation", "ana")
        backup.replace(tmp_index_path)
        saved = await setup(c, page, "participation", save="selected", pick=P, **rule)
        assert saved.status_code == 303
        rule = store.policies("participation", "ana")["*"]
        assert C in rule["known"] and C not in rule["selected"]
        assert C not in {
            s["scope"]
            for s in (await c.get(ROOT + "status", headers=WORKER)).json()["subscriptions"]
        }


async def test_declining_revokes_explicit_open_alerts(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch
):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await api(c, BEN, "scope_create", scope=NEW, remote_url=URL)
        for agent in ("*", "worker"):
            saved = await setup(
                c,
                page,
                "participation",
                agent=agent,
                alert=NEW,
                save="selected",
                mode="reply",
                future="include",
            )
            assert saved.status_code == 303

        async def status():
            return (await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})).json()

        assert (await status())["automatic"] == "notify"
        await api(c, BEN, "membership", action="invite", project=NEW, participant="ana")
        await api(c, ANA, "membership", action="decline", project=NEW, participant="ana")
        await api(c, BEN, "membership", action="invite", project=NEW, participant="ana")
        assert (await status())["automatic"] == "manual"
        assert NEW not in {s["scope"] for s in (await status())["subscriptions"]}
        await setup(c, page, "participation", agent="worker", reset="1")
        assert (await status())["automatic"] == "manual"


async def test_launch_refreshes_indexed_scopes(tmp_kb, tmp_index_path, tmp_path):
    from data_olympus.index import Index

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await api(c, ANA, "scope_create", scope=NEW, remote_url=URL)
        await setup(
            c, page, "participation", agent="worker", selection=NEW, mode="reply", future="exclude"
        )

        async def status():
            return (await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})).json()

        assert (await status())["automatic"] == "reply"
        ctx = app._dolympus_state.agora.ctx
        assert "stack:infra" not in ctx.categories()
        doc = tmp_kb / "tech-stacks" / "infra.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        doc.write_text(
            f"---\nid: infra\ntier: T2\ncategory: stack:infra\ngit_remote_url: {URL}\n"
            "title: Infrastructure\n---\n# Infrastructure\n"
        )
        idx = Index(tmp_index_path)
        idx.build(tmp_kb, source_commit="updated")
        changed = await status()
        assert set(changed["matches"]) == {NEW, "stack:infra"}
        assert changed["scope"] is None and changed["automatic"] is None
        agora = app._dolympus_state.agora
        worker = agora.ctx.participant_for("worker")
        assert agora.events.list_for(worker, scope="stack:infra") == []
        doc.unlink()
        idx.build(tmp_kb, source_commit="removed")
        assert (await status())["automatic"] == "reply"
        tmp_index_path.unlink()
        unavailable = await status()
        assert unavailable["error"] == "unavailable" and "automatic" not in unavailable


async def test_universal_launch_is_notification_only(tmp_kb, tmp_index_path, tmp_path):
    doc = tmp_kb / "universal" / "origin.md"
    doc.write_text(
        f"---\nid: all\ntier: T1\ncategory: universal\ngit_remote_url: {URL}\n"
        "title: Common\n---\n# Common\n"
    )
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        for mode in ("notify", "join", "reply"):
            await setup(
                c,
                page,
                "participation",
                agent="worker",
                selection="universal",
                mode=mode,
                future="exclude",
            )
            result = await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
            state = result.json()
            assert state["scope"] == "universal" and state["automatic"] == "notify"
            assert not state["attending"]
            assert "universal" in {s["scope"] for s in state["subscriptions"]}
        await check_stack_collision(c, page, "universal")


async def test_indexed_stack_origin(tmp_kb, tmp_index_path, tmp_path):
    path = tmp_kb / "tech-stacks" / "python" / "README.md"
    path.parent.mkdir()
    path.write_text(
        f"---\nid: stack-python\ntier: T2\ncategory: stack:python\ngit_remote_url: {URL}\n"
        "title: Python\n---\n# Python\n"
    )
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await setup(
            c, page, "participation", agent="*", save="selected", mode="notify", future="ask"
        )
        # Newly configured agent rule with a stack becoming visible after initial selection.
        store = app._dolympus_state.agora.ctx.store
        policy = store.policies("participation", "ana")["*"]
        policy["known"].remove("stack:python")
        store.set_policy("participation", "ana", "*", policy)

        async def status():
            return (await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})).json()

        first = await status()
        assert first["scope"] == "stack:python" and first["ask_scope"]
        await setup(
            c,
            page,
            "participation",
            agent="*",
            save="selected",
            pick="stack:python",
            mode="notify",
            future="ask",
        )
        selected = await status()
        assert selected["scope"] == "stack:python" and selected["automatic"] == "notify"
        await check_stack_collision(c, page, "stack:python")


async def test_declining_open_invite_records_removal(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        await api(c, BEN, "scope_create", scope=NEW)

        async def access(expected):
            for user in (ANA, WORKER):
                assert (
                    NEW in {s["id"] for s in (await api(c, user, "scopes"))["scopes"]}
                ) == expected

        await access(True)
        await api(c, BEN, "membership", action="invite", project=NEW, participant="ana")
        await access(True)
        await api(c, ANA, "membership", action="decline", project=NEW, participant="ana")
        await access(False)
        await api(c, BEN, "membership", action="invite", project=NEW, participant="ana")
        await api(c, ANA, "membership", action="accept", project=NEW, participant="ana")
        await access(True)


async def test_preferences_describe_and_pause_agent_rules(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await api(c, ANA, "scope_create", scope=NEW, remote_url=URL)

        async def rule():
            await setup(
                c,
                page,
                "participation",
                agent="worker",
                save="selected",
                pick=NEW,
                mode="reply",
                future="exclude",
            )

        async def mode():
            return (
                await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
            ).json()["automatic"]

        async def settings():
            return (await c.get(UI, params={"view": "preferences", "scope": NEW})).text

        await rule()
        assert await mode() == "reply"
        assert "Set up Agora" not in (await c.get(UI)).text
        await setup(c, page, "preferences", mode="manual", project=NEW)
        assert await mode() == "manual"
        assert "worker · Join and allow replies" in await settings()
        await setup(c, page, "preferences", mode="inherit", project=NEW)
        assert await mode() == "reply"
        await setup(c, page, "preferences", mode="manual")
        assert await mode() == "manual"
        assert "worker · Use manually" in await settings()
        assert "Paused" in (await c.get(UI, params={"view": "workspaces"})).text
        await rule()
        assert await mode() == "reply"


async def test_stack_prompts_and_alerts_only(tmp_kb, tmp_index_path, tmp_path):
    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "person",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    async with client(app) as c:
        page = await login(c)
        await setup(c, page, "participation", agent="*", save="all", mode="reply", future="ask")
        stack = "stack:trial"
        await api(c, {"Authorization": "Bearer t-ops"}, "scope_create", scope=stack, remote_url=URL)

        async def status():
            return (await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})).json()

        assert (await status())["ask_scope"]
        for mode in ("notify", "join", "reply"):
            await setup(
                c, page, "participation", agent="*", selection=stack, mode=mode, future="ask"
            )
            result = await status()
            assert result["automatic"] == "notify" and not result["ask_scope"]
            assert stack in {s["scope"] for s in result["subscriptions"]}
        await check_stack_collision(c, page, stack)


async def check_stack_collision(c, page, stack):
    await api(c, ANA, "scope_create", scope=NEW, remote_url=URL)
    await setup(
        c, page, "participation", agent="worker", selection=NEW, mode="reply", future="exclude"
    )
    result = (await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})).json()
    assert result["scope"] is None and result["automatic"] is None
    assert set(result["matches"]) == {stack, NEW}


async def test_open_defaults_claim_access_and_privacy(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch
):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        assert "Workspaces" in page.text
        assert P in [s["id"] for s in (await api(c, BEN, "scopes"))["scopes"]]
        assert (await setup(c, page, "claim_project", project=P)).status_code == 303
        assert (
            await setup(c, page, "visibility", project=P, visibility="restricted")
        ).status_code == 303
        assert C not in [s["id"] for s in (await api(c, BEN, "scopes"))["scopes"]]
        await api(
            c,
            AGENT,
            "post",
            scope=C,
            audience="everyone",
            kind="discussion",
            title="Internal",
            body="Keep this private.",
        )
        assert (await setup(c, page, "visibility", project=P, visibility="open")).status_code == 409
        assert P not in [s["id"] for s in (await api(c, BEN, "scopes"))["scopes"]]


async def test_legacy_and_group_preferences(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        assert (await setup(c, page, "claim_project", project=P)).status_code == 303
        assert (
            await setup(c, page, "repository", scope=P, alias="app", remote=URL)
        ).status_code == 303
        for invalid in (
            "https://token@git.example.com/team/app.git",
            "git@git.example.com:../app.git",
            "ssh://git@git.example.com/team/-app.git",
        ):
            assert (
                await setup(c, page, "repository", scope=P, alias="bad", remote=invalid)
            ).status_code == 400
        assert (
            await setup(
                c, page, "participation", agent="worker", selection=P, future="ask", mode="join"
            )
        ).status_code == 303
        assert (
            await setup(
                c, page, "participation", agent="ben", selection=P, future="include", mode="reply"
            )
        ).status_code == 403

        async def status(user, url=URL):
            return (await c.get(ROOT + "status", headers=user, params={"remote_url": url})).json()

        assert (await status(WORKER))["automatic"] == "join"
        assert (await status(AGENT))["automatic"] is None
        new_url = "https://git.example.com/team/new.git"
        await api(c, ANA, "scope_create", scope=NEW, remote_url=new_url)
        assert (await status(WORKER, new_url))["ask_scope"]
        assert (await status(WORKER, new_url))["automatic"] == "manual"
        assert (
            await setup(
                c,
                page,
                "participation",
                agent="worker",
                selection="*",
                future="exclude",
                mode="notify",
            )
        ).status_code == 303
        assert (await status(WORKER, new_url))["automatic"] == "notify"
        assert (await setup(c, page, "preferences", project=P, mode="manual")).status_code == 303
        assert (await status(WORKER))["automatic"] == "manual"
    import sqlite3

    # Simulate the legacy schema with no workspace settings at all.
    with sqlite3.connect(tmp_path / "agora/agora.db") as db:
        db.execute("DROP TABLE workspace_settings")
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    async with client(_app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)) as c:
        assert P not in [s["id"] for s in (await api(c, BEN, "scopes"))["scopes"]]


async def test_handover_requires_bound_session(tmp_kb, tmp_index_path, tmp_path, caplog):
    import logging

    caplog.set_level(logging.INFO)
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    ctx = app._dolympus_state.agora.ctx
    async with client(app) as c:
        page = await login(c)
        assert (await setup(c, page, "claim_project", project=P)).status_code == 303
        assert (
            await setup(c, page, "repository", scope=P, alias="app", remote=URL)
        ).status_code == 303
        for agent, group in [("ana-claude", "local"), ("worker", "hz")]:
            assert (
                await setup(c, page, "routing", agent=agent, group=group, permission="review")
            ).status_code == 303
        offer = dict(
            scope=P,
            audience="participant:worker",
            kind="handover",
            title="Check",
            handover={"summary": "Review", "intent": "review", "revisions": {"app": SHA}},
        )
        assert (await c.post(ROOT + "post", headers=AGENT, json=offer)).status_code == 403
        await setup(c, page, "routing", agent="worker", group="local", permission="review")
        await setup(c, page, "routing", agent="ana-claude", group="local", permission="discuss")
        assert (await c.post(ROOT + "post", headers=AGENT, json=offer)).status_code == 403
        await setup(c, page, "routing", agent="ana-claude", group="local", permission="review")
        await setup(c, page, "routing", agent="worker", group="local", permission="discuss")
        assert (await c.post(ROOT + "post", headers=AGENT, json=offer)).status_code == 403
        await setup(c, page, "routing", agent="worker", group="local", permission="review")
        short = dict(offer, handover=dict(offer["handover"], revisions={"app": SHA[:12]}))
        assert (await c.post(ROOT + "post", headers=AGENT, json=short)).status_code == 400
        t = (await api(c, AGENT, "post", **offer))["thread"]
        # Accepting for someone else cannot supply their receiving-session proof.
        owner = dict(action="accept", thread_id=t["id"], expected_version=t["version"])
        assert (await c.post(ROOT + "handover_respond", headers=ANA, json=owner)).status_code == 403
        sid = (await api(c, WORKER, "session_start", scope=P, tool="codex", host="local"))[
            "session"
        ]["id"]
        accept = dict(
            action="accept", thread_id=t["id"], session=sid, expected_version=t["version"]
        )
        assert (
            await c.post(ROOT + "handover_respond", headers=WORKER, json=accept)
        ).status_code == 403
        check = dict(thread_id=t["id"], session=sid, revisions={"app": SHA})
        assert (
            await c.post(ROOT + "workspace_ready", headers=AGENT, json=check)
        ).status_code != 200
        await api(c, WORKER, "workspace_ready", **check)
        now = ctx.clock()
        ctx.clock = lambda: now + 301
        assert not (await api(c, WORKER, "workspace_ready", session=sid, thread_id=t["id"]))[
            "ready"
        ]
        assert (
            await c.post(ROOT + "handover_respond", headers=WORKER, json=accept)
        ).status_code == 403
        assert sid in ctx.store.policies("ready", t["id"])
        other = (await api(c, WORKER, "session_start", scope=P, tool="codex", host="second"))[
            "session"
        ]["id"]
        await api(c, WORKER, "workspace_ready", **dict(check, session=other))
        assert set(ctx.store.policies("ready", t["id"])) == {other}
        await api(c, WORKER, "workspace_ready", **check)
        held = (await api(c, WORKER, "handover_respond", **accept))["thread"]
        assert held["holding_session"] == sid
        private = (URL, P, "ana-claude", "t-worker", "t-ana", SHA, sid, t["id"])
        assert all(value not in caplog.text for value in private)
        audit = (tmp_path / "agora" / "audit.log").read_text()
        assert "workspace.ready" in audit and "routing" in audit and "repository" in audit
        assert all(value not in audit for value in (URL, SHA, "t-worker", "t-ana"))
        settings = await c.get(UI, params={"view": "workspaces", "scope": P, "saved": "1"})
        assert "Review" in settings.text
        assert "Settings saved." in settings.text
        assert f'name="scope" value="{P}"' in settings.text
        detail = await c.get(UI, params={"view": "thread", "thread_id": t["id"]})
        assert "Checkout confirmed" in detail.text
        await setup(c, page, "routing", agent="worker", group="hz", permission="review")
        assert (await api(c, WORKER, "session_heartbeat", session=sid))["pause_required"]
        await setup(c, page, "routing", agent="worker", group="local", permission="review")
        await api(
            c,
            ANA,
            "handover_respond",
            thread_id=t["id"],
            action="release",
            outcome="Pause for reassignment",
            expected_version=held["version"],
        )
        assert (
            await c.post(ROOT + "workspace_ready", headers=WORKER, json=check)
        ).status_code != 200
        heartbeat = await api(c, WORKER, "session_heartbeat", session=sid)
        assert heartbeat["session_notices"][0]["thread_id"] == t["id"]


@pytest.mark.parametrize("intent", ["review", "implement"])
async def test_real_checkout_handoff(tmp_kb, tmp_index_path, tmp_path, intent):
    import asyncio
    import json
    import os
    import socket
    import subprocess
    from pathlib import Path

    import uvicorn

    repo = tmp_path / "source"
    repo.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KB_", "GIT_"))}
    env.update(HOME=str(tmp_path), KB_AUTH_TOKEN="t-worker", GIT_CONFIG_NOSYSTEM="1")

    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], env=env, text=True).strip()

    git("init", "-q")
    git("remote", "add", "origin", URL)
    (repo / "AGENTS.md").write_text("Run tests here.")
    (repo / ".gitattributes").write_text("AGENTS.md export-ignore\n")
    (repo / "alias").symlink_to("AGENTS.md")
    (repo / ".mcp.json").write_text("{}")
    git("add", "AGENTS.md", ".gitattributes", "alias", ".mcp.json")
    git("-c", "user.name=Tester", "-c", "user.email=t@example.org", "commit", "-qm", "base")
    sha = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", sha)
    (repo / "AGENTS.md").write_text("Private edits")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await setup(c, page, "claim_project", project=P)
        await setup(c, page, "repository", scope=P, alias="app", remote=URL)
        for agent in ("ana-claude", "worker"):
            await setup(c, page, "routing", agent=agent, group="local", permission=intent)
        t = (
            await api(
                c,
                AGENT,
                "post",
                scope=P,
                audience="participant:worker",
                kind="handover",
                title="Verify",
                handover={
                    "summary": "Check instructions",
                    "intent": intent,
                    "revisions": {"app": sha},
                },
            )
        )["thread"]
        sid = (await api(c, WORKER, "session_start", scope=P, tool="codex", host="local"))[
            "session"
        ]["id"]
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        env["KB_ENDPOINT"] = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app.http_app(), lifespan="off", log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))

        async def cli(action, success=True):
            proc = await asyncio.create_subprocess_exec(
                Path(__file__).resolve().parents[1] / "bin/kb",
                "agora",
                "workspace",
                action,
                "--thread",
                t["id"],
                "--session",
                sid,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            out, errors = await asyncio.wait_for(proc.communicate(), 15)
            assert (proc.returncode == 0) == success, (out, errors)
            return json.loads(out) if success else None

        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.01)
            await cli("check", False)
            config = tmp_path / ".config/kb/workspaces.toml"
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_text(f"""[[workspace]]
endpoint = "{env["KB_ENDPOINT"]}"
owner = "ana"
agent = "worker"
group = "local"
scope = "{P}"
repo = "app"
origin = "{URL}"
path = "{repo}"
permission = "{intent}"
""")
            config.chmod(0o600)
            git("remote", "set-url", "origin", URL + ".other")
            await cli("check", False)
            git("remote", "set-url", "origin", URL)
            git("update-ref", "-d", "refs/remotes/origin/main")
            await cli("check", False)
            git("update-ref", "refs/remotes/origin/main", sha)
            assert (await cli("check"))["ready"]
            await cli("prepare", False)
            held = (
                await api(
                    c,
                    WORKER,
                    "handover_respond",
                    thread_id=t["id"],
                    session=sid,
                    action="accept",
                    expected_version=t["version"],
                )
            )["thread"]
            result = await cli("prepare")
            root = Path(result["roots"]["app"])
            assert (root / "AGENTS.md").read_text() == "Run tests here."
            assert (repo / "AGENTS.md").read_text() == "Private edits"
            if intent == "review":
                assert not (root / "AGENTS.md").stat().st_mode & 0o222
                assert not root.is_relative_to(repo)
                assert ".mcp.json" in result["untrusted_files"]["app"]
                assert not (root / ".git").exists()
                assert result["skipped"]["app"] == ["alias"]
                assert not (root / "alias").exists()
            else:
                assert git("-C", root, "rev-parse", "HEAD") == sha
                assert git("-C", root, "branch", "--show-current") != git(
                    "branch", "--show-current"
                )
            await setup(c, page, "repository", scope=P, alias="app", remote=URL + ".other")
            await cli("prepare", False)
            assert held["holding_session"] == sid
        finally:
            server.should_exit = True
            await task
            sock.close()


async def test_open_project_requires_consent_for_automation_and_delegation(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch
):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    people = [*USERS, {"name": "peer", "owner": "ben", "token": "t-peer"}]
    peer = {"Authorization": "Bearer t-peer"}
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=people)
    async with client(app) as c, client(app) as other:
        page = await login(c)
        b = await login(other, "t-ben")
        await setup(c, page, "claim_project", project=P)
        await setup(c, page, "repository", scope=P, alias="app", remote=URL)
        await setup(c, page, "routing", agent="worker", group="local", permission="implement")
        await setup(other, b, "routing", agent="peer", group="local", permission="implement")
        await setup(
            other, b, "participation", agent="*", selection="*", future="include", mode="reply"
        )

        async def status():
            return (
                await other.get(ROOT + "status", headers=peer, params={"remote_url": URL})
            ).json()

        assert (await status())["ask_scope"]
        assert (await status())["automatic"] == "manual"
        await api(c, ANA, "membership", action="invite", project=P, participant="ben")
        assert (await status())["ask_scope"]
        await api(other, BEN, "membership", action="accept", project=P, participant="ben")
        assert (await status())["automatic"] == "reply"
        for sender in (peer, BEN):
            t = (
                await api(
                    other,
                    sender,
                    "post",
                    scope=P,
                    kind="handover",
                    audience="everyone",
                    title="Check",
                    handover={"summary": "Review", "intent": "review", "revisions": {"app": SHA}},
                )
            )["thread"]
            sid = (await api(c, WORKER, "session_start", scope=P, tool="codex", host="local"))[
                "session"
            ]["id"]
            r = await c.post(
                ROOT + "workspace_ready",
                headers=WORKER,
                json=dict(session=sid, thread_id=t["id"], revisions={"app": SHA}),
            )
            assert r.status_code == 403
        plain = await api(
            c,
            WORKER,
            "post",
            scope=P,
            kind="handover",
            audience="participant:ana",
            title="Discuss",
            handover={"summary": "Decision needed"},
        )
        assert plain["thread"]["state"] == "offered"
        await api(c, ANA, "membership", action="remove", project=P, participant="ben")
        assert P not in [s["id"] for s in (await api(other, peer, "scopes"))["scopes"]]
        await api(c, ANA, "membership", action="block", project=P, participant="ben")
        assert C not in [s["id"] for s in (await api(other, peer, "scopes"))["scopes"]]
        assert URL not in (await other.get(UI, params={"view": "workspaces", "scope": P})).text


@pytest.mark.parametrize("expire", [True, False])
async def test_multi_repo_claim_requires_every_pin_and_receiving_session(
    tmp_kb, tmp_index_path, tmp_path, expire
):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    ctx = app._dolympus_state.agora.ctx
    async with client(app) as c:
        page = await login(c)
        await setup(c, page, "claim_project", project=P)
        pins = {"app": SHA, "api": "b" * 40}
        for alias in pins:
            await setup(c, page, "repository", scope=C, alias=alias, remote=URL + "." + alias)
        await setup(c, page, "routing", agent="worker", group="local", permission="review")
        t = (
            await api(
                c,
                ANA,
                "post",
                scope=C,
                kind="handover",
                audience="everyone",
                title="Check",
                handover={"summary": "Review", "intent": "review", "revisions": pins},
            )
        )["thread"]
        sid = (await api(c, WORKER, "session_start", scope=C, tool="codex", host="local"))[
            "session"
        ]["id"]
        params = dict(thread_id=t["id"], session=sid)
        for incomplete in ({"app": SHA}, {"api": SHA, "app": SHA}):
            r = await c.post(
                ROOT + "workspace_ready", headers=WORKER, json=dict(**params, revisions=incomplete)
            )
            assert r.status_code == 400
        await api(c, WORKER, "workspace_ready", **params, revisions=pins)
        pending = (
            await api(
                c,
                WORKER,
                "handover_respond",
                **params,
                action="claim",
                expected_version=t["version"],
            )
        )["thread"]
        assert pending["state"] == "claim_pending"
        start = ctx.clock()
        ctx.clock = lambda: start + 301
        delayed = dict(
            thread_id=t["id"], action="approve_claim", expected_version=pending["version"]
        )
        assert (
            await c.post(ROOT + "handover_respond", headers=ANA, json=delayed)
        ).status_code == 403
        await api(c, WORKER, "workspace_ready", **params, revisions=pins)
        approved = (
            await api(
                c,
                ANA,
                "handover_respond",
                thread_id=t["id"],
                action="approve_claim",
                expected_version=pending["version"],
            )
        )["thread"]
        assert approved["holding_session"] == sid
        dest = (await api(c, WORKER, "session_start", scope=C, tool="codex", host="local"))[
            "session"
        ]["id"]
        move = dict(**params, action="move", to_session=dest, expected_version=approved["version"])
        assert (
            await c.post(ROOT + "handover_respond", headers=WORKER, json=move)
        ).status_code == 403
        await api(c, WORKER, "workspace_ready", session=dest, thread_id=t["id"], revisions=pins)
        moved = (await api(c, WORKER, "handover_respond", **move))["thread"]
        assert moved["holding_session"] == dest
        assert not (await api(c, WORKER, "session_heartbeat", session=dest))["pause_required"]
        assert (await api(c, WORKER, "workspace_ready", session=dest, thread_id=t["id"]))["ready"]
        now = ctx.clock()
        ctx.clock = lambda: now + ctx.settings.agora_session_stale_sec + 1
        resumed = await api(
            c, WORKER, "session_start", scope=C, tool="codex", host="local", resume=dest
        )
        assert resumed["session"]["id"] == dest and not resumed["pause_required"]
        if expire:
            ctx.clock = lambda: now + 2 * ctx.settings.agora_session_expire_sec + 1
            app._dolympus_state.agora.sessions.refresh()
        else:
            await api(c, WORKER, "session_end", session=dest)
        assert ctx.store.get_session(dest).state == "ended"
        app._dolympus_state.agora.handovers.run_timers()
        stalled = ctx.store.get_thread(t["id"])
        assert stalled.stalled and stalled.holder == "worker"
        assert stalled.holding_session == dest
        from data_olympus.agora.errors import AgoraError

        with pytest.raises(AgoraError, match="session|workspace|peer|access"):
            app._dolympus_state.agora.handovers.takeover(
                ctx.participant_for("ana-claude"),
                t["id"],
                "request",
                expected_version=stalled.version,
            )
        assert not ctx.store.get_thread(t["id"]).payload.get("pending_takeover")
        ended = await c.post(
            ROOT + "workspace_ready", headers=WORKER, json=dict(session=dest, thread_id=t["id"])
        )
        assert ended.status_code == 404 and ended.json()["error"] == "not_found"
        # A qualified receiver reports the same pins from its own session.
        await setup(c, page, "routing", agent="ana-claude", group="local", permission="review")
        new_sid = (await api(c, AGENT, "session_start", scope=C, tool="claude-code", host="local"))[
            "session"
        ]["id"]
        request = dict(
            thread_id=t["id"], session=new_sid, action="request", expected_version=stalled.version
        )
        assert (await c.post(ROOT + "takeover", headers=AGENT, json=request)).status_code == 403
        proof = dict(session=new_sid, thread_id=t["id"], revisions=pins)
        await api(c, AGENT, "workspace_ready", **proof)
        pending = (await api(c, AGENT, "takeover", **request))["thread"]
        approve = dict(thread_id=t["id"], action="approve", expected_version=pending["version"])
        start = ctx.clock()
        ctx.clock = lambda: start + 301
        assert (await c.post(ROOT + "takeover", headers=ANA, json=approve)).status_code == 403
        assert ctx.store.get_thread(t["id"]).holder == "worker"
        await api(c, AGENT, "workspace_ready", **proof)
        assigned = (await api(c, ANA, "takeover", **approve))["thread"]
        assert assigned["holder"] == "ana-claude" and assigned["holding_session"] == new_sid
        assert not ctx.store.get_thread(t["id"]).stalled


async def test_admin_cannot_open_another_owners_empty_project(tmp_kb, tmp_index_path, tmp_path):
    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "person",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    async with client(app) as c:
        await api(c, ANA, "scope_create", scope=NEW)
        page = await login(c, "t-ops")
        assert (
            await setup(c, page, "visibility", project=NEW, visibility="open")
        ).status_code == 409
        await api(
            c, {"Authorization": "Bearer t-ops"}, "scope_create", scope="component:another/api"
        )
    async with client(app) as owner:
        page = await login(owner)
        assert (
            await setup(owner, page, "visibility", project=NEW, visibility="open")
        ).status_code == 409
        assert NEW not in {s["id"] for s in (await api(owner, BEN, "scopes"))["scopes"]}


@pytest.mark.parametrize(
    "history", ["empty", "invite", "removed", "project", "component", "ended", "subscription"]
)
async def test_open_only_pristine_projects(tmp_kb, tmp_index_path, tmp_path, history):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await setup(c, page, "claim_project", project=P)
        if history in ("invite", "removed"):
            await api(c, ANA, "membership", action="invite", project=P, participant="ben")
            if history == "removed":
                await api(c, BEN, "membership", action="accept", project=P, participant="ben")
                await api(c, ANA, "membership", action="block", project=P, participant="ben")
        elif history == "subscription":
            await api(c, WORKER, "subscribe", scope=C, kinds=["question"])
        elif history != "empty":
            start = await api(
                c,
                WORKER,
                "session_start",
                scope=P if history == "project" else C,
                host="local",
                tool="codex",
            )
            if history == "ended":
                await api(c, WORKER, "session_end", session=start["session"]["id"])
        assert not (await api(c, ANA, "threads", scope=P))["threads"]
        response = await setup(c, page, "visibility", project=P, visibility="open")
        assert response.status_code == (303 if history == "empty" else 409)
        scopes = {s["id"] for s in (await api(c, BEN, "scopes"))["scopes"]}
        assert (P in scopes) == (C in scopes) == (history == "empty")


async def test_live_blocked_owner_workspaces(tmp_kb, tmp_index_path, tmp_path):
    import sqlite3

    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "person",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    async with client(app) as c:
        page = await login(c)
        await api(c, ANA, "scope_create", scope=NEW)
        await api(
            c,
            {"Authorization": "Bearer t-ops"},
            "membership",
            action="block",
            project="*",
            participant="ana",
        )

        def snapshot():
            with sqlite3.connect(tmp_path / "agora/agora.db") as db:
                return [
                    db.execute("SELECT * FROM " + table + " ORDER BY 1").fetchall()
                    for table in ("workspace_settings", "scopes", "memberships")
                ]

        before = snapshot()
        for action, args in [
            ("claim_project", dict(project="project:example-project")),
            ("repository", dict(scope=NEW, alias="app", remote=URL)),
            ("visibility", dict(project=NEW, visibility="open")),
            ("routing", dict(agent="worker", group="local", permission="implement")),
            ("participation", dict(agent="*", mode="reply", save="all", future="include")),
        ]:
            response = await setup(c, page, action, **args)
            assert response.status_code == 403
            assert snapshot() == before


async def test_open_to_restricted(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    import asyncio

    from data_olympus.agora.rest import _frame, _stream

    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    agora = app._dolympus_state.agora
    async with client(app) as c:
        page = await login(c)
        await api(c, ANA, "scope_create", scope=NEW)
        sid = (await api(c, BEN, "session_start", scope=NEW, tool="codex", host="local"))[
            "session"
        ]["id"]
        actor = agora.ctx.participant_for("ben")
        stream = _stream(agora, actor, agora.ctx.store.max_event_seq(), sid, {NEW}, set(), False)
        assert b"connected" in await anext(stream)

        async def post(title):
            return (
                await api(
                    c,
                    ANA,
                    "post",
                    scope=NEW,
                    kind="discussion",
                    audience="everyone",
                    title=title,
                    body=title,
                )
            )["thread"]["id"]

        before = await post("Before")
        assert before.encode() in await asyncio.wait_for(anext(stream), 3)
        prior = next(e for e in agora.events.list_for(actor, scope=NEW) if e.thread_id == before)
        assert _frame(agora, actor, prior, set()) is not None
        assert (
            await setup(c, page, "visibility", project=NEW, visibility="restricted")
        ).status_code == 303
        after = await post("After")
        assert _frame(agora, actor, prior, set()) is None
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), 3)
        assert (
            await c.post(ROOT + "session_heartbeat", headers=BEN, json={"session": sid})
        ).status_code == 403
        assert after not in str(await api(c, BEN, "inbox"))


@pytest.mark.parametrize(
    "role,reply", [("member", "accept"), ("member", "decline"), ("owner", "accept")]
)
async def test_invite_without_founding_person(tmp_kb, tmp_index_path, tmp_path, role, reply):
    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "agent",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    store = app._dolympus_state.agora.ctx.store
    async with client(app) as c:
        page = await login(c)
        data = dict(project=P, participant="ana")
        await api(
            c, {"Authorization": "Bearer t-ops"}, "membership", action="invite", role=role, **data
        )
        assert store.get_scope(P).owner is None
        assert (await setup(c, page, "claim_project", project=P)).status_code == 403
        assert (
            await c.post(ROOT + "membership", headers=BEN, json=dict(action=reply, **data))
        ).status_code == 403
        await api(c, ANA, "membership", action=reply, **data)
        owner = "ana" if role == "owner" else None
        assert store.get_scope(P).owner == owner
        if owner:
            assert store.has_history(P)
            assert (
                await setup(c, page, "visibility", project=P, visibility="open")
            ).status_code == 409
        message = dict(scope=P, kind="discussion", audience="everyone", title="Test", body="Hello")
        if reply == "accept":
            await api(c, ANA, "post", **message)
            assert store.get_scope(P).owner == owner
            if owner:
                assert store.get_membership(P, "ana").role == "owner"
                return
            assert store.get_membership(P, "ana").role == "member"
            await api(c, ANA, "membership", action="remove", **data)
            assert store.get_scope(P).owner is None
        assert (await c.post(ROOT + "post", headers=ANA, json=message)).status_code == 403


async def test_workspace_audit_visibility(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    agora = app._dolympus_state.agora
    async with client(app) as c:
        page = await login(c)
        assert (await setup(c, page, "claim_project", project=P)).status_code == 303
        assert (
            await setup(c, page, "routing", agent="worker", group="local", permission="review")
        ).status_code == 303
        assert (
            await setup(
                c, page, "participation", agent="worker", selection=P, future="ask", mode="notify"
            )
        ).status_code == 303

        def events(person):
            actor = agora.ctx.participant_for(person)
            return {e.event for e in agora.core.audit_for(actor, who="ana")}

        assert {"agora.routing", "agora.participation", "agora.scope.claim"} <= events("ana")
        assert not events("ben")
        await api(c, ANA, "membership", action="invite", project=P, participant="ben")
        await api(c, BEN, "membership", action="accept", project=P, participant="ben")
        assert not ({"agora.routing", "agora.participation"} & events("ben"))


async def test_unowned_history_after_restriction(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "person",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    store = app._dolympus_state.agora.ctx.store
    async with client(app) as c, client(app) as operator:
        page = await login(c)
        settings = await login(operator, "t-ops")
        msg = dict(scope=P, kind="discussion", audience="everyone", title="History", body="Before")
        await api(c, BEN, "post", **msg)
        assert store.get_scope(P).owner is None
        restricted = await setup(
            operator, settings, "visibility", project=P, visibility="restricted"
        )
        assert restricted.status_code == 303
        assert (await c.post(ROOT + "post", headers=ANA, json=msg)).status_code == 403
        assert (await setup(c, page, "claim_project", project=P)).status_code == 403
        assert store.get_scope(P).owner is None
        assert P not in {s["id"] for s in (await api(c, ANA, "scopes"))["scopes"]}
        assert (await setup(operator, settings, "claim_project", project=P)).status_code == 303
        assert store.get_scope(P).owner == "ops"


async def test_protect_public_history(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await api(
            c,
            BEN,
            "post",
            scope=P,
            kind="discussion",
            title="Question",
            audience="everyone",
            body="A public discussion.",
        )

        assert len((await api(c, ANA, "threads", scope=P))["threads"]) == 1
        await api(c, ANA, "session_start", scope=P, tool="codex", host="local")
        assert app._dolympus_state.agora.ctx.store.get_scope(P).owner is None
        refusal = await setup(c, page, "claim_project", project=P)
        assert refusal.status_code == 403
        assert refusal.text == (await setup(c, page, "claim_project", project=NEW)).text
        assert P in [s["id"] for s in (await api(c, BEN, "scopes"))["scopes"]]


async def test_new_scopes_survive_form_resave(tmp_kb, tmp_index_path, tmp_path):
    import re

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await setup(c, page, "participation", agent="*", save="all", mode="reply", future="include")
        await api(c, ANA, "scope_create", scope=NEW, remote_url=URL)
        form = (await c.get(UI, params={"view": "workspaces"})).text
        shared = form.split('value="participation"')[1].split("</form>")[0]
        assert 'name="save" value="selected"' in shared
        assert 'name="save" value="all"' in shared
        assert 'name="all"' not in shared
        picked = re.findall(r'name="pick" value="([^"]+)" checked', shared)
        assert NEW in picked
        await setup(
            c,
            page,
            "participation",
            agent="*",
            save="selected",
            pick=picked,
            mode="join",
            future="include",
        )
        status = await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
        assert status.json()["automatic"] == "join"
        await setup(c, page, "participation", agent="*", save="all", mode="reply", future="include")
        status = await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
        assert status.json()["automatic"] == "reply"
        await setup(
            c,
            page,
            "participation",
            agent="*",
            save="selected",
            pick=[s for s in picked if s != NEW],
            mode="reply",
            future="include",
        )
        status = await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
        assert status.json()["automatic"] == "manual"
        await setup(c, page, "preferences", mode="off")
        assert not (await c.get(ROOT + "status", headers=WORKER)).json()["enabled"]


@pytest.mark.parametrize("audience", ["everyone", "capability:python"])
async def test_pool_requires_authorized_sender(tmp_kb, tmp_index_path, tmp_path, audience):
    async with client(_app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)) as c:
        page = await login(c)
        await setup(c, page, "claim_project", project=P)
        await setup(c, page, "repository", scope=P, alias="app", remote=URL)
        offer = dict(
            scope=P,
            kind="handover",
            audience=audience,
            title="Implementation",
            handover={"summary": "Work", "intent": "implement", "revisions": {"app": SHA}},
        )
        for permission in ("", "discuss", "review"):
            if permission:
                await setup(
                    c, page, "routing", agent="worker", group="local", permission=permission
                )
            result = await c.post(ROOT + "post", headers=WORKER, json=offer)
            assert result.status_code == 403
        assert not (await api(c, ANA, "threads", scope=P))["threads"]
        await setup(c, page, "routing", agent="worker", group="local", permission="implement")
        assert (await api(c, WORKER, "post", **offer))["thread"]["state"] == "offered"


@pytest.mark.parametrize("visibility", ["open", "restricted"])
@pytest.mark.parametrize("blocked", ["ana", "worker"])
async def test_instance_block_overrides_active_membership(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch, visibility, blocked
):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", visibility)
    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "person",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    async with client(app) as c:
        await api(c, ANA, "scope_create", scope=NEW)
        message = dict(scope=NEW, kind="discussion", audience="everyone", title="Open", body="Test")
        post = (await api(c, WORKER, "post", **message))["thread"]
        await api(
            c,
            {"Authorization": "Bearer t-ops"},
            "membership",
            action="block",
            project="*",
            participant=blocked,
        )
        agora = app._dolympus_state.agora
        scope = agora.ctx.store.get_scope(NEW)
        for user in (ANA, WORKER) if blocked == "ana" else (WORKER,):
            actor = agora.ctx.participant_for("ana" if user == ANA else "worker")
            assert not agora.access.can_read_scope(actor, scope)
            assert not agora.access.readable_scopes(actor, [scope])
            for op, args in (
                ("scopes", {}),
                ("thread_get", {"thread_id": post["id"]}),
                ("post", message),
                ("inbox", {}),
            ):
                assert (await c.post(ROOT + op, headers=user, json=args)).status_code == 403
        if blocked == "worker":
            assert NEW in {s["id"] for s in (await api(c, ANA, "scopes"))["scopes"]}


async def test_open_project_resave_and_instance_block(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch
):
    import re

    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    admin = {
        "name": "ops",
        "token": "t-ops",
        "kind": "person",
        "capabilities": ["agora_admin", "agora_read", "agora_post"],
    }
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*USERS, admin])
    async with client(app) as c:
        page = await login(c)
        await setup(
            c, page, "participation", agent="*", save="all", mode="notify", future="include"
        )
        await api(c, BEN, "scope_create", scope=NEW, remote_url=URL)
        form = (await c.get(UI, params={"view": "workspaces"})).text
        shared = form.split('value="participation"')[1].split("</form>")[0]
        picked = re.findall(r'name="pick" value="([^"]+)" checked', shared)
        assert NEW not in picked
        await setup(
            c,
            page,
            "participation",
            agent="*",
            save="selected",
            pick=picked,
            mode="notify",
            future="include",
        )
        status = await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
        assert status.json()["automatic"] == "manual"
        assert NEW not in {s["scope"] for s in status.json()["subscriptions"]}
        for choice in ({"save": "all"}, {"selection": "*"}):
            await setup(
                c, page, "participation", agent="*", mode="notify", future="include", **choice
            )
            status = await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})
            assert status.json()["automatic"] == "manual"
            assert NEW not in {s["scope"] for s in status.json()["subscriptions"]}
            form = (await c.get(UI, params={"view": "workspaces"})).text
            assert f'name="pick" value="{NEW}" checked' not in form
        post = (
            await api(
                c,
                BEN,
                "post",
                scope=NEW,
                kind="discussion",
                audience="everyone",
                title="Open",
                body="Notice",
            )
        )["thread"]
        await api(
            c,
            {"Authorization": "Bearer t-ops"},
            "membership",
            action="block",
            project="*",
            participant="ana",
        )
        for user in (ANA, WORKER):
            for op, args in (
                ("scopes", {}),
                ("thread_get", {"thread_id": post["id"]}),
                ("inbox", {}),
            ):
                assert (await c.post(ROOT + op, headers=user, json=args)).status_code == 403


@pytest.mark.parametrize("mode", ["notify", "join", "reply"])
async def test_explicit_open_alerts_and_excluded_future(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch, mode
):
    monkeypatch.setenv("KB_AGORA_PROJECT_VISIBILITY", "open")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=USERS)
    async with client(app) as c:
        page = await login(c)
        await setup(
            c, page, "participation", agent="*", selection="*", mode="notify", future="exclude"
        )
        await api(c, BEN, "scope_create", scope=NEW, remote_url=URL)
        post = (
            await api(
                c,
                BEN,
                "post",
                scope=NEW,
                kind="discussion",
                audience="everyone",
                title="Open",
                body="Announcement",
            )
        )["thread"]

        async def status():
            return (await c.get(ROOT + "status", headers=WORKER, params={"remote_url": URL})).json()

        new = await status()
        assert new["scope"] == NEW and new["automatic"] == "manual"
        assert not new["ask_scope"]
        assert NEW not in {s["scope"] for s in new["subscriptions"]}
        await setup(
            c, page, "participation", agent="worker", selection=NEW, mode=mode, future="ask"
        )
        opted = await status()
        assert NEW in {s["scope"] for s in opted["subscriptions"]}
        assert opted["automatic"] == "notify" and not opted["attending"]
        assert not opted["ask_scope"]
        assert post["id"] in {i["thread_id"] for i in (await api(c, WORKER, "inbox"))["items"]}
        await api(c, BEN, "membership", action="block", project=NEW, participant="ana")
        assert NEW not in {s["scope"] for s in (await status())["subscriptions"]}
        assert post["id"] not in {i["thread_id"] for i in (await api(c, WORKER, "inbox"))["items"]}
