"""REST tests for /api/v1/audit."""
from __future__ import annotations

import os
import subprocess

import httpx
import pytest

from data_olympus.server import build_app


@pytest.fixture
def http_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@e.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@e.com")
    env = {**os.environ}
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=tmp_kb, check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "commit", "-m", "init"], check=True, env=env)
    app = build_app(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path,
        sync_interval_sec=60, staleness_degraded_sec=600, bootstrap_now=True,
        kb_remote_url="dummy",
        worktree_root=str(tmp_path / "wts"),
        pending_root=str(tmp_path / "pending"),
        push_queue_root=str(tmp_path / "pq"),
        audit_log_path=str(tmp_path / "audit.log"),
        write_block_tiers=[],
        write_block_paths=[],
    )
    return app.http_app()


@pytest.mark.asyncio
async def test_rest_audit_returns_events(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/api/v1/propose/memory",
            json={"text": "x", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.9})
        resp = await client.get("/api/v1/audit")
    assert resp.status_code == 200
    body = resp.json()
    assert body["returned"] >= 1


@pytest.fixture
def authed_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@e.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@e.com")
    env = {**os.environ}
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=tmp_kb, check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "commit", "-m", "init"], check=True, env=env)
    app = build_app(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path,
        sync_interval_sec=60, staleness_degraded_sec=600, bootstrap_now=True,
        kb_remote_url="dummy", worktree_root=str(tmp_path / "wts"),
        pending_root=str(tmp_path / "pending"), push_queue_root=str(tmp_path / "pq"),
        audit_log_path=str(tmp_path / "audit.log"), auth_token="tok",
    )
    return app.http_app()


@pytest.mark.asyncio
async def test_audit_and_pending_gated_when_auth_configured(authed_app) -> None:
    """Observability routes require a token when KB_AUTH_TOKEN is set."""
    transport = httpx.ASGITransport(app=authed_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/v1/audit")).status_code == 401
        assert (await client.get("/api/v1/pending")).status_code == 401
        assert (await client.get("/api/v1/audit/verify")).status_code == 401
        assert (await client.get("/api/v1/compliance")).status_code == 401
        h = {"Authorization": "Bearer tok"}
        assert (await client.get("/api/v1/audit", headers=h)).status_code == 200
        assert (await client.get("/api/v1/pending", headers=h)).status_code == 200
        assert (await client.get("/api/v1/audit/verify", headers=h)).status_code == 200
        assert (await client.get("/api/v1/compliance", headers=h)).status_code == 200


@pytest.mark.asyncio
async def test_rest_audit_verify_ok(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for _ in range(3):
            await client.post("/api/v1/propose/memory",
                json={"text": "x", "tags": [], "source_session": "s",
                      "agent_identity": "claude", "confidence": 0.9})
        resp = await client.get("/api/v1/audit/verify")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["first_broken_index"] == -1


def _make_principal_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch, seed=None):
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@e.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@e.com")
    env = {**os.environ}
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=tmp_kb, check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "commit", "-m", "init"], check=True, env=env)
    log = tmp_path / "audit.log"
    if seed:
        from data_olympus.audit_log import AuditLog

        old = AuditLog(log_path=str(log))
        for ev in seed:
            old.append(ev)
    app = build_app(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path,
        sync_interval_sec=60, staleness_degraded_sec=600, bootstrap_now=True,
        kb_remote_url="dummy", worktree_root=str(tmp_path / "wts"),
        pending_root=str(tmp_path / "pending"), push_queue_root=str(tmp_path / "pq"),
        audit_log_path=str(log),
        auth_principals=[
            {"name": "alice", "token": "ta",
             "capabilities": ["read", "propose", "auto_commit", "resolve", "bootstrap"]},
        ],
    )
    return app.http_app(), log


@pytest.fixture
def principal_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    return _make_principal_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch)


@pytest.fixture
def legacy_principal_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    # Hash chained lines written before the log recorded a principal.
    seed = [
        {"ts": 1.0, "event_type": "propose_memory", "status": "committed",
         "agent_identity": "legacy-agent"},
        {"ts": 2.0, "event_type": "resolve", "status": "committed",
         "agent_identity": "legacy-agent"},
    ]
    return _make_principal_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch, seed)


