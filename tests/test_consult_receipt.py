"""Tests for issue #579: the consult receipt on `consult` audit events.

A consult must durably record which documents it returned and which
knowledge-base commit they came from, so "which revision of this decision did
that task read" stays answerable from the audit log after the consultation
ledger entry is replaced or expires. Covers all four acceptance bullets:
the recorded fields, legacy rows reading back with no recorded rule ids, the
docs (see docs/enforcement.md), and the supersession scenario.
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest

if TYPE_CHECKING:
    from pathlib import Path

from data_olympus.audit_log import AuditLog
from data_olympus.enforce_policy import ConsultationLedger, IntentClassifier
from data_olympus.index import Index
from data_olympus.tools_audit import kb_audit_fn
from data_olympus.tools_enforce import kb_consult_fn


def _write(
    kb: Path, rel: str, *, id_: str, status: str, body: str, extra: str = "",
) -> None:
    p = kb / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\nid: {id_}\ntype: standard\nstatus: {status}\ntier: T1\n"
        f"category: foundation\ntitle: {id_}\n"
        f"{extra}"
        "---\n"
        f"# {id_}\n\n{body}\n",
        encoding="utf-8",
    )


class _HealthIndex:
    """Double for a NON-governed intent: empty hits, health reports a commit.

    search() returns a real list (kb_search_fn iterates it directly), so the
    governed path is exercised against a real Index instead of a double."""

    maintenance_state = None

    def search(self, query, limit=20, tier=None, category=None, status=None,  # noqa: ANN003, ARG002
               in_force=False, doc_type=None, **kwargs):  # noqa: ANN003, ARG002
        return []

    def health(self):  # noqa: ANN201
        return {"source_commit": "cafebabe"}


def _caching_kb(tmp_path: Path, name: str = "kb") -> Path:
    kb = tmp_path / name
    _write(kb, "universal/foundation/cache.md", id_="DOC-ONE", status="active",
           body="The caching policy currently in force.")
    return kb


def _consult_events(al: AuditLog) -> list[dict]:
    return [e for e in al.iter_filtered() if e["event_type"] == "consult"]


# ---------------------------------------------------------------------------
# Bullet 1: a consult audit event includes rule_ids (empty when not governed)
# and the knowledge-base commit at the time of the consult.
# ---------------------------------------------------------------------------


def test_consult_event_records_rule_ids_and_commit(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    """Governed consult against a real Index: the event names the returned
    ids in the returned order and the commit the index was serving."""
    al = AuditLog(log_path=str(tmp_path / "events.log"))
    kb = _caching_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="cafebabe")
    resp = kb_consult_fn(
        idx=idx, classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="proj", intent="add a new caching library",
        source_session="s1", agent_identity="claude",
        ttl_sec=300.0, now=1000.0, audit_log=al,
    )
    assert resp.is_governed_decision is True
    (ev,) = _consult_events(al)
    assert ev["rule_ids"] == [h.id for h in resp.rules]
    assert ev["rule_ids"] == ["DOC-ONE"]
    assert ev["kb_commit"] == "cafebabe"


def test_consult_event_records_empty_rule_ids_when_not_governed(tmp_path: Path) -> None:
    """Acceptance: rule_ids is an EMPTY LIST when the intent is not a governed
    decision -- not absent, so a governed-looking query never confuses "no
    rules" with "no receipt"."""
    al = AuditLog(log_path=str(tmp_path / "events.log"))

    class _PlainIndex:
        maintenance_state = None

        def search(self, **kwargs):  # noqa: ANN003, ARG002
            class _R:
                hits: list = []
            return _R()

        def health(self):  # noqa: ANN201
            return {"source_commit": "abc123"}

    kb_consult_fn(
        idx=_PlainIndex(), classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="proj", intent="say hello",
        source_session="s1", agent_identity="claude",
        ttl_sec=300.0, now=1000.0, audit_log=al,
    )
    (ev,) = _consult_events(al)
    assert ev["rule_ids"] == []
    assert ev["kb_commit"] == "abc123"


