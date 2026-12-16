"""Latency harness: percentile maths and a small end-to-end measurement."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from benchmarks.latency import (
    _check_gate,
    format_report,
    main,
    measure,
    percentile,
    summarize,
)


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


RESULT_FILES = (
    "benchmarks/results/results.json",
    "benchmarks/results/report.md",
    "benchmarks/results/receipt.json",
)


def _digests() -> dict[str, str]:
    root = Path(__file__).resolve().parent.parent
    return {f: hashlib.sha256((root / f).read_bytes()).hexdigest() for f in RESULT_FILES}


def test_measure_reports_every_row_with_exact_counts_and_keys() -> None:
    before = _digests()
    r = measure(n=30, repeats=1)
    assert _digests() == before  # committed benchmark outputs are untouched
    assert r["corpus_size"] == 30
    assert r["machine"]["platform"] and r["machine"]["cpu_count"]
    assert set(r["search"]) == {"index", "in_process", "loopback_http"}
    assert set(r["gate_check"]) == {"allow", "consult_required"}
    for modes in r["gate_check"].values():
        assert set(modes) == {"in_process", "loopback_http"}
    stats = [
        *r["search"].values(),
        *(m for kind in r["gate_check"].values() for m in kind.values()),
    ]
    assert len(stats) == 7
    for s in stats:
        assert s["n"] == r["queries"] > 0  # one sample per timed call
        assert 0 < s["median_ms"] <= s["p95_ms"]
    report = format_report(r)
    m = r["machine"]
    for needle in ("30 documents", "median", "p95", m["platform"], m["processor"],
                   f"{m['cpu_count']} CPUs", m["python"],
                   "gate check (allow), in_process", "gate check (allow), loopback_http",
                   "gate check (consult_required), in_process",
                   "gate check (consult_required), loopback_http",
                   "search, index", "search, in_process", "search, loopback_http"):
        assert needle in report


def test_gate_verdict_mismatch_fails_the_measurement() -> None:
    class Resp:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, str]:
            return {"verdict": "allow"}

    _check_gate(Resp(), "allow")
    with pytest.raises(RuntimeError):
        _check_gate(Resp(), "consult_required")


def test_main_writes_nothing_without_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["latency", "--n", "20", "--repeats", "1"])
    main()
    assert list(tmp_path.iterdir()) == []
    assert "median" in capsys.readouterr().out
    out = tmp_path / "x" / "lat.json"
    monkeypatch.setattr("sys.argv", ["latency", "--n", "20", "--repeats", "1", "--out", str(out)])
    main()
    assert json.loads(out.read_text())["corpus_size"] == 20


@pytest.mark.parametrize(
    "name", ["results/results.json", "results/report.md", "results/receipt.json",
             "governance_results/ablation.json", "latency.py"]
)
def test_out_refuses_to_overwrite_benchmark_artifacts(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    import benchmarks.latency as lat

    target = Path(lat.__file__).resolve().parent / name
    before = target.read_bytes()
    argv = ["latency", "--n", "20", "--repeats", "1", "--out", str(target)]
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(SystemExit):
        main()
    assert target.read_bytes() == before


def test_out_refuses_unrelated_existing_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other = tmp_path / "notes.json"
    other.write_text("{}")
    monkeypatch.setattr("sys.argv", ["latency", "--n", "20", "--repeats", "1", "--out", str(other)])
    with pytest.raises(SystemExit):
        main()
    assert other.read_text() == "{}"
