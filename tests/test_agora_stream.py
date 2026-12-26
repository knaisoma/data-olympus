"""Drive the real ASGI stream without buffering an infinite response in httpx."""
from __future__ import annotations

import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager

import pytest

from data_olympus.agora import rest
from tests.test_agora_mcp import PRINCIPALS, _app
from tests.test_agora_rest import AGENT, ANA, BEN, ROOT, _client

pytestmark = pytest.mark.asyncio


@asynccontextmanager
async def stream(app, headers, cursor=0, query=b""):
    queue = asyncio.Queue()
    path = ROOT + "events"
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    raw.append((b"last-event-id", str(cursor).encode()))
    scope = dict(type="http", asgi={"version": "3.0", "spec_version": "2.4"},
                 method="GET", headers=raw, path=path, raw_path=path.encode(),
                 query_string=query, http_version="1.1", scheme="http",
                 server=("test", 80), client=("127.0.0.1", 5001))

    async def read():
        return await asyncio.wait_for(queue.get(), 5)

    task = asyncio.create_task(app(scope, asyncio.Queue().get, queue.put))
    try:
        assert (await read())["status"] == 200
        assert (await read())["body"].startswith(b": connected")
        yield read
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def decode(frame):
    line, data = frame["body"].decode().strip().splitlines()
    result = json.loads(data.removeprefix("data: "))
    assert line == f"id: {result['seq']}"
    return result


async def test_live_delivery_limits_resume_and_visibility(tmp_kb, tmp_index_path, tmp_path,
                                                          monkeypatch):
    monkeypatch.setenv("KB_AGORA_STREAM_MAX_PER_PARTICIPANT", "1")
    monkeypatch.setenv("KB_AGORA_STREAM_MAX_TOTAL", "2")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    asgi = app.http_app()
    async with _client(app) as c:
        async def post(user, route, **body):
            r = await c.post(ROOT + route, headers=user, json=body)
            assert r.status_code == 200, r.text
            return r.json()

        scope = "project:one"
        await post(ANA, "scope_create", scope=scope)
        await post(ANA, "membership", action="invite", participant="ben", project=scope)
        await post(BEN, "membership", action="accept", participant="ben", project=scope)
        cursor = (await c.get(ROOT + "status", headers=BEN)).json()["cursor"]
        async with stream(asgi, BEN, cursor) as read:
            async with stream(asgi, ANA, cursor):
                assert (await c.get(ROOT + "events", headers=AGENT)).status_code == 429
            assert (await c.get(ROOT + "events", headers=BEN)).status_code == 429
            posted = await post(AGENT, "post", scope=scope, kind="handover", audience="everyone",
                                title="Check tests", handover={"summary": "Check the output"})
            tid = posted["thread"]["id"]
            first = decode(await read())
            assert first["thread_id"] == tid and first["seq"] > cursor
            assert first["source"] == first["sender"] == {"agent": "ana-claude", "person": "ana"}
            assert first["title"].startswith("<<agora-untrusted ")
            assert "Check tests" in first["title"] and "Check the output" not in str(first)
        await post(AGENT, "reply", thread_id=tid, body="offline")
        await post(ANA, "reply", thread_id=tid, body="another")
        async with stream(asgi, BEN, first["seq"]) as read:
            second, third = decode(await read()), decode(await read())
            assert [second["seq"], third["seq"]] == [first["seq"] + 1, first["seq"] + 2]
            assert second["type"] == third["type"] == "message"
            await post(ANA, "membership", action="remove", participant="ben", project=scope)
            removed = decode(await read())
            assert removed["type"] == "membership" and removed["scope"] == ""
            assert not removed["title"] and removed["thread_id"] is None
            assert removed["sender"] is None and removed["source"] is None
            await post(AGENT, "reply", thread_id=tid, body="invisible after removal")
            await post(ANA, "post", scope="universal", kind="discussion", audience="everyone",
                       title="Visible", body="A public discussion")
            assert decode(await read())["scope"] == "universal"


