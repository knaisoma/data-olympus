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
            assert (await c.get(ROOT + "guides")).status_code == 403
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


@pytest.mark.asyncio
async def test_observer_preferences(tmp_kb, tmp_index_path, tmp_path):
    from data_olympus.agora.preferences import choices
    from tests.test_agora_web import UI, client, csrf, login

    principals = [{**PRINCIPALS[0], "capabilities": ["agora_read"]}, *PRINCIPALS[1:]]
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=principals)
    agora = app._dolympus_state.agora
    project = "project:trial"
    agora.core.scope_create(agora.ctx.participant_for("ana"), project)
    agent = agora.ctx.participant_for("ana-claude")
    async with client(app) as c:
        token = csrf(await login(c))
        settings = await c.get(UI, params={"view": "preferences"})
        assert "Turn Agora off" in settings.text and 'value="reply"' not in settings.text
        for scope in ("", project):
            form = dict(csrf=token, action="preferences", project=scope, mode="reply")
            assert (await c.post(UI, data=form)).status_code == 403
        assert not agora.ctx.store.preferences("ana")
        agora.ctx.store.set_preference("ana", project, "reply")
        assert "reply" not in choices(agora, agent).values()
        form.update(project="", mode="off")
        assert (await c.post(UI, data=form)).status_code == 303
        assert choices(agora, agent).get("") == "off"


@pytest.mark.asyncio
async def test_excluded_owner(tmp_kb, tmp_index_path, tmp_path):
    from tests.test_agora_rest import AGENT, BEN

    principals = [{**PRINCIPALS[0], "capabilities": []}, *PRINCIPALS[1:]]
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=principals)
    async with _client(app) as c:
        directory = await c.post(ROOT + "directory", headers=BEN, json={"scope": "universal"})
        assert directory.status_code == 200 and "ana" not in directory.text
        card = await c.post(ROOT + "profile_get", headers=BEN, json={"name": "ana-claude"})
        assert card.status_code == 404
        assert (await c.post(ROOT + "inbox", headers=AGENT, json={})).status_code == 403


def test_revoke_pin_and_vote(world):  # noqa: F811
    for sender in (world.ben, world.ben_claude):
        world.core.contact(sender, action="request", other="ana")
        world.core.contact(world.ana, action="accept", other=sender.name)
    thread, option = _decision(world.threads, world.ben_claude, audience="participant:ana")
    world.decisions.vote(world.ben_claude, thread.id, option, confidence=0.1, rationale="A")
    message = world.threads.reply(world.ben, thread.id, "review")
    for sender in (world.ben, world.ben_claude):
        world.core.contact(world.ana, action="revoke", other=sender.name)
    before = world.store.max_event_seq()
    with pytest.raises(AgoraError, match="contact"):
        world.highlights.pin(world.ben, message_id=message.id, headline="update")
    with pytest.raises(AgoraError, match="contact"):
        world.decisions.review_vote(world.ben, thread.id, agent="ben-claude", action="confirm")
    assert world.store.max_event_seq() == before


