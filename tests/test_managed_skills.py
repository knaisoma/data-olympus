"""Reviewed KB guidance, from an indexed instruction to a pinned resource."""
import dataclasses
import hashlib
import json

import httpx
import pytest
from fastmcp import Client
from fastmcp.skills import SkillsClientExtension
from mcp.shared.exceptions import MCPError

from data_olympus.config import load_config
from data_olympus.server import build_app_from_config
from tests.test_agora_mcp import _as

TEXT = """---
id: kb-review
name: kb-review
description: Check a change before review
type: skill
status: active
---
Review the acceptance tests.
"""
PIN = dict(name="kb-review", sha256=hashlib.sha256(TEXT.encode()).hexdigest())
URI = f"skill://kb/{PIN['sha256']}/kb-review/SKILL.md"
CALL = dict(workspace="demo", intent="unrelated", agent_identity="bot",
            source_session="s", scope={"step": "review"})


@pytest.fixture
def config(monkeypatch, tmp_kb, tmp_path):
    folder = tmp_kb / "skills/kb-review"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(TEXT)
    (folder / "other.txt").write_text("private")
    (tmp_kb / "universal/widget.md").write_text(
        "---\nid: SAMPLE\ntitle: Widget\nstatus: active\n"
        f"skill_refs: [{json.dumps(PIN)}]\n---\n\nCheck the release.\n"
    )
    monkeypatch.setenv("KB_MANAGED_SKILLS", json.dumps([PIN]))
    monkeypatch.setenv("KB_CONSULT_SCOPES", '[{"workspace":"demo","required":["SAMPLE"]}]')
    _as(monkeypatch, "reader")
    return dataclasses.replace(
        load_config(), kb_main_path=tmp_kb, kb_index_path=tmp_path / "kb.db",
        ledger_path=str(tmp_path / "ledger.json"), audit_log_path=str(tmp_path / "audit.log"),
        kb_remote_url="", agora_enabled=False, auth_token="operator",
        auth_principals=[{"name": "bot", "token": "reader",
                          "capabilities": ["read", "record_event"]}],
    )


@pytest.mark.asyncio
async def test_consult_and_consume(config, monkeypatch):
    app = build_app_from_config(config)
    async with Client(app, extensions=[SkillsClientExtension()]) as client, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.http_app()), base_url="http://test",
    ) as rest:
        data = (await client.call_tool("kb_consult", CALL)).data
        assert data["required_ids"] == ["SAMPLE"]
        assert data["skill_refs"] == [dict(PIN, rule_id="SAMPLE", status="available", uri=URI)]
        assert "Review the acceptance" not in str(data)
        response = await rest.post("/api/v1/consult", json=CALL,
                                   headers={"authorization": "Bearer reader"})
        assert response.json()["skill_refs"] == data["skill_refs"]
        assert len(await client.list_skills()) == 1
        tool = next(t for t in await client.list_tools() if t.name == "kb_skill_get")
        assert tool.title == "KB Read Pinned Skill"
        assert (await client.get_skill(URI)).frontmatter.name == PIN["name"]
        assert (await client.read_resource(URI))[0].text == TEXT
        assert (await client.call_tool("kb_skill_get", PIN)).data["content"] == TEXT
        with pytest.raises(MCPError):
            await client.read_resource(URI.replace("SKILL.md", "other.txt"))
        _as(monkeypatch, None)
        assert not await client.list_skills()
        with pytest.raises(MCPError):
            await client.read_resource(URI)
        assert (await client.call_tool("kb_skill_get", PIN)).data == {"status": "unavailable"}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["edit", "remove", "move", "supersede"])
