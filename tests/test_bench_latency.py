"""Latency harness: percentile maths and a small end-to-end measurement."""
from __future__ import annotations

import pytest

from benchmarks.latency import format_report, measure, percentile, summarize


def test_percentile_nearest_rank() -> None:
    values = [float(i) for i in range(1, 101)]
    assert percentile(values, 50) == 50.0
    assert percentile(values, 95) == 95.0
    assert percentile(values, 100) == 100.0
    assert percentile([7.0], 95) == 7.0


def test_percentile_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        percentile([], 50)
    with pytest.raises(ValueError):
        percentile([1.0], 101)


def test_summarize_reports_median_and_p95() -> None:
    s = summarize([1.0, 2.0, 3.0, 4.0, 100.0])
    assert s == {"n": 5, "median_ms": 3.0, "p95_ms": 100.0}


def test_measure_covers_search_and_gate_in_process_and_loopback() -> None:
    r = measure(n=30, repeats=1)
    assert r["corpus_size"] == 30
    assert r["machine"]["platform"] and r["machine"]["cpu_count"]
    assert set(r["search"]) == {"index", "in_process", "loopback_http"}
    assert set(r["gate_check"]) == {"allow", "consult_required"}
    stats = [
        *r["search"].values(),
        *(m for kind in r["gate_check"].values() for m in kind.values()),
    ]
    for s in stats:
        assert s["n"] > 0
        assert 0 < s["median_ms"] <= s["p95_ms"]
    report = format_report(r)
    assert "30 documents" in report and "median" in report and "p95" in report