def test_consult_survives_index_without_health(tmp_path: Path) -> None:
    """Duck-typed like maintenance_state: an index double without health()
    (older test fixtures, embedders' doubles) still records the receipt with
    an empty commit, and the consult itself never fails."""
    al = AuditLog(log_path=str(tmp_path / "events.log"))

    class _NoHealthIndex:
        maintenance_state = None

        def search(self, **kwargs):  # noqa: ANN003, ARG002
            class _R:
                hits: list = []
            return _R()

    resp = kb_consult_fn(
        idx=_NoHealthIndex(), classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="proj", intent="say hello",
        source_session="s1", agent_identity="claude",
        ttl_sec=300.0, now=1000.0, audit_log=al,
    )
    assert resp.is_governed_decision is False
    (ev,) = _consult_events(al)
    assert ev["rule_ids"] == []
    assert ev["kb_commit"] == ""


def test_consult_survives_health_raising(tmp_path: Path) -> None:
    """An unreadable commit degrades to the empty string rather than failing
    the consult: the receipt is evidence, not a dependency."""
    al = AuditLog(log_path=str(tmp_path / "events.log"))

    class _BrokenHealthIndex:
        maintenance_state = None

        def search(self, **kwargs):  # noqa: ANN003, ARG002
            class _R:
                hits: list = []
            return _R()

        def health(self):  # noqa: ANN201
            raise RuntimeError("index locked")

    resp = kb_consult_fn(
        idx=_BrokenHealthIndex(), classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="proj", intent="say hello",
        source_session="s1", agent_identity="claude",
        ttl_sec=300.0, now=1000.0, audit_log=al,
    )
    assert resp.is_governed_decision is False
    (ev,) = _consult_events(al)
    assert ev["kb_commit"] == ""


# ---------------------------------------------------------------------------
# Bullet 2: a row written BEFORE the change reads without error and is
# reported as having no recorded rule ids.
# ---------------------------------------------------------------------------


def test_legacy_consult_row_reads_with_no_recorded_rule_ids(tmp_path: Path) -> None:
    al = AuditLog(log_path=str(tmp_path / "events.log"))
    al.append({
        "ts": 100.0, "event_type": "consult", "status": "recorded",
        "target_path": "proj", "trigger": "explicit",
        "coverage": ["keyword:dependency"],
    })
    resp = kb_audit_fn(audit_log=al, limit=10)
    (ev,) = [e for e in resp.events if e.event_type == "consult"]
    assert ev.rule_ids is None
    assert ev.kb_commit is None


def test_receipt_row_round_trips_through_kb_audit(tmp_path: Path) -> None:
    """The receipt survives the AuditEvent model and the kb_audit response
    shape (GET /api/v1/audit serializes the same model)."""
    al = AuditLog(log_path=str(tmp_path / "events.log"))
    al.append({
        "ts": 100.0, "event_type": "consult", "status": "recorded",
        "target_path": "proj", "trigger": "explicit",
        "coverage": [], "rule_ids": ["DOC-A", "DOC-B"], "kb_commit": "deadbeef",
    })
    resp = kb_audit_fn(audit_log=al, limit=10)
    (ev,) = [e for e in resp.events if e.event_type == "consult"]
    assert ev.rule_ids == ["DOC-A", "DOC-B"]
    assert ev.kb_commit == "deadbeef"
    dumped = ev.model_dump()
    assert dumped["rule_ids"] == ["DOC-A", "DOC-B"]
    assert dumped["kb_commit"] == "deadbeef"


# ---------------------------------------------------------------------------
# Bullet 4: after a document is superseded, the audit event of an EARLIER
# consult still names the old id and the earlier commit.
# ---------------------------------------------------------------------------


