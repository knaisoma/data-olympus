"""Cross-transport and service invariants for the Agora preview."""
from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from data_olympus.agora.errors import AgoraError
from data_olympus.agora.web import _operation
from tests.agora_world import make_ctx, start, world  # noqa: F401
from tests.test_agora_mcp import PRINCIPALS, _app, _as
from tests.test_agora_rest import ANA, ROOT, _client
from tests.test_agora_review_fixes import _decision


@pytest.mark.asyncio
async def test_local_boundary(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path)
    for ip, host, headers in [
        ("192.0.2.1", "localhost", {}),
        ("127.0.0.1", "example.org", {}),
        ("127.0.0.1", "localhost", {"Origin": "https://example.org"}),
        ("127.0.0.1", "localhost", {"X-Forwarded-For": "192.0.2.2"}),
    ]:
        asgi = httpx.ASGITransport(app=app.http_app(), client=(ip, 4400))
        async with httpx.AsyncClient(transport=asgi, base_url="http://" + host,
                                     headers=headers) as c:
            assert (await c.post(ROOT + "inbox", json={})).status_code == 403
            assert (await c.get(ROOT + "status")).status_code == 403
            assert (await c.get(ROOT + "events?limit=invalid", headers={
                "Last-Event-ID": "invalid"})).status_code == 403
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.http_app()),
                                 base_url="http://localhost") as c:
        assert (await c.post(ROOT + "inbox", json={})).status_code == 200
        assert (await c.post(ROOT + "inbox", content="{}",
                             headers={"Content-Type": "text/plain"})).status_code == 415


