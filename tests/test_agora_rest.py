"""Cross-transport Agora contracts, including the authenticated event stream."""
from __future__ import annotations

import httpx
import pytest

from data_olympus.principals import AGORA_TOOL_CAPABILITY
from tests.test_agora_mcp import PRINCIPALS, _app

pytestmark = pytest.mark.asyncio
ANA = {"Authorization": "Bearer t-ana"}
AGENT = {"Authorization": "Bearer t-ac"}
BEN = {"Authorization": "Bearer t-ben"}
ROOT = "/api/v1/agora/"


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app.http_app()),
                             base_url="http://test")


async def test_default_upgrade_preserves_read_only_tokens(tmp_kb, tmp_index_path, tmp_path):
    principals = [{**PRINCIPALS[0], "capabilities": ["read"]},
                  {**PRINCIPALS[1], "capabilities": ["agora_read"]}]
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=principals)
    async with _client(app) as c:
        for headers in (ANA, BEN):
            assert (await c.post(ROOT + "post", headers=headers, json={})).status_code == 403
        assert (await c.get(ROOT + "status", headers=ANA)).status_code == 403
        assert (await c.get(ROOT + "status", headers=BEN)).status_code == 200
        assert (await c.get(ROOT + "guides", headers=ANA)).status_code == 403
        assert (await c.get(ROOT + "guides", headers=BEN)).status_code == 200


async def test_off_has_no_agora_routes(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, agora_enabled=False)
    async with _client(app) as c:
        assert (await c.get(ROOT + "status")).status_code == 404
        assert (await c.get(ROOT + "events")).status_code == 404
        assert (await c.get(ROOT + "guides")).status_code == 404
        assert (await c.post(ROOT + "inbox", json={})).status_code == 404


async def test_every_operation_checks_access_before_input(tmp_kb, tmp_index_path, tmp_path,
                                                          monkeypatch):
    monkeypatch.setenv("KB_AGORA_IMPLICIT_CAPS", "off")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, auth_required=True)
    async with _client(app) as c:
        for name in AGORA_TOOL_CAPABILITY:
            url = ROOT + name.removeprefix("agora_")
            assert (await c.post(url, content=b"{")).status_code == 401, name
            assert (await c.post(url, headers=ANA, content=b"{")).status_code == 403, name
        for suffix in ("status", "events"):
            assert (await c.get(ROOT + suffix)).status_code == 401
            assert (await c.get(ROOT + suffix, headers=ANA)).status_code == 403