@pytest.mark.parametrize("failure", ["partial", "sync", "persistent"])
def test_failed_disk_append(world, tmp_path, monkeypatch, failure):  # noqa: F811
    path = tmp_path / "agora" / "audit.log"
    before = path.read_bytes()
    seq = world.store.max_event_seq()
    sync, write = os.fsync, os.write
    calls = 0

    def fail(fd):
        nonlocal calls
        calls += 1
        if calls == 1 or failure == "persistent":
            raise OSError("sync failure")
        sync(fd)

    with monkeypatch.context() as m:
        if failure == "partial":
            m.setattr(os, "write", lambda fd, data: write(fd, data[:len(data) // 2]))
        else:
            m.setattr(os, "fsync", fail)
        with pytest.raises(AgoraError, match="audit"):
            world.pool_handover()
    assert path.read_bytes() == before
    assert world.store.max_event_seq() == seq
    if failure == "persistent":
        with pytest.raises(AgoraError, match="audit"):
            world.pool_handover()
        assert world.store.max_event_seq() == seq
        world.ctx.audit = make_ctx(tmp_path).audit
    assert world.pool_handover().id and world.ctx.audit.verify()[0]
    with path.open("ab") as f:
        f.write(b'{"partial":')
    with pytest.raises(OSError):
        make_ctx(tmp_path)


@pytest.mark.asyncio
async def test_private_invite_stream(world):  # noqa: F811
    import asyncio

    from data_olympus.agora.rest import _stream

    scope = "project:private"
    world.core.scope_create(world.ana, scope)
    cursor = world.store.max_event_seq()
    stream = _stream(world.agora, world.ben, cursor, None, set(), set(), True)
    assert b"connected" in await anext(stream)
    world.core.membership(world.ana, action="invite", project=scope, participant="ben")
    world.post_handover(world.ana, scope=scope)
    frame = await asyncio.wait_for(anext(stream), 2)
    assert b'"membership"' in frame and scope.encode() not in frame
    await stream.aclose()
    assert not world.events.list_for(world.carol, after_seq=cursor)
    assert len(world.events.list_for(world.ben, after_seq=cursor)) == 1


@pytest.mark.parametrize("wrong_scope", [True, False])
def test_legacy_recovery(world, tmp_path, wrong_scope):  # noqa: F811
    import sqlite3

    from data_olympus.agora.models import SessionNotice
    from tests.agora_world import stalled_item

    thread = stalled_item(world, world.ben)
    world.lifecycle.takeover(world.carol, thread.id, "request")
    assert world.store.get_thread(thread.id).payload["pending_takeover"]
    scope = "project:other"
    world.core.scope_create(world.ben, scope)
    session = start(world, world.ben, scope)
    with sqlite3.connect(tmp_path / "agora" / "agora.db") as db:
        db.execute("UPDATE threads SET holding_session=?,holder=? WHERE id=?",
                   (session.id, "ben" if wrong_scope else "carol", thread.id))
        if not wrong_scope:
            db.execute("UPDATE threads SET scope=? WHERE id=?", (scope, thread.id))
    if wrong_scope:
        world.remove_member(thread.scope, "ben")
        world.store.add_notice(SessionNotice(session.id, thread.id, "moved", world.clock()))
        assert not world.sessions.notices(session.id)
    before = world.store.get_thread(thread.id)
    world.sessions.heartbeat(world.ben, session.id)
    assert world.store.get_thread(thread.id) == before
    world.store.initialize()
    fresh = world.store.get_thread(thread.id)
    assert fresh.stalled and fresh.holding_session is None and fresh.payload == before.payload


@pytest.mark.asyncio
async def test_quota_for_ack_and_leases(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    from tests.test_agora_rest import BEN

    principals = [PRINCIPALS[0], {**PRINCIPALS[1], "capabilities": ["agora_read"]}]
    app = _app(tmp_kb, tmp_index_path, tmp_path, mode="all", principals=principals, rate=2)
    _as(monkeypatch, "t-ana")
    async with _client(app) as c, Client(app) as m:
        scope = "project:trial"
        assert (await c.post(ROOT + "scope_create", headers=ANA, json={"scope": scope})).is_success
        res = await c.post(ROOT + "session_start", headers=ANA,
                           json=dict(tool="codex", host="dev", scope=scope))
        sid = res.json()["session"]["id"]
        for name, args in [("caught_up", {"ack": 0}), ("mark_seen", {"thread_ids": []}),
                           ("inbox", {"session": sid})]:
            assert (await c.post(ROOT + name, headers=BEN, json=args)).status_code == 403
            assert (await c.post(ROOT + name, headers=ANA, json=args)).status_code == 429
            assert (await m.call_tool("agora_" + name, args)).data["error"] == "rate_limited"
        events = await c.get(ROOT + "events", headers=ANA, params={"session": sid})
        assert events.status_code == 429
        assert (await m.call_tool("agora_inbox", {})).data["ok"]


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("mode", ["all", "search"])
async def test_real_mcp_http_access(tmp_kb, tmp_index_path, tmp_path, local, mode):
    from tests.agora_world import local as actor
    from tests.test_agora_skills import URIS

    app = _app(tmp_kb, tmp_index_path, tmp_path, mode=mode)
    agora = app._dolympus_state.agora
    agora.core.touch(actor("sender"))
    _decision(agora.threads, actor("sender"), recommend=True)
    http = app.http_app(transport="streamable-http", json_response=True)
    ip = "127.0.0.1" if local else "192.0.2.1"
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "preview", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {}}
    async with http.router.lifespan_context(http), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=http, client=(ip, 4400)), base_url="http://localhost"
    ) as client:
        async def rpc(method, **args):
            headers = {"Accept": "application/json, text/event-stream",
                       "Mcp-Protocol-Version": "2026-07-28", "Mcp-Method": method}
            if method == "tools/call":
                headers["Mcp-Name"] = args["name"]
            if method == "resources/read":
                headers["Mcp-Name"] = args["uri"]
            payload = {"jsonrpc": "2.0", "id": 1, "method": method,
                       "params": {"_meta": meta, **args}}
            response = await client.post("/mcp", headers=headers, json=payload)
            return response.json()

        hello = (await rpc("server/discover"))["result"]
        assert ("Agora lets people" in (hello.get("instructions") or "")) == local
        skills = (await rpc("skills/list"))["result"]["skills"]
        assert {s["uri"] for s in skills} == (URIS if local else set())
        skill = await rpc("resources/read", uri=min(URIS))
        assert ("result" in skill) == local
        name, args = "agora_inbox", {}
        if mode == "search":
            name, args = "call_tool", {"name": name, "arguments": args}
        result = await rpc("tools/call", name=name, arguments=args)
        if local:
            assert result["result"]["structuredContent"]["ok"]
        else:
            assert "unauthorized" in str(result) and "untrusted_notice" not in str(result)
        consult = await rpc("tools/call", name="kb_consult", arguments={
            "workspace": "test", "intent": "testing", "source_session": "test",
            "agent_identity": "aj"})
        data = consult["result"]["structuredContent"]
        assert any(p["kind"] == "agora" for p in data.get("pending_actions") or []) == local


@pytest.mark.asyncio
async def test_exhausted_stream_stops_before_renewal(world, monkeypatch):  # noqa: F811
    from data_olympus.agora import rest
    from data_olympus.agora.access import check_write_budget
    from data_olympus.rate_limit import SlidingWindowLimiter

    session = start(world, world.ben)
    limiter = SlidingWindowLimiter(max_per_hour=1)
    monkeypatch.setattr(rest, "HEARTBEAT_SECONDS", 0)
    stream = rest._stream(world.agora, world.ben, world.store.max_event_seq(), session.id,
                          set(), set(), False, limiter=limiter)
    assert b"connected" in await anext(stream)
    check_write_budget(limiter, world.ben)
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert world.store.get_session(session.id) == session


def test_repeated_marker_does_not_append(world, tmp_path):  # noqa: F811
    marker = world.highlights.mark_caught_up(world.ben, world.store.max_seq())
    log = tmp_path / "agora" / "audit.log"
    before = log.read_bytes()
    assert world.highlights.mark_caught_up(world.ben, marker) == marker
    assert log.read_bytes() == before


@pytest.mark.asyncio
async def test_invite_on_board_before_and_after_sign_in(tmp_kb, tmp_index_path, tmp_path):
    from tests.test_agora_web import UI, client, csrf, login

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    scope = "project:trial"
    async with client(app) as c:
        await login(c, "t-ben")
        assert (await c.post(ROOT + "scope_create", headers=ANA, json={"scope": scope})).is_success
        res = await c.post(ROOT + "membership", headers=ANA, json={
            "action": "invite", "participant": "ben", "project": scope})
        assert res.status_code == 200
        for path in (UI + "notifications", UI):
            page = await c.get(path)
            assert page.status_code == 200 and ">Join<" in page.text
        assert (await c.get(UI, params={"scope": scope})).status_code == 403
    async with client(app) as c:
        page = await login(c, "t-ben")
        assert ">Join<" in page.text
        joined = await c.post(UI, data=dict(csrf=csrf(page), action="membership",
                                            change="accept", project=scope, participant="ben"))
        assert joined.status_code == 303
        page = await c.get(UI, params={"scope": scope})
        assert page.status_code == 200 and ">Join<" not in page.text


def test_recovery_audit_or_rollback(world, tmp_path, monkeypatch):  # noqa: F811
    from tests.agora_world import stalled_item

    t = stalled_item(world, world.ben_claude)
    before = world.lifecycle.takeover(world.carol, t.id, "request")
    session = world.store.get_session(t.holding_session)
    seq = world.store.max_event_seq()

    def fail(_entry):
        raise OSError("unavailable")

    with monkeypatch.context() as m:
        m.setattr(world.ctx.audit, "append", fail)
        with pytest.raises(AgoraError, match="audit"):
            world.sessions.heartbeat(world.ben_claude, session.id)
    reopened = make_ctx(tmp_path)
    assert reopened.store.get_thread(t.id) == before
    assert reopened.store.get_session(session.id) == session
    assert reopened.store.max_event_seq() == seq
    world.sessions.heartbeat(world.ben_claude, session.id)
    world.sessions.heartbeat(world.ben_claude, session.id)
    assert reopened.store.get_thread(t.id).payload["pending_takeover"] is None
    [entry] = [e for e in world.ctx.audit.iter_filtered()
               if e["event"] == "agora.handover.resume"]
    assert entry["actor"] == "ben-claude" and entry["session"] == session.id
    assert entry["thread"] == t.id and entry["cancelled_takeover"] == "carol"
    assert world.ctx.audit.verify()[0]


def test_revoked_author_cannot_send_recovery_notes(world):  # noqa: F811
    from tests.agora_world import started

    t = started(world, world.ben_claude, with_session=True)
    world.clock.advance(901)
    world.lifecycle.run_timers()
    other = start(world, world.ben_claude)
    world.lifecycle.takeover(world.ben_claude, t.id, "request", session=other.id)
    world.clock.advance(14401)
    world.lifecycle.run_timers()
    world.core.contact(world.ben_claude, action="revoke", other="ana")
    before = world.store.get_thread(t.id)
    with pytest.raises(AgoraError, match="contact"):
        world.lifecycle.takeover(world.ana, t.id, "reject", note="new text")
    assert world.store.get_thread(t.id) == before
    after = world.lifecycle.takeover(world.ana, t.id, "reject")
    assert after.payload["pending_takeover"] is None


def test_revoked_originator_can_withdraw_without_text(world):  # noqa: F811
    t = world.handover("ben")
    decision, option = _decision(world.threads, world.ana, audience="participant:ben")
    q = world.threads.post(world.ana, scope="universal", audience="participant:ben",
                           kind="question", title="Q", body="?")
    world.core.contact(world.ben, action="revoke", other="ana")
    with pytest.raises(AgoraError, match="contact"):
        world.threads.set_state(world.ana, q.id, "closed", "new text")
    with pytest.raises(AgoraError, match="contact"):
        world.decisions.decide(world.ana, decision.id, option, "new text", "closed")
    for item in (t, decision):
        with pytest.raises(AgoraError, match="contact"):
            world.decisions.withdraw(world.ana, item.id, "new text")
        assert world.decisions.withdraw(world.ana, item.id).state == "withdrawn"


@pytest.mark.asyncio
async def test_unfollowed_stack_vote_review(tmp_kb, tmp_index_path, tmp_path):
    from data_olympus.agora.threads import DecisionInput, OptionInput
    from tests.test_agora_web import UI, client, login

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    agora = app._dolympus_state.agora
    person = agora.ctx.participant_for
    scope = "stack:python"
    if not agora.access.exists(scope):
        from dataclasses import replace
        agora.core.scope_create(replace(person("ben"), admin=True), scope)
    thread = agora.threads.post(person("ben"), scope=scope, audience="everyone",
                                kind="decision", title="Review me",
                                decision=DecisionInput(question="Choose",
                                options=[OptionInput("A"), OptionInput("B")]))
    vote = agora.decisions.vote(person("ana-claude"), thread.id,
                                thread.payload["options"][0]["id"], confidence=0.1,
                                rationale="pending")
    assert vote.status == "tentative"
    assert not agora.ctx.store.list_subscriptions("ana")
    async with client(app) as c:
        page = await login(c)
        assert "Review tentative vote" in page.text
        assert "Review tentative vote" in (await c.get(UI + "notifications")).text
        data = (await c.post(ROOT + "inbox", headers=ANA, json={})).json()
        assert any(i["reason"] == "tentative_vote_to_review" and i["thread_id"] == thread.id
                   for i in data["items"])
        agora.decisions.review_vote(person("ana"), thread.id, agent="ana-claude", action="drop")
        assert "Review tentative vote" not in (await c.get(UI + "notifications")).text


@pytest.mark.asyncio
async def test_busy_inbox_can_join(tmp_kb, tmp_index_path, tmp_path):
    from dataclasses import replace

    from data_olympus.agora.models import EventSpec
    from tests.test_agora_web import UI, client, csrf, login

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    agora = app._dolympus_state.agora
    ana, ben = map(agora.ctx.participant_for, ("ana", "ben"))
    scope = "project:trial"
    agora.core.scope_create(ben, scope)
    agora.core.contact(ben, action="request", other="ana")
    agora.core.contact(ana, action="accept", other="ben")
    question = agora.threads.post(ben, scope="universal", audience="participant:ana",
                                   kind="question", title="Question", body="Q")
    with agora.ctx.store.audited():
        for i in range(199):
            agora.ctx.store.create_thread(replace(question, id=f"th_test{i}"), None,
                                          event=EventSpec("thread_opened", "ben"))
    ids = [question.id, *(f"th_test{i}" for i in range(199))]
    with agora.ctx.store.audited():
        assert agora.threads.mark_seen(ana, ids) == 200
    async with client(app) as c:
        summary = (await c.get(ROOT + "status", headers=ANA)).json()
        assert summary["items"] == 0 and not summary["truncated"]
        data = (await c.post(ROOT + "inbox", headers=ANA, json={"limit": 200})).json()
        assert len(data["items"]) == 200 and not data["truncated"]
        agora.core.membership(ben, action="invite", participant="ana", project=scope)
        assert (await c.get(ROOT + "status", headers=ANA)).json()["truncated"]
        page = await login(c)
        assert ">Join<" in page.text and "Select a project" in page.text
        assert ">Join<" in (await c.get(UI + "notifications")).text
        data = (await c.post(ROOT + "inbox", headers=ANA, json={"limit": 200})).json()
        assert len(data["items"]) == 200 and data["truncated"]
        assert (await c.post(ROOT + "catch_up", headers=ANA, json={})).json()["needs_you_truncated"]
        for query in ({"offset": 200}, {"invitations_only": True}):
            last = (await c.post(ROOT + "inbox", headers=ANA, json=query)).json()
            assert not last["truncated"] and last["items"][0]["subject"] == scope
        res = await c.post(UI, data=dict(csrf=csrf(page), action="membership",
                                         change="accept", project=scope, participant="ana"))
        assert res.status_code == 303
        assert ">Join<" not in (await c.get(UI + "notifications")).text
        assert (await c.get(UI, params={"scope": scope})).status_code == 200


@pytest.mark.asyncio
async def test_audit_and_state_retention(tmp_kb, tmp_index_path, tmp_path, caplog):
    import logging

    from tests.test_agora_web import UI, client, csrf, login

    caplog.set_level(logging.INFO)
    principal = {**PRINCIPALS[0], "name": "retention-person"}
    name = principal["name"]
    scope = "project:retention"
    body = "Retention test private discussion"
    label = "private-client-label"

    def server(enabled):
        return _app(tmp_kb, tmp_index_path, tmp_path, principals=[principal], agora_enabled=enabled)

    app = server(True)
    async with client(app) as c:
        page = await login(c)
        assert (await c.post(ROOT + "scope_create", headers=ANA, json={"scope": scope})).is_success
        res = await c.post(ROOT + "post", headers=ANA, json={
            "scope": scope, "audience": "everyone", "kind": "discussion", "title": "Plan",
            "body": body, "agent_identity": label})
        tid = res.json()["thread"]["id"]
        for project, mode in ((scope, "notify"), ("", "off")):
            form = dict(csrf=csrf(page), action="preferences", mode=mode, project=project)
            assert (await c.post(UI, data=form)).status_code == 303
        assert (await c.post(ROOT + "inbox", headers=ANA, json={})).status_code == 403
    audit = tmp_path / "agora" / "audit.log"
    before = audit.read_bytes()
    assert name.encode() in before and tid.encode() in before
    assert body.encode() not in before and label.encode() not in before
    async with client(server(False)) as c:
        assert (await c.get(UI)).status_code == 404
    ctx = server(True)._dolympus_state.agora.ctx
    assert ctx.store.get_membership(scope, name).state == "active"
    assert ctx.store.preferences(name) == {scope: "notify", "": "off"}
    assert ctx.store.list_messages(tid)[0].body == body
    assert audit.read_bytes() == before and ctx.audit.verify()[0]
    assert all(value not in caplog.text for value in (name, scope, tid, body, label, "t-ana"))


def test_tracker_guidance_parity(monkeypatch):
    from data_olympus.agora.discovery import TRACKER_GUIDANCE

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "bin"))
    import _kb_agora

    assert _kb_agora.TRACKER_GUIDANCE == TRACKER_GUIDANCE


