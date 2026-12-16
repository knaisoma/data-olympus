"""Named people, agent attribution, personal updates and explicit decisions."""
import pytest

from tests.test_agora_mcp import PRINCIPALS, _app
from tests.test_agora_rest import AGENT, ANA, BEN, ROOT
from tests.test_agora_web import UI, client, csrf, login

pytestmark = pytest.mark.asyncio


async def test_personal_actions(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c, client(app) as other:
        ana = csrf(await login(c))
        ben = csrf(await login(other, "t-ben"))
        rename = dict(action="rename", agent="ana-claude", label="Athena")
        assert (await other.post(UI, data=dict(rename, csrf=ben))).status_code == 403
        assert (await c.post(UI, data=dict(rename, csrf=ana))).status_code == 303
        await c.post(ROOT + "profile_set", headers=AGENT, json={"display_name": "Spoofed"})
        card = (await c.post(ROOT + "profile_get", headers=ANA, json={
            "name": "ana-claude"})).json()["card"]
        assert "Athena" in card["x-agora"]["display_name"]
        assert "Spoofed" not in str(card)
        assert "Athena" in (await c.get(UI + "?view=preferences")).text
        assert "Athena" not in (await other.get(UI + "?view=preferences")).text
        assert (await c.post(UI, data=dict(rename, csrf=ana, label="A\u202eB"))).is_error

        async def post(user, op, **args):
            r = await c.post(ROOT + op, headers=user, json=args)
            assert r.is_success, r.text
            return r.json()

        await post(AGENT, "contact", action="request", other="ben")
        await post(BEN, "contact", action="accept", other="ana-claude")
        request = dict(scope="universal", audience="participant:ben", title="Ship?")
        question = (await post(AGENT, "post", **request, kind="question", body="When?"))["thread"]
        source = {"agent": "ana-claude", "person": "ana"}
        assert question["source"] == source
        tid = question["id"]
        inbox = (await post(BEN, "inbox"))["items"]
        assert next(i for i in inbox if i["thread_id"] == tid)["source"] == source
        path = UI + "?view=thread&thread_id=" + tid
        assert "Waiting for ben" in (await c.get(path)).text
        panel = await other.get(UI + "notifications")
        assert all(t in panel.text for t in ("Athena", "ana-claude", "owned by ana", tid))
        assert tid not in (await c.get(UI + "notifications")).text
        data = dict(action="answer", thread_id=tid, body="Tomorrow")
        assert (await c.post(UI, data=dict(data, csrf=ana))).status_code == 403
        assert (await other.post(UI, data=dict(data, csrf=ben))).status_code == 303
        assert (await other.post(UI, data=dict(data, csrf=ben))).status_code == 409
        assert tid not in (await other.get(UI + "notifications")).text
        assert (await post(AGENT, "thread_get", thread_id=tid))["thread"]["state"] == "answered"

        decision = dict(question="Ship?", approver="ben", voting=False,
                        options=[{"title": "Approve"}, {"title": "Reject"}])
        opened = (await post(AGENT, "post", **request, kind="decision",
                             decision=decision))["thread"]
        tid = opened["id"]
        assert opened["payload"]["approver"] == "ben"
        feed = await post(BEN, "catch_up")
        entry = next(h for group in feed["groups"] for h in group["items"] if h["thread_id"] == tid)
        assert entry["source"] == source
        assert tid in (await other.get(UI + "notifications")).text
        choice = dict(thread_id=tid, option_id=opened["payload"]["options"][0]["id"],
                      rationale="Tests pass", outcome="Agreed")
        for user in (ANA, AGENT):
            assert (await c.post(ROOT + "decide", headers=user, json=choice)).status_code == 403
        await post(BEN, "decide", **choice)
        assert tid not in (await other.get(UI + "notifications")).text
        for wrong in ("ana", "ana-claude", "unknown"):
            r = await c.post(ROOT + "post", headers=AGENT, json=dict(
                request, kind="decision", decision=dict(decision, approver=wrong)))
            assert r.is_error
        assert (await c.post(UI, data=dict(rename, csrf=ana, label=""))).status_code == 303
        assert "Athena" not in (await c.get(path)).text
    async with client(app) as anon:
        assert (await anon.get(UI + "notifications")).status_code == 403


async def test_direct_approval_requires_contact_and_person(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        for person in ("ben", "ana-claude"):
            result = await c.post(ROOT + "post", headers=ANA, json={
                "scope": "universal", "audience": "participant:" + person, "kind": "decision",
                "title": "Deploy?", "decision": {"question": "Deploy?", "approver": person,
                                                "options": [{"title": "Wait"}]}})
            assert result.is_error
            assert result.json()["error"] == ("contact_required" if person == "ben" else "invalid")
        ben = csrf(await login(c, "t-ben"))
        await c.post(ROOT + "contact", headers=ANA, json={"action": "request", "other": "ben"})
        await c.post(ROOT + "contact", headers=BEN, json={"action": "accept", "other": "ana"})
        off = await c.post(UI, data=dict(action="preferences", mode="off", csrf=ben))
        assert off.status_code == 303
        result = await c.post(ROOT + "post", headers=ANA, json={
            "scope": "universal", "audience": "participant:ben", "kind": "decision",
            "title": "Deploy?", "decision": {"question": "Deploy?", "approver": "ben",
                                            "options": [{"title": "Wait"}]}})
        assert result.is_error
