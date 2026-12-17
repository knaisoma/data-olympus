"""Browser surface of Agora. Exercise the real FastMCP routes and store."""
import re

import httpx
import pytest

from tests.test_agora_mcp import PRINCIPALS, _app
from tests.test_agora_rest import ANA, ROOT

pytestmark = pytest.mark.asyncio
UI = "/agora/"


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app.http_app()),
                             base_url="https://test")


def csrf(response):
    match = re.search('name="csrf" value="([^"]+)"', response.text)
    assert match, response.status_code
    return match[1]


async def login(c, token="t-ana"):
    page = await c.get(UI)
    data = {"action": "login", "csrf": csrf(page), "token": token}
    result = await c.post(UI, data=data)
    assert result.status_code == 303
    board = await c.get(UI)
    assert "Catch-up board" in board.text
    return board


@pytest.mark.parametrize("settings", [{"agora_enabled": False}, {"read_only": True}])
async def test_off(tmp_kb, tmp_index_path, tmp_path, settings):
    async with client(_app(tmp_kb, tmp_index_path, tmp_path, **settings)) as c:
        for path in ("", "events", "board.js", "board.css"):
            assert (await c.get(UI + path)).status_code == 404
        for path in ("/ui/", "/ui/shell.css"):
            assert (await c.get(path)).status_code == 404