@pytest.mark.parametrize("finish", ["agent", "owner"])
async def test_http_claim_and_checkpoint(tmp_kb, tmp_index_path, tmp_path, finish):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, auth_required=True)
    async with _client(app) as c:
        async def post(user, operation, **args):
            response = await c.post(ROOT + operation, headers=user, json=args)
            assert response.status_code == 200, (operation, response.text)
            assert response.json()["ok"]
            return response.json()

        scope = "project:trial"
        remote = "https://example.org/org/trial.git"
        await post(ANA, "scope_create", scope=scope, remote_url=remote)
        first, second = [await post(AGENT, "session_start", scope=scope, host="dev",
                                    tool="codex") for _ in range(2)]
        sid = first["session"]["id"]
        assert sid != second["session"]["id"]
        assert first["session"]["host"].startswith("<<agora-untrusted ")
        state = (await c.get(ROOT + "status", headers=AGENT,
                             params={"remote_url": remote, "session": sid})).json()
        assert state["scope"] == scope and state["attending"]
        thread = (await post(ANA, "post", scope=scope, kind="handover", audience="everyone",
                             title="Verify rollout", handover={"summary": "Check logs"}))["thread"]
        tid = thread["id"]
        assert "activity" not in await post(ANA, "catch_up")
        claimed = await post(AGENT, "handover_respond", thread_id=tid, action="claim",
                             session=sid, agent_identity="ana")
        assert claimed["thread"]["state"] == "claim_pending"
        assert claimed["thread"]["waiting_for"] == "ana"
        assert (await post(ANA, "thread_get", thread_id=tid))["thread"]["waiting_for"] == "ana"
        approved = await post(ANA, "handover_respond", thread_id=tid, action="approve_claim")
        assert approved["thread"]["state"] == "in_progress"
        assert approved["thread"]["waiting_for"] is None
        assert approved["thread"]["holding_session"] == sid
        await post(AGENT, "handover_respond", thread_id=tid, session=sid, action="progress",
                   note="Verified", checkpoint={"done": "Logs checked", "commit": "abc1234"})
        result = await post(ANA, "status_request", thread_id=tid)
        assert result["status"]["last_note"]["body"].startswith("<<agora-untrusted ")
        assert result["status"]["last_note"]["handover_action"] == "progress"
        other = await post(AGENT, "session_heartbeat", session=second["session"]["id"])
        assert not other["status_requests"]
        heartbeat = await post(AGENT, "session_heartbeat", session=sid)
        assert [r["thread_id"] for r in heartbeat["status_requests"]] == [tid]
        assert not heartbeat["pause_required"] and not heartbeat["session_notices"]
        await post(AGENT, "handover_respond", thread_id=tid, session=sid, action="progress",
                   note="Latest progress")
        assert not (await post(AGENT, "session_heartbeat", session=sid))["status_requests"]
        retry = await c.post(ROOT + "status_request", headers=ANA, json={"thread_id": tid})
        assert retry.status_code == 429
        assert 1 <= retry.json()["retry_after"] <= 300
        assert retry.headers["retry-after"] == str(retry.json()["retry_after"])
        checkpoint = result["status"]["thread"]["payload"]["checkpoint"]
        assert checkpoint["done"].startswith("<<agora-untrusted ")
        assert (await c.post(ROOT + "session_heartbeat", headers=BEN,
                             json={"session": sid})).status_code in (403, 404)
        owner = finish == "owner"
        finished = await post(ANA if owner else AGENT, "handover_respond", thread_id=tid,
                              session=None if owner else sid, action="done", outcome="Logs clean")
        assert finished["thread"]["state"] == "done"
        for _ in range(2):
            renewal = await post(AGENT, "session_heartbeat", session=sid, renew_only=True)
            assert not renewal["session_notices"] and "pause_required" not in renewal
        explicit = await post(AGENT, "session_heartbeat", session=sid)
        notices = [(n["thread_id"], n["reason"]) for n in explicit["session_notices"]]
        assert notices == ([(tid, "ended")] if owner else [])
        assert not (await post(AGENT, "session_heartbeat", session=sid))["session_notices"]
        invalid = await c.post(ROOT + "post", headers=ANA, json={"kind": "bad-input-private"})
        assert invalid.status_code == 400 and "bad-input-private" not in invalid.text
        assert {"field": "kind", "type": "literal_error"} in invalid.json()["details"]
        assert (await c.get(ROOT + "events", headers={**ANA, "Last-Event-ID": "-1"})
                ).status_code == 400


async def test_observer_can_answer_own_invite_without_posting(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch,
):
    monkeypatch.setenv("KB_AGORA_IMPLICIT_CAPS", "off")
    principals = [{**PRINCIPALS[0], "capabilities": ["agora_read", "agora_post"]},
                  {**PRINCIPALS[1], "capabilities": ["agora_read"]}]
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=principals)
    async with _client(app) as c:
        scope = "project:trial"
        assert (await c.post(ROOT + "scope_create", headers=ANA, json={
            "scope": scope})).status_code == 200
        invitation = {"project": scope, "participant": "ben"}
        own = {**invitation, "action": "accept"}
        assert (await c.post(ROOT + "membership", headers=ANA, json={
            **invitation, "action": "invite"})).status_code == 200
        assert (await c.post(ROOT + "membership", headers=ANA, json=own)).status_code == 403
        assert (await c.post(ROOT + "membership", headers=BEN, json=own)).status_code == 200
        assert (await c.post(ROOT + "threads", headers=BEN, json={
            "scope": scope})).status_code == 200
        for action in ("invite", "remove", "block", "unblock", "set_role"):
            assert (await c.post(ROOT + "membership", headers=BEN, json={
                **invitation, "action": action})).status_code == 403
        assert (await c.post(ROOT + "post", headers=BEN, json={})).status_code == 403


async def test_rest_argument_errors_name_fields_and_supported_session_tools(
    tmp_kb, tmp_index_path, tmp_path,
):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with _client(app) as c:
        response = await c.post(ROOT + "post", headers=ANA, json={
            "scope": "universal", "audience": "everyone", "kind": "decision",
            "title": "Plan", "decision": {"question": "Plan?", "options": [
                {"title": "A", "pros": ["private-value"]}]}})
        assert response.status_code == 400
        assert response.json()["details"] == [
            {"field": "decision.options.0.pros", "type": "string_type"}]
        assert "private-value" not in response.text
        response = await c.post(ROOT + "session_start", headers=ANA, json={
            "scope": "project:test", "tool": "private-tool", "host": "dev"})
        assert response.status_code == 400
        assert "claude-code, codex, opencode, gemini, other" in response.json()["message"]
        assert "private-tool" not in response.text
        response = await c.post(ROOT + "missing", headers=ANA, json={})
        assert response.status_code == 404 and response.json()["error"] == "not_found"


