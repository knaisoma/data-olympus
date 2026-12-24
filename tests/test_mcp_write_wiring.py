"""MCP-surface wiring parity with REST (0.3.0 epic #72 scope item 9):

(a) the MCP kb_resolve_pending tool applies the KB_MAX_POSTIMAGE_BYTES edited_text
    cap (REST already did; MCP did not);
(b) the MCP consult / gate-check / cleanup-plan tools apply the shared rate
    limiter (REST already did; MCP did not).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest
from fastmcp import Client

from data_olympus.server import build_app

if TYPE_CHECKING:
    from pathlib import Path


def _app_with_pipeline(tmp_git_kb: Path, tmp_path: Path, **overrides):
    """Build an app with the write pipeline enabled (kb_remote_url set) so the
    rate limiter and write tools are wired. The remote is the KB repo itself; the
    tests here never push, only exercise the reject-before-commit paths."""
    return build_app(
        kb_main_path=tmp_git_kb,
        kb_index_path=tmp_path / "idx.db",
        sync_interval_sec=60, staleness_degraded_sec=600, bootstrap_now=True,
        kb_remote_url=str(tmp_git_kb),
        worktree_root=str(tmp_path / "wts"),
        pending_root=str(tmp_path / "pending"),
        push_queue_root=str(tmp_path / "pushq"),
        audit_log_path=str(tmp_path / "audit.log"),
        **overrides,
    )


@pytest.mark.asyncio
async def test_mcp_resolve_edited_text_cap_enforced(
    tmp_git_kb: Path, tmp_path: Path,
) -> None:
    """item 9(a): a low-confidence memory parked as pending, then resolved via the
    MCP tool with an oversize edited_text, is rejected with the same distinct
    status the REST path returns."""
    app = _app_with_pipeline(tmp_git_kb, tmp_path, max_postimage_bytes=100)
    async with Client(app) as client:
        park = await client.call_tool("kb_propose_memory", {
            "text": "small note", "tags": [], "source_session": "s",
            "agent_identity": "claude", "confidence": 0.3,
        })
        data = park.data if hasattr(park, "data") else None
        pid = (data or {}).get("pending_id") if isinstance(data, dict) else None
        if pid is None:
            # Fallback: parse from the serialized result.
            import re
            m = re.search(r'"pending_id"\s*:\s*"([0-9a-f]{32})"', str(park))
            assert m, f"no pending_id in {park}"
            pid = m.group(1)
        res = await client.call_tool("kb_resolve_pending", {
            "pending_id": pid, "decision": "approve",
            "edited_text": "X" * 5000,
        })
        assert "rejected_edited_text_too_large" in str(res)


@pytest.mark.asyncio
async def test_mcp_consult_rate_limited(tmp_git_kb: Path, tmp_path: Path) -> None:
    """item 9(b): the MCP kb_consult tool honors the shared limiter. With the
    per-hour quota set to 0, the first consult is rejected_rate_limited."""
    app = _app_with_pipeline(tmp_git_kb, tmp_path, rate_limit_per_hour=0)
    async with Client(app) as client:
        res = await client.call_tool("kb_consult", {
            "workspace": "example-project", "intent": "add a feature",
            "source_session": "s", "agent_identity": "claude",
        })
        assert "rejected_rate_limited" in str(res)


@pytest.mark.asyncio
async def test_search_diagnostics_and_consult_receipt_wire_parity(
    tmp_git_kb: Path, tmp_path: Path,
) -> None:
    app = _app_with_pipeline(tmp_git_kb, tmp_path)
    async with Client(app) as client:
        consult = await client.call_tool("kb_consult", {
            "workspace": "example-project", "intent": "schema convention for worktree",
            "source_session": "s", "agent_identity": "claude",
        })
        mcp_audit = (await client.call_tool("kb_audit", {})).data
        mcp_search = (await client.call_tool("kb_search", {
            "query": "worktree", "in_force": True,
        })).data
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app.http_app()), base_url="http://test",
        ) as rest:
            response = await rest.get("/api/v1/audit")
            assert response.status_code == 200
            assert response.json() == mcp_audit
            response = await rest.get(
                "/api/v1/search", params={"q": "worktree", "in_force": "true"},
            )
            assert response.status_code == 200
            assert response.json() == mcp_search

    event = next(e for e in mcp_audit["events"] if e["event_type"] == "consult")
    rule_ids = [rule["id"] for rule in consult.data["rules"]]
    assert rule_ids
    assert event["rule_ids"] == rule_ids
    assert event["kb_commit"] == mcp_search["source_commit"]
    assert [revision["id"] for revision in event["rule_revisions"]] == rule_ids
    assert mcp_search["in_force_exclusions"] == {
        "inbox": 0, "status_class": 0, "validity_window": 0, "supersession_graph": 0,
    }


@pytest.mark.asyncio
async def test_mcp_gate_check_not_rate_limited_by_default(
    tmp_git_kb: Path, tmp_path: Path,
) -> None:
    """kb_gate_check must NOT share the write/consult limiter: it is the hook's
    per-tool-action probe. Even with the write quota exhausted (rate_limit=0) and
    no gate ceiling configured, gate_check is unthrottled."""
    app = _app_with_pipeline(tmp_git_kb, tmp_path, rate_limit_per_hour=0)
    async with Client(app) as client:
        for _ in range(3):
            res = await client.call_tool("kb_gate_check", {
                "workspace": "example-project", "session_id": "s",
                "tool_name": "Edit",
            })
            assert "rejected_rate_limited" not in str(res)


@pytest.mark.asyncio
async def test_mcp_gate_check_rate_limited_when_ceiling_set(
    tmp_git_kb: Path, tmp_path: Path,
) -> None:
    """With an explicit KB_GATE_CHECK_RATE_LIMIT_PER_HOUR backstop, gate_check
    throttles at that ceiling (here 1/hour), independent of the write limiter."""
    app = _app_with_pipeline(
        tmp_git_kb, tmp_path, rate_limit_per_hour=1000,
        gate_check_rate_limit_per_hour=1,
    )
    async with Client(app) as client:
        first = await client.call_tool("kb_gate_check", {
            "workspace": "example-project", "session_id": "s", "tool_name": "Edit",
        })
        second = await client.call_tool("kb_gate_check", {
            "workspace": "example-project", "session_id": "s", "tool_name": "Edit",
        })
        assert "rejected_rate_limited" not in str(first)
        assert "rejected_rate_limited" in str(second)


@pytest.mark.asyncio
async def test_mcp_cleanup_plan_rate_limited(tmp_git_kb: Path, tmp_path: Path) -> None:
    """Codex Nit 1: the MCP kb_cleanup_plan tool honors the shared limiter too."""
    app = _app_with_pipeline(tmp_git_kb, tmp_path, rate_limit_per_hour=0)
    async with Client(app) as client:
        res = await client.call_tool("kb_cleanup_plan", {
            "workspace": "example-project",
            "local_files": [{"path": "README.md", "content": "hi"}],
        })
        assert "rejected_rate_limited" in str(res)


@pytest.mark.asyncio
async def test_mcp_kb_session_recap_counts_writes(
    tmp_git_kb: Path, tmp_path: Path, monkeypatch,
) -> None:
    """issue #112: kb_session_recap is registered and reflects the audit log
    for the given source_session."""
    # Unlike the other tests in this file (which park at low confidence and
    # never commit), the confidence-0.9 propose below runs a real `git commit`
    # inside the session worktree, which needs an author identity. CI runners
    # have no global git user.name/user.email (the conftest GIT_CONFIG_GLOBAL
    # pin carries only init.defaultBranch), so set the env-var identity the
    # other committing tests use.
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@e.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@e.com")
    app = _app_with_pipeline(tmp_git_kb, tmp_path)
    async with Client(app) as client:
        await client.call_tool("kb_propose_memory", {
            "text": "recap note", "tags": [], "source_session": "recap-mcp",
            "agent_identity": "claude", "confidence": 0.9,
        })
        res = await client.call_tool("kb_session_recap", {
            "source_session": "recap-mcp",
        })
        data = res.data if hasattr(res, "data") else res
        assert isinstance(data, dict)
        assert data["source_session"] == "recap-mcp"
        assert data["committed"] == 1


@pytest.mark.asyncio
async def test_mcp_propose_edit_rejects_blob_sha_as_file_hash(
    tmp_git_kb: Path, tmp_path: Path,
) -> None:
    """#263 over MCP: a git blob id in target_file_hash is refused before
    anything is parked, with the field named and the value not echoed."""
    app = _app_with_pipeline(tmp_git_kb, tmp_path)
    blob_like = "a" * 40
    async with Client(app) as client:
        res = await client.call_tool("kb_propose_edit", {
            "target_path": "universal/foundation/STD-U-001.md",
            "postimage": "x\n", "base_commit": "HEAD",
            "base_blob_sha": None, "target_file_hash": blob_like,
            "reason": "test", "source_session": "s",
            "agent_identity": "claude", "confidence": 0.5,
        })
    rendered = str(res.data if getattr(res, "data", None) is not None else res)
    assert "rejected_invalid_base" in rendered
    assert "target_file_hash" in rendered
    assert blob_like not in rendered


@pytest.mark.asyncio
async def test_mcp_propose_edit_returns_the_unresolved_target_code(
    tmp_git_kb: Path, tmp_path: Path,
) -> None:
    """#259 over MCP: the commit-path rejection carries the prefixed code."""
    app = _app_with_pipeline(tmp_git_kb, tmp_path)
    async with Client(app) as client:
        res = await client.call_tool("kb_propose_edit", {
            "target_path": "projects/example-project/new-decision.md",
            "postimage": "---\nid: EXAMPLE-NEW\ntype: decision\nstatus: draft\ntier: T3\n"
                         "supersedes: GHOST-TARGET\n---\n# New\n",
            "base_commit": "HEAD", "base_blob_sha": None, "target_file_hash": None,
            "reason": "test", "source_session": "s",
            "agent_identity": "claude", "confidence": 0.95,
        })
    rendered = str(res.data if getattr(res, "data", None) is not None else res)
    assert "rejected_invalid_document" in rendered
    assert "unresolved_supersedes_target: " in rendered