@pytest.mark.asyncio
async def test_remote_mcp(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    from starlette.requests import Request
    app = _app(tmp_kb, tmp_index_path, tmp_path, mode="all")
    req = Request({"type": "http", "scheme": "http", "path": "/mcp", "query_string": b"",
                   "headers": [(b"host", b"localhost")], "client": ("192.0.2.4", 4800)})
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_request", lambda: req)
    async with Client(app) as c:
        with pytest.raises(ToolError, match="unauthorized"):
            await c.call_tool("agora_inbox", {})


@pytest.mark.asyncio
async def test_explicit_caps(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    principals = [PRINCIPALS[0], {**PRINCIPALS[1], "capabilities": ["agora_post"]},
                  {"name": "excluded", "token": "t-none", "capabilities": []}]
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=principals, mode="all")
    _as(monkeypatch, "t-ben")
    async with _client(app) as c, Client(app) as m:
        for name, args in [("session_start", {"scope": "project:test", "host": "dev",
                                              "tool": "codex"}),
                           ("status_request", {"thread_id": "th_unknown"})]:
            res = await c.post(ROOT + name, headers={"Authorization": "Bearer t-ben"}, json=args)
            assert res.status_code == 403
            with pytest.raises(ToolError, match="agora_read"):
                await m.call_tool("agora_" + name, args)
        directory = await c.post(ROOT + "directory", headers=ANA, json={"scope": "universal"})
        assert directory.status_code == 200 and "excluded" not in directory.text


def test_reject_cross_project_and_hide_old_sessions(world, monkeypatch):  # noqa: F811
    from dataclasses import replace
    s = start(world, world.ben)
    world.core.scope_create(world.ben, "project:private")
    private = start(world, world.ben, "project:private")
    private_agent = start(world, world.ben_claude, "project:private")
    pending = world.pool_handover()
    with pytest.raises(AgoraError):
        world.lifecycle.respond(world.ben_claude, pending.id, "claim", session=private_agent.id)
    assert world.store.get_thread(pending.id).state == pending.state
    t = world.pool_handover()
    with pytest.raises(AgoraError):
        world.lifecycle.respond(world.ben, t.id, "claim", session=private.id)
    world.lifecycle.respond(world.ben, t.id, "claim", session=s.id)
    lookup = world.store.get_session
    monkeypatch.setattr(world.store, "get_session", lambda sid: (
        replace(s, scope=private.scope) if sid == s.id else lookup(sid)))
    assert world.lifecycle.status(world.ana, t.id).session is None


def test_contact_recipient_and_pending(world):  # noqa: F811
    _, args, _ = _operation(dict(action="contact", other="ben", recipient="ana-claude"))
    with pytest.raises(AgoraError):
        world.core.contact(world.ana, **args)
    world.core.contact(world.ben, action="request", other="ana-claude")
    with pytest.raises(AgoraError):
        world.core.contact(world.carol, **args)
    world.core.contact(world.ana, **args)
    assert world.store.get_contact("ana-claude", "ben").state == "accepted"
    assert world.store.get_contact("ana", "ben") is None


def test_vote_form_binds_reviewed_revision(world):  # noqa: F811
    t, opt = _decision(world.threads, world.ana)
    vote = world.decisions.vote(world.ana_claude, t.id, opt, rationale="old", confidence=0.1)
    _, args, _ = _operation(dict(action="vote_review", change="confirm", thread_id=t.id,
                                 agent=vote.voter, revision=vote.revision))
    world.decisions.vote(world.ana_claude, t.id, t.payload["options"][1]["id"],
                         rationale="new", confidence=0.1)
    with pytest.raises(AgoraError, match="conflict"):
        world.decisions.review_vote(world.ana, **args)
    assert world.store.list_votes(t.id)[0].status == "tentative"


def test_block_covers_owner_and_agents(world):  # noqa: F811
    world.core.contact(world.ben, action="request", other="ana-claude")
    world.core.membership(world.admin, action="block", project="*", participant="ana")
    for actor in (world.ana, world.ana_claude):
        with pytest.raises(AgoraError):
            world.core.profile_set(actor, description="blocked")
        with pytest.raises(AgoraError):
            world.core.profile_get(actor, "ben")
        with pytest.raises(AgoraError):
            world.core.contact(actor, action="request", other="carol")
        with pytest.raises(AgoraError):
            world.threads.inbox(actor)


def test_failed_audit_cannot_leave_unaudited_post(world, tmp_path, monkeypatch):  # noqa: F811
    def unavailable(*_args, **_kwargs):
        raise OSError("disk unavailable")

    before = world.store.max_event_seq()
    with monkeypatch.context() as m:
        m.setattr(world.ctx.audit, "append", unavailable)
        with pytest.raises(AgoraError, match="audit"):
            world.pool_handover()
    ctx = make_ctx(tmp_path)
    assert ctx.store.max_event_seq() == before
    assert not world.threads.list(world.ana, scope="project:alpha")
    assert world.pool_handover().id
    assert world.ctx.audit.verify()[0]


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_private_storage(world, tmp_path):  # noqa: F811
    assert world.ctx.audit.verify()[0]
    for name in ("agora.db", "audit.log"):
        assert not Path(tmp_path, "agora", name).stat().st_mode & 0o077



def test_membership_audit_failure_rolls_back_after_restart(world, tmp_path, monkeypatch):  # noqa: F811
    def unavailable(*_args):
        raise OSError("permission denied")

    with monkeypatch.context() as m:
        m.setattr(world.ctx.audit, "append", unavailable)
        with pytest.raises(AgoraError, match="audit"):
            world.core.membership(world.ana, action="remove", project="project:alpha",
                                  participant="ben")
    ctx = make_ctx(tmp_path)
    assert ctx.store.get_membership("project:alpha", "ben").state == "active"
    world.core.membership(world.ana, action="remove", project="project:alpha", participant="ben")
    assert ctx.store.get_membership("project:alpha", "ben").state == "removed"
    assert ctx.audit.verify()[0]


def test_direct_ledger_default_paths(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    from data_olympus.server import build_app

    for key in ("KB_AGORA_STATE_PATH", "KB_AGORA_AUDIT_LOG_PATH"):
        monkeypatch.delenv(key, raising=False)
    base = tmp_path / "custom"
    app = build_app(kb_main_path=tmp_kb, kb_index_path=tmp_index_path,
                    sync_interval_sec=60, staleness_degraded_sec=600,
                    ledger_path=str(base / "ledger.json"))
    assert app._dolympus_state.agora is not None
    assert (base / "agora" / "agora.db").is_file()
    assert (base / "agora" / "audit.log").is_file()


@pytest.mark.asyncio
async def test_browser_contact_and_changed_vote(tmp_kb, tmp_index_path, tmp_path):
    import re

    from tests.test_agora_rest import AGENT, BEN
    from tests.test_agora_web import UI, client, login

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        async def post(user, suffix, **args):
            response = await c.post(ROOT + suffix, headers=user, json=args)
            assert response.status_code == 200, response.text
            return response.json()

        def fields(page, action):
            for form in re.findall(r"<form .*?</form>", page.text, re.S):
                data = dict(re.findall('name="([^"]+)" value="([^"]*)"', form))
                if data.get("action") == action:
                    return data
            pytest.fail("missing form " + action)

        await post(BEN, "contact", action="request", other="ana-claude")
        form = fields(await login(c), "contact")
        assert form["recipient"] == "ana-claude"
        assert (await c.post(UI, data=form)).status_code == 303
        store = app._dolympus_state.agora.ctx.store
        assert store.get_contact("ana-claude", "ben").state == "accepted"
        assert store.get_contact("ana", "ben") is None
        created = await post(ANA, "post", scope="universal", audience="everyone",
                             kind="decision", title="Plan", decision={"question": "Which?",
                             "options": [{"title": "A"}, {"title": "B"}]})
        tid = created["thread"]["id"]
        a, b = store.get_thread(tid).payload["options"]
        await post(AGENT, "vote", thread_id=tid, option_id=a["id"], confidence=0.1,
                   rationale="A", needs_human=True)
        page = await c.get(UI, params={"view": "thread", "thread_id": tid})
        prior = fields(page, "vote_review")
        await post(AGENT, "vote", thread_id=tid, option_id=b["id"], confidence=0.1,
                   rationale="B", needs_human=True)
        assert (await c.post(UI, data=prior)).status_code == 409
        fresh = fields(await c.get(UI, params={"view": "thread", "thread_id": tid}), "vote_review")
        assert (await c.post(UI, data=fresh)).status_code == 303
        assert store.list_votes(tid)[0].status == "confirmed"


@pytest.mark.asyncio
async def test_one_write_budget_across_transports(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    from tests.test_agora_rest import BEN
    from tests.test_agora_web import UI, client, csrf, login

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, mode="all", rate=2)
    _as(monkeypatch, "t-ana")
    body = dict(scope="universal", audience="everyone", kind="discussion", title="Plan", body="A")
    async with client(app) as c, Client(app) as m:
        page = await login(c)
        token = csrf(page)
        opened = await c.post(ROOT + "post", headers=ANA, json=body)
        assert opened.status_code == 200
        tid = opened.json()["thread"]["id"]
        assert (await m.call_tool("agora_post", body)).data["ok"]
        assert (await c.post(ROOT + "post", headers=ANA, json=body)).status_code == 429
        assert (await c.post(ROOT + "post", headers=BEN, json=body)).status_code == 200
        assert (await c.post(ROOT + "inbox", headers=ANA, json={})).status_code == 200
        for fields in [dict(action="reply", thread_id=tid, body="B"),
                       dict(action="rename", agent="ana-claude", label="Runner"),
                       dict(action="preferences", project="", mode="notify")]:
            assert (await c.post(UI, data=dict(csrf=token, **fields))).status_code == 429
        assert (await m.call_tool("agora_post", body)).data["error"] == "rate_limited"