@pytest.mark.asyncio
async def test_rest_audit_returns_principal_for_propose_resolve_auto_commit(
    principal_app,
) -> None:
    app, _log = principal_app
    h = {"Authorization": "Bearer ta"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # auto-commit (high confidence) and a propose that parks (low confidence)
        r = await client.post("/api/v1/propose/memory", headers=h,
            json={"text": "auto fact", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.95})
        assert r.status_code in (200, 201, 202), r.text
        r = await client.post("/api/v1/propose/memory", headers=h,
            json={"text": "parked fact", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.1})
        assert r.status_code in (200, 201, 202), r.text
        pending_id = r.json()["pending_id"]
        r = await client.post(f"/api/v1/resolve/{pending_id}", headers=h,
            json={"decision": "approve"})
        assert r.status_code in (200, 201, 202), r.text
        r = await client.post("/api/v1/onboarding/bootstrap", headers=h,
            json={"workspace": "demo", "component": None,
                  "workspace_remote_url": None, "component_remote_url": None,
                  "source_session": "s", "agent_identity": "claude",
                  "confidence": 0.4,
                  "files": [{"target_path": "projects/demo/README.md",
                             "postimage": "---\nid: DEMO-1\ntype: standard\n"
                                          "status: active\ntier: T3\n---\n\nbody\n"}]})
        assert r.status_code < 500, r.text
        events = (await client.get("/api/v1/audit", headers=h)).json()["events"]
        verify = (await client.get("/api/v1/audit/verify", headers=h)).json()

    by_type = {(e["event_type"], e["status"]) for e in events}
    assert ("propose_memory", "committed") in by_type
    assert ("propose_memory", "pending_confirmation") in by_type
    assert any(e["event_type"] == "resolve" for e in events)
    assert any(e["event_type"] == "bootstrap" for e in events), events
    for e in events:
        assert e["principal"] == "alice", e
    assert verify["ok"] is True


@pytest.mark.asyncio
async def test_rest_audit_legacy_line_is_null_and_mixed_log_verifies(
    legacy_principal_app,
) -> None:
    app, log = legacy_principal_app
    h = {"Authorization": "Bearer ta"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post("/api/v1/propose/memory", headers=h,
            json={"text": "new fact", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.95})
        assert r.status_code in (200, 201, 202), r.text
        events = (await client.get("/api/v1/audit", headers=h)).json()["events"]
        verify = (await client.get("/api/v1/audit/verify", headers=h)).json()
    legacy = [e for e in events if e["agent_identity"] == "legacy-agent"]
    assert len(legacy) == 2 and all(e["principal"] is None for e in legacy)
    assert any(e["principal"] == "alice" for e in events)
    lines = log.read_text().splitlines()
    assert '"principal"' not in lines[0] and '"principal"' in lines[-1]
    assert '"hash"' in lines[0]
    assert verify["ok"] is True and verify["first_broken_index"] == -1


@pytest.mark.asyncio
async def test_rest_audit_principal_not_disclosed_without_token(principal_app) -> None:
    app, _log = principal_app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/api/v1/audit")
        assert r.status_code == 401
        assert "principal" not in r.text
        r = await client.get("/api/v1/audit", headers={"Authorization": "Bearer wrong"})
        assert r.status_code == 401


def test_audit_event_without_principal_key_parses_as_null() -> None:
    from data_olympus.models import AuditEvent

    ev = AuditEvent(**{"ts": 1.0, "event_type": "propose_memory", "status": "committed"})
    assert ev.principal is None


def test_audit_log_mixing_old_and_new_lines_verifies_and_parses(tmp_path) -> None:
    from data_olympus.audit_log import AuditLog
    from data_olympus.models import AuditEvent

    al = AuditLog(log_path=str(tmp_path / "events.log"))
    al.append({"ts": 1.0, "event_type": "propose_memory", "status": "committed"})
    al.append({"ts": 2.0, "event_type": "propose_memory", "status": "committed",
               "principal": "alice"})
    al.append({"ts": 3.0, "event_type": "resolve", "status": "committed"})
    assert al.verify() == (True, -1)
    parsed = [AuditEvent(**e) for e in al.iter_filtered()]
    assert sorted(p.principal or "" for p in parsed) == ["", "", "alice"]


@pytest.mark.asyncio
async def test_rest_audit_verify_against_git(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        plain = (await client.get("/api/v1/audit/verify")).json()
        assert set(plain) == {"ok", "first_broken_index"}
        resp = await client.get("/api/v1/audit/verify?against=git")
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True and body["first_broken_index"] == -1
        assert body["git"]["ok"] is True
        assert body["git"]["missing_commits"] == []
        assert (await client.get("/api/v1/audit/verify?against=nope")).status_code == 400


def _kb_git(tmp_kb, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(tmp_kb), *args], check=True, capture_output=True,
        text=True, env={**os.environ},
    ).stdout.strip()


@pytest.fixture
def kb_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    """The built app (not just its ASGI app), over a real git-backed KB."""
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@e.com"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@e.com")):
        monkeypatch.setenv(k, v)
    _kb_git(tmp_kb, "init", "--initial-branch=main")
    _kb_git(tmp_kb, "add", "-A")
    _kb_git(tmp_kb, "commit", "-m", "init")
    return build_app(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path,
        sync_interval_sec=60, staleness_degraded_sec=600, bootstrap_now=True,
        kb_remote_url="dummy", worktree_root=str(tmp_path / "wts"),
        pending_root=str(tmp_path / "pending"),
        push_queue_root=str(tmp_path / "pq"),
        audit_log_path=str(tmp_path / "audit.log"),
        write_block_tiers=[], write_block_paths=[],
    )