async def test_revocation_on_reindex(config, tmp_kb, change):
    app = build_app_from_config(config)
    async with Client(app, extensions=[SkillsClientExtension()]) as client:
        assert (await client.read_resource(URI))[0].text == TEXT
        path = tmp_kb / "skills/kb-review/SKILL.md"
        if change == "edit":
            path.write_text(TEXT + "Changed\n")
        elif change == "remove":
            path.unlink()
        elif change == "move":
            path.rename(tmp_kb / "other.md")
        else:
            (tmp_kb / "new.md").write_text(
                "---\nid: NEXT\nstatus: active\nsupersedes: [kb-review]\n---\nNew\n"
            )
        app._dolympus_state.idx.build(tmp_kb, source_commit="updated")
        data = (await client.call_tool("kb_consult", CALL)).data
        assert data["skill_refs"] == [dict(PIN, rule_id="SAMPLE", status="unavailable")]
        assert not await client.list_skills()
        with pytest.raises(MCPError):
            await client.read_resource(URI)
        assert (await client.call_tool("kb_skill_get", PIN)).data == {"status": "unavailable"}


@pytest.mark.parametrize("pins", [[PIN, PIN], [dict(PIN, name="agora-coordinate")],
                                  [dict(PIN, name="kb-../x")], [dict(PIN, sha256="bad")], {}])
def test_bad_policy_rejected(monkeypatch, pins):
    monkeypatch.setenv("KB_MANAGED_SKILLS", json.dumps(pins))
    with pytest.raises(ValueError, match="KB_MANAGED_SKILLS"):
        load_config()


@pytest.mark.asyncio
async def test_agora_and_kb_permissions_are_independent(config, tmp_kb, tmp_path, monkeypatch):
    from tests.test_agora_mcp import _app

    monkeypatch.setenv("KB_AGORA_IMPLICIT_CAPS", "off")
    app = _app(tmp_kb, config.kb_index_path, tmp_path, principals=[
        *config.auth_principals, {"name": "peer", "token": "peer", "capabilities": ["agora_read"]},
    ])
    async with Client(app, extensions=[SkillsClientExtension()]) as client:
        assert [str(s.uri) for s in await client.list_skills()] == [URI]
        _as(monkeypatch, "peer")
        assert {s.frontmatter.name for s in await client.list_skills()} == {
            "agora-coordinate", "agora-decisions", "agora-handover",
        }
        with pytest.raises(MCPError):
            await client.read_resource(URI)
        assert (await client.call_tool("kb_skill_get", PIN)).data == {"status": "unavailable"}


@pytest.mark.asyncio
async def test_revision_mismatch_and_disabled(config, tmp_kb):
    rule = tmp_kb / "universal/widget.md"
    other = dict(PIN, sha256="0" * 64)
    rule.write_text(rule.read_text().replace(json.dumps(PIN), json.dumps(other)))
    async with Client(build_app_from_config(config)) as client:
        data = (await client.call_tool("kb_consult", CALL)).data
        assert data["skill_refs"] == [dict(other, rule_id="SAMPLE", status="unavailable")]
        assert (await client.call_tool("kb_skill_get", other)).data == {"status": "unavailable"}
    async with Client(build_app_from_config(dataclasses.replace(config, managed_skills=()))) as c:
        disabled = (await c.call_tool("kb_consult", CALL)).data
        assert disabled["rules"] == data["rules"] and disabled["ttl_seconds"] == data["ttl_seconds"]
        assert "skill_refs" not in disabled
        assert "kb_skill_get" not in {tool.name for tool in await c.list_tools()}
        with pytest.raises(MCPError):
            await c.read_resource(URI)


@pytest.mark.parametrize("change", [
    "status: draft", "status: accepted", "status: active\nvalidity: {valid_until: 2000-01-01}",
    "status: active\nvalidity: {valid_from: 2099-01-01}",
    "status: active\nvalidity: {valid_until: bad}", "status: active\nsuperseded_by: [other]",
    "status: active\nmore: " + "x" * 32768,
], ids=["draft", "not-active", "expired", "upcoming", "invalid", "retired", "oversize"])
def test_digest_alone_cannot_publish(config, tmp_kb, change):
    text = TEXT.replace("status: active", change)
    (tmp_kb / "skills/kb-review/SKILL.md").write_text(text)
    pin = config.managed_skills[0].model_copy(
        update={"sha256": hashlib.sha256(text.encode()).hexdigest()})
    app = build_app_from_config(config)
    assert app._dolympus_state.idx.skill_catalog((pin,)) == {}
    assert app._dolympus_state.idx.skill_catalog("team") == {}