async def test_resume_large_holdings_does_not_drop_stop_notices(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, auth_required=True)
    async with _client(app) as c:
        async def post(user, operation, **args):
            response = await c.post(ROOT + operation, headers=user, json=args)
            assert response.status_code == 200, (operation, response.text[:128])
            assert len(response.content) < 2**20
            return response.json()

        scope = "project:trial"
        await post(ANA, "scope_create", scope=scope)
        await post(ANA, "membership", action="invite", participant="ben", project=scope)
        await post(BEN, "membership", action="accept", participant="ben", project=scope)
        args = dict(scope=scope, host="local", tool="codex")
        sid = (await post(AGENT, "session_start", **args))["session"]["id"]
        tids = []
        text = "work " * 6500
        for _ in range(6):
            thread = (await post(ANA, "post", scope=scope, kind="handover", audience="everyone",
                                 title="Test", handover=dict.fromkeys(
                                     ("summary", "done", "left", "verify"), text)))["thread"]
            tid = thread["id"]
            tids.append(tid)
            await post(AGENT, "handover_respond", thread_id=tid, action="claim", session=sid)
            await post(ANA, "handover_respond", thread_id=tid, action="approve_claim")
            await post(AGENT, "handover_respond", thread_id=tid, action="progress", session=sid,
                       checkpoint={"done": text, "left": text}, note="Progress")
        await post(ANA, "handover_respond", thread_id=tid, action="release", outcome="Stop")
        await post(BEN, "handover_respond", thread_id=tid, action="claim")
        for _ in range(2):
            resumed = await post(AGENT, "session_start", **args, resume=sid, compact=True)
            assert resumed["held"] == [] and resumed["notices"][0]["thread_id"] == tid
        await post(ANA, "handover_respond", thread_id=tids[0], action="done", outcome="Done")
        stale = await post(AGENT, "session_heartbeat", session=sid, renew_only=True,
                           ack_notices=resumed["notice_receipt"])
        assert stale["acknowledged"] is False and stale["pause_required"]
        second = await post(AGENT, "session_start", **args, resume=sid, compact=True)
        assert {n["thread_id"] for n in second["notices"]} == {tid, tids[0]}
        invalid = await c.post(ROOT + "session_heartbeat", headers=AGENT, json={
            "session": sid, "ack_notices": second["notice_receipt"]})
        assert invalid.status_code == 400
        ack = await post(AGENT, "session_heartbeat", session=sid, renew_only=True,
                         ack_notices=second["notice_receipt"])
        assert ack["acknowledged"] is True and not ack["more_notices"] and not ack["pause_required"]
        assert not (await post(AGENT, "session_heartbeat", session=sid))["session_notices"]


async def test_same_session_reclaim_clears_stop_notice(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, auth_required=True)
    async with _client(app) as c:
        async def post(user, operation, **args):
            response = await c.post(ROOT + operation, headers=user, json=args)
            assert response.status_code == 200 and response.json()["ok"]
            return response.json()

        scope = "project:trial"
        await post(ANA, "scope_create", scope=scope)
        args = dict(scope=scope, host="local", tool="codex")
        sid = (await post(AGENT, "session_start", **args))["session"]["id"]
        thread = (await post(ANA, "post", scope=scope, kind="handover", audience="everyone",
                             title="Handover", handover={"summary": "Check the build"}))["thread"]
        tid = thread["id"]
        for attempt in range(2):
            await post(AGENT, "handover_respond", thread_id=tid, action="claim", session=sid)
            result = await post(ANA, "handover_respond", thread_id=tid, action="approve_claim")
            assert result["thread"]["holding_session"] == sid
            if attempt == 0:
                await post(ANA, "handover_respond", thread_id=tid, action="release", outcome="Stop")
                pending = await post(AGENT, "session_start", **args, resume=sid, compact=True)
                assert [n["reason"] for n in pending["notices"]] == ["released"]
        for compact in (True, False):
            result = await post(AGENT, "session_start", **args, resume=sid, compact=compact)
            assert not result["notices"] and not result["pause_required"]
            assert len(result["held"]) == (0 if compact else 1)
        for finish in (False, True):
            if finish:
                done = await post(AGENT, "handover_respond", thread_id=tid, session=sid,
                                  action="done", outcome="Done")
                assert not done["session_notices"]
            beat = await post(AGENT, "session_heartbeat", session=sid)
            assert not beat["session_notices"] and not beat["pause_required"]