def test_server_bind_default(tmp_kb, monkeypatch):
    from data_olympus.config import load_config

    monkeypatch.setenv("KB_MAIN_PATH", str(tmp_kb))
    monkeypatch.delenv("KB_HTTP_LOOPBACK_ONLY", raising=False)
    assert not load_config().http_loopback_only
    monkeypatch.setenv("KB_HTTP_LOOPBACK_ONLY", "invalid")
    with pytest.raises(ValueError, match="KB_HTTP_LOOPBACK_ONLY"):
        load_config()


def test_quickstart_state(tmp_kb, tmp_path, monkeypatch):
    import shlex

    from data_olympus.config import load_config
    from data_olympus.server import build_app

    root = Path(__file__).resolve().parents[1]
    command = (root / "docs/quickstart.md").read_text().split("Start the installed MCP server")[1]
    command = command.split("KB_MAIN_PATH=", 1)[1].split("data-olympus-mcp", 1)[0]
    state = tmp_path / ".data-olympus"
    state.mkdir()
    for key in ("KB_LEDGER_PATH", "KB_AGORA_STATE_PATH", "KB_AGORA_AUDIT_LOG_PATH"):
        monkeypatch.delenv(key, raising=False)
    for assignment in shlex.split("KB_MAIN_PATH=" + command.replace("\\\n", " ")):
        key, value = assignment.split("=", 1)
        monkeypatch.setenv(key, value.replace("$PWD", str(tmp_path)))
    monkeypatch.setenv("KB_MAIN_PATH", str(tmp_kb))
    cfg = load_config()
    assert Path(cfg.ledger_path).parent == state
    assert cfg.http_loopback_only
    app = build_app(kb_main_path=tmp_kb, kb_index_path=cfg.kb_index_path,
                    sync_interval_sec=60, staleness_degraded_sec=600,
                    bootstrap_now=True, loaded_config=cfg)
    assert app._dolympus_state.agora
    assert (state / "agora/agora.db").is_file() and (state / "agora/audit.log").is_file()
    assert "KB_LEDGER_PATH=" in (root / "scripts/run-local.sh").read_text().split(
        'echo "Serving')[-1]