@pytest.mark.asyncio
async def test_repeated_references_resolve_once(config, tmp_kb, monkeypatch):
    from data_olympus import index
    from data_olympus.consult_scope import ScopeRule

    other = dict(PIN, sha256="a" * 64)
    (tmp_kb / "universal/other.md").write_text(
        f"---\nid: OTHER\nstatus: active\nskill_refs: {json.dumps([PIN, other])}\n---\nNext\n"
    )
    calls = []
    resolve = index._skill_catalog

    def track(*args):
        calls.append(args[0])
        return resolve(*args)

    monkeypatch.setattr(index, "_skill_catalog", track)
    scope = ScopeRule(workspace="demo", required=["SAMPLE", "OTHER"])
    app = build_app_from_config(dataclasses.replace(config, consult_scopes=[scope]))
    async with Client(app) as client:
        calls.clear()  # Exclude FastMCP discovery during the initial handshake.
        data = (await client.call_tool("kb_consult", CALL)).data
        assert len(calls) == 1
        assert data["skill_refs"] == [
            dict(PIN, rule_id="OTHER", status="available", uri=URI),
            dict(other, rule_id="OTHER", status="unavailable"),
            dict(PIN, rule_id="SAMPLE", status="available", uri=URI),
        ]


@pytest.mark.asyncio
async def test_resource_only_client_on_replica(config):
    app = build_app_from_config(dataclasses.replace(config, read_only=True))
    async with Client(app, mode="legacy") as client:
        assert URI in {str(resource.uri) for resource in await client.list_resources()}
        assert (await client.read_resource(URI))[0].text == TEXT
        assert (await client.call_tool("kb_skill_get", PIN)).data["content"] == TEXT


@pytest.mark.asyncio
async def test_no_auth_requires_local_transport(config, monkeypatch):
    app = build_app_from_config(dataclasses.replace(config, auth_token="", auth_principals=[]))
    async with Client(app, extensions=[SkillsClientExtension()]) as client:
        assert (await client.read_resource(URI))[0].text == TEXT
        monkeypatch.setattr("data_olympus.agora.skill_catalog.trusted_mcp", lambda: False)
        assert not await client.list_skills()
        with pytest.raises(MCPError):
            await client.read_resource(URI)
        assert (await client.call_tool("kb_skill_get", PIN)).data == {"status": "unavailable"}


def test_blank_policy_disables_catalog(monkeypatch):
    monkeypatch.setenv("KB_MANAGED_SKILLS", "  \n")
    assert load_config().managed_skills == ()


@pytest.mark.asyncio
async def test_index_failure_only_withdraws_managed_skills(config, tmp_kb, tmp_path, monkeypatch):
    import sqlite3

    from tests.test_agora_mcp import _app

    app = _app(tmp_kb, config.kb_index_path, tmp_path)
    async with Client(app, extensions=[SkillsClientExtension()]) as client:
        assert len(await client.list_skills()) == 4

        def unavailable():
            raise sqlite3.OperationalError("index unavailable")

        monkeypatch.setattr(app._dolympus_state.idx, "_connect", unavailable)
        bundled = "skill://agora-coordinate/SKILL.md"
        assert {s.frontmatter.name for s in await client.list_skills()} == {
            "agora-coordinate", "agora-decisions", "agora-handover",
        }
        assert await client.read_resource(bundled)
        with pytest.raises(MCPError):
            await client.read_resource(URI)
        assert (await client.call_tool("kb_skill_get", PIN)).data == {"status": "unavailable"}