@pytest.mark.asyncio
async def test_mcp_pending_and_audit_tools_answer_without_a_remote(
    tmp_git_kb: Path, tmp_path: Path,
) -> None:
    """Issue #312: without KB_REMOTE_URL (and not a read-only replica) the write
    objects are absent. The MCP pending and audit tools must then return the
    same outcomes as their REST equivalents (an empty list, not_found, no
    events) instead of failing on an assertion with an empty tool error."""
    app = build_app(
        kb_main_path=tmp_git_kb, kb_index_path=tmp_path / "idx.db",
        sync_interval_sec=60, staleness_degraded_sec=600, bootstrap_now=True,
        kb_remote_url=None,
        worktree_root=str(tmp_path / "wts"),
        pending_root=str(tmp_path / "pending"),
        push_queue_root=str(tmp_path / "pushq"),
    )
    async with Client(app) as client:
        listed = await client.call_tool("kb_list_pending", {}, raise_on_error=False)
        got = await client.call_tool(
            "kb_get_pending", {"pending_id": "abc"}, raise_on_error=False)
        audited = await client.call_tool("kb_audit", {}, raise_on_error=False)
    assert not listed.is_error, listed.content
    assert listed.structured_content["pending"] == []
    assert not got.is_error, got.content
    assert got.structured_content["status"] == "not_found"
    assert got.structured_content["pending_id"] == "abc"
    assert not audited.is_error, audited.content
    assert audited.structured_content["events"] == []
    assert audited.structured_content["returned"] == 0
    assert audited.structured_content["limit_hit"] is False


