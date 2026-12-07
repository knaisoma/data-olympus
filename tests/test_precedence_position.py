"""Issue #299: precedence between in-force documents at different tiers.

The position in docs/precedence.md is that tier carries no precedence and that
no behaviour changes. These tests pin that: a T1 and a T4 document that
conflict are both returned by kb_consult, in the same order whatever their
tier, and the position note exists and states its effect.
"""

from __future__ import annotations

from pathlib import Path

from data_olympus.enforce_policy import ConsultationLedger, IntentClassifier
from data_olympus.index import Index
from data_olympus.tools_enforce import kb_consult_fn

DOC = Path(__file__).resolve().parent.parent / "docs" / "precedence.md"
EM_DASH = chr(0x2014)


def _write(kb: Path, rel: str, *, id_: str, tier: str, body: str) -> None:
    p = kb / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        f"---\nid: {id_}\ntype: standard\nstatus: active\ntier: {tier}\n"
        f"category: foundation\ntitle: {id_}\n---\n# {id_}\n\n{body}\n",
        encoding="utf-8",
    )


def _consult(kb: Path, db: Path) -> list[str]:
    idx = Index(db)
    idx.build(kb, source_commit="x")
    resp = kb_consult_fn(
        idx=idx,
        classifier=IntentClassifier(),
        ledger=ConsultationLedger(),
        workspace="ws",
        intent="schema convention for widget docs",
        source_session="s1",
        agent_identity="tester",
        ttl_sec=3600,
        now=1000.0,
    )
    return [h.id for h in resp.rules]


def _conflicting_kb(root: Path, *, swap: bool) -> Path:
    kb = root / "kb"
    t1, t4 = ("T4", "T1") if swap else ("T1", "T4")
    _write(
        kb,
        "universal/foundation/a.md",
        id_="DOC-A",
        tier=t1,
        body="widget schema must always use tabs",
    )
    _write(
        kb,
        "universal/foundation/b.md",
        id_="DOC-B",
        tier=t4,
        body="widget schema must never use tabs",
    )
    return kb


def test_conflicting_t1_and_t4_documents_are_both_returned(tmp_path: Path) -> None:
    rules = _consult(_conflicting_kb(tmp_path, swap=False), tmp_path / "i.db")
    assert sorted(rules) == ["DOC-A", "DOC-B"]


def test_consult_order_does_not_depend_on_tier(tmp_path: Path) -> None:
    a = _consult(_conflicting_kb(tmp_path / "a", swap=False), tmp_path / "a.db")
    b = _consult(_conflicting_kb(tmp_path / "b", swap=True), tmp_path / "b.db")
    assert a == b


def test_position_note_states_position_and_effect() -> None:
    text = DOC.read_text(encoding="utf-8")
    assert EM_DASH not in text
    assert "Tier does not carry precedence" in text
    assert "## Effect on existing corpora" in text
    assert "are unchanged" in text
    assert "recommends no change" in text
    assert "The reader arbitrates" in text
    assert "The agent's judgement is the default" in text
