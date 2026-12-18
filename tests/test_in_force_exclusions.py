"""Tests for issue #560: kb_search reports how many matching documents the
in-force filter excluded.

Covers the Index.in_force_exclusion_breakdown SQL counter (one bucket per
failing half of the single-sourced in-force predicate: status class, validity
window, memory inbox, supersession graph), the additive kb_search response
field (present exactly when in_force=True, omitted for in_force=False in both
compact and verbose shapes), and the acceptance scenarios from the issue:
an in_force search whose only match is superseded returns no hits and reports
one exclusion attributed to the supersession graph.

All date logic runs against an explicit injected ``today`` (mirrors
tests/test_graph_exclusion.py), so nothing here touches the wall clock.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from data_olympus.index import Index
from data_olympus.tools_read import kb_search_fn

if TYPE_CHECKING:
    from pathlib import Path

TODAY = "2026-07-08"

BUCKET_KEYS = {"status_class", "validity_window", "inbox", "supersession_graph"}


def _write(
    kb: Path,
    rel: str,
    *,
    id_: str,
    status: str,
    body: str = "widget body",
    extra: str = "",
    tier: str = "T1",
) -> None:
    p = kb / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\nid: {id_}\ntype: standard\nstatus: {status}\ntier: {tier}\n"
        f"category: foundation\ntitle: {id_}\n"
        f"{extra}"
        "---\n"
        f"# {id_}\n\n{body}\n",
        encoding="utf-8",
    )


def _full_kb(tmp_path: Path) -> Index:
    """One excluded doc per predicate half plus one control doc in force.

    DOC-DRAFT     -> status_class (draft is not an in-force status)
    DOC-EXPIRED   -> validity_window (active but valid_until past)
    DOC-UPCOMING  -> validity_window (active but valid_from future)
    DOC-INBOX     -> inbox (active, under the memory-inbox prefix)
    DOC-B         -> supersession_graph (forgotten status flip; DOC-A supersedes)
    DOC-A/G       -> in force (controls; A also the superseding source)
    """
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/d.md", id_="DOC-DRAFT", status="draft")
    _write(
        kb, "universal/foundation/e.md", id_="DOC-EXPIRED", status="active",
        extra="validity:\n  valid_until: 2026-07-01\n",
    )
    _write(
        kb, "universal/foundation/u.md", id_="DOC-UPCOMING", status="active",
        extra="validity:\n  valid_from: 2026-08-01\n",
    )
    _write(kb, "memory/inbox/m.md", id_="DOC-INBOX", status="active")
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget source", extra="supersedes: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget target")
    _write(kb, "universal/foundation/g.md", id_="DOC-G", status="active", body="widget control")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    return idx


# ---------------------------------------------------------------------------
# The counter itself
# ---------------------------------------------------------------------------


def test_breakdown_buckets_one_doc_per_predicate_half(tmp_path: Path) -> None:
    idx = _full_kb(tmp_path)
    bd = idx.in_force_exclusion_breakdown("widget", today=TODAY)
    assert set(bd) == BUCKET_KEYS
    assert bd == {
        "status_class": 1,
        "validity_window": 2,
        "inbox": 1,
        "supersession_graph": 1,
    }


def test_breakdown_empty_query_is_all_zero(tmp_path: Path) -> None:
    idx = _full_kb(tmp_path)
    assert idx.in_force_exclusion_breakdown("", today=TODAY) == {k: 0 for k in BUCKET_KEYS}
    assert idx.in_force_exclusion_breakdown("   ", today=TODAY) == {k: 0 for k in BUCKET_KEYS}


def test_breakdown_counts_only_query_matches(tmp_path: Path) -> None:
    """A doc that does not match the query is not counted: the number answers
    'how many MATCHING docs did the filter remove', not corpus totals."""
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/d.md", id_="DOC-DRAFT", status="draft",
           body="gadget only")
    _write(kb, "universal/foundation/g.md", id_="DOC-G", status="active",
           body="widget control")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    assert idx.in_force_exclusion_breakdown("widget", today=TODAY) == {
        "status_class": 0, "validity_window": 0, "inbox": 0, "supersession_graph": 0,
    }
    assert idx.in_force_exclusion_breakdown("gadget", today=TODAY)["status_class"] == 1


def test_breakdown_respects_facet_filters(tmp_path: Path) -> None:
    """Facets narrow the counted population the same way they narrow results:
    a draft T2 doc is not counted by a tier=T1 breakdown."""
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/d.md", id_="DOC-D1", status="draft", tier="T1")
    _write(kb, "stack/foundation/d2.md", id_="DOC-D2", status="draft", tier="T2")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    assert idx.in_force_exclusion_breakdown("widget", tier="T2", today=TODAY)["status_class"] == 1
    assert idx.in_force_exclusion_breakdown("widget", tier="T1", today=TODAY)["status_class"] == 1
    assert idx.in_force_exclusion_breakdown("widget", today=TODAY)["status_class"] == 2


def test_breakdown_attribution_order_inbox_wins(tmp_path: Path) -> None:
    """is_in_force short-circuits on the inbox floor, so an inbox doc that ALSO
    fails the status class lands in the inbox bucket only, exactly once."""
    kb = tmp_path / "kb"
    _write(kb, "memory/inbox/d.md", id_="DOC-DRAFT-INBOX", status="draft")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    bd = idx.in_force_exclusion_breakdown("widget", today=TODAY)
    assert bd["inbox"] == 1
    assert bd["status_class"] == 0
    assert sum(bd.values()) == 1


def test_breakdown_attribution_order_status_wins_over_window(tmp_path: Path) -> None:
    """A superseded doc past its valid_until fails both halves; the predicate
    checks status first, so it is attributed to status_class only."""
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/s.md", id_="DOC-S", status="superseded",
        extra="validity:\n  valid_until: 2026-07-01\n",
    )
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    bd = idx.in_force_exclusion_breakdown("widget", today=TODAY)
    assert bd["status_class"] == 1
    assert bd["validity_window"] == 0


def test_breakdown_graph_bucket_excludes_draft_source_edges(tmp_path: Path) -> None:
    """The in-force-source guard applies to the bucket too: a doc superseded
    only by a DRAFT source passes every half (draft sources retire nothing) and
    appears in no bucket, matching retrieval."""
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/d.md", id_="DOC-D", status="draft",
        body="widget draft source", extra="supersedes: DOC-T\n",
    )
    _write(kb, "universal/foundation/t.md", id_="DOC-T", status="active",
           body="widget target")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    bd = idx.in_force_exclusion_breakdown("widget", today=TODAY)
    assert bd["supersession_graph"] == 0
    # DOC-T is in force, so nothing counts it; DOC-D is a status_class miss.
    assert bd["status_class"] == 1
    assert {"DOC-T"} <= {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}


def test_breakdown_graph_bucket_date_relative(tmp_path: Path) -> None:
    """Bucket membership follows the same clock as the filter: before the
    source's window opens nothing is graph-excluded; after it, the target is."""
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget source",
        extra="validity:\n  valid_from: 2026-08-01\nsupersedes: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active",
           body="widget target")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    before = idx.in_force_exclusion_breakdown("widget", today=TODAY)
    assert before["supersession_graph"] == 0
    after = idx.in_force_exclusion_breakdown("widget", today="2026-08-02")
    assert after["supersession_graph"] == 1