_PROPOSE = {"text": "x", "tags": [], "source_session": "s",
            "agent_identity": "claude", "confidence": 0.9}


@pytest.mark.asyncio
async def test_rest_verify_against_git_real_write_then_missing_commit(
        kb_app) -> None:
    transport = httpx.ASGITransport(app=kb_app.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.post("/api/v1/propose/memory",
                                  json=_PROPOSE)).status_code == 201
        ev = (await client.get("/api/v1/audit")).json()["events"][0]
        assert ev["status"] == "committed" and ev["blob_sha"]
        plain_before = (await client.get("/api/v1/audit/verify")).json()
        body = (await client.get("/api/v1/audit/verify?against=git")).json()
        # Matching event: ok, and chain output is the plain output plus "git".
        assert body["git"]["ok"] is True and body["git"]["checked"] == 1
        assert {k: body[k] for k in plain_before} == plain_before
        assert set(plain_before) == {"ok", "first_broken_index"}
        # Rewritten commit: the blob is wrong for the recorded commit.
        state = kb_app._dolympus_state
        state.audit_log.append({
            "ts": 1.0, "event_type": "propose_memory", "status": "committed",
            "target_path": ev["target_path"], "commit_sha": ev["commit_sha"],
            "blob_sha": "0" * 40})
        # Missing commit.
        state.audit_log.append({
            "ts": 2.0, "event_type": "propose_memory", "status": "committed",
            "target_path": ev["target_path"], "commit_sha": "f" * 40,
            "blob_sha": ev["blob_sha"]})
        lines = (await client.get("/api/v1/audit?limit=10")).json()["events"]
        by_sha = {e["commit_sha"]: e["event_id"] for e in lines}
        body = (await client.get("/api/v1/audit/verify?against=git")).json()
    assert body["ok"] is True and body["first_broken_index"] == -1  # chain intact
    git = body["git"]
    assert git["ok"] is False
    assert [m["event_id"] for m in git["missing_commits"]] == [by_sha["f" * 40]]
    assert [(m["event_id"], m["reason"]) for m in git["mismatches"]] == [
        (next(e["event_id"] for e in lines if e["blob_sha"] == "0" * 40),
         "blob_mismatch")]


@pytest.mark.asyncio
async def test_rest_verify_against_git_offset_and_busy(kb_app) -> None:
    transport = httpx.ASGITransport(app=kb_app.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post("/api/v1/propose/memory", json=_PROPOSE)
        body = (await client.get("/api/v1/audit/verify?against=git&offset=1")).json()
        assert body["git"]["checked"] == 0 and body["git"]["unchecked"] == 1
        bad = await client.get("/api/v1/audit/verify?against=git&offset=-1")
        assert bad.status_code == 400
        # Busy: refused before any worker or log read, and the slot stays free.
        log = kb_app._dolympus_state.audit_log
        assert log.try_acquire_git_gate()
        busy = await client.get("/api/v1/audit/verify?against=git")
        assert busy.status_code == 429
        log.release_git_gate()
        ok = await client.get("/api/v1/audit/verify?against=git")
        assert ok.status_code == 200
        assert log.try_acquire_git_gate()  # released after the request
        log.release_git_gate()


@pytest.mark.asyncio
async def test_failed_audit_append_shows_in_kb_health_tool(kb_app) -> None:
    from fastmcp import Client
    log = kb_app._dolympus_state.audit_log

    def boom(_event):
        raise OSError("disk full")
    log.append = boom  # type: ignore[method-assign]
    transport = httpx.ASGITransport(app=kb_app.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post("/api/v1/propose/memory", json=_PROPOSE)
        assert r.status_code == 201  # the write itself is not failed
    assert log.append_failures == 1
    async with Client(kb_app) as client:
        result = await client.call_tool("kb_health", {"verbose": True})
    assert result.data["audit_append_failures"] == 1
