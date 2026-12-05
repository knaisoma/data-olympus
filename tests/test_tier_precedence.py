"""Issue #299: pins the behaviour described in docs/tier-precedence.md.

When a T1 standard and a T4 component rule are both in force and disagree,
retrieval returns both with their tiers and does not rank or filter by tier.
A `contradicts` edge between them changes nothing either. This is the baseline
the follow-up change (the `narrows` field) must keep for corpora without it.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from data_olympus.enforce_policy import ConsultationLedger, IntentClassifier
from data_olympus.index import Index
from data_olympus.tools_enforce import kb_consult_fn
from data_olympus.tools_read import kb_search_fn

if TYPE_CHECKING:
    from pathlib import Path

TODAY = "2026-07-08"


def _write(kb: Path, rel: str, *, id_: str, tier: str, body: str, extra: str = "") -> None:
    p = kb / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\nid: {id_}\ntype: standard\nstatus: active\ntier: {tier}\n"
        f"category: foundation\ntitle: {id_}\n{extra}---\n# {id_}\n\n{body}\n",
        encoding="utf-8",
    )


def _build(tmp_path: Path, tmp_index_path: Path, *, edge: bool) -> Index:
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/t1.md", id_="STD-T1", tier="T1",
           body="widget retries must always use exponential backoff")
    _write(kb, "component/foundation/t4.md", id_="NOTE-T4", tier="T4",
           body="widget retries must never use exponential backoff",
           extra="contradicts: STD-T1\n" if edge else "")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    return idx


def _consult(idx: Index) -> list[str]:
    resp = kb_consult_fn(
        idx=idx, classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="ws", intent="design widget retries backoff schema convention",
        source_session="s1", agent_identity="tester", ttl_sec=3600, now=1000.0,
    )
    return [h.id for h in resp.rules]


def test_consult_returns_both_conflicting_tiers(tmp_path: Path, tmp_index_path: Path) -> None:
    rules = _consult(_build(tmp_path, tmp_index_path, edge=False))
    assert "STD-T1" in rules
    assert "NOTE-T4" in rules


def test_search_in_force_returns_both_with_tiers(tmp_path: Path, tmp_index_path: Path) -> None:
    idx = _build(tmp_path, tmp_index_path, edge=False)
    for tier, doc_id in (("T1", "STD-T1"), ("T4", "NOTE-T4")):
        hits = kb_search_fn(idx=idx, query="widget retries backoff", limit=20,
                            tier=tier, in_force=True, today=TODAY).hits
        assert [h.id for h in hits] == [doc_id]
    both = kb_search_fn(idx=idx, query="widget retries backoff", limit=20,
                        in_force=True, today=TODAY).hits
    assert {h.id for h in both} == {"STD-T1", "NOTE-T4"}


def test_contradicts_edge_does_not_filter_or_reorder(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    plain = _consult(_build(tmp_path / "a", tmp_index_path.with_name("a.db"), edge=False))
    edged = _consult(_build(tmp_path / "b", tmp_index_path.with_name("b.db"), edge=True))
    assert edged == plain