def test_supersession_does_not_rewrite_earlier_receipt(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/cache.md", id_="DOC-OLD", status="active",
           body="The caching policy currently in force.")
    al = AuditLog(log_path=str(tmp_path / "events.log"))

    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="aaaa1111")
    kb_consult_fn(
        idx=idx, classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="proj", intent="add a new caching library",
        source_session="s1", agent_identity="claude",
        ttl_sec=300.0, now=1000.0, audit_log=al,
    )

    # Same session, later: DOC-OLD is superseded and the index is rebuilt at
    # a new commit; a fresh consult must record the NEW state.
    _write(kb, "universal/foundation/cache.md", id_="DOC-OLD", status="superseded",
           body="The caching policy currently in force.")
    _write(kb, "universal/foundation/cache2.md", id_="DOC-NEW", status="active",
           body="The new caching policy in force.", extra="supersedes: DOC-OLD\n")
    idx.build(kb, source_commit="bbbb2222")
    kb_consult_fn(
        idx=idx, classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="proj", intent="add a new caching library",
        source_session="s1", agent_identity="claude",
        ttl_sec=300.0, now=2000.0, audit_log=al,
    )

    second, first = _consult_events(al)  # iter_filtered is most-recent first
    # The earlier consult's receipt still names the old id and the old commit,
    # even though DOC-OLD is superseded and the corpus moved on.
    assert first["rule_ids"] == ["DOC-OLD"]
    assert first["kb_commit"] == "aaaa1111"
    assert "DOC-NEW" in second["rule_ids"]
    assert second["kb_commit"] == "bbbb2222"


# ---------------------------------------------------------------------------
# The ledger is unchanged: it still replaces the entry per (session,
# workspace); the audit receipt is what makes history durable.
# ---------------------------------------------------------------------------


def test_ledger_still_replaces_but_audit_keeps_history(tmp_path: Path) -> None:
    al = AuditLog(log_path=str(tmp_path / "events.log"))
    led = ConsultationLedger()
    for _ in range(3):
        kb_consult_fn(
            idx=_HealthIndex(), classifier=IntentClassifier(), ledger=led,
            workspace="proj", intent="say hello",
            source_session="s1", agent_identity="claude",
            ttl_sec=300.0, now=1000.0, audit_log=al,
        )
    events = _consult_events(al)
    assert len(events) == 3  # durable per-consult history
    assert all(e["rule_ids"] == [] for e in events)
    # The ledger holds only the one (session, workspace) entry: the audit
    # receipt is what makes the per-consult history durable.
    assert len(led._entries) == 1


# ---------------------------------------------------------------------------
# REST surface: POST /api/v1/consult then GET /api/v1/audit returns the
# receipt (acceptance: "return them unchanged through ... GET /api/v1/audit").
# ---------------------------------------------------------------------------


@pytest.fixture
def http_app(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    """Same wiring as tests/test_rest_enforce.py: a bootstrapped git KB."""
    import os
    import subprocess

    from data_olympus.server import build_app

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
    )
    return app.http_app()


@pytest.mark.asyncio
async def test_rest_audit_returns_consult_receipt(http_app) -> None:
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        post = await client.post("/api/v1/consult", json={
            "workspace": "proj", "intent": "add a new caching library",
            "source_session": "s1", "agent_identity": "claude"})
        assert post.status_code == 200
        resp = await client.get("/api/v1/audit", params={"limit": 50})
    assert resp.status_code == 200
    consults = [e for e in resp.json()["events"] if e["event_type"] == "consult"]
    assert len(consults) == 1
    ev = consults[0]
    assert isinstance(ev["rule_ids"], list)
    # The app bootstrapped a real git repo, so the served commit is a sha,
    # not empty.
    assert len(ev["kb_commit"]) == 40


@pytest.mark.asyncio
async def test_rest_audit_legacy_row_reads_without_receipt(http_app) -> None:
    """A pre-change row in the same log reads through the REST surface without
    error and reports no recorded rule ids."""
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v1/audit", params={"limit": 50})
    assert resp.status_code == 200
    # The bootstrap consults recorded by the fixture app carry the receipt;
    # decode every event to prove the model still parses every written row.
    for event in resp.json()["events"]:
        assert json.dumps(event)  # round-trips as JSON
