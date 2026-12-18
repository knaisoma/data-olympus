"""REST tests for write endpoints."""
from __future__ import annotations

import os
import subprocess

import httpx
import pytest

from data_olympus.server import build_app


@pytest.fixture
def http_app(tmp_kb, tmp_index_path, tmp_path):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.com"}
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=tmp_kb, check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "commit", "-m", "init"], check=True, env=env)

    app = build_app(
        kb_main_path=tmp_kb,
        kb_index_path=tmp_index_path,
        sync_interval_sec=60,
        staleness_degraded_sec=600,
        bootstrap_now=True,
        kb_remote_url="dummy",  # enables write-side wiring
        worktree_root=str(tmp_path / "wts"),
        pending_root=str(tmp_path / "pending"),
        push_queue_root=str(tmp_path / "pq"),
        write_block_tiers=[],
        write_block_paths=[],
    )
    return app.http_app()


@pytest.fixture(autouse=True)
def _git_env(monkeypatch):
    """Ensure git commits inside write fns have author info."""
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@e.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@e.com")


@pytest.mark.asyncio
async def test_rest_propose_memory_high_conf_returns_201(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/memory",
            json={"text": "test", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.9},
        )
    assert resp.status_code in (200, 201)
    body = resp.json()
    assert body["status"] == "committed"


@pytest.mark.asyncio
async def test_rest_propose_edit_rejects_traversal(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/edit",
            json={
                "target_path": "projects/foo/../memory/x.md",
                "postimage": "x", "base_commit": "HEAD",
                "base_blob_sha": None, "target_file_hash": None,
                "reason": "test", "source_session": "s",
                "agent_identity": "claude", "confidence": 0.9,
            },
        )
    body = resp.json()
    assert body["status"] == "rejected_path_not_indexable"


@pytest.mark.asyncio
async def test_rest_propose_edit_missing_base_commit_returns_400(http_app) -> None:
    """A missing required field must yield a clean 400, never a 500/KeyError.

    Regression: the handler accessed body["base_commit"] directly, so a body
    without it raised KeyError -> HTTP 500 with a plain-text "Internal Server
    Error" that the kb CLI then fed to jq, aborting with a parse error.
    """
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/edit",
            json={
                "target_path": "universal/foundation/STD-U-001.md",
                "postimage": "x",
                # base_commit intentionally omitted
                "reason": "test", "source_session": "s",
                "agent_identity": "claude", "confidence": 0.9,
            },
        )
    assert resp.status_code == 400
    body = resp.json()
    assert "base_commit" in f"{body.get('error', '')} {body.get('message', '')}"


@pytest.mark.asyncio
async def test_rest_propose_edit_null_base_commit_returns_400(http_app) -> None:
    """An explicit JSON null for a required field is treated as missing -> 400,
    not passed through as None (which would crash deeper in the write path)."""
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/edit",
            json={"target_path": "universal/foundation/STD-U-001.md",
                  "postimage": "x", "base_commit": None,
                  "reason": "t", "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.9},
        )
    assert resp.status_code == 400
    body = resp.json()
    assert "base_commit" in f"{body.get('error', '')} {body.get('message', '')}"


@pytest.mark.asyncio
async def test_rest_propose_edit_non_numeric_confidence_returns_400(http_app) -> None:
    """A non-numeric confidence yields a clean 400, not a 500 from float()."""
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/edit",
            json={"target_path": "universal/foundation/STD-U-001.md",
                  "postimage": "x", "base_commit": "HEAD",
                  "reason": "t", "source_session": "s",
                  "agent_identity": "claude", "confidence": "high"},
        )
    assert resp.status_code == 400
    body = resp.json()
    assert "confidence" in f"{body.get('error', '')} {body.get('message', '')}"


@pytest.mark.asyncio
async def test_rest_propose_memory_missing_text_returns_400(http_app) -> None:
    """propose/memory must also 400 (not 500) on a missing required field."""
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/memory",
            json={"tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.9},
        )
    assert resp.status_code == 400
    body = resp.json()
    assert "text" in f"{body.get('error', '')} {body.get('message', '')}"