@pytest.mark.asyncio
async def test_long_conversation(tmp_kb, tmp_index_path, tmp_path):
    import re

    from data_olympus.agora.models import EventSpec, Message
    from tests.test_agora_web import UI, client, csrf, login

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    agora = app._dolympus_state.agora
    ben = agora.ctx.participant_for("ben")
    t = agora.threads.post(ben, scope="universal", audience="everyone", kind="discussion",
                           title="Long conversation", body="first message")
    with agora.ctx.store.audited():
        for i in range(201):
            message = Message(f"msg_test{i}", t.id, "ben", "", f"paragraph {i}.", (),
                              agora.ctx.clock())
            agora.ctx.store.add_message(message, event=EventSpec("message", "ben"))
    async with client(app) as c:
        await login(c)
        args = dict(view="thread", thread_id=t.id)
        page = await c.get(UI, params=args)
        assert "paragraph 200." in page.text and "Earlier messages" in page.text
        latest = (await c.post(ROOT + "thread_get", headers=ANA, json={"thread_id": t.id})).json()
        assert latest["messages_truncated"] and len(latest["messages"]) == 200
        assert latest["messages"][-1]["id"] == "msg_test200" and not latest["newer"]
        anchor = latest["older"]
        prior = (await c.post(ROOT + "thread_get", headers=ANA,
                              json={"thread_id": t.id, "around": anchor})).json()
        assert prior["newer"] and "first message" in prior["messages"][0]["body"]
        old = await c.get(UI, params={**args, "around": anchor})
        assert "Later messages" in old.text and "Latest messages" in old.text
        assert "Mark seen" not in old.text and "first message" in old.text
        reader = agora.ctx.participant_for("ana")

        def unread():
            return any(i.thread_id == t.id and i.unseen for i in agora.threads.inbox(reader))

        assert unread()
        reply = dict(action="reply", thread_id=t.id, csrf=csrf(old), body="about the start")
        assert (await c.post(UI, data=reply)).status_code == 303
        assert unread()
        page = await c.get(UI, params=args)

        def mark_data(resp):
            form = next(f for f in re.findall(r"<form .*?</form>", resp.text, re.S)
                        if 'value="mark_seen"' in f)
            return dict(re.findall('name="([^"]+)" value="([^"]*)"', form))

        stale = mark_data(page)
        assert stale["csrf"] == csrf(page)
        agora.threads.reply(ben, t.id, "newest")
        assert (await c.post(UI, data=stale)).status_code == 409
        assert unread()
        assert (await c.post(ROOT + "reply", headers=ANA, json={
            "thread_id": t.id, "body": "sent from earlier view"})).is_success
        assert unread()
        fresh = await c.get(UI, params=args)
        assert "newest" in fresh.text
        assert (await c.post(UI, data=mark_data(fresh))).status_code == 303
        assert not agora.threads.inbox(agora.ctx.participant_for("ana"))
        agora.threads.reply(ben, t.id, "arrived while composing")
        assert (await c.post(UI, data=reply)).status_code == 303
        assert unread()