@pytest.mark.parametrize("change", ["create", "edit", "retire"])
def test_team_skills_keep_instruction_review_and_audit(tmp_path, monkeypatch, change):
    import subprocess

    from data_olympus.audit_log import AuditLog
    from data_olympus.auth import PathBlocklist
    from data_olympus.index import Index
    from data_olympus.tools_write import kb_propose_edit_fn, kb_resolve_pending_fn
    from tests.test_governed_lane_write_integration import _set_git_env, _state

    _set_git_env(monkeypatch)
    monkeypatch.delenv("KB_INDEXED_PREFIXES", raising=False)
    path = "skills/kb-review/SKILL.md"
    seed = {} if change == "create" else {path: TEXT}
    repo, _, reg, pq, pen, rl, bl = _state(tmp_path, seed_files=seed)
    idx = Index(tmp_path / "index.db")
    idx.build(repo, source_commit="seed")
    audit = AuditLog(log_path=str(tmp_path / "audit.log"), hmac_key="")
    replacement = {
        "create": TEXT,
        "edit": TEXT + "Record results.\n",
        "retire": TEXT.replace("status: active", "status: deprecated"),
    }[change]

    def propose(policy=bl):
        return kb_propose_edit_fn(
            target_path=path, postimage=replacement, base_commit="HEAD",
            base_blob_sha=None, target_file_hash=None, reason=change,
            source_session="author", agent_identity="author", confidence=0.99,
            confidence_threshold=0.85, worktrees=reg, push_queue=pq, pending=pen,
            rate_limiter=rl, blocklist=policy, remote_addr="mcp", idx=idx, audit_log=audit,
        )

    blocked = PathBlocklist(tier_blocks=[], path_blocks=["skills/*"])
    assert propose(blocked).status == "rejected_path_blocked"
    result = propose()
    assert result.status == "pending_confirmation"
    expected = ("governed_target" if change == "retire" else "status_promotion")
    assert result.demotion_reason == expected
    assert pq.size() == 0
    before = [] if change == "create" else [f"kb/{PIN['sha256']}/kb-review"]
    assert list(idx.skill_catalog("team")) == before
    approved = kb_resolve_pending_fn(
        pending_id=result.pending_id, decision="approve", edited_text=None,
        worktrees=reg, push_queue=pq, pending=pen, source_session="reviewer",
        agent_identity="reviewer", idx=idx, audit_log=audit,
    )
    assert approved.status == "committed"
    assert pq.size() == 1
    statuses = [e["status"] for e in audit.iter_filtered()]
    assert statuses.index("committed") < statuses.index("pending_confirmation")
    assert approved.commit_sha
    subprocess.run(["git", "checkout", "--detach", approved.commit_sha], cwd=repo, check=True)
    idx.build(repo, source_commit=approved.commit_sha)
    digest = hashlib.sha256(replacement.encode()).hexdigest()
    after = [] if change == "retire" else [f"kb/{digest}/kb-review"]
    assert list(idx.skill_catalog("team")) == after
    monkeypatch.setenv("KB_INDEXED_PREFIXES", "projects/")
    assert propose().status == "rejected_path_not_indexable"


def test_skill_write_names_and_paths(monkeypatch):
    from data_olympus.auth import is_writable_path, path_rejection_reason
    from data_olympus.write_gate import validate_postimage

    monkeypatch.delenv("KB_INDEXED_PREFIXES", raising=False)
    path = "skills/kb-review/SKILL.md"
    assert is_writable_path(path)
    assert validate_postimage(target_path=path, postimage=TEXT, idx=None).ok
    assert not is_writable_path("skills/kb-review/other.md")
    for target in ("skills/agora-handover/SKILL.md",
                   "skills/kb-review/nested/SKILL.md", "skills/kb--bad/SKILL.md"):
        assert not is_writable_path(target)
        assert path_rejection_reason(target) == "structurally_invalid"
    for invalid in (TEXT.replace("kb-review", "agora-handover"), TEXT.replace("kb-review", "kb-x"),
                    TEXT.replace("type: skill", "type: workflow"), TEXT + "a" * 32768):
        assert not validate_postimage(target_path=path, postimage=invalid, idx=None).ok


