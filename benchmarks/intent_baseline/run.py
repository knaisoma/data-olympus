"""Baseline for issue #383: how often does IntentClassifier miss a task that a
human would call governed, on the hand-labelled set in labelled.yaml.

Run: uv run python -m benchmarks.intent_baseline.run
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import yaml

from data_olympus.enforce_policy import IntentClassifier

LABELLED = Path(__file__).with_name("labelled.yaml")


def load_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = yaml.safe_load(LABELLED.read_text())["cases"]
    return cases


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson interval for a proportion k/n."""
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def evaluate(cases: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    cases = cases if cases is not None else load_cases()
    clf = IntentClassifier()
    rows: dict[str, dict[str, int]] = {}
    missed: list[dict[str, Any]] = []
    for c in cases:
        got = clf.classify(
            intent=c.get("intent", ""),
            action_path=c.get("action_path"),
            action_diff=c.get("action_diff", ""),
        ).is_governed_decision
        r = rows.setdefault(c["kind"], {"gov": 0, "missed": 0, "ord": 0, "fp": 0})
        if c["governed"]:
            r["gov"] += 1
            if not got:
                r["missed"] += 1
                missed.append(c)
        else:
            r["ord"] += 1
            if got:
                r["fp"] += 1
    total = {k: sum(r[k] for r in rows.values()) for k in ("gov", "missed", "ord", "fp")}
    return {
        "by_kind": rows,
        "total": total,
        "missed_rate": total["missed"] / total["gov"],
        "missed_ci": wilson(total["missed"], total["gov"]),
        "fp_rate": total["fp"] / total["ord"],
        "fp_ci": wilson(total["fp"], total["ord"]),
        "missed_cases": missed,
    }


def main() -> None:
    res = evaluate()
    print("kind        governed missed  ordinary false-pos")
    for kind, r in res["by_kind"].items():
        print(f"{kind:<11} {r['gov']:>8} {r['missed']:>6} {r['ord']:>9} {r['fp']:>9}")
    t = res["total"]
    lo, hi = res["missed_ci"]
    print(f"missed-governed rate: {t['missed']}/{t['gov']} = {res['missed_rate']:.1%} "
          f"(95% CI {lo:.1%} to {hi:.1%})")
    lo, hi = res["fp_ci"]
    print(f"false-positive rate:  {t['fp']}/{t['ord']} = {res['fp_rate']:.1%} "
          f"(95% CI {lo:.1%} to {hi:.1%})")
    print("missed:")
    for c in res["missed_cases"]:
        print("  -", c.get("intent") or c.get("action_path") or c.get("action_diff"))


if __name__ == "__main__":
    main()