async def test_consult_reminder_follows_seen_and_catch_up(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with _client(app) as c:
        async def reminders():
            response = await c.post("/api/v1/consult", headers=AGENT, json={
                "workspace": "test", "intent": "Check inbox", "source_session": "s",
                "agent_identity": "ana"})
            assert response.status_code == 200
            return [item for item in response.json().get("pending_actions", [])
                    if item["kind"] == "agora"]

        assert not await reminders()
        offer = await c.post(ROOT + "post", headers=ANA, json={
            "scope": "universal", "audience": "participant:ana-claude",
            "kind": "handover", "title": "Check", "handover": {"summary": "Review"}})
        tid = offer.json()["thread"]["id"]
        assert (await reminders())[0]["count"] == 1
        await c.post(ROOT + "mark_seen", headers=AGENT, json={"thread_ids": [tid]})
        assert (await reminders())[0]["count"] == 0
        assert (await reminders())[0]["new_headlines"] == 1
        page = (await c.post(ROOT + "catch_up", headers=AGENT, json={})).json()
        await c.post(ROOT + "caught_up", headers=AGENT, json={"ack": page["ack"]})
        assert not await reminders()


@pytest.mark.parametrize("spec", ["2.3", "2.4"])
async def test_stalled_reader_releases_capacity(monkeypatch, spec):
    async def frames():
        yield b": connected\n\n"

    async def send(message):
        if message["type"] == "http.response.body":
            await asyncio.Event().wait()

    monkeypatch.setattr(rest, "HEARTBEAT_SECONDS", 0.02)
    counters = Counter()
    response = rest.EventStream(frames(), counters, "reader")
    assert counters["reader"] == 1
    await asyncio.wait_for(response({"type": "http", "asgi": {"spec_version": spec}},
                                    asyncio.Queue().get, send), 1)
    assert not counters


async def test_filtered_replay_and_heartbeat(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with _client(app) as c:
        scope = "project:trial"
        await c.post(ROOT + "scope_create", headers=ANA, json={"scope": scope})
        session = (await c.post(ROOT + "session_start", headers=AGENT,
                                json=dict(scope=scope, tool="codex", host="dev"))).json()
        sid = session["session"]["id"]
        for target, kind, audience in [
                ("universal", "question", "participant:ana-claude"),
                (scope, "discussion", "participant:ana-claude"),
                (scope, "question", "everyone"),
                (scope, "question", "participant:ana-claude")]:
            r = await c.post(ROOT + "post", headers=ANA, json={
                "scope": target, "kind": kind, "audience": audience,
                "title": "Check the build", "body": "Did tests pass?"})
            assert r.status_code == 200
        query = f"session={sid}&scope={scope}&kinds=question&needs_me=true"
        monkeypatch.setattr(rest, "HEARTBEAT_SECONDS", 1)
        async with stream(app.http_app(), AGENT, query=query.encode()) as read:
            assert decode(await read())["thread_id"] == r.json()["thread"]["id"]
            assert (await read())["body"] == b": heartbeat\n\n"


async def test_actionable_replay_and_addressed_union(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    asgi = app.http_app()
    monkeypatch.setattr(rest, "PAGE_SIZE", 2)
    async with _client(app) as c:
        async def post(user, route, **body):
            r = await c.post(ROOT + route, headers=user, json=body)
            assert r.status_code == 200, r.text
            return r.json()

        scope = "project:trial"
        await post(ANA, "scope_create", scope=scope)
        cursor = (await c.get(ROOT + "status", headers=ANA)).json()["cursor"]

        async def decision(audience):
            posted = await post(AGENT, "post", scope=scope, kind="decision",
                                title="Choose", audience=audience, decision={
                                    "question": "Which plan?",
                                    "options": [{"title": "A"}, {"title": "B"}],
                                    "recommendation": {"option_index": 0, "rationale": "Faster"},
                                })
            return posted["thread"]["id"]

        for _ in range(3):
            tid = await decision("everyone")
            await post(AGENT, "withdraw", thread_id=tid)
        before_open = (await c.get(ROOT + "status", headers=ANA)).json()["cursor"]
        broadcast = await decision("everyone")
        direct = await decision("participant:ana")
        await post(AGENT, "reply", thread_id=broadcast, body="Context only")
        inbox = await post(ANA, "inbox", scope=scope)
        assert {i["thread_id"] for i in inbox["items"] if i["reason"] == "decision_to_decide"} == {
            broadcast, direct}
        query = b"scope=project:trial&kinds=decision&actionable=true"
        async with stream(asgi, ANA, cursor, query) as read:
            first, second = decode(await read()), decode(await read())
            assert [first["thread_id"], second["thread_id"]] == [broadcast, direct]
            assert first["seq"] < second["seq"]
        async with stream(asgi, ANA, first["seq"], query) as read:
            assert decode(await read())["seq"] == second["seq"]
        async with stream(asgi, ANA, before_open, b"kinds=decision&needs_me=true") as read:
            assert decode(await read())["thread_id"] == direct
        # The directed decision still has addressed events after withdrawal.
        await post(ANA, "withdraw", thread_id=direct)
        async with stream(asgi, ANA, before_open, query + b"&needs_me=1") as read:
            assert decode(await read())["thread_id"] == broadcast
            assert decode(await read())["thread_id"] == direct
        async with stream(asgi, ANA, cursor, query) as read:
            assert decode(await read())["thread_id"] == broadcast
            await post(AGENT, "post", scope="universal", kind="question",
                       audience="participant:ana", title="Question", body="When?")
            fresh = await decision("everyone")
            assert decode(await read())["thread_id"] == fresh
        assert (await c.get(ROOT + "events?actionable=maybe", headers=ANA)).status_code == 400


async def test_pending_private_actions_only(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    asgi = app.http_app()
    async with _client(app) as c:
        async def post(user, route, **body):
            r = await c.post(ROOT + route, headers=user, json=body)
            assert r.status_code == 200, r.text

        await post(ANA, "scope_create", scope="project:trial")
        await post(BEN, "contact", action="request", other="ana-claude")
        await post(ANA, "membership", action="invite", participant="ben", project="project:trial")
        for user, kind in ((ANA, "contact"), (AGENT, "contact"), (BEN, "membership")):
            async with stream(asgi, user, query=b"actionable=1") as read:
                event = decode(await read())
                assert event["type"] == kind and event["scope"] == ""
        await post(AGENT, "contact", action="accept", other="ben")
        await post(BEN, "membership", action="accept", participant="ben", project="project:trial")
        await post(BEN, "post", scope="project:trial", audience="participant:ana-claude",
                   kind="question", title="Ready?", body="Reply when ready")
        for user in (ANA, AGENT):
            async with stream(asgi, user, query=b"actionable=1") as read:
                assert decode(await read())["type"] == "thread_opened"
        await post(ANA, "scope_create", scope="project:second")
        await post(ANA, "membership", action="invite", participant="ben", project="project:second")
        async with stream(asgi, BEN, query=b"actionable=true") as read:
            assert decode(await read())["type"] == "membership"
