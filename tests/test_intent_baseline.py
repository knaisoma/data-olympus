"""The #383 baseline harness runs and reports the classifier's known behaviour."""
from benchmarks.intent_baseline.run import evaluate, load_cases, wilson


def test_every_case_has_kind_and_label():
    for c in load_cases():
        assert c["kind"] in {"literal", "paraphrase", "negation", "ordinary", "action"}
        assert isinstance(c["governed"], bool)


def test_baseline_counts_per_kind():
    res = evaluate()["by_kind"]
    # Keyword vocabulary is caught; wording without a listed keyword is not.
    assert res["literal"]["missed"] == 0
    assert res["paraphrase"]["missed"] == res["paraphrase"]["gov"]
    # Topic mentions of a keyword in an ordinary task are false positives.
    assert res["negation"]["fp"] > 0
    assert res["ordinary"]["fp"] == 0


def test_wilson_interval_bounds():
    lo, hi = wilson(0, 10)
    assert lo == 0.0 and 0 < hi < 1
    assert wilson(0, 0) == (0.0, 1.0)