def test_historic_owner(world):  # noqa: F811
    from data_olympus.agora.views import thread

    t = world.threads.post(world.ana_claude, scope="universal", audience="everyone",
                           kind="question", title="Hello", body="First")
    world.reassign_owner("ana-claude", "carol")
    page = thread(world.agora, world.ben, "test", {"thread_id": t.id}, None)
    assert "owned by ana" in page and "currently owned by carol" not in page


@pytest.mark.asyncio
async def test_withdrawn_invite_refresh(world):  # noqa: F811
    import asyncio

    from data_olympus.agora.rest import _stream
    from data_olympus.agora.views import notifications

    scope = "project:trial"
    world.core.scope_create(world.ana, scope)
    cursor = world.store.max_event_seq()
    stream = _stream(world.agora, world.ben, cursor, None, set(), set(), True)
    assert b"connected" in await anext(stream)
    for action in ("invite", "remove"):
        world.core.membership(world.ana, action=action, participant="ben", project=scope)
        frame = await asyncio.wait_for(anext(stream), 2)
        assert b'"membership"' in frame and scope.encode() not in frame
        panel = notifications(world.agora, world.ben, "test", activity_id="browser")
        assert (">Join<" in panel) == (action == "invite")
    assert not world.events.list_for(world.carol, after_seq=cursor)
    await stream.aclose()


@pytest.mark.parametrize("recipient", ["ben", "ben-claude"])
def test_direct_recipient_access(world, recipient):  # noqa: F811
    scope = "project:private"
    world.core.scope_create(world.ana, scope)
    target = world.ctx.participant_for(recipient)
    world.core.contact(world.ana, action="request", other=recipient)
    world.core.contact(target, action="accept", other="ana")

    def send():
        return world.threads.post(world.ana, scope=scope, audience="participant:" + recipient,
                                  kind="question", title="Hello", body="Question")

    for state in ("absent", "pending"):
        before = world.store.max_event_seq()
        with pytest.raises(AgoraError, match="unavailable"):
            send()
        assert world.store.max_event_seq() == before
        if state == "absent":
            world.core.membership(world.ana, action="invite", participant="ben", project=scope)
    world.core.membership(world.ben, action="accept", participant="ben", project=scope)
    thread = send()
    assert thread.waiting_for == recipient
    assert any(i.thread_id == thread.id for i in world.threads.inbox(target))
    world.store.set_preference("ben", "", "off")
    with pytest.raises(AgoraError, match="unavailable"):
        send()


def test_bounded_audit_tail(tmp_path, monkeypatch):
    import json
    from io import BytesIO

    from data_olympus.audit_log import AuditLog

    path = tmp_path / "audit.log"
    log = AuditLog(log_path=str(path))
    data = b"".join(json.dumps({"ts": n, "name": "ä" * 25},
                               ensure_ascii=False).encode() + b"\n" for n in range(50000))
    data += b"\n" + json.dumps({"ts": 50000, "name": "z" * 70000}).encode()
    path.write_bytes(data)
    sizes = []

    class Metered(BytesIO):
        def read(self, n=-1):
            sizes.append(n)
            return super().read(n)

        def readlines(self, *_args):
            pytest.fail("unbounded read of retained history")

    monkeypatch.setattr("data_olympus.audit_log.open", lambda *_a, **_k: Metered(data),
                        raising=False)
    tail = list(log.iter_filtered(max_scan_events=2000))
    assert [r["ts"] for r in tail] == list(range(50000, 48000, -1))
    assert sizes and min(sizes) > 0 and sum(sizes) < len(data) // 4


