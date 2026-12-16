"""REST tests for /api/v1/audit."""
from __future__ import annotations

import os
import subprocess

import httpx
import pytest

from data_olympus.onboarding import OnboardingStatus
from data_olympus.onboarding_inflight import BootstrapInFlight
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
            {"name": "bob", "token": "tb", "capabilities": ["read", "resolve"]},
        ],
    )
    return app.http_app(), log


@pytest.fixture
def principal_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    return _make_principal_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "code"), [
    ("rejected_empty_bundle", 400),
    ("rejected_already_onboarded", 400),
    ("rejected_already_in_progress", 409),
    ("committed", 201),
    ("pending_confirmation", 202),
])
async def test_bootstrap_attribution(principal_app, tmp_kb, tmp_path, monkeypatch, status, code):
    app, _ = principal_app
    if status == "rejected_already_onboarded":
        monkeypatch.setattr(
            "data_olympus.tools_onboarding.compute_status",
            lambda **_kwargs: OnboardingStatus("onboarded", "demo", None),
        )
    if status == "rejected_already_in_progress":
        guard = BootstrapInFlight(str(tmp_path / "bootstrap-inflight"))
        assert guard.claim("demo", None) is not None

    files = [{"target_path": "projects/demo/README.md",
              "postimage": "---\nid: projects-demo-README\ntype: project\n"
                           "status: draft\ntier: T3\n---\n# Demo\n"}]
    parked = status == "pending_confirmation"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
        headers={"Authorization": "Bearer ta"},
    ) as client:
        response = await client.post("/api/v1/onboarding/bootstrap", json={
            "workspace": "demo", "source_session": "s", "agent_identity": "untrusted",
            "confidence": 0.4 if parked else 0.99,
            "files": [] if status == "rejected_empty_bundle" else files,
        })
        assert response.status_code == code, response.text
        body = response.json()
        assert body["status"] == status
        if parked:
            resolved = await client.post(
                f"/api/v1/resolve/{body['pending_id']}", json={"decision": "approve"},
                headers={"Authorization": "Bearer tb"},
            )
            assert resolved.status_code == 200, resolved.text
            body = resolved.json()
        events = (await client.get("/api/v1/audit")).json()["events"]

    assert [(e["status"], e["principal"]) for e in events if e["event_type"] == "bootstrap"] == [
        (status, "alice"),
    ]
    if parked:
        assert [e["principal"] for e in events if e["event_type"] == "resolve"] == ["bob"]
    if code >= 400:
        assert body["commit_sha"] is None and body["pending_id"] is None
        return
    trailer = subprocess.check_output(
        ["git", "-C", str(tmp_kb), "show", "-s",
         "--format=%(trailers:key=KB-Principal,valueonly)", body["commit_sha"]], text=True,
    )
    assert trailer.strip().splitlines() == ["bob" if parked else "alice"]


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