def test_breakdown_malformed_validity_never_counts(tmp_path: Path) -> None:
    """A malformed validity date is normalized to NULL at build (fail-open), so
    the doc stays in force and is not counted as a window exclusion."""
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/bad.md", id_="DOC-BAD", status="active",
        extra="validity:\n  valid_until: not-a-date\n",
    )
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    assert idx.in_force_exclusion_breakdown("widget", today=TODAY) == {
        k: 0 for k in BUCKET_KEYS
    }
    assert {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)} == {"DOC-BAD"}


def test_breakdown_dangling_edge_excludes_nothing(tmp_path: Path) -> None:
    """A supersedes edge to an id with no document drops out of both the
    retrieval filter and the bucket, exactly as documented."""
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        extra="supersedes: DOC-GHOST\n",
    )
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    assert idx.in_force_exclusion_breakdown("widget", today=TODAY)["supersession_graph"] == 0


# ---------------------------------------------------------------------------
# The response field (kb_search_fn shape contract)
# ---------------------------------------------------------------------------


def test_response_field_present_only_with_in_force(tmp_path: Path) -> None:
    idx = _full_kb(tmp_path)
    on = kb_search_fn(idx=idx, query="widget", in_force=True, today=TODAY)
    assert on.in_force_exclusions is not None
    assert "in_force_exclusions" in on.compact_dump()
    assert "in_force_exclusions" in on.model_dump()

    off = kb_search_fn(idx=idx, query="widget", today=TODAY)
    assert off.in_force_exclusions is None
    assert "in_force_exclusions" not in off.compact_dump()
    # Verbose keeps the documented shape: the field is omitted, not null.
    assert "in_force_exclusions" not in off.model_dump()

    explicit_off = kb_search_fn(idx=idx, query="widget", in_force=False, today=TODAY)
    assert "in_force_exclusions" not in explicit_off.compact_dump()


def test_response_field_matches_counter(tmp_path: Path) -> None:
    idx = _full_kb(tmp_path)
    resp = kb_search_fn(
        idx=idx, query="widget", in_force=True, today=TODAY, tier="T1",
        category="foundation",
    )
    assert resp.in_force_exclusions == idx.in_force_exclusion_breakdown(
        "widget", tier="T1", category="foundation", today=TODAY,
    )