async def test_inbox_version_tracks_reviewed_thread(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, auth_required=True)
    async with _client(app) as c:
        async def post(user, operation, **args):
            response = await c.post(ROOT + operation, headers=user, json=args)
            assert response.status_code == 200, response.text
            return response.json()

        await post(ANA, "contact", action="request", other="ben")
        await post(BEN, "contact", action="accept", other="ana")
        question = (await post(ANA, "post", scope="universal", kind="question",
                               audience="participant:ben", title="Review?", body="First"))["thread"]
        tid = question["id"]
        initial = (await post(BEN, "inbox"))["items"][0]
        read = (await post(BEN, "thread_get", thread_id=tid))["thread"]
        assert initial["thread_id"] == tid
        assert initial["version"] == read["version"] == 0

        await post(ANA, "reply", thread_id=tid, body="Second")
        changed = (await post(BEN, "inbox"))["items"][0]
        assert changed["version"] == read["version"] + 1
        stale = await c.post(ROOT + "mark_seen", headers=BEN, json={
            "thread_ids": [tid], "expected_version": read["version"]})
        assert stale.status_code == 409
        assert (await post(BEN, "inbox"))["items"][0]["unseen"] is True

        latest = (await post(BEN, "thread_get", thread_id=tid))["thread"]
        assert latest["version"] == changed["version"]
        marked = await post(BEN, "mark_seen", thread_ids=[tid], expected_version=latest["version"])
        assert marked["marked"] == 1
        pending = (await post(BEN, "inbox"))["items"][0]
        assert pending["reason"] == "question_to_you" and pending["unseen"] is False
        assert pending["version"] == latest["version"]


async def test_scoped_inbox_before_paging_and_for_owned_agents(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with _client(app) as c:
        async def post(user, route, **body):
            r = await c.post(ROOT + route, headers=user, json=body)
            assert r.status_code == 200, r.text
            return r.json()

        await post(BEN, "contact", action="request", other="ana-claude")
        await post(AGENT, "contact", action="accept", other="ben")
        first, other = "project:one", "project:two"
        for scope in (first, other):
            await post(ANA, "scope_create", scope=scope)
            await post(ANA, "membership", action="invite", participant="ben", project=scope)
        invites = await post(BEN, "inbox", scope=first, invitations_only=True)
        assert [i["subject"] for i in invites["items"]] == [first]
        assert invites["new_headlines"] == 0
        for scope in (first, other):
            await post(BEN, "membership", action="accept", participant="ben", project=scope)
            for title in ("Which?", "When?"):
                await post(BEN, "post", scope=scope, kind="question",
                           audience="participant:ana-claude", title=title, body="Reply here")
        all_items = (await post(ANA, "inbox"))["items"]
        expected = [i["thread_id"] for i in all_items if i["scope"] == first]
        assert len(expected) == 2 and len(all_items) == 4
        for offset in (0, 1, 2):
            page = await post(ANA, "inbox", scope=first, offset=offset, limit=1)
            assert [i["thread_id"] for i in page["items"]] == expected[offset:offset + 1]
            assert page["truncated"] is (offset == 0)
        await post(BEN, "thread_state", thread_id=expected[0], state="answered", outcome="Done")
        assert (await post(ANA, "inbox", scope=first))["new_headlines"] > (
            await post(ANA, "inbox", scope=other))["new_headlines"]
        await post(ANA, "scope_create", scope="project:private")
        assert (await c.post(ROOT + "inbox", headers=BEN,
                             json={"scope": "project:private"})).status_code == 403


async def test_builtin_guides_and_decision_withdrawal_hint(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, auth_required=True)
    async with _client(app) as c:
        scope = "project:trial"
        await c.post(ROOT + "scope_create", headers=ANA, json={"scope": scope})
        start = await c.post(ROOT + "session_start", headers=AGENT,
                             json={"scope": scope, "tool": "codex", "host": "local"})
        url = start.json()["guides_url"]
        assert url == ROOT + "guides"
        assert (await c.get(url)).status_code in (401, 403)
        guides = (await c.get(url, headers=AGENT)).json()["guides"]
        assert set(guides) == {"agora-coordinate", "agora-handover", "agora-decisions"}
        assert "agora_withdraw" in guides["agora-decisions"]
        opened = await c.post(ROOT + "post", headers=AGENT, json={
            "scope": scope, "kind": "decision", "audience": "everyone", "title": "Plan",
            "decision": {"question": "Which plan?", "options": [{"title": "A"}, {"title": "B"}]},
        })
        tid = opened.json()["thread"]["id"]
        invalid = await c.post(ROOT + "thread_state", headers=ANA, json={
            "thread_id": tid, "state": "closed", "outcome": "Cancelled"})
        assert invalid.status_code == 400 and "agora_withdraw" in invalid.text
        result = await c.post(ROOT + "withdraw", headers=ANA, json={"thread_id": tid})
        assert result.json()["thread"]["state"] == "withdrawn"