def test_pending_status_and_unread_replies(world):  # noqa: F811
    from tests.agora_world import started

    holder = world.ben_claude
    thread = started(world, holder, with_session=True)

    def unseen():
        return next(i.unseen for i in world.threads.inbox(holder)
                    if i.reason == "status_requested")

    world.threads.mark_seen(holder, [thread.id])
    world.lifecycle.status(world.ana, thread.id)
    assert unseen()
    world.threads.reply(holder, thread.id, "about the earlier subject")
    assert unseen()
    world.threads.mark_seen(holder, [thread.id])
    assert not unseen()
    world.threads.reply(world.ana, thread.id, "new subject")
    assert unseen()
    world.threads.reply(holder, thread.id, "other topic")
    assert unseen()


@pytest.mark.parametrize("linked", [True, False])
def test_transfer_consent(world, linked):  # noqa: F811
    from tests.agora_world import stalled_item

    t = stalled_item(world, world.ben)
    candidate = world.ana_claude if linked else world.carol
    before = world.lifecycle.takeover(candidate, t.id, "request")
    seq = world.store.max_event_seq()
    world.store.set_preference(candidate.accountable, "", "off")
    with pytest.raises(AgoraError, match="forbidden"):
        world.lifecycle.takeover(world.ben, t.id, "approve")
    assert world.store.get_thread(t.id) == before
    assert not world.sessions.notices(t.holding_session)
    assert world.store.max_event_seq() == seq


def test_observer_acceptance(world):  # noqa: F811
    from data_olympus.principals import PrincipalRegistry
    from tests.agora_world import PRINCIPALS

    offer = world.handover("ben-claude")
    registry = PrincipalRegistry(principals=[
        {**p, "capabilities": ["agora_read"]} if p["name"] == "ben-claude" else p
        for p in PRINCIPALS
    ], agora_implicit_caps=True)
    world.ctx.principal_lookup = registry.get
    world.ctx.principal_list = registry.principals
    with pytest.raises(AgoraError, match="forbidden"):
        world.lifecycle.respond(world.ben, offer.id, "accept")
    assert world.store.get_thread(offer.id) == offer


@pytest.mark.asyncio
async def test_generic_host(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    import socket

    from tests.test_agora_rest import AGENT
    from tests.test_agora_web import UI, client, login

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "bin"))
    import _kb_agora

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    scope = "project:trial"
    store = app._dolympus_state.agora.ctx.store
    sent = []
    cli = object.__new__(_kb_agora.Client)
    cli.state = tmp_path / "session"
    cli.agent = "codex"

    def record(method, **args):
        assert method == "session_start"
        sent.append(args)
        return {"ok": True, "session": {"id": "test-id"}, "notices": []}

    cli.call = record
    with monkeypatch.context() as m:
        m.setattr(socket, "gethostname", lambda: "private-workstation")
        cli.start(scope, "notify")
    assert sent[0]["host"] == "local"
    async with client(app) as c:
        assert (await c.post(ROOT + "scope_create", headers=ANA, json={"scope": scope})).is_success
        res = await c.post(ROOT + "session_start", headers=AGENT, json=sent[0])
        sid = res.json()["session"]["id"]
        directory = await c.post(ROOT + "directory", headers=ANA, json={"scope": scope})
        assert "local" in directory.text and "private-workstation" not in directory.text
        await login(c)
        page = await c.get(UI, params={"scope": scope})
        assert "local" in page.text and "private-workstation" not in page.text
        assert (await c.post(ROOT + "session_end", headers=AGENT, json={"session": sid})).is_success
        assert store.get_session(sid).host == "local" and store.get_session(sid).state == "ended"
        assert not store.list_sessions(scope=scope)


def test_owner_unread_status(world):  # noqa: F811
    from tests.agora_world import started

    t = started(world, world.ben_claude, with_session=True)
    for participant in (world.ben, world.ben_claude):
        world.threads.mark_seen(participant, [t.id])
    old = world.store.get_thread(t.id)
    world.lifecycle.status(world.ana, t.id)
    world.threads.reply(world.ben, t.id, "about the earlier subject")
    for participant in (world.ben, world.ben_claude):
        assert any(i.reason == "status_requested" and i.unseen
                   for i in world.threads.inbox(participant))
    assert world.store.get_thread(t.id).version == old.version + 2


@pytest.mark.asyncio
async def test_stale_status_acknowledgement(tmp_kb, tmp_index_path, tmp_path):
    import re

    from tests.test_agora_web import UI, client, login

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    agora = app._dolympus_state.agora
    person = agora.ctx.participant_for
    ana, agent = person("ana"), person("ana-claude")
    scope = "project:trial"
    agora.core.scope_create(ana, scope)
    session = agora.sessions.start(agent, scope=scope, tool="codex", host="local")
    from data_olympus.agora.threads import HandoverInput

    thread = agora.threads.post(ana, scope=scope, kind="handover", title="Review",
                                handover=HandoverInput(summary="check"),
                                audience="participant:ana-claude")
    agora.handovers.respond(agent, thread.id, "accept", session=session.session.id)

    def form(page):
        html = next(f for f in re.findall(r"<form .*?</form>", page.text, re.S)
                    if 'value="mark_seen"' in f)
        return dict(re.findall('name="([^"]+)" value="([^"]*)"', html))

    async with client(app) as c:
        await login(c)
        args = dict(view="thread", thread_id=thread.id)
        prior = form(await c.get(UI, params=args))
        before = agora.threads.get(agent, thread.id, mark_seen=False)
        agora.handovers.status(ana, thread.id)
        request = next(i for i in agora.threads.inbox(agent)
                       if i.thread_id == thread.id and i.reason == "status_requested")
        assert request.version == before.thread.version + 1
        assert (await c.post(UI, data=prior)).status_code == 409
        fresh = await c.get(UI, params=args)
        assert "Status requested" in fresh.text
        assert (await c.post(UI, data=form(fresh))).status_code == 303
        assert not any(i.unseen for i in agora.threads.inbox(ana) if i.thread_id == thread.id)


