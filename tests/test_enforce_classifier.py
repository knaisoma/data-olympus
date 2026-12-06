"""Tests for the heuristic intent classifier."""
from __future__ import annotations

from data_olympus.enforce_policy import IntentClassifier


def test_keyword_in_intent_is_governed() -> None:
    c = IntentClassifier()
    r = c.classify(intent="should we add a new logging library here?")
    assert r.is_governed_decision is True
    assert any(s.startswith("keyword:") for s in r.signals)


def test_plain_chat_is_not_governed() -> None:
    c = IntentClassifier()
    r = c.classify(intent="what time is it?")
    assert r.is_governed_decision is False
    assert r.signals == []


def test_dependency_manifest_path_is_governed() -> None:
    c = IntentClassifier()
    r = c.classify(action_path="/home/me/proj/pyproject.toml")
    assert r.is_governed_decision is True
    assert any(s.startswith("path:") for s in r.signals)


def test_ordinary_source_edit_is_not_governed_by_path_alone() -> None:
    c = IntentClassifier()
    r = c.classify(action_path="/home/me/proj/src/util/strings.py")
    assert r.is_governed_decision is False


def test_file_write_quoting_install_command_is_not_governed() -> None:
    c = IntentClassifier()
    r = c.classify(
        intent="update the readme",
        action_path="docs/install.md",
        action_diff="To install, run:\n\n    pip install data-olympus\n",
    )
    assert r.is_governed_decision is False
    assert r.signals == []


def test_bash_command_with_install_fragment_is_governed() -> None:
    c = IntentClassifier()
    r = c.classify(action_diff="pip install data-olympus")
    assert r.is_governed_decision is True
    assert "command:pip install" in r.signals
    r = c.classify(action_path="", action_diff="pip install data-olympus")
    assert "command:pip install" in r.signals


def test_write_to_governed_path_is_still_governed_with_install_content() -> None:
    c = IntentClassifier()
    r = c.classify(action_path="pyproject.toml", action_diff="pip install x")
    assert r.is_governed_decision is True
    assert any(s.startswith("path:") for s in r.signals)
    assert "command:pip install" not in r.signals


def test_non_file_write_tool_with_ungoverned_path_keeps_command_signal() -> None:
    c = IntentClassifier()
    tools = ("Bash", "bash", "shell", "run_shell_command", "local_shell", "patch",
             "apply_patch", "", "SomeNewTool")
    for tool in tools:
        r = c.classify(
            action_path="docs/notes.md", action_diff="pip install x", tool_name=tool,
        )
        assert "command:pip install" in r.signals, tool


def test_file_write_tools_with_ungoverned_path_are_not_governed() -> None:
    c = IntentClassifier()
    for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit", "write_file", "replace"):
        r = c.classify(
            action_path="docs/notes.md", action_diff="pip install x", tool_name=tool,
        )
        assert r.is_governed_decision is False, tool