@pytest.fixture
def readonly_app(tmp_kb, tmp_index_path, tmp_path):
    """App with no remote -> write pipeline disabled (read-only mode)."""
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.com"}
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=tmp_kb, check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "commit", "-m", "init"], check=True, env=env)
    app = build_app(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path,
        sync_interval_sec=60, staleness_degraded_sec=600, bootstrap_now=True,
        kb_remote_url="",  # read-only: no write pipeline
        worktree_root=str(tmp_path / "wts"),
        pending_root=str(tmp_path / "pending"), push_queue_root=str(tmp_path / "pq"),
    )
    return app.http_app()


@pytest.mark.asyncio
async def test_readonly_propose_memory_returns_503(readonly_app) -> None:
    """A read-only deployment must return a structured 503, not an opaque 500."""
    transport = httpx.ASGITransport(app=readonly_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/memory",
            json={"text": "x", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.9},
        )
    assert resp.status_code == 503
    assert resp.json()["error"] == "write_pipeline_disabled"


@pytest.mark.asyncio
async def test_readonly_resolve_returns_503(readonly_app) -> None:
    transport = httpx.ASGITransport(app=readonly_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/resolve/some-id", json={"decision": "approve"})
    assert resp.status_code == 503
    assert resp.json()["error"] == "write_pipeline_disabled"


@pytest.mark.asyncio
async def test_resolve_missing_decision_returns_400(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/resolve/some-id", json={})
    assert resp.status_code == 400
    assert "decision" in f"{resp.json()}"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["false", "true", 1, 0, None, [], {}])
async def test_resolve_requires_boolean_override(http_app, value) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/resolve/some-id", json={
            "decision": "approve", "override_secret_scan": value,
        })
    assert resp.status_code == 400
    assert resp.json() == {"error": "invalid_override_secret_scan"}


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [False, True])
async def test_resolve_accepts_boolean_override(http_app, value: bool) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/resolve/unknown-id", json={
            "decision": "approve", "override_secret_scan": value,
        })
    assert resp.status_code == 404
    assert resp.json()["error"] == "not_found"


