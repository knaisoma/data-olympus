"""Onboarding is per person and independent of a particular MCP connection."""
import sqlite3

import pytest
from fastmcp import Client

from tests.test_agora_mcp import PRINCIPALS, _app, _as, _call
from tests.test_agora_rest import AGENT, ANA, BEN, ROOT
from tests.test_agora_web import UI, client, csrf, login

pytestmark = pytest.mark.asyncio
REMOTE = "https://example.com/team/alpha.git"
PROJECT = "project:trial"


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_personal_discovery_without_enrollment(tmp_kb, tmp_index_path, tmp_path,
                                                      monkeypatch, mode):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, mode="all")
    _as(monkeypatch, None)
    async with Client(app, mode=mode) as c:
        assert "Agora" not in (c.instructions or "")
    _as(monkeypatch, "t-ac")
    async with Client(app, mode=mode) as c:
        assert "Preferences" in c.instructions
        assert "tracker" in c.instructions
        assert "onboarding" in await _call(c, "agora_inbox", {})
        assert "agora_preferences" not in {tool.name for tool in await c.list_tools()}
    with sqlite3.connect(tmp_path / "agora" / "agora.db") as db:
        for table in ("participants", "agent_sessions", "subscriptions", "preferences"):
            assert db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] == 0
    async with client(app) as web:
        page = await login(web)
        assert (await web.post(UI, data={"csrf": csrf(page), "action": "preferences",
                                        "mode": "manual"})).status_code == 303
    _as(monkeypatch, "t-ac")
    async with Client(app, mode=mode) as c:
        assert "Preferences" not in (c.instructions or "")
        assert "tracker" in c.instructions
        assert "onboarding" not in await _call(c, "agora_inbox", {})
    _as(monkeypatch, "t-ben")
    async with Client(app, mode=mode) as c:
        assert "Preferences" in c.instructions
    async with client(app) as web:
        page = await login(web)
        assert (await web.post(UI, data={"csrf": csrf(page), "action": "preferences",
                                        "mode": "off"})).status_code == 303
    _as(monkeypatch, "t-ac")
    async with Client(app, mode=mode) as c:
        assert "Agora" not in (c.instructions or "")


async def test_person_project_and_component_override(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c, client(app) as ben:
        page = await login(c)
        other = await login(ben, "t-ben")

        async def preference(mode, project="", headers=ANA):
            if headers == AGENT:
                return await c.post(ROOT + "preferences", headers=headers, json={"mode": mode})
            user, token = (ben, csrf(other)) if headers == BEN else (c, csrf(page))
            return await user.post(UI, data={"action": "preferences", "csrf": token,
                                             "project": project, "mode": mode})

        async def status(remote=REMOTE, headers=AGENT):
            return (await c.get(ROOT + "status", headers=headers,
                                params={"remote_url": remote})).json()

        assert (await status())["onboarding"]
        assert (await preference("join", PROJECT)).status_code == 403
        assert (await preference("inherit")).status_code == 400
        assert (await preference("act")).status_code == 400
        assert (await preference("join", "universal")).status_code == 400
        for scope, url in [(PROJECT, REMOTE), ("component:trial/api", REMOTE + "/api")]:
            result = await c.post(ROOT + "scope_create", headers=ANA,
                                  json={"scope": scope, "remote_url": url})
            assert result.is_success
        assert (await preference("join", PROJECT, BEN)).status_code == 403
        assert (await preference("notify", PROJECT)).status_code == 303
        assert (await status())["automatic"] == "notify"
        assert (await status(REMOTE + "/api"))["automatic"] == "notify"
        assert (await preference("reply")).status_code == 303
        assert (await status())["automatic"] == "notify"
        assert (await status("https://example.com/unrelated"))["automatic"] is None
        assert (await preference("inherit", PROJECT)).status_code == 303
        assert (await status())["automatic"] == "reply"
        assert (await preference("manual", PROJECT)).status_code == 303
        assert (await status())["automatic"] == "manual"
        assert (await status(headers=BEN))["onboarding"]
        assert (await preference("off")).status_code == 303
        assert await status() == {"ok": True, "enabled": False}
        assert (await preference("join", PROJECT)).status_code == 403
        assert (await preference("manual", headers=AGENT)).status_code == 404
        assert (await c.get(ROOT + "events", headers=AGENT)).status_code == 403
        assert (await c.post(ROOT + "inbox", headers=ANA, json={})).status_code == 403
        assert (await preference("join")).status_code == 303
        assert (await status())["automatic"] == "manual"
        assert (await preference("inherit", PROJECT)).status_code == 303
        assert (await status())["automatic"] == "join"


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_workspace_rule_suppresses_setup(tmp_kb, tmp_index_path, tmp_path, monkeypatch, mode):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, mode="all")
    async with client(app) as web:
        page = await login(web)
        form = dict(csrf=csrf(page), action="participation", agent="*", save="all",
                    mode="notify", future="exclude")
        assert (await web.post(UI, data=form)).status_code == 303
        assert not (await web.get(ROOT + "status", headers=AGENT)).json()["onboarding"]
    for token in ("t-ac", "t-ana", "t-ben"):
        _as(monkeypatch, token)
        async with Client(app, mode=mode) as c:
            assert "tracker" in c.instructions
            assert ("Preferences" in c.instructions) == (token == "t-ben")
            assert ("onboarding" in await _call(c, "agora_inbox", {})) == (token == "t-ben")


async def test_browser_opt_out_and_restore(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        board = await login(c)
        assert "Set up Agora" in board.text
        settings = await c.get(UI + "?view=preferences")
        assert "Join and allow replies" in settings.text
        data = {"action": "preferences", "mode": "off"}
        assert (await c.post(UI, data=data)).status_code == 403
        data["csrf"] = csrf(settings)
        assert (await c.post(UI, data=data)).status_code == 303
        for view in ("board", "directory", "thread", "audit"):
            page = await c.get(UI, params={"view": view})
            assert "Agora is off" in page.text and "data-after" not in page.text
            assert "Set up Agora" not in page.text
        assert (await c.get(UI + "events")).status_code == 403
        data["mode"] = "manual"
        assert (await c.post(UI, data=data)).status_code == 303
        restored = await c.get(UI)
        assert "Catch-up board" in restored.text and "Set up Agora" not in restored.text


async def test_personal_off_ends_linked_agent_stream_before_next_event(tmp_path):
    from data_olympus.agora.preferences import save
    from data_olympus.agora.rest import _stream
    from tests.agora_world import World

    world = World(tmp_path)
    stream = _stream(world.agora, world.ana_claude, world.store.max_event_seq(),
                     None, set(), set(), False)
    assert await anext(stream) == b": connected\n\n"
    save(world.agora, world.ana, "", "off")
    world.pool_handover()
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


async def test_preferences_link_survives_sign_in(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        page = await c.get(UI + "?view=preferences")
        assert 'name="destination" value="preferences"' in page.text
        result = await c.post(UI, data={"csrf": csrf(page), "action": "login",
                                        "token": "t-ana", "destination": "preferences"})
        assert result.headers["location"] == UI + "?view=preferences"
        assert "Join and allow replies" in (await c.get(result.headers["location"])).text
