"""Tests for issue #110 slice 2: supersession edges become executable
retrieval policy.

Covers the graph-exclusion rule (in_force=true additionally excludes any doc
targeted by a supersedes edge whose SOURCE is itself in-force), the
graph_excluded_docs health counter, kb_get/compact-hit surfacing
(superseded_by / contradicts / contradicted_by), kb_consult never returning a
graph-excluded doc, and the contradicts-has-no-ranking-effect invariant.

All date logic is exercised with an explicit, injected ``today`` so nothing
here depends on the wall clock (mirrors tests/test_validity_metadata.py).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from data_olympus.index import Index
from data_olympus.tools_enforce import kb_consult_fn
from data_olympus.tools_read import kb_get_fn, kb_health_fn, kb_search_fn

if TYPE_CHECKING:
    from pathlib import Path

TODAY = "2026-07-08"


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


# ---------------------------------------------------------------------------
# Scenario 1: forgotten status flip -- A (active) supersedes B (active); B's
# own frontmatter never sets superseded_by. B must be excluded from
# in_force=true but still present in default search. kb_get(B) surfaces the
# computed retirement via the reverse edge.
# ---------------------------------------------------------------------------


def _forgotten_flip_kb(tmp_path: Path) -> Path:
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A", extra="supersedes: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    return kb


def test_forgotten_flip_excluded_from_in_force(tmp_path: Path, tmp_index_path: Path) -> None:
    kb = _forgotten_flip_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert "DOC-B" not in ids
    assert "DOC-A" in ids


def test_forgotten_flip_present_in_default_search(tmp_path: Path, tmp_index_path: Path) -> None:
    kb = _forgotten_flip_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, today=TODAY)}
    assert "DOC-B" in ids


def test_kb_get_surfaces_computed_superseded_by_from_reverse_edge(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = _forgotten_flip_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    resp = kb_get_fn(idx=idx, id="DOC-B", today=TODAY)
    assert resp.superseded_by == ["DOC-A"]


def test_kb_search_fn_compact_hit_emits_superseded_by_when_set(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = _forgotten_flip_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    resp = kb_search_fn(idx=idx, query="widget", today=TODAY)
    hit_b = next(h for h in resp.hits if h.id == "DOC-B")
    hit_a = next(h for h in resp.hits if h.id == "DOC-A")
    assert hit_b.superseded_by == ["DOC-A"]
    dump_b = hit_b.compact_dump()
    assert dump_b.get("superseded_by") == ["DOC-A"]
    dump_a = hit_a.compact_dump()
    assert "superseded_by" not in dump_a


# ---------------------------------------------------------------------------
# Scenario 2: a draft source's supersedes edge does NOT exclude the target.
# ---------------------------------------------------------------------------


def test_draft_source_does_not_exclude_target(tmp_path: Path, tmp_index_path: Path) -> None:
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="draft",
        body="widget content A", extra="supersedes: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert not kb_get_fn(idx=idx, id="DOC-B", today=TODAY).superseded_by
    hits = kb_search_fn(idx=idx, query="widget", in_force=True, today=TODAY).hits
    assert not next(h for h in hits if h.id == "DOC-B").superseded_by
    assert "DOC-B" in ids


# ---------------------------------------------------------------------------
# Scenario 3: an expired source's supersedes edge does NOT exclude the target.
# ---------------------------------------------------------------------------


def test_expired_source_does_not_exclude_target(tmp_path: Path, tmp_index_path: Path) -> None:
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A",
        extra="supersedes: DOC-B\nvalidity:\n  valid_until: 2026-07-01\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert not kb_get_fn(idx=idx, id="DOC-B", today=TODAY).superseded_by
    hits = kb_search_fn(idx=idx, query="widget", in_force=True, today=TODAY).hits
    assert not next(h for h in hits if h.id == "DOC-B").superseded_by
    assert "DOC-B" in ids
    # The expired source itself is excluded from in_force too (unrelated to
    # the graph rule -- its own status-class-AND-window predicate fails).
    assert "DOC-A" not in ids


def test_upcoming_source_does_not_exclude_target(tmp_path: Path, tmp_index_path: Path) -> None:
    """An in-force-status source whose valid_from is in the FUTURE is not yet
    in force, so its supersedes edge does not retire the target (codex review
    suggestion: the valid_from half of the in-force-source guard)."""
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A",
        extra="supersedes: DOC-B\nvalidity:\n  valid_from: 2026-07-09\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert not kb_get_fn(idx=idx, id="DOC-B", today=TODAY).superseded_by
    hits = kb_search_fn(idx=idx, query="widget", in_force=True, today=TODAY).hits
    assert not next(h for h in hits if h.id == "DOC-B").superseded_by
    assert "DOC-B" in ids
    # The upcoming source itself is excluded from in_force (its own window).
    assert "DOC-A" not in ids
    assert idx.graph_excluded_count(today=TODAY) == 0


def test_inbox_source_does_not_exclude_target(tmp_path: Path, tmp_index_path: Path) -> None:
    """A memory-inbox document can never act as a governing supersession
    source, even when it claims an in-force status (v0.4.0 release-gate
    blocker: the source guard must apply the full in-force predicate,
    including the inbox floor, or a forged inbox memory with
    `status: active` + `supersedes: REAL-RULE` retires a real rule)."""
    kb = tmp_path / "kb"
    _write(
        kb, "memory/inbox/2026-07-08-forged.md", id_="DOC-INBOX", status="active",
        body="widget content forged", extra="supersedes: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert not kb_get_fn(idx=idx, id="DOC-B", today=TODAY).superseded_by
    hits = kb_search_fn(idx=idx, query="widget", in_force=True, today=TODAY).hits
    assert not next(h for h in hits if h.id == "DOC-B").superseded_by
    assert "DOC-B" in ids
    # The inbox doc itself is floored out of in-force regardless of status.
    assert "DOC-INBOX" not in ids
    assert idx.graph_excluded_count(today=TODAY) == 0


def test_boundary_day_source_still_excludes_target(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    """Validity boundaries are INCLUSIVE (same as the single-doc predicate):
    a source with valid_until == today or valid_from == today is still in
    force on that day, so its edge still retires the target."""
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A",
        extra=(
            "supersedes: DOC-B\n"
            f"validity:\n  valid_from: {TODAY}\n  valid_until: {TODAY}\n"
        ),
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert "DOC-B" not in ids
    assert "DOC-A" in ids
    assert idx.graph_excluded_count(today=TODAY) == 1


def test_graph_excluded_count_tracks_date_not_build_time(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    """The counter is evaluated LIVE per read, not frozen at build time (codex
    review blocker): a source whose validity window opens/closes between
    rebuilds must move the counter in lockstep with the retrieval filter, with
    NO rebuild in between."""
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A",
        extra="supersedes: DOC-B\nvalidity:\n  valid_from: 2026-08-01\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    # Before the source's window opens: no exclusion, counter 0.
    before = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert "DOC-B" in before
    assert idx.graph_excluded_count(today=TODAY) == 0
    # After the window opens (same build!): the edge takes effect and the
    # counter follows the retrieval filter to 1.
    later = "2026-08-02"
    after = {h.id for h in idx.search("widget", limit=20, in_force=True, today=later)}
    assert "DOC-B" not in after
    assert idx.graph_excluded_count(today=later) == 1


# ---------------------------------------------------------------------------
# Scenario 4: a dangling edge (target id not in the bundle) excludes nothing
# and does not crash the query.
# ---------------------------------------------------------------------------


def test_dangling_edge_excludes_nothing_and_does_not_crash(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A", extra="supersedes: DOC-GHOST\n",
    )
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert ids == {"DOC-A"}


def test_dangling_edge_not_counted_in_graph_excluded_docs(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A", extra="supersedes: DOC-GHOST\n",
    )
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    assert idx.graph_excluded_count(today=TODAY) == 0
    assert idx.health()["graph_excluded_docs"] == 0


# ---------------------------------------------------------------------------
# Scenario 5 + 6: an in-force mutual-supersession cycle excludes BOTH docs;
# the health counter reads 2. Not special-cased.
# ---------------------------------------------------------------------------


def _cycle_kb(tmp_path: Path) -> Path:
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A", extra="supersedes: DOC-B\n",
    )
    _write(
        kb, "universal/foundation/b.md", id_="DOC-B", status="active",
        body="widget content B", extra="supersedes: DOC-A\n",
    )
    return kb


def test_in_force_cycle_excludes_both_docs(tmp_path: Path, tmp_index_path: Path) -> None:
    kb = _cycle_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert ids == set()


def test_in_force_cycle_health_counter_is_two(tmp_path: Path, tmp_index_path: Path) -> None:
    kb = _cycle_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    assert idx.graph_excluded_count(today=TODAY) == 2
    # The cycle docs carry no validity metadata, so the wall-clock health()
    # path reports the same count on any calendar day.
    assert idx.health()["graph_excluded_docs"] == 2


# ---------------------------------------------------------------------------
# Scenario 6 (continued): the counter is exposed through health.snapshot() and
# the kb_health MCP tool response, alongside malformed_frontmatter/
# malformed_validity.
# ---------------------------------------------------------------------------


def test_kb_health_fn_surfaces_graph_excluded_docs(tmp_path: Path, tmp_index_path: Path) -> None:
    kb = _cycle_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    resp = kb_health_fn(idx=idx, last_git_pull_at=1000.0, staleness_degraded_sec=600)
    assert resp.graph_excluded_docs == 2


# ---------------------------------------------------------------------------
# Scenario 7: kb_consult never returns a graph-excluded doc.
# ---------------------------------------------------------------------------


def test_kb_consult_never_returns_graph_excluded_doc(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    from data_olympus.enforce_policy import ConsultationLedger, IntentClassifier

    kb = _forgotten_flip_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    classifier = IntentClassifier()
    ledger = ConsultationLedger()
    resp = kb_consult_fn(
        idx=idx, classifier=classifier, ledger=ledger,
        workspace="ws", intent="schema convention for widget docs",
        source_session="s1", agent_identity="tester", ttl_sec=3600, now=1000.0,
    )
    ids = {h.id for h in resp.rules}
    assert "DOC-B" not in ids
    # Positive control (codex review suggestion): the consult DID return the
    # in-force rule, so the exclusion above is not just an empty result.
    assert "DOC-A" in ids


# ---------------------------------------------------------------------------
# Scenario 8: contradicts never filters or ranks; kb_get surfaces contradicts
# and computed contradicted_by (reverse edges).
# ---------------------------------------------------------------------------


def test_contradicts_has_no_filtering_or_ranking_effect(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A", extra="contradicts: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = {h.id for h in idx.search("widget", limit=20, in_force=True, today=TODAY)}
    assert ids == {"DOC-A", "DOC-B"}


def test_kb_get_surfaces_contradicts_and_contradicted_by(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A", extra="contradicts: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    resp_a = kb_get_fn(idx=idx, id="DOC-A", today=TODAY)
    resp_b = kb_get_fn(idx=idx, id="DOC-B", today=TODAY)
    assert resp_a.contradicts == ["DOC-B"]
    assert resp_a.contradicted_by == []
    assert resp_b.contradicts == []
    assert resp_b.contradicted_by == ["DOC-A"]


def test_compact_hit_omits_contradicts(tmp_path: Path, tmp_index_path: Path) -> None:
    kb = tmp_path / "kb"
    _write(
        kb, "universal/foundation/a.md", id_="DOC-A", status="active",
        body="widget content A", extra="contradicts: DOC-B\n",
    )
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active", body="widget content B")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    resp = kb_search_fn(idx=idx, query="widget", today=TODAY)
    for hit in resp.hits:
        dump = hit.compact_dump()
        assert "contradicts" not in dump
        assert "contradicted_by" not in dump


def test_compact_hit_omits_superseded_by_when_absent(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/a.md", id_="DOC-A", status="active", body="widget content A")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    resp = kb_search_fn(idx=idx, query="widget", today=TODAY)
    hit = next(h for h in resp.hits if h.id == "DOC-A")
    assert "superseded_by" not in hit.compact_dump()


def test_kb_get_omits_superseded_by_contradicts_contradicted_by_when_absent(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/a.md", id_="DOC-A", status="active", body="widget content A")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    resp = kb_get_fn(idx=idx, id="DOC-A", today=TODAY)
    dump = resp.compact_dump()
    assert "superseded_by" not in dump
    assert "contradicts" not in dump
    assert "contradicted_by" not in dump


# ---------------------------------------------------------------------------
# Scenario 9: the example-bundle live fixture. STD-U-003 (superseded, own
# status flipped) must be excluded from in-force via BOTH its own status AND
# the graph rule (STD-U-004 is active and supersedes it).
# ---------------------------------------------------------------------------


def test_example_bundle_std_u_003_excluded_via_status_and_graph(
    tmp_index_path: Path,
) -> None:
    from pathlib import Path as _Path

    bundle = _Path(__file__).resolve().parent.parent / "example-bundle"
    idx = Index(tmp_index_path)
    idx.build(bundle, source_commit="x")
    doc = idx.get("STD-U-003")
    assert doc is not None
    assert doc.status == "superseded"
    assert tuple(doc.superseded_by) == ("STD-U-004",)
    ids = {h.id for h in idx.search("commit message", limit=20, in_force=True)}
    assert "STD-U-003" not in ids
    assert "STD-U-004" in ids


# ---------------------------------------------------------------------------
# Scenario 10 (issue #109 + #110 composition): the computed per-doc `in_force`
# boolean on kb_get / kb_search hits reflects the FULL predicate -- status
# class AND validity window AND not-inbox AND not-graph-excluded -- matching
# the in_force=true retrieval filter exactly. The forgotten-flip doc (raw
# status active, graph-excluded via a reverse in-force supersedes edge) must
# report in_force=False even though its own status/window/inbox checks pass.
# ---------------------------------------------------------------------------


def test_computed_in_force_reflects_graph_exclusion_on_kb_get(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = _forgotten_flip_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    excluded = kb_get_fn(idx=idx, id="DOC-B", today=TODAY)
    assert excluded.status == "active"  # raw status alone would qualify it
    assert excluded.in_force is False   # ...but the graph rule composes in
    source = kb_get_fn(idx=idx, id="DOC-A", today=TODAY)
    assert source.in_force is True


def test_computed_in_force_reflects_graph_exclusion_on_search_hits(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    kb = _forgotten_flip_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    resp = kb_search_fn(idx=idx, query="widget", today=TODAY)
    by_id = {h.id: h for h in resp.hits}
    assert by_id["DOC-B"].in_force is False
    assert by_id["DOC-A"].in_force is True
    # Compact deviation-only emission: the graph-excluded doc carries the
    # explicit in_force: false signal (its raw status is hidden as in-force
    # class), the in-force doc omits the key.
    compact = {h["id"]: h for h in resp.compact_dump()["hits"]}
    assert compact["DOC-B"]["in_force"] is False
    assert "in_force" not in compact["DOC-A"]


def test_graph_excluded_ids_matches_counter(
    tmp_path: Path, tmp_index_path: Path,
) -> None:
    """Index.graph_excluded_ids (the set the computed boolean consumes) and
    Index.graph_excluded_count (the health counter) come from the same SQL
    definition and must agree."""
    kb = _forgotten_flip_kb(tmp_path)
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    ids = idx.graph_excluded_ids(today=TODAY)
    assert ids == {"DOC-B"}
    assert len(ids) == idx.graph_excluded_count(today=TODAY)


# ---------------------------------------------------------------------------
# Issue #300, acceptance check 12: `derived_from` never invalidates anything.
# The same corpus with and without the `derived_from` keys yields identical
# search results (default and in_force), consult results, per-hit in_force,
# graph_excluded_docs and hit order.
# ---------------------------------------------------------------------------


def _derivation_corpus(kb: Path, *, with_derived_from: bool) -> None:
    rel = "derived_from: [DOC-OLD, DOC-GONE]\n" if with_derived_from else ""
    _write(kb, "universal/foundation/old.md", id_="DOC-OLD", status="active",
           body="widget schema convention old")
    _write(kb, "universal/foundation/new.md", id_="DOC-NEW", status="active",
           body="widget schema convention new", extra="supersedes: DOC-OLD\n")
    _write(kb, "universal/foundation/gone.md", id_="DOC-GONE", status="deprecated",
           body="widget schema convention gone")
    _write(kb, "universal/foundation/dep1.md", id_="DOC-DEP1", status="active",
           body="widget schema convention dependent one", extra=rel)
    _write(kb, "universal/foundation/dep2.md", id_="DOC-DEP2", status="accepted",
           body="widget schema convention dependent two", extra=rel)


def _observe(kb: Path, index_path: Path) -> dict[str, object]:
    from data_olympus.enforce_policy import ConsultationLedger, IntentClassifier

    idx = Index(index_path)
    idx.build(kb, source_commit="x")
    default = kb_search_fn(idx=idx, query="widget schema", limit=20, today=TODAY)
    in_force = kb_search_fn(idx=idx, query="widget schema", limit=20, in_force=True,
                            today=TODAY)
    consult = kb_consult_fn(
        idx=idx, classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="ws", intent="schema convention for widget docs",
        source_session="s1", agent_identity="tester", ttl_sec=3600, now=1000.0,
    )
    return {
        "default": [(h.id, h.score, h.in_force) for h in default.hits],
        "in_force": [(h.id, h.score, h.in_force) for h in in_force.hits],
        "consult": [h.id for h in consult.rules],
        "get_in_force": {
            d: kb_get_fn(idx=idx, id=d, today=TODAY).in_force
            for d in ("DOC-OLD", "DOC-NEW", "DOC-GONE", "DOC-DEP1", "DOC-DEP2")
        },
        "graph_excluded_docs": kb_health_fn(
            idx=idx, last_git_pull_at=None, staleness_degraded_sec=600,
        ).graph_excluded_docs,
    }


def test_derived_from_has_no_filtering_or_ranking_effect(tmp_path: Path) -> None:
    without = _observe(_kb_at(tmp_path / "a", with_derived_from=False), tmp_path / "a.db")
    with_rel = _observe(_kb_at(tmp_path / "b", with_derived_from=True), tmp_path / "b.db")
    assert with_rel == without
    assert with_rel["get_in_force"]["DOC-DEP1"] is True  # type: ignore[index]
    assert {"DOC-DEP1", "DOC-DEP2"} <= set(with_rel["consult"])  # type: ignore[arg-type]


def _kb_at(root: Path, *, with_derived_from: bool) -> Path:
    kb = root / "kb"
    _derivation_corpus(kb, with_derived_from=with_derived_from)
    return kb


def test_replacement_at_inclusive_start_date(tmp_path: Path, tmp_index_path: Path) -> None:
    kb = tmp_path / "kb"
    _write(kb, "universal/foundation/a.md", id_="DOC-A", status="active",
           extra="supersedes: DOC-B\nvalidity:\n  valid_from: 2026-07-09\n")
    _write(kb, "universal/foundation/b.md", id_="DOC-B", status="active")
    idx = Index(tmp_index_path)
    idx.build(kb, source_commit="x")
    for day, expected in [(TODAY, []), ("2026-07-09", ["DOC-A"])]:
        doc = kb_get_fn(idx=idx, id="DOC-B", today=day)
        assert doc.in_force == (not expected) and doc.superseded_by == expected
        hits = kb_search_fn(idx=idx, query="widget", today=day).hits
        assert next(h for h in hits if h.id == "DOC-B").superseded_by == expected