async def test_data_olympus_entry_and_section(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        entry = await c.get("/ui/")
        assert entry.status_code == 303 and entry.headers["location"] == UI
        login_page = await c.get(UI)
        assert "<title>Sign in · Data Olympus</title>" in login_page.text
        assert "Continue to Agora" in login_page.text
        assert "board.js" not in login_page.text
        board = await login(c)
        assert "<title>Catch-up board · Agora · Data Olympus</title>" in board.text
        assert 'aria-label="Data Olympus"' in board.text
        assert 'aria-label="Agora"' in board.text
        assert board.text.count('aria-current="page"') == 1
        for path in ("/ui/shell.css", "/agora/board.css", "/agora/board.js"):
            assert f'href="{path}"' in board.text or f'src="{path}"' in board.text
            assert (await c.get(path)).is_success
        problem = await c.get(UI + "?view=bogus")
        assert problem.status_code == 404
        assert "<title>Request declined · Data Olympus</title>" in problem.text
        assert "Back to Agora" in problem.text
        assert "board.js" not in problem.text


async def test_tracker_links_and_agora_state_are_separate(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        await login(c)
        tickets = [
            {"system": "youtrack", "key": "OPS-21", "url": "https://yt.example/issue/OPS-21"},
            {"system": "github", "key": "team/app#9", "url": "https://github.com/team/app/issues/9"},
            {"system": "jira", "key": "APP-7", "title": "<private>"},
        ]
        response = await c.post(ROOT + "post", headers=ANA, json={
            "scope": "universal", "audience": "everyone", "kind": "question",
            "title": "Expected delay?", "body": "Is the delay intentional?", "tickets": tickets})
        assert response.is_success
        tid = response.json()["thread"]["id"]
        closed = await c.post(ROOT + "thread_state", headers=ANA, json={
            "thread_id": tid, "state": "answered", "outcome": "Expected per the design."})
        assert closed.is_success
        thread = (await c.post(ROOT + "thread_get", headers=ANA,
                               json={"thread_id": tid})).json()["thread"]
        assert thread["state"] == "answered"
        assert [ref["key"] for ref in thread["tickets"]] == [t["key"] for t in tickets]
        page = await c.get(UI, params={"view": "thread", "thread_id": tid})
        for name in ("YouTrack", "GitHub", "Jira"):
            assert name in page.text
        for ticket in tickets[:2]:
            assert f'href="{ticket["url"]}"' in page.text
        assert "&lt;private&gt;" in page.text and "<private>" not in page.text


async def test_cookie_and_csrf(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        page = await c.get(UI)
        assert "Sign in" in page.text
        assert (await c.get(UI + "events")).status_code == 403
        before = dict(c.cookies)
        data = {"action": "login", "token": "t-ana"}
        assert (await c.post(UI, data=data)).status_code == 403
        data["csrf"] = csrf(page)
        assert (await c.post(UI, data=data, headers={"Origin": "https://evil"})).status_code == 403
        assert (await c.post(UI, data={**data, "token": "t-ac"})).status_code == 403
        result = await c.post(UI, data=data)
        cookie = result.headers["set-cookie"].lower()
        assert all(k in cookie for k in ("secure", "httponly", "samesite=strict", "__host-"))
        assert "t-ana" not in cookie
        assert before != dict(c.cookies)
        board = await c.get(UI)
        saved = dict(c.cookies)
        assert csrf(board) != csrf(page)
        for action in ("logout", "vote", "approve_claim", "approve_takeover", "membership"):
            r = await c.post(UI, data={"action": action, "csrf": csrf(page)})
            assert r.status_code == 403
        assert (await c.post(UI, data={"action": "logout", "csrf": csrf(board)})).status_code == 303
        c.cookies.update(saved)
        assert "Sign in" in (await c.get(UI)).text


async def test_visibility_and_escaping(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        scope = "project:trial"
        await c.post(ROOT + "scope_create", headers=ANA, json={"scope": scope})
        body = '<script>alert(1)</script><img src=x onerror="alert(2)">'
        opened = await c.post(ROOT + "post", headers=ANA, json={
            "scope": scope, "audience": "everyone", "kind": "question",
             "title": "Private trial", "body": body})
        tid = opened.json()["thread"]["id"]
        url = UI + "?view=thread&thread_id=" + tid
        await login(c)
        thread = await c.get(url)
        assert "&lt;script&gt;" in thread.text and "<img" not in thread.text
        assert "default-src 'none'" in thread.headers["content-security-policy"]
        assert thread.headers["cache-control"] == "no-store"
        c.cookies.clear()
        await login(c, "t-ben")
        assert (await c.get(url)).status_code in (403, 404)
        for view in ("board", "scopes", "work", "members", "directory", "audit"):
            page = await c.get(UI, params={"view": view})
            assert "Private trial" not in page.text and scope not in page.text
            assert tid not in page.text


async def test_local_and_token_transport(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path)
    async with client(app) as c:
        assert (await c.get(UI)).status_code == 403
        page = await c.get("http://127.0.0.1/agora/")
        assert "Catch-up board" in page.text and "Sign in" not in page.text
    secure = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(secure) as c:
        assert (await c.get("http://test/agora/")).status_code == 403


async def test_board_approvals_and_audit(tmp_kb, tmp_index_path, tmp_path):
    from tests.test_agora_rest import AGENT, BEN
    from tests.test_agora_rest_parity import PROJECT, join_project

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        async def post(user, suffix, **args):
            response = await c.post(ROOT + suffix, headers=user, json=args)
            assert response.status_code == 200, response.text
            return response.json()

        await join_project(post)
        start = await post(AGENT, "session_start", scope=PROJECT, tool="codex", host="laptop")
        sid = start["session"]["id"]
        offer = await post(ANA, "post", scope=PROJECT, kind="handover", audience="everyone",
                           title="Review release", handover={"summary": "Check the launch"})
        tid = offer["thread"]["id"]
        await post(AGENT, "handover_respond", thread_id=tid, session=sid, action="claim")
        page = await login(c)
        for action in ("approve_claim", "approve_takeover"):
            assert action in page.text, page.text
            version = int(re.search('name="version" value="([0-9]+)"', page.text)[1])
            data = dict(action=action, csrf=csrf(page), thread_id=tid, version=version)
            stale = await c.post(UI, data={**data, "version": version - 1})
            assert stale.status_code == 409
            assert (await c.post(UI, data=data)).status_code == 303
            if action == "approve_claim":
                await post(AGENT, "session_end", session=sid)
                await post(BEN, "takeover", thread_id=tid, action="request")
                page = await c.get(UI)
        work = await c.get(UI, params={"view": "work", "scope": PROJECT})
        assert "ben" in work.text
        audit = await c.get(UI, params={"view": "audit", "scope": PROJECT, "who": "ana"})
        assert "Handover approve claim" in audit.text and "Handover takeover approve" in audit.text


async def test_local_requires_loopback_peer(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path)
    transport = httpx.ASGITransport(app=app.http_app(), client=("192.0.2.1", 5000))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as c:
        assert (await c.get(UI)).status_code == 403
        assert (await c.get(UI + "events")).status_code == 403


async def test_expiry_duplicate_fields_and_read_only_principal(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch,
):
    from data_olympus.ui import sessions

    monkeypatch.setenv("KB_AGORA_IMPLICIT_CAPS", "off")
    principals = [{**PRINCIPALS[0], "capabilities": ["agora_read"]}]
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=principals)
    async with client(app) as c:
        board = await login(c)
        token = csrf(board)
        data = {"action": "reply", "thread_id": "t", "body": "Hello", "csrf": token}
        assert (await c.post(UI, data=data)).status_code == 403
        headers = {"content-type": "application/x-www-form-urlencoded"}
        content = f"action=logout&csrf={token}&csrf={token}"
        assert (await c.post(UI, content=content, headers=headers)).status_code == 403
        assert (await c.post(UI, data={"csrf": token, "body": "a" * 65537})).status_code == 413
        expired = sessions.monotonic() + sessions.TTL + 1
        monkeypatch.setattr(sessions, "monotonic", lambda: expired)
        assert (await c.post(UI, data=data)).status_code == 403
        assert "Sign in" in (await c.get(UI)).text


async def test_audit_rechecks_membership_and_privacy(tmp_kb, tmp_index_path, tmp_path):
    from tests.test_agora_rest import BEN
    from tests.test_agora_rest_parity import PROJECT, join_project

    third = {"name": "jo", "token": "t-jo", "kind": "person"}
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=[*PRINCIPALS, third])
    async with client(app) as c:
        async def post(user, suffix, **args):
            response = await c.post(ROOT + suffix, headers=user, json=args)
            assert response.status_code == 200, response.text
            return response.json()

        await join_project(post)
        jo = {"Authorization": "Bearer t-jo"}
        await post(ANA, "membership", project=PROJECT, participant="jo", action="invite")
        await post(jo, "membership", project=PROJECT, participant="jo", action="accept")
        for audience, title in (("everyone", "Shared topic"), ("participant:ben", "Direct topic")):
            await post(ANA, "post", scope=PROJECT, audience=audience, kind="discussion",
                       title=title, body="Sensitive body")
        for token in ("t-ana", "t-ben", "t-jo"):
            c.cookies.clear()
            await login(c, token)
            audit = await c.get(UI + "?view=audit")
            assert "Shared topic" in audit.text and "Sensitive body" not in audit.text
            assert ("Direct topic" in audit.text) == (token != "t-jo")
            assert ("Membership invite" in audit.text) == (token == "t-ana")
        for action in ("remove", "block"):
            await post(ANA, "membership", project=PROJECT, participant="jo", action=action)
            audit = await c.get(UI + "?view=audit")
            assert "Shared topic" not in audit.text
            assert "Direct topic" not in audit.text
            assert (await c.get(UI + "?view=audit&scope=" + PROJECT)).status_code == 403
        assert (await c.post(ROOT + "threads", headers=BEN, json={"scope": PROJECT})).is_success


async def test_csrf_source_and_stateless_challenges(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        page = await c.get(UI)
        data = {"action": "login", "csrf": csrf(page), "token": "t-ana"}
        for headers in ({"Sec-Fetch-Site": "cross-site"}, {"Content-Type": "text/plain"},
                        {"Origin": "null"}):
            assert (await c.post(UI, headers=headers, data=data)).status_code == 403
        async with client(app) as other:
            for _ in range(70):
                other.cookies.clear()
                assert (await other.get(UI)).status_code == 200
            assert (await other.post(UI, data=data)).status_code == 403
        assert (await c.post(UI, data=data)).status_code == 303


async def test_login_challenge_integrity_expiry_and_consumption(
        tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    now = 100
    monkeypatch.setattr("data_olympus.ui.sessions.monotonic", lambda: now)
    async with client(app) as c:
        page = await c.get(UI)
        sid = c.cookies["__Host-olympus"]
        data = {"action": "login", "csrf": csrf(page), "token": "t-ana"}
        for value in (sid + "a", sid.replace("login.700.", "login.900.")):
            c.cookies.clear()
            c.cookies.set("__Host-olympus", value, domain="test.local", path="/")
            assert (await c.post(UI, data=data)).status_code == 403
        c.cookies.clear()
        c.cookies.set("__Host-olympus", sid, domain="test.local", path="/")
        now += 601
        assert (await c.post(UI, data=data)).status_code == 403
        page = await c.get(UI)
        before = dict(c.cookies)
        data["csrf"] = csrf(page)
        assert (await c.post(UI, data=data)).status_code == 303
        c.cookies.clear()
        c.cookies.update(before)
        assert (await c.post(UI, data=data)).status_code == 403


async def test_alert_key_is_per_login(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, mode="all")
    async with client(app) as c:
        board = await login(c)
        assert "data-user=" not in board.text
        marker = re.search('data-alerts="([a-f0-9]{64})"', board.text)[1]
        assert marker != csrf(board)
        assert marker in (await c.get(UI + "?view=preferences")).text
        assert (await c.post(UI, data={"action": "logout", "csrf": csrf(board)})).status_code == 303
        assert marker not in (await login(c)).text


async def test_multiple_tabs_cannot_restore_revoked_alerts(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, mode="all")
    async with client(app) as c, client(app) as other, client(app) as ben:
        page = await login(c)
        markers = []
        for board in (page, await login(other), await login(ben, "t-ben")):
            markers.append(re.search('data-alerts="([a-f0-9]{64})"', board.text)[1])
        for mode in ("off", "manual"):
            response = await c.post(UI, data=dict(action="preferences", mode=mode, csrf=csrf(page)))
            assert response.status_code == 303
        for session, old in zip((c, other), markers[:2], strict=True):
            current = (await session.get(UI)).text
            marker = re.search('data-alerts="([a-f0-9]{64})"', current)[1]
            assert marker != old
            assert marker in (await session.get(UI + "notifications")).text
        assert markers[2] in (await ben.get(UI)).text
