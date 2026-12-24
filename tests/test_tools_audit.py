"""Tests for kb_audit_fn."""
from __future__ import annotations

from data_olympus.audit_log import AuditLog
from data_olympus.tools_audit import kb_audit_fn


def test_kb_audit_fn_returns_filtered_events(tmp_path) -> None:
    al = AuditLog(log_path=str(tmp_path / "events.log"))
    al.append({
        "ts": 100.0, "event_type": "propose_memory",
        "status": "committed", "agent_identity": "claude",
    })
    al.append({
        "ts": 200.0, "event_type": "propose_edit",
        "status": "rejected_rate_limited", "agent_identity": "codex",
    })
    resp = kb_audit_fn(audit_log=al, status="committed", limit=100)
    assert resp.returned == 1
    assert resp.events[0].agent_identity == "claude"


def test_kb_audit_fn_limit_hit_flag(tmp_path) -> None:
    al = AuditLog(log_path=str(tmp_path / "events.log"))
    for i in range(5):
        al.append({"ts": float(i), "event_type": "propose_memory", "status": "committed"})
    resp = kb_audit_fn(audit_log=al, limit=3)
    assert resp.returned == 3
    assert resp.limit_hit is True


def test_kb_audit_fn_returns_consult_coverage_and_trigger(tmp_path) -> None:
    """Issue #309: the report reads consults through this surface, so the
    coverage set and trigger must survive it; a legacy row has no coverage."""
    al = AuditLog(log_path=str(tmp_path / "events.log"))
    al.append({
        "ts": 100.0, "event_type": "consult", "status": "recorded",
        "target_path": "proj", "trigger": "explicit",
        "coverage": ["keyword:dependency"],
    })
    al.append({"ts": 200.0, "event_type": "consult", "status": "recorded",
               "target_path": "proj"})
    by_ts = {e.ts: e for e in kb_audit_fn(audit_log=al, limit=100).events}
    assert by_ts[100.0].coverage == ["keyword:dependency"]
    assert by_ts[100.0].trigger == "explicit"
    assert by_ts[200.0].coverage is None


def test_consult_receipt_survives_rebuild_during_search(tmp_path) -> None:
    from hashlib import sha256

    from data_olympus.enforce_policy import ConsultationLedger, IntentClassifier
    from data_olympus.index import Index
    from data_olympus.tools_enforce import kb_consult_fn

    kb = tmp_path / "kb"
    kb.mkdir()

    def put(id_: str, text: str, extra: str = "") -> str:
        markdown = (
            f"---\nid: {id_}\nstatus: active\ntitle: Widget schema\n"
            f"{extra}---\n\n{text}\n"
        )
        (kb / f"{id_}.md").write_text(markdown, encoding="utf-8")
        return sha256(markdown.encode()).hexdigest()

    old_digests = {
        "OLD": put("OLD", "Old widget schema."),
        "KEPT": put("KEPT", "Widget schema still in force."),
    }
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="earlier")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    ledger = ConsultationLedger()
    new_digests: dict[str, str] = {}

    def rebuild(_query, hits):
        idx.reranker = None
        new_digests.update(
            NEW=put("NEW", "Replacement widget schema.", "supersedes: OLD\n"),
            KEPT=put("KEPT", "Revised widget schema."),
        )
        idx.build(kb, source_commit="later")
        return list(reversed(hits))

    def consult(intent: str, now: float):
        return kb_consult_fn(
            idx=idx, classifier=IntentClassifier(), ledger=ledger,
            workspace="ws", intent=intent, source_session="s1", agent_identity="tester",
            ttl_sec=300, now=now, audit_log=log,
        )

    idx.reranker = rebuild
    first = consult("schema convention for widget", 200.0)
    second = consult("schema convention for widget", 300.0)
    consult("say hello", 400.0)
    log.append({"ts": 100.0, "event_type": "consult", "status": "recorded"})
    events = {e.ts: e.model_dump() for e in kb_audit_fn(audit_log=log).events}

    for ts, response, commit, digests in [
        (200.0, first, "earlier", old_digests),
        (300.0, second, "later", new_digests),
    ]:
        ids = [rule.id for rule in response.rules]
        assert set(ids) == set(digests)
        assert events[ts]["rule_ids"] == ids
        assert events[ts]["kb_commit"] == commit
        assert events[ts]["rule_revisions"] == [
            {"id": id_, "content_sha256": digests[id_]} for id_ in ids
        ]
    assert events[400.0]["rule_ids"] == []
    assert events[400.0]["kb_commit"] == "later"
    assert events[400.0]["rule_revisions"] == []
    assert events[100.0].get("rule_ids") is None
    assert events[100.0].get("kb_commit") is None
    assert events[100.0].get("rule_revisions") is None