def test_response_only_match_superseded_reports_graph_bucket(tmp_path: Path) -> None:
    """Issue #560 acceptance bullet 1: the only doc matching the query is
    superseded via a supersedes edge; an in_force search returns no hits and
    reports one exclusion attributed to the supersession graph."""
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget successor", extra="supersedes: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active",
           body="widget obsolete")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    resp = kb_search_fn(idx=idx, query="obsolete", in_force=True, today=TODAY)
    assert resp.hits == []
    assert resp.in_force_exclusions == {
        "status_class": 0, "validity_window": 0, "inbox": 0, "supersession_graph": 1,
    }


def test_response_empty_corpus_in_force_all_zero(tmp_path: Path) -> None:
    """An in-force search over a corpus with no match at all reports all-zero
    buckets -- the caller can tell 'nothing matches' from 'a rule left force'."""
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/g.md", id_="DOC-G", status="active")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    resp = kb_search_fn(idx=idx, query="nonexistentterm", in_force=True, today=TODAY)
    assert resp.hits == []
    assert resp.in_force_exclusions == {k: 0 for k in BUCKET_KEYS}


def test_field_survives_abstain_gate_fire(tmp_path: Path) -> None:
    """The accounting describes the filter, so it is present even when the
    abstain gate (a different mechanism) fires."""
    kb = tmp_path / "kb"
    # title/id carry no 'widget'; only the body matches, so the abstain gate
    # (title/tags/applies_when are the discriminating columns) fires.
    _write(kb, "universal/foundation/d.md", id_="DOC-D", status="draft",
           body="widget draft")
    idx = Index(tmp_path / "kb.db")
    idx.build(kb, source_commit="x")
    # 'widget' matches only the body: no discriminating-column signal, so the
    # gate fires and the search abstains.
    resp = kb_search_fn(idx=idx, query="widget", in_force=True, abstain=True, today=TODAY)
    assert resp.abstained is True
    assert resp.abstain_reason == "no_signal_match"
    # The accounting still describes the filter, independent of the gate.
    assert resp.in_force_exclusions == {
        "status_class": 1, "validity_window": 0, "inbox": 0, "supersession_graph": 0,
    }


def test_existing_fields_keep_meaning(tmp_path: Path) -> None:
    """Issue #560 acceptance bullet 3: every pre-existing response field keeps
    its meaning -- hits, total_returned, abstained/abstain_reason, and the
    per-hit computed in_force boolean are unchanged by the new field."""
    idx = _full_kb(tmp_path)
    resp = kb_search_fn(idx=idx, query="widget", in_force=True, today=TODAY)
    ids = {h.id for h in resp.hits}
    assert ids == {"DOC-A", "DOC-G"}  # the two controls only
    assert resp.total_returned == len(resp.hits) == 2
    assert all(h.in_force for h in resp.hits)
    assert resp.abstained is False and resp.abstain_reason is None


def test_counter_absent_on_duck_typed_index() -> None:
    """A stand-in Index exposing only search/health/get (the documented
    minimal double) still yields a valid response with the field omitted."""
    class _Double:
        def search(self, _query, **kwargs):
            kwargs.pop("in_force", None)
            return []
        def health(self):
            return {"source_commit": "x"}

    resp = kb_search_fn(idx=_Double(), query="widget", in_force=True, today=TODAY)
    assert resp.in_force_exclusions is None
    assert "in_force_exclusions" not in resp.compact_dump()


# ---------------------------------------------------------------------------
# REST threading (GET /api/v1/search?in_force=true)
# ---------------------------------------------------------------------------


def _rest_app(tmp_path: Path):
    from data_olympus.server import build_app
    kb = tmp_path / "rest-kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget alpha", extra="supersedes: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active",
           body="widget obsolete")
    return build_app(
        kb_main_path=kb,
        kb_index_path=tmp_path / "rest.db",
        sync_interval_sec=60,
        staleness_degraded_sec=600,
        bootstrap_now=True,
    ).http_app()


async def test_rest_search_threads_in_force_exclusions(tmp_path: Path) -> None:
    import httpx
    http_app = _rest_app(tmp_path)
    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.get("/api/v1/search", params={"q": "obsolete", "in_force": "true"})
        assert r.status_code == 200
        body = r.json()
        assert body["hits"] == []
        assert body["in_force_exclusions"] == {
            "status_class": 0, "validity_window": 0,
            "inbox": 0, "supersession_graph": 1,
        }
        r2 = await client.get("/api/v1/search", params={"q": "obsolete"})
        assert "in_force_exclusions" not in r2.json()
