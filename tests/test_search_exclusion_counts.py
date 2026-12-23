"""Query-scoped in-force diagnostics across the live retrieval paths."""
from __future__ import annotations

from typing import TYPE_CHECKING

from data_olympus.embeddings import EmbeddingsConfig
from data_olympus.index import Index
from data_olympus.tools_read import kb_search_fn, shape_response

if TYPE_CHECKING:
    from pathlib import Path


class _Embedder:
    model_name = "stub"

    def embed_one(self, text: str) -> list[float]:
        return [1.0, 0.0] if text == "widget" or "semanticmatch" in text else [0.0, 1.0]

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_one(text) for text in texts]


def _write(kb: Path, id_: str, text: str, *, status: str = "active",
           extra: str = "", inbox: bool = False, tier: str = "T1") -> Path:
    parent = kb / ("memory/inbox" if inbox else "universal/foundation")
    parent.mkdir(parents=True, exist_ok=True)
    file = parent / f"{id_}.md"
    file.write_text(
        f"---\nid: {id_}\ntitle: {id_}\ntier: {tier}\n"
        f"type: standard\nstatus: {status}\n{extra}---\n\n{text}\n",
        encoding="utf-8",
    )
    return file


def test_reports_graph_exclusion_on_an_empty_search(tmp_path: Path) -> None:
    _write(tmp_path, "OLD", "widget")
    _write(tmp_path, "NEW", "replacement", extra="supersedes: OLD\n")
    idx = Index(tmp_path / "index.db")
    idx.build(tmp_path, source_commit="one")

    result = kb_search_fn(idx=idx, query="widget", in_force=True)
    assert result.hits == []
    for verbose in (False, True):
        assert shape_response(result, verbose=verbose)["in_force_exclusions"] == {
            "status_class": 0, "validity_window": 0, "inbox": 0, "supersession_graph": 1,
        }
        plain = kb_search_fn(idx=idx, query="widget")
        assert "in_force_exclusions" not in shape_response(plain, verbose=verbose)


def test_counts_all_executed_paths_once_before_limits(tmp_path: Path) -> None:
    _write(tmp_path, "OVERLAP", "widget synonymtoken semanticmatch", status="superseded")
    _write(tmp_path, "EXACT", "widget", status="draft")
    _write(tmp_path, "EXPANSION", "synonymtoken",
           extra="validity:\n  valid_until: 2020-01-01\n")
    _write(tmp_path, "TRIGRAM", "superwidgetizer", status="draft", inbox=True)
    _write(tmp_path, "DENSE", "semanticmatch", status="superseded")
    _write(tmp_path, "DISTANT", "unrelated", status="superseded")
    _write(tmp_path, "OFF-TIER", "widget", status="superseded", tier="T2")
    _write(tmp_path, "OK", "widget")
    idx = Index(
        tmp_path / "index.db", trigram_fallback=True, trigram_fallback_threshold=1,
        embeddings=EmbeddingsConfig(model_name="stub", weight=0.5), embedder=_Embedder(),
        dense_candidate_count=1, dense_min_cosine=0.5,
    )
    idx.query_expander = lambda terms: [*terms, "synonymtoken"]
    idx.build(tmp_path, source_commit="one")

    result = kb_search_fn(idx=idx, query="widget", in_force=True, limit=1, tier="T1")
    assert [h.id for h in result.hits] == ["OK"]
    assert result.compact_dump()["in_force_exclusions"] == {
        "status_class": 3, "validity_window": 1, "inbox": 1, "supersession_graph": 0,
    }
    idx.trigram_fallback_threshold = 0
    result = kb_search_fn(idx=idx, query="widget", in_force=True, limit=1, tier="T1")
    assert result.compact_dump()["in_force_exclusions"] == {
        "status_class": 3, "validity_window": 1, "inbox": 0, "supersession_graph": 0,
    }


def test_abstention_does_not_report_exclusions(tmp_path: Path) -> None:
    _write(tmp_path, "OLD", "widget", status="draft")
    idx = Index(tmp_path / "index.db")
    idx.build(tmp_path, source_commit="one")

    result = kb_search_fn(idx=idx, query="widget", in_force=True, abstain=True)
    assert result.abstained
    for verbose in (False, True):
        assert "in_force_exclusions" not in shape_response(result, verbose=verbose)
