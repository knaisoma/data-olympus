"""#305: the research note must answer each acceptance criterion."""

from __future__ import annotations

import re
from pathlib import Path

NOTE = Path(__file__).resolve().parent.parent / "docs" / "research" / "cas-granularity.md"


def _text() -> str:
    return NOTE.read_text(encoding="utf-8")


def _section(heading: str) -> str:
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", _text(), re.S | re.M)
    assert match, heading
    return match.group(1)


def test_note_gives_a_recommendation_with_reasons() -> None:
    body = _section("Recommendation")
    assert "Keep the whole-file" in body
    assert "no evidence" in body.lower()
    assert "one governing rule per document" in body


def test_note_records_the_evidence_considered() -> None:
    body = _section("Evidence considered")
    for source in ("openai/codex#40575", "deftai/directive#3637"):
        assert source in _text()
    assert "rejected_stale_base" in body
    assert "No rejection-rate data" in body
    assert "check_cas" in _text()


def test_note_states_each_outcome_per_option() -> None:
    heading = "Whitespace-only edit and real change, now and under the options"
    rows = {
        line.split("|")[1].strip(): [c.strip() for c in line.split("|")[2:-1]]
        for line in _section(heading).splitlines()
        if line.startswith("|") and not line.startswith("|---")
    }
    # columns: current check, normalised frontmatter, section or field unit
    assert rows["Whitespace-only edit in frontmatter formatting"][0] == "Rejected as stale"
    assert rows["Whitespace-only edit in frontmatter formatting"][1] == "Passes"
    assert rows["Whitespace-only edit in the body"][0] == "Rejected as stale"
    assert rows["Whitespace-only edit in the body"][1].startswith("Rejected")
    assert rows["Real change in the field or section being written"] == [
        "Rejected as stale", "Rejected", "Rejected"]
    assert rows["Real change in a different section or field"][0] == "Rejected as stale"
    assert rows["Real change in a different section or field"][2] == "Passes"


def test_note_records_follow_up_decision_and_test_pair() -> None:
    text = " ".join(_text().split())
    assert "No follow-up issue is opened" in text
    assert "the reflow that passes" in text
    assert "the real drift that fails" in text
    assert "test_cas_whole_file_compare_per_marker" in text


def test_note_has_no_em_dash() -> None:
    assert "\u2014" not in _text()
