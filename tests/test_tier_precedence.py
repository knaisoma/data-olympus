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
    _write(
        kb,
        "universal/foundation/t1.md",
        id_="STD-T1",
        tier="T1",
        body="widget retries must always use exponential backoff",
    )
    _write(
        kb,
        "component/foundation/t4.md",
        id_="NOTE-T4",
        tier="T4",
        body="widget retries must never use exponential backoff",
        extra="contradicts: STD-T1\n" if edge else "",
    )
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    return idx


def _consult(idx: Index) -> list[str]:
    resp = kb_consult_fn(
        idx=idx,
        classifier=IntentClassifier(),
        ledger=ConsultationLedger(),
        workspace="ws",
        intent="design widget retries backoff schema convention",
        source_session="s1",
        agent_identity="tester",
        ttl_sec=3600,
        now=1000.0,
    )
    return [h.id for h in resp.rules]


def test_consult_returns_both_conflicting_tiers(tmp_path: Path, tmp_index_path: Path) -> None:
    rules = _consult(_build(tmp_path, tmp_index_path, edge=False))
    assert "STD-T1" in rules
    assert "NOTE-T4" in rules


def test_search_in_force_returns_both_with_tiers(tmp_path: Path, tmp_index_path: Path) -> None:
    idx = _build(tmp_path, tmp_index_path, edge=False)
    for tier, doc_id in (("T1", "STD-T1"), ("T4", "NOTE-T4")):
        hits = kb_search_fn(
            idx=idx, query="widget retries backoff", limit=20, tier=tier, in_force=True, today=TODAY
        ).hits
        assert [h.id for h in hits] == [doc_id]
    both = kb_search_fn(
        idx=idx, query="widget retries backoff", limit=20, in_force=True, today=TODAY
    ).hits
    assert {h.id for h in both} == {"STD-T1", "NOTE-T4"}


def test_contradicts_edge_does_not_filter_or_reorder(
    tmp_path: Path,
    tmp_index_path: Path,
) -> None:
    plain = _consult(_build(tmp_path / "a", tmp_index_path.with_name("a.db"), edge=False))
    edged = _consult(_build(tmp_path / "b", tmp_index_path.with_name("b.db"), edge=True))
    assert edged == plain


def _build_pair(
    tmp_path: Path,
    idx_path: Path,
    *,
    t1_tier: str,
    t4_tier: str,
    t1_body: str,
    t4_body: str,
    t4_extra: str = "",
) -> Index:
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/a.md", id_="STD-A", tier=t1_tier, body=t1_body)
    _write(
        kb, "component/foundation/b.md", id_="NOTE-B", tier=t4_tier, body=t4_body, extra=t4_extra
    )
    idx = Index(idx_path)
    idx.build(kb, source_commit="x")
    return idx


def _search_ids(idx: Index) -> list[str]:
    hits = kb_search_fn(
        idx=idx, query="widget retries backoff", limit=20, in_force=True, today=TODAY
    ).hits
    return [h.id for h in hits]


def test_order_follows_relevance_not_tier(tmp_path: Path, tmp_index_path: Path) -> None:
    """Swapping which document carries T1 and T4 must not change the order."""
    strong = "widget retries backoff widget retries backoff widget retries backoff"
    weak = "widget retries"
    a = _build_pair(
        tmp_path / "a",
        tmp_index_path.with_name("a.db"),
        t1_tier="T1",
        t4_tier="T4",
        t1_body=weak,
        t4_body=strong,
    )
    b = _build_pair(
        tmp_path / "b",
        tmp_index_path.with_name("b.db"),
        t1_tier="T4",
        t4_tier="T1",
        t1_body=weak,
        t4_body=strong,
    )
    assert _search_ids(a) == _search_ids(b)
    assert _search_ids(a)[0] == "NOTE-B"


def test_both_found_under_their_own_tier_facet(tmp_path: Path, tmp_index_path: Path) -> None:
    """The tier is a filter, not a ranking key: each document sits under its own tier."""
    idx = _build(tmp_path, tmp_index_path, edge=False)
    for tier, doc_id in (("T1", "STD-T1"), ("T4", "NOTE-T4")):
        hits = kb_search_fn(
            idx=idx, query="widget retries backoff", limit=20, tier=tier, in_force=True, today=TODAY
        ).hits
        assert [h.id for h in hits] == [doc_id]


def test_only_in_force_documents_compete(tmp_path: Path, tmp_index_path: Path) -> None:
    """A retired T4 note or a superseded T1 standard never appears in force."""
    kb = tmp_path / "kb"
    _write(
        kb,
        "universal/foundation/t1.md",
        id_="STD-T1",
        tier="T1",
        body="widget retries backoff old rule",
    )
    _write(
        kb,
        "component/foundation/t4.md",
        id_="NOTE-T4",
        tier="T4",
        body="widget retries backoff new rule",
        extra="supersedes: STD-T1\n",
    )
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    assert _search_ids(idx) == ["NOTE-T4"]