_CAPTURE = {
    "capture_source": "codex.transcript",
    "capture_event_id": "evt-77",
    "source_event_hash": "sha256:" + "9" * 64,
    "transformation": "automem.distill/1.4.2",
    "raw_retention": "redacted",
}


@pytest.mark.asyncio
async def test_mcp_propose_memory_accepts_and_forwards_capture(
    tmp_git_kb: Path, tmp_path: Path,
) -> None:
    """Issue #141, acceptance check 11: the MCP tool exposes ``capture``,
    forwards it to the pipeline, and the listing and readback carry it. The
    tool schema rejects an unknown argument, so a successful call with
    ``capture`` is itself the proof that the parameter is exposed."""
    app = _app_with_pipeline(tmp_git_kb, tmp_path)
    async with Client(app) as client:
        park = await client.call_tool("kb_propose_memory", {
            "text": "captured note", "tags": [], "source_session": "s",
            "agent_identity": "claude", "confidence": 0.3, "capture": _CAPTURE,
        })
        assert park.data["status"] == "pending_confirmation", park.data
        listing = await client.call_tool("kb_list_pending", {})
        detail = await client.call_tool("kb_get_pending", {
            "pending_id": park.data["pending_id"],
        })
        recap = await client.call_tool("kb_session_recap", {"source_session": "s"})
        bad = await client.call_tool("kb_propose_memory", {
            "text": "captured note", "tags": [], "source_session": "s",
            "agent_identity": "claude", "confidence": 0.3,
            "capture": {**_CAPTURE, "raw_retention": "forever"},
        })

    [entry] = listing.data["pending"]
    assert entry["capture"]["capture_event_id"] == "evt-77"
    assert detail.data["capture"]["capture_event_id"] == "evt-77"
    assert recap.data["capture_derived"] == 1
    assert bad.data["status"] == "rejected_invalid_capture"
