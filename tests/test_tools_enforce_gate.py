# tests/test_tools_enforce_gate.py
"""Tests for kb_gate_check_fn under KB_GATE_CLEARANCE=pair, the pre-#296 rule,
which must keep reproducing these results unchanged."""
from __future__ import annotations

from data_olympus.audit_log import AuditLog
from data_olympus.enforce_policy import (
    GATE_CLEARANCE_PAIR,
    ConsultationLedger,
    IntentClassifier,
)
from data_olympus.tools_enforce import kb_gate_check_fn


def test_non_governed_action_allows_without_consult() -> None:
    resp = kb_gate_check_fn(
        classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="proj", session_id="s1", tool_name="Edit",
        action_path="/p/src/util/strings.py", action_diff="",
        now=1000.0, ttl_sec=300.0, clearance=GATE_CLEARANCE_PAIR,
    )
    assert resp.verdict == "allow"


def test_governed_action_without_consult_requires_consult(tmp_path) -> None:
    al = AuditLog(log_path=str(tmp_path / "events.log"))
    resp = kb_gate_check_fn(
        classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="proj", session_id="s1", tool_name="Edit",
        action_path="/p/pyproject.toml", action_diff="",
        now=1000.0, ttl_sec=300.0, audit_log=al, clearance=GATE_CLEARANCE_PAIR,
    )
    assert resp.verdict == "consult_required"
    events = list(al.iter_filtered())
    assert any(e["event_type"] == "gate_block" for e in events)


def test_governed_action_with_fresh_consult_allows() -> None:
    led = ConsultationLedger()
    led.record(session_id="s1", workspace="proj", rule_ids=[], now=1000.0)
    resp = kb_gate_check_fn(
        classifier=IntentClassifier(), ledger=led,
        workspace="proj", session_id="s1", tool_name="Edit",
        action_path="/p/pyproject.toml", action_diff="",
        now=1100.0, ttl_sec=300.0, clearance=GATE_CLEARANCE_PAIR,
    )
    assert resp.verdict == "allow"


# The hook maps Write.content, Edit.new_string and Bash.command to action_diff,
# and Write/Edit file_path to action_path (Bash and OpenCode patch carry no path).
_INSTALL_TEXT = "To install, run:\n\n    pip install data-olympus\n"


def _gate(tool_name: str, action_path: str | None, action_diff: str):
    return kb_gate_check_fn(
        classifier=IntentClassifier(), ledger=ConsultationLedger(),
        workspace="proj", session_id="s1", tool_name=tool_name,
        action_path=action_path, action_diff=action_diff,
        now=1000.0, ttl_sec=300.0, clearance=GATE_CLEARANCE_PAIR,
    )


def test_write_content_quoting_install_command_to_ungoverned_path_allows() -> None:
    assert _gate("Write", "/p/docs/install.md", _INSTALL_TEXT).verdict == "allow"


def test_edit_new_string_quoting_install_command_to_ungoverned_path_allows() -> None:
    assert _gate("Edit", "/p/docs/install.md", "    pip install data-olympus").verdict == "allow"


def test_bash_install_command_still_requires_consult() -> None:
    for tool in ("Bash", "bash"):
        assert _gate(tool, None, "pip install data-olympus").verdict == "consult_required"
        assert _gate(tool, "", "pip install data-olympus").verdict == "consult_required"


def test_write_and_edit_to_governed_path_still_require_consult() -> None:
    for tool in ("Write", "Edit"):
        resp = _gate(tool, "/p/pyproject.toml", "pip install x")
        assert resp.verdict == "consult_required"


def test_bash_install_with_ungoverned_affected_path_still_requires_consult() -> None:
    for tool in ("Bash", "bash", "patch"):
        resp = _gate(tool, "/p/docs/install.md", "pip install data-olympus")
        assert resp.verdict == "consult_required", tool


def test_antigravity_edit_file_content_is_not_a_command() -> None:
    assert _gate("edit_file", "/p/docs/install.md", _INSTALL_TEXT).verdict == "allow"
    assert _gate("edit_file", "/p/pyproject.toml", "x").verdict == "consult_required"
    assert _gate("run_command", None, "pip install example").verdict == "consult_required"