@pytest.mark.parametrize("linked", [True, False])
def test_vote_activity_on_acknowledged_decision(world, linked):  # noqa: F811
    from data_olympus.agora.status import counts, reminder

    t, _ = _decision(world.threads, world.ana)
    voter = world.ana_claude if linked else world.ben
    expected = "tentative_vote_to_review" if linked else "decision_to_decide"
    world.highlights.mark_caught_up(world.ana, world.store.max_seq())
    for option in t.payload["options"]:
        world.threads.mark_seen(world.ana, [t.id])
        old = world.store.get_thread(t.id)
        world.decisions.vote(voter, t.id, option["id"], **(
            {"confidence": 0.1, "rationale": "review"} if linked else {}))
        assert any(i.reason == expected and i.unseen for i in world.threads.inbox(world.ana))
        assert counts(world.agora, world.ana)["items"] >= 1
        assert reminder(world.agora, world.ctx.principal_lookup("ana"), "")["count"] >= 1
        with pytest.raises(AgoraError, match="conflict"):
            world.threads.mark_seen(world.ana, [t.id], expected_version=old.version)


def test_stale_transfer_preserves_holding(world):  # noqa: F811
    from tests.agora_world import stalled_item

    t = stalled_item(world, world.ben_claude)
    destination = start(world, world.carol)
    pending = world.lifecycle.takeover(world.carol, t.id, "request", session=destination.id)
    world.clock.advance(14401)
    world.lifecycle.run_timers()
    escalated = world.store.get_thread(t.id)
    assert escalated.version == pending.version + 1
    assert (escalated.holder, escalated.holding_session) == (t.holder, t.holding_session)
    assert escalated.payload["pending_takeover"]["session"] == destination.id
    with pytest.raises(AgoraError, match="conflict|forbidden"):
        world.lifecycle.takeover(world.ana, t.id, "approve")
    assert world.store.get_thread(t.id) == escalated
    assert not world.sessions.notices(t.holding_session)
    world.sessions.heartbeat(world.carol, destination.id)
    assert world.lifecycle.takeover(world.ana, t.id, "approve").holder == "carol"


@pytest.mark.parametrize("originated", [False, True])
def test_personal_decision_reminder(world, originated):  # noqa: F811
    from data_olympus.agora.status import counts, reminder
    from data_olympus.agora.threads import DecisionInput, OptionInput, RecommendationInput

    agent, human = world.ana_claude, world.ana
    principal = world.ctx.principal_lookup(human.name)
    reason = "decision_to_decide" if originated else "tentative_vote_to_review"
    t = world.threads.post(agent if originated else world.ben, scope="stack:python",
                           audience="everyone", kind="decision", title="Choose",
                           decision=DecisionInput(
                               question="?", options=[OptionInput("A"), OptionInput("B")],
                               recommendation=RecommendationInput(0, "x") if originated else None))
    assert not world.store.list_subscriptions(human.name)
    world.highlights.mark_caught_up(human, world.store.max_seq())
    for option in t.payload["options"][:1 if originated else 2]:
        if not originated:
            world.clock.advance(1)
            world.decisions.vote(agent, t.id, option["id"], confidence=0.1, rationale="review")
        world.threads.mark_seen(agent, [t.id])
        assert any(i.reason == reason and i.unseen for i in world.threads.inbox(human))
        assert counts(world.agora, human)["items"] >= 1
        assert reminder(world.agora, principal, "")["count"] >= 1
        world.threads.mark_seen(human, [t.id])
        assert counts(world.agora, human)["items"] == 0
        assert reminder(world.agora, principal, "") is None


@pytest.mark.asyncio
async def test_quiet_escalation(world):  # noqa: F811
    import asyncio

    from data_olympus.agora.rest import _stream
    from data_olympus.agora.status import counts, reminder
    from tests.agora_world import stalled_item

    t = stalled_item(world, world.ben_claude)
    pending = world.lifecycle.takeover(world.carol, t.id, "request")
    world.threads.mark_seen(world.ana, [t.id])
    cursor = world.store.max_event_seq()
    stream = _stream(world.agora, world.ana, cursor, None, set(), set(), True)
    assert b"connected" in await anext(stream)
    world.clock.advance(14399)
    world.lifecycle.run_timers()
    assert world.store.max_event_seq() == cursor
    world.clock.advance(2)
    world.lifecycle.run_timers()
    assert world.store.max_event_seq() == cursor + 1
    assert b"takeover_escalated" in await asyncio.wait_for(anext(stream), 3)
    await stream.aclose()
    assert any(i.reason == "takeover_to_approve" and i.unseen
               for i in world.threads.inbox(world.ana))
    assert counts(world.agora, world.ana)["items"] >= 1
    assert reminder(world.agora, world.ctx.principal_lookup("ana"), "")["count"] >= 1
    assert not world.agora.events.list_for(world.carol, after_seq=cursor)
    with pytest.raises(AgoraError, match="conflict"):
        world.threads.mark_seen(world.ana, [t.id], expected_version=pending.version)
    world.threads.mark_seen(world.ana, [t.id])
    assert not any(i.unseen for i in world.threads.inbox(world.ana) if i.thread_id == t.id)
    assert world.store.max_event_seq() == cursor + 1


