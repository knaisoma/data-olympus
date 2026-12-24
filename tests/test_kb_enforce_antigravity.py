"""Antigravity hook provider for the kb enforce installer (#574).

Antigravity's hooks.json schema is namespaced: the file maps hook names to
objects whose event keys hold handler lists directly (matcher is ignored for
SessionStart/PreInvocation/Stop). The provider merges one managed entry and
uninstalls only it, leaving operator entries untouched.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

HELPER = Path(__file__).resolve().parents[1] / "bin" / "_kb_enforce.py"

MANAGED = "data-olympus-enforce"


def _run(*args: str, env=None):
    return subprocess.run([sys.executable, str(HELPER), *args],
                          capture_output=True, text=True, env=env)


OPERATOR_ENTRY = {
    "my-linter-hook": {
        "PostToolUse": [
            {"matcher": "write_file",
             "hooks": [{"type": "command", "command": "./scripts/lint.sh",
                        "timeout": 10}]}]
    }
}


def test_install_writes_events_for_all_wired_surfaces(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(json.dumps(OPERATOR_ENTRY))
    r = _run("install", "--agent", "antigravity", "--settings", str(hooks_file))
    assert r.returncode == 0, r.stderr
    data = json.loads(hooks_file.read_text())
    # Operator entry survives untouched (acceptance: merge, not clobber).
    assert data["my-linter-hook"] == OPERATOR_ENTRY["my-linter-hook"]
    spec = data[MANAGED]
    assert spec["enabled"] is True
    # PreToolUse is the blocking gate; PreInvocation is the prompt hook that
    # injects governing rules (issue #574 suggested wiring).
    assert "PreToolUse" in spec
    assert "PreInvocation" in spec
    assert "SessionStart" in spec
    assert "Stop" in spec
    blob = json.dumps(spec)
    assert "--dialect antigravity" in blob
    assert "--agent antigravity" in blob  # consult audit records the agent


def test_install_managed_entry_matches_documented_schema(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    r = _run("install", "--agent", "antigravity", "--settings", str(hooks_file))
    assert r.returncode == 0, r.stderr
    spec = json.loads(hooks_file.read_text())[MANAGED]
    # Matcher-less events: handler objects directly under the event key, each
    # tagged with the managed marker (the file is a global namespace shared by
    # products, so per-handler tags are what uninstall keys on).
    for event in ("SessionStart", "PreInvocation", "Stop"):
        handlers = spec[event]
        assert isinstance(handlers, list) and len(handlers) == 1
        assert handlers[0][MANAGED] == "1"
        assert "matcher" not in handlers[0]
    # PreToolUse uses the {matcher, hooks:[handler]} block form.
    block = spec["PreToolUse"][0]
    assert block["matcher"] == "^(write_file|edit_file|run_command)$"
    assert block["hooks"][0][MANAGED] == "1"
    # Every handler sets a bounded timeout (platform default is 30s).
    for h in (spec["SessionStart"][0], spec["PreInvocation"][0],
              spec["Stop"][0], block["hooks"][0]):
        assert h.get("timeout")


def test_pretool_matcher_is_anchored(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    _run("install", "--agent", "antigravity", "--settings", str(hooks_file))
    m = json.loads(hooks_file.read_text())[MANAGED]["PreToolUse"][0]["matcher"]
    assert re.fullmatch(m, "write_file")
    assert re.fullmatch(m, "edit_file")
    assert re.fullmatch(m, "run_command")
    # No substring drift onto read-only or unrelated tools.
    assert not re.fullmatch(m, "read_file")
    assert not re.fullmatch(m, "edit_file_v2")
    assert not re.fullmatch(m, "run_command_async")


def test_install_is_idempotent(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    _run("install", "--agent", "antigravity", "--settings", str(hooks_file))
    first = json.loads(hooks_file.read_text())
    _run("install", "--agent", "antigravity", "--settings", str(hooks_file))
    second = json.loads(hooks_file.read_text())
    assert first == second  # one managed entry, never duplicated


def test_uninstall_removes_only_the_managed_entry(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(json.dumps(OPERATOR_ENTRY))
    _run("install", "--agent", "antigravity", "--settings", str(hooks_file))
    r = _run("uninstall", "--agent", "antigravity", "--settings", str(hooks_file))
    assert r.returncode == 0, r.stderr
    data = json.loads(hooks_file.read_text())
    assert MANAGED not in data
    assert "kb-enforce-hook" not in json.dumps(data)
    # Operator content is byte-identical after the round-trip.
    assert data == OPERATOR_ENTRY


def test_uninstall_without_target_is_noop(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    r = _run("uninstall", "--agent", "antigravity", "--settings", str(hooks_file))
    assert r.returncode == 0
    assert "nothing to uninstall" in r.stdout
    assert not hooks_file.exists()


def test_default_target_is_the_documented_global_path(tmp_path):
    import os
    env = {**os.environ, "KB_ENFORCE_HOME": str(tmp_path)}
    r = _run("install", "--agent", "antigravity", env=env)
    assert r.returncode == 0, r.stderr
    # Documented global location: ~/.gemini/config/hooks.json (NOT
    # ~/.gemini/settings.json, whose hooks the CLI does not load).
    assert (tmp_path / ".gemini" / "config" / "hooks.json").exists()


def test_status_reports_installed_and_not_installed(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    r = _run("status", "--agent", "antigravity", "--settings", str(hooks_file))
    assert r.returncode == 0
    assert "not installed" in r.stdout
    _run("install", "--agent", "antigravity", "--settings", str(hooks_file))
    r = _run("status", "--agent", "antigravity", "--settings", str(hooks_file))
    assert "installed, tier=hard" in r.stdout


def test_mode_soft_skips_the_blocking_gate(tmp_path):
    hooks_file = tmp_path / "hooks.json"
    r = _run("install", "--agent", "antigravity", "--mode", "soft",
             "--settings", str(hooks_file))
    assert r.returncode == 0, r.stderr
    spec = json.loads(hooks_file.read_text())[MANAGED]
    assert "PreToolUse" not in spec       # advisory only: no block
    assert "PreInvocation" in spec        # rule injection stays


def _load_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_kb_enforce_ag", HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_doctor_fails_when_managed_entry_absent(tmp_path, monkeypatch) -> None:
    """The platform fails open silently, so doctor must catch a missing or
    broken install (acceptance: hook failure is reported by doctor)."""
    mod = _load_module()
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text("{}")
    fake_bin = tmp_path / "kb-enforce-hook"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(mod, "HOOK_BIN", str(fake_bin))
    monkeypatch.setenv("KB_ENDPOINT", "http://127.0.0.1:1")
    prov = mod.AntigravityProvider()
    rc = prov.doctor(hooks_file)
    assert rc != 0


def test_doctor_fails_when_dispatcher_not_executable(tmp_path, monkeypatch) -> None:
    """A non-executable dispatcher on Antigravity means the hook never runs and
    the agent never hears about it; doctor must surface it."""
    mod = _load_module()
    hooks_file = tmp_path / "hooks.json"
    prov = mod.AntigravityProvider()
    prov.install(hooks_file)
    dead_bin = tmp_path / "kb-enforce-hook"
    dead_bin.write_text("#!/bin/sh\n")
    dead_bin.chmod(0o644)  # present but NOT executable
    monkeypatch.setattr(mod, "HOOK_BIN", str(dead_bin))
    monkeypatch.setenv("KB_ENDPOINT", "http://127.0.0.1:1")
    rc = prov.doctor(hooks_file)
    assert rc != 0


def test_doctor_warns_when_gate_missing_from_entry(tmp_path, monkeypatch) -> None:
    """A hand-edited entry that lost PreToolUse is ungated; doctor says so."""
    import contextlib
    import io
    mod = _load_module()
    hooks_file = tmp_path / "hooks.json"
    prov = mod.AntigravityProvider()
    prov.install(hooks_file)
    data = json.loads(hooks_file.read_text())
    del data[mod.MARKER]["PreToolUse"]
    hooks_file.write_text(json.dumps(data))
    fake_bin = tmp_path / "kb-enforce-hook"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(mod, "HOOK_BIN", str(fake_bin))
    monkeypatch.setenv("KB_ENDPOINT", "http://127.0.0.1:1")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = prov.doctor(hooks_file)
    assert rc != 0
    assert "no PreToolUse" in buf.getvalue()


def test_doctor_reports_fail_open_caveat(tmp_path, monkeypatch) -> None:
    import contextlib
    import io
    mod = _load_module()
    hooks_file = tmp_path / "hooks.json"
    prov = mod.AntigravityProvider()
    prov.install(hooks_file)
    fake_bin = tmp_path / "kb-enforce-hook"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(mod, "HOOK_BIN", str(fake_bin))
    monkeypatch.setenv("KB_ENDPOINT", "http://127.0.0.1:1")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        prov.doctor(hooks_file)
    assert "fail OPEN" in buf.getvalue()


def test_antigravity_name_collision_preserves_operator_entry(tmp_path):
    mod = _load_module()
    provider = mod.AntigravityProvider()
    target = tmp_path / "hooks.json"
    original = {MANAGED: OPERATOR_ENTRY["my-linter-hook"]}
    target.write_text(json.dumps(original))
    assert provider.install(target) == 0
    installed = json.loads(target.read_text())
    assert installed[MANAGED] == original[MANAGED]
    assert provider.install(target) == 0
    assert json.loads(target.read_text()) == installed
    assert provider.uninstall(target) == 0
    assert json.loads(target.read_text()) == original


def test_antigravity_preserves_untagged_handlers_in_mixed_entry(tmp_path):
    mod = _load_module()
    provider = mod.AntigravityProvider()
    target = tmp_path / "hooks.json"
    provider.install(target)
    entry = json.loads(target.read_text())[MANAGED]
    other = {"command": "./user-task"}
    entry["Stop"].append(other)
    entry["PreToolUse"][0]["hooks"].append(other)
    target.write_text(json.dumps({"renamed": entry}))
    assert provider.install(target) == 0
    assert provider.uninstall(target) == 0
    retained = json.loads(target.read_text())["renamed"]
    assert retained["Stop"] == [other]
    assert retained["PreToolUse"][0]["hooks"] == [other]
    assert "PreInvocation" not in retained


def test_antigravity_doctor_checks_active_gate_with_healthy_endpoint(tmp_path, monkeypatch):
    import shlex

    mod = _load_module()
    dispatcher = tmp_path / "path with spaces" / "kb-enforce-hook"
    dispatcher.parent.mkdir()
    dispatcher.write_text("#!/bin/sh\n")
    dispatcher.chmod(0o755)
    monkeypatch.setattr(mod, "HOOK_BIN", str(dispatcher))
    monkeypatch.setattr(mod, "_doctor_endpoint", lambda: (True, "reachable"))
    prov = mod.AntigravityProvider()
    target = tmp_path / "hooks.json"
    prov.install(target)
    assert prov.doctor(target) == 0
    initial = target.read_text()
    for change in (
        lambda spec: spec.update(enabled=False),
        lambda spec: spec.update(PreToolUse=[]),
        lambda spec: spec["PreToolUse"][0].update(matcher="^read_file$"),
        lambda spec: spec["PreToolUse"][0]["hooks"][0].pop("command"),
        lambda spec: spec["PreToolUse"][0]["hooks"][0].update(command="false"),
        lambda spec: spec["PreToolUse"][0]["hooks"][0].update({MANAGED: "old"}),
    ):
        data = json.loads(initial)
        change(data[MANAGED])
        target.write_text(json.dumps(data))
        assert prov.doctor(target) != 0
    block = json.loads(initial)[MANAGED]["PreToolUse"][0]
    assert shlex.split(block["hooks"][0]["command"])[0] == str(dispatcher)