@pytest.mark.asyncio
async def test_consult_missing_source_session_returns_400(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/consult", json={"workspace": "ws"})
    assert resp.status_code == 400
    assert "source_session" in f"{resp.json()}"


@pytest.mark.asyncio
async def test_gate_check_missing_session_id_returns_400(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/gate/check", json={"workspace": "ws"})
    assert resp.status_code == 400
    assert "session_id" in f"{resp.json()}"


@pytest.mark.asyncio
async def test_rest_list_pending_returns_entries(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Create one pending.
        await client.post(
            "/api/v1/propose/memory",
            json={"text": "x", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.3},
        )
        resp = await client.get("/api/v1/pending")
    body = resp.json()
    assert len(body["pending"]) == 1


@pytest.mark.asyncio
async def test_rest_pending_readback_does_not_leak_into_listing(http_app) -> None:
    """The listing stays metadata-only. Only the scoped detail route returns
    content, so an ordinary observability call cannot sweep up every draft."""
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post(
            "/api/v1/propose/memory",
            json={"text": "another unapproved draft", "tags": [],
                  "source_session": "session-A", "agent_identity": "claude",
                  "confidence": 0.4},
        )
        listing = await client.get("/api/v1/pending")

    assert listing.status_code == 200
    assert "another unapproved draft" not in listing.text


@pytest.mark.asyncio
async def test_rest_pending_readback_is_open_when_auth_is_unconfigured(http_app) -> None:
    """With no principals configured every caller can already resolve any entry,
    and so can already see its content by approving it. Gating the readback more
    tightly than resolve would protect nothing, so it matches the posture of
    every other write surface here. The session scoping is enforced where it
    means something: see tests/test_rest_principals.py."""
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        parked = await client.post(
            "/api/v1/propose/memory",
            json={"text": "a draft nobody approved", "tags": [],
                  "source_session": "session-A", "agent_identity": "claude",
                  "confidence": 0.4},
        )
        pending_id = parked.json()["pending_id"]
        resp = await client.get(f"/api/v1/pending/{pending_id}")

    assert resp.status_code == 200
    assert resp.json()["in_force"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value"), [
    ("base_blob_sha", "a" * 64),
    ("target_file_hash", "a" * 40),
    ("target_file_hash", 12345),
    ("base_blob_sha", ["a" * 40]),
])
async def test_rest_propose_edit_rejects_malformed_base_markers(http_app, field, value) -> None:
    """#263 over REST: a malformed marker is refused with 400, the field named
    and the submitted value never echoed."""
    transport = httpx.ASGITransport(app=http_app)
    payload = {
        "target_path": "universal/foundation/STD-U-001.md",
        "postimage": "x", "base_commit": "HEAD",
        "base_blob_sha": None, "target_file_hash": None,
        "reason": "test", "source_session": "s",
        "agent_identity": "claude", "confidence": 0.5,
    }
    payload[field] = value
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/propose/edit", json=payload)
    body = resp.json()
    assert resp.status_code == 400
    assert body["status"] == "rejected_invalid_base"
    assert field in body["reason"]
    assert str(value) not in body["reason"]


@pytest.mark.asyncio
async def test_rest_propose_edit_returns_the_unresolved_target_code(http_app) -> None:
    """#259 over REST: the commit-path rejection carries the prefixed code."""
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/edit",
            json={
                "target_path": "projects/example-project/new-decision.md",
                "postimage": "---\nid: EXAMPLE-NEW\ntype: decision\nstatus: draft\ntier: T3\n"
                             "supersedes: GHOST-TARGET\n---\n# New\n",
                "base_commit": "HEAD", "base_blob_sha": None, "target_file_hash": None,
                "reason": "test", "source_session": "s",
                "agent_identity": "claude", "confidence": 0.95,
            },
        )
    body = resp.json()
    assert body["status"] == "rejected_invalid_document", body
    assert body["reason"].startswith("unresolved_supersedes_target: ")


# ---- issue #141: capture provenance envelope ----

_CAPTURE = {
    "capture_source": "claude_code.hook",
    "capture_event_id": "evt-0001",
    "source_event_hash": "sha256:" + "f" * 64,
    "transformation": "automem.distill/1.4.2",
    "raw_retention": "discarded",
}


@pytest.mark.asyncio
async def test_rest_propose_memory_passes_capture_through(http_app) -> None:
    """Acceptance checks 4 and 10: the REST memory route forwards capture, the
    listing (kb_list_pending_fn's projection) carries it, and the detail route
    returns it on ok."""
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        parked = await client.post(
            "/api/v1/propose/memory",
            json={"text": "captured", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.3,
                  "capture": _CAPTURE},
        )
        assert parked.status_code == 202, parked.json()
        pid = parked.json()["pending_id"]
        listing = await client.get("/api/v1/pending")
        detail = await client.get(f"/api/v1/pending/{pid}")

    import hashlib
    expected = {**_CAPTURE, "capture_session": None, "classification": None,
                "derived_memory_hash": "sha256:" + hashlib.sha256(b"captured").hexdigest()}
    [entry] = listing.json()["pending"]
    assert entry["capture"] == expected
    assert detail.status_code == 200
    assert detail.json()["capture"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("capture", [
    {}, [], "x", {**_CAPTURE, "raw_retention": "forever"},
    {**_CAPTURE, "unexpected": "y"},
])
async def test_rest_propose_memory_invalid_capture_is_400(http_app, capture) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/memory",
            json={"text": "captured", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.9,
                  "capture": capture},
        )
        listing = await client.get("/api/v1/pending")
    assert resp.status_code == 400
    assert resp.json()["status"] == "rejected_invalid_capture"
    assert listing.json()["pending"] == []


@pytest.mark.asyncio
async def test_rest_propose_memory_without_capture_lists_capture_null(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post(
            "/api/v1/propose/memory",
            json={"text": "plain", "tags": [], "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.3},
        )
        listing = await client.get("/api/v1/pending")
    [entry] = listing.json()["pending"]
    assert entry["capture"] is None


@pytest.mark.asyncio
async def test_rest_propose_edit_refuses_capture(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/propose/edit",
            json={"target_path": "universal/foundation/x.md",
                  "postimage": "---\nstatus: draft\n---\nbody\n",
                  "base_commit": "HEAD", "source_session": "s",
                  "agent_identity": "claude", "confidence": 0.3,
                  "capture": _CAPTURE},
        )
    assert resp.status_code == 400
    assert resp.json() == {
        "status": "rejected_invalid_capture",
        "reason": "capture is not supported for edit proposals",
    }