def test_browser_alert_lifetime():
    import shutil
    import subprocess

    from data_olympus.agora.views import JS

    if not shutil.which("node"):
        pytest.skip("requires Node")
    script = """
    const assert = require("node:assert/strict");
    const code = require("node:fs").readFileSync(0, "utf8");
    const storage = () => Object.create({
      getItem(k) { return this[k] ?? null; },
      setItem(k, v) { this[k] = v; },
      removeItem(k) { delete this[k]; }
    });
    const localStorage = storage(), sessionStorage = storage();
    localStorage["olympus.alerts.alice"] = "yes";
    localStorage.unrelated = "preserved";
    const channels = [];
    class BroadcastChannel {
      constructor() { channels.push(this); }
      postMessage(value) {
        assert.equal(value, "off");
        for (const peer of channels) if (peer !== this) peer.onmessage({data: value});
      }
    }
    function page(marker, tab=sessionStorage) {
      let submit;
      const button = {dataset: {user: "alice"}};
      const document = {
        currentScript: {dataset: {alerts: marker}},
        querySelector: () => null,
        getElementById: id => id === "alerts" ? button : null,
        addEventListener(type, cb) { if (type === "submit") submit = cb; }
      };
      const Notification = {permission: "granted", requestPermission: async () => "granted"};
      require("node:vm").runInNewContext(code, {document, Notification,
        BroadcastChannel, window: {Notification, BroadcastChannel, isSecureContext: true},
        localStorage, sessionStorage: tab});
      return {button, leave(action, mode) {
        submit({target: {elements: {namedItem: k => ({value: ({action, mode})[k]})}}});
      }};
    }
    (async () => {
      const first = page("a");
      assert.deepEqual(Object.keys(localStorage), ["unrelated"]);
      await first.button.onclick();
      assert.deepEqual({...sessionStorage}, {"olympus.alerts": "a"});
      assert.equal(page("a").button.textContent, "Disable alerts");
      assert.equal(page("b").button.textContent, "Enable alerts");
      assert.deepEqual(Object.keys(sessionStorage), []);
      for (const action of ["logout", "preferences", "disable", "off"]) {
        const next = page("b");
        await next.button.onclick();
        if (action === "disable") await next.button.onclick();
        else if (action === "off") page("");
        else next.leave(action, "off");
        assert.deepEqual(Object.keys(sessionStorage), []);
      }
      for (const action of ["logout", "preferences"]) {
        const second = storage();
        const active = page("b", second);
        await active.button.onclick();
        assert.equal(active.button.textContent, "Disable alerts");
        page("b").leave(action, "off");
        assert.deepEqual(Object.keys(second), []);
        assert.equal(page("b", second).button.textContent, "Enable alerts");
      }
      assert.deepEqual(Object.keys(localStorage), ["unrelated"]);
    })().catch(err => {console.error(err); process.exitCode = 1;});
    """
    subprocess.run(["node", "-e", script], input=JS, check=True, timeout=10)


def test_late_optionless_decision(world):  # noqa: F811
    from data_olympus.agora.threads import DecisionInput, OptionInput
    from data_olympus.agora.views import decision

    th = world.threads.post(world.ana, scope="project:alpha", kind="decision",
                            audience="everyone", title="Choose", decision=DecisionInput("Which?"))
    world.clock.advance(604801)
    view = world.threads.get(world.ana, th.id)
    assert view.thread.state == "unresolved_advisory"
    assert "option_add" in decision(world.agora, world.ana, view, "nonce")
    assert "option_add" not in decision(world.agora, world.ben, view, "nonce")
    op, fields, _ = _operation(dict(action="option_add", title="A", thread_id=th.id, agent="ben"))
    assert op == "option_add" and fields == {"title": "A", "thread_id": th.id}
    ds = world.decisions
    with pytest.raises(AgoraError):
        ds.add_option(world.ben, th.id, OptionInput("B"))
    oid = ds.add_option(world.ana, th.id, OptionInput("A"))
    with pytest.raises(AgoraError):
        ds.add_option(world.ana, th.id, OptionInput("B"))
    assert ds.decide(world.ana, th.id, oid, "Needed", outcome="Selected A").state == "decided"


@pytest.mark.parametrize("more", [True, False])
def test_exact_inbox_page(world, monkeypatch, more):  # noqa: F811
    from types import SimpleNamespace

    from data_olympus.agora.status import counts

    items = [SimpleNamespace(unseen=False, reason="activity")] * 200
    monkeypatch.setattr(world.threads, "inbox_page", lambda _actor, limit: (items[:limit], more))
    summary = counts(world.agora, world.ana)
    assert summary["items"] == 0 and summary["truncated"] is more


def test_keyed_restore(tmp_path):
    from data_olympus.audit_log import AuditLog

    live, restored = tmp_path / "live", tmp_path / "restored"
    key = "test-key-v1"
    AuditLog(log_path=str(live), hmac_key=key).append({"action": "before"})
    restored.write_bytes(live.read_bytes())
    for wrong in ("", "test-key-v2"):
        assert not AuditLog(log_path=str(restored), hmac_key=wrong).verify()[0]
    writer = AuditLog(log_path=str(restored), hmac_key=key)
    assert writer.verify()[0]
    writer.append({"action": "after"})
    assert writer.verify()[0]


@pytest.mark.asyncio
async def test_notification_revision_across_unobserved_changes(tmp_kb, tmp_index_path, tmp_path):
    from tests.test_agora_rest import AGENT, BEN
    from tests.test_agora_web import UI, client, csrf, login

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        page = await login(c)

        async def preference(mode):
            r = await c.post(UI, data=dict(action="preferences", mode=mode, csrf=csrf(page)))
            assert r.status_code == 303

        async def revision(who=AGENT):
            return (await c.get(ROOT + "status", headers=who)).json()["notification_revision"]

        await preference("manual")
        unrelated, original = await revision(BEN), await revision()
        await preference("off")
        await preference("manual")
        assert original != await revision()
        first = None
        for op in ["subscribe", "unsubscribe", "subscribe"]:
            result = await c.post(ROOT + op, headers=AGENT, json={"scope": "universal"})
            assert result.status_code == 200
            if op == "subscribe" and first is None:
                first = await revision()
        assert first and first != await revision()
        assert unrelated == await revision(BEN)