def test_existing_custom_skill_prefix_keeps_ordinary_documents(monkeypatch):
    from data_olympus.auth import is_writable_path
    from data_olympus.write_gate import validate_postimage

    path = "skills/onboarding.md"
    ordinary = "---\nid: ONBOARD\ntype: workflow\nstatus: active\n---\nWelcome.\n"
    monkeypatch.delenv("KB_INDEXED_PREFIXES", raising=False)
    assert not is_writable_path(path)
    monkeypatch.setenv("KB_INDEXED_PREFIXES", "skills/")
    assert is_writable_path(path)
    assert validate_postimage(target_path=path, postimage=ordinary, idx=None).ok
    assert not validate_postimage(target_path=path, postimage=TEXT, idx=None).ok
    assert not is_writable_path("skills/agora-handover/SKILL.md")
    assert is_writable_path("skills/kb-review/SKILL.md")
    monkeypatch.setenv("KB_INDEXED_PREFIXES", "skills/other/")
    assert not is_writable_path(path)
    assert not is_writable_path("skills/kb-review/SKILL.md")


@pytest.mark.asyncio
async def test_team_revisions_follow_the_index_without_restart(config, tmp_kb, monkeypatch):
    monkeypatch.setenv("KB_MANAGED_SKILLS", "team")
    policy = load_config().managed_skills
    app = build_app_from_config(dataclasses.replace(config, managed_skills=policy))
    path = tmp_kb / "skills/kb-review/SKILL.md"
    rule = tmp_kb / "universal/widget.md"

    def rebuild():
        app._dolympus_state.idx.build(tmp_kb, source_commit="changed")

    async with Client(app, extensions=[SkillsClientExtension()]) as client:
        assert [str(s.uri) for s in await client.list_skills()] == [URI]
        assert (await client.call_tool("kb_skill_get", PIN)).data["content"] == TEXT
        updated = TEXT + "Record results.\n"
        new = dict(PIN, sha256=hashlib.sha256(updated.encode()).hexdigest())
        path.write_text(updated)
        rebuild()
        assert (await client.call_tool("kb_skill_get", PIN)).data == {"status": "unavailable"}
        with pytest.raises(MCPError):
            await client.read_resource(URI)
        result = (await client.call_tool("kb_consult", CALL)).data
        assert result["skill_refs"][0]["status"] == "unavailable"
        assert (await client.call_tool("kb_skill_get", new)).data["content"] == updated
        rule.write_text(rule.read_text().replace(PIN["sha256"], new["sha256"]))
        rebuild()
        ref = (await client.call_tool("kb_consult", CALL)).data["skill_refs"][0]
        assert ref["status"] == "available"
        assert (await client.read_resource(ref["uri"]))[0].text == updated
        for status in ("deprecated", "draft", "proposed", "superseded"):
            path.write_text(updated.replace("status: active", f"status: {status}"))
            rebuild()
            assert not await client.list_skills()
        path.unlink()
        rebuild()
        assert (await client.call_tool("kb_skill_get", new)).data == {"status": "unavailable"}
        assert not await client.list_skills()


@pytest.mark.asyncio
async def test_team_cannot_publish_over_bundled_skills(config, tmp_kb, tmp_path, monkeypatch):
    from tests.test_agora_mcp import _app

    monkeypatch.setenv("KB_MANAGED_SKILLS", "team")
    monkeypatch.setenv("KB_AGORA_IMPLICIT_CAPS", "off")
    for name in ("agora-coordinate", "agora-handover", "agora-decisions", "kb--bad"):
        folder = tmp_kb / "skills" / name
        folder.mkdir()
        (folder / "SKILL.md").write_text(TEXT.replace("kb-review", name) + "Imposter\n")
    app = _app(tmp_kb, config.kb_index_path, tmp_path, principals=[
        *config.auth_principals, {"name": "peer", "token": "peer", "capabilities": ["agora_read"]},
    ])
    async with Client(app, extensions=[SkillsClientExtension()]) as client:
        assert [str(s.uri) for s in await client.list_skills()] == [URI]
        _as(monkeypatch, "peer")
        assert len(await client.list_skills()) == 3
        assert (await client.call_tool("kb_skill_get", PIN)).data == {"status": "unavailable"}
        content = (await client.read_resource("skill://agora-coordinate/SKILL.md"))[0].text
        assert "Imposter" not in content
