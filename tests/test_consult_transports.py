"""Both transports share scope resolution, receipt ownership and the review surface."""
from __future__ import annotations

import dataclasses

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from data_olympus.config import load_config
from data_olympus.server import build_app_from_config


@pytest.fixture
def config(monkeypatch, tmp_kb, tmp_path):
    (tmp_kb / "universal" / "widget.md").write_text(
        "---\nid: SAMPLE\ntitle: Widget\nstatus: active\n---\n\nExample\n"
    )
    monkeypatch.setenv("KB_CONSULT_FEEDBACK_PATH", str(tmp_path / "feedback.sqlite"))
    monkeypatch.setenv("KB_CONSULT_SCOPES", '[{"workspace":"demo","required":["SAMPLE"]}]')
    return dataclasses.replace(
        load_config(), kb_main_path=tmp_kb, kb_index_path=tmp_path / "kb.db",
        ledger_path=str(tmp_path / "ledger.json"), audit_log_path=str(tmp_path / "audit.log"),
        kb_remote_url="", agora_enabled=False, tool_discovery_mode="all",
        auth_token="operator-token",
        auth_principals=[{"name": "bot", "token": "bot-token",
                          "capabilities": ["read", "record_event"]}],
    )


@pytest.mark.asyncio
async def test_transport_parity_and_principal_binding(config, monkeypatch):
    app = build_app_from_config(config)
    bot = {"authorization": "Bearer bot-token"}
    operator = {"authorization": "Bearer operator-token"}
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_kw: bot)
    payload = dict(workspace="demo", intent="unrelated", source_session="s",
                   agent_identity="operator", scope={"step": "review", "feedback": True})
    path = "/api/v1/consult/feedback"
    async with Client(app) as client, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.http_app()), base_url="http://test",
    ) as rest:
        data = (await client.call_tool("kb_consult", payload)).data
        assert data["required_ids"] == ["SAMPLE"]
        consult = await rest.post("/api/v1/consult", json=payload, headers=bot)
        assert consult.json()["rules"] == data["rules"]
        invalid = await rest.post("/api/v1/consult", json={**payload, "scope": {"limit": -1}},
                                  headers=bot)
        assert invalid.status_code == 400
        vote = dict(receipt=data["feedback_receipt"], document="SAMPLE",
                    rating="helpful", reason="useful_example")
        assert (await rest.post(path, json=vote)).status_code == 401
        assert not (await rest.post(path, json=vote, headers=operator)).json()["recorded"]
        assert (await rest.post(path, json=vote, headers=bot)).json()["recorded"]
        assert (await rest.post(path, json={**vote, "kind": "person"},
                                headers=bot)).status_code == 400
        assert (await rest.get(path, headers=bot)).status_code == 403
        with pytest.raises(ToolError):
            await client.call_tool("kb_feedback_summary", {})
        vote["receipt"] = consult.json()["feedback_receipt"]
        assert (await client.call_tool("kb_consult_feedback", {"vote": vote})).data["recorded"]
        groups = (await rest.get(path, headers=operator)).json()["groups"]
        assert len(groups) == 1 and groups[0]["kind"] == "agent" and groups[0]["count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [{"read_only": True}, {"consult_feedback_path": ""}])
async def test_disabled_has_no_feedback_surface(config, changes, tmp_path):
    app = build_app_from_config(dataclasses.replace(config, **changes))
    assert not any("feedback" in t.name for t in await app.list_tools())
    assert not (tmp_path / "feedback.sqlite").exists()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.http_app()),
                                 base_url="http://test") as rest:
        assert (await rest.get("/api/v1/consult/feedback")).status_code == 404


def test_feedback_needs_private_storage_and_authentication(config):
    with pytest.raises(ValueError, match="authenticated"):
        build_app_from_config(dataclasses.replace(config, auth_token="", auth_principals=[]))
    for suffix in ("", "-wal"):
        with pytest.raises(ValueError, match="separate files"):
            dataclasses.replace(config, consult_feedback_path=str(config.kb_index_path) + suffix)


def test_invalid_scope_config_rejected(monkeypatch):
    monkeypatch.setenv("KB_CONSULT_SCOPES", '[{"workspace":"x","require":["SAMPLE"]}]')
    with pytest.raises(ValueError, match="KB_CONSULT_SCOPES"):
        load_config()


def test_feedback_does_not_write_to_the_corpus(config):
    path = config.kb_main_path / "feedback.sqlite"
    with pytest.raises(ValueError, match="outside"):
        build_app_from_config(dataclasses.replace(config, consult_feedback_path=str(path)))
    assert not path.exists()


@pytest.mark.asyncio
async def test_exact_id_obeys_scope_on_both_transports(config, monkeypatch, tmp_path):
    import json

    from data_olympus.consult_scope import ScopeRule

    def put(folder, name, extra=""):
        path = config.kb_main_path / folder / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nid: {name}\ntitle: Quiet\nstatus: active\n{extra}---\n\nExample\n")

    put("universal", "REQ-ONE")
    put("universal", "OLD-TWO", "validity:\n  valid_until: 2020-01-01\n")
    put("projects/demo/components/db", "DB-THREE")
    put("projects/other", "OTHER-FOUR")
    put("memory/inbox", "INBOX-FIVE")
    put("projects/demo", "GOOD-SIX")
    rule = ScopeRule(workspace="demo", required=["REQ-ONE"])
    app = build_app_from_config(dataclasses.replace(config, consult_scopes=[rule]))
    bot = {"authorization": "Bearer bot-token"}
    monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers", lambda **_kw: bot)
    async with Client(app) as client, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.http_app()), base_url="http://test",
    ) as rest:
        for name in ("REQ-ONE", "DB-THREE", "OTHER-FOUR", "OLD-TWO", "INBOX-FIVE", "GOOD-SIX"):
            payload = dict(workspace="demo", intent=name, source_session="s",
                           agent_identity="bot", scope={"step": "review"})
            data = (await client.call_tool("kb_consult", payload)).data
            response = await rest.post("/api/v1/consult", json=payload, headers=bot)
            assert response.status_code == 200 and response.json()["rules"] == data["rules"]
            expected = ["REQ-ONE", "GOOD-SIX"] if name == "GOOD-SIX" else ["REQ-ONE"]
            assert [r["id"] for r in data["rules"]] == expected
            ledger = json.loads((tmp_path / "ledger.json").read_text())
            assert ledger[0]["rule_ids"] == expected
