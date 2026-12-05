"""#305: the research note must answer each acceptance criterion."""

from __future__ import annotations

from pathlib import Path

NOTE = Path(__file__).resolve().parent.parent / "docs" / "research" / "cas-granularity.md"


def _text() -> str:
    return NOTE.read_text(encoding="utf-8")


def test_note_gives_a_recommendation() -> None:
    assert "## Recommendation" in _text()
    assert "Keep the whole-file" in _text()


def test_note_states_whitespace_and_real_change_outcomes() -> None:
    text = _text()
    assert "Whitespace-only edit" in text
    assert "Real change" in text
    assert "Current check" in text


def test_note_records_follow_up_decision_and_test_pair() -> None:
    text = _text()
    assert "No follow-up issue is opened" in text
    assert "reflow" in text and "real drift" in text


def test_note_has_no_em_dash() -> None:
    assert "—" not in _text()
