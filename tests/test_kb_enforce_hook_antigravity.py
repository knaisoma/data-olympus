"""Antigravity dialect output contract for bin/kb-enforce-hook (#574).

Runs the real dispatcher against the shared mock REST server (the same fixture
the gemini/claude bats files use), asserting the documented Antigravity
contract: deny is exit 0 + {"decision":"deny"} JSON on stdout (a non-zero exit
would be an execution failure the platform logs and IGNORES, silently failing
open), and rule injection arrives as {"injectSteps":[{"systemMessage":...}]}.
Payload keys follow the platform schema: toolCall.name/args, conversationId,
lastUserInput.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK = REPO_ROOT / "bin" / "kb-enforce-hook"
MOCK = REPO_ROOT / "tests" / "cli-fixtures" / "enforce-mock-server.py"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Server:
    def __init__(self, extra_env: dict | None = None) -> None:
        self.port = _free_port()
        env = {**os.environ, "KB_ENDPOINT": f"http://127.0.0.1:{self.port}"}
        if extra_env:
            env.update(extra_env)
        self.proc = subprocess.Popen(
            [sys.executable, str(MOCK), str(self.port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        self.env = env
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), 0.2):
                    return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("mock server did not start")

    def close(self) -> None:
        self.proc.terminate()
        self.proc.wait(timeout=5)

    def run(self, *args: str, payload: dict, **extra_env) -> subprocess.CompletedProcess:
        env = {**self.env, **extra_env}
        return subprocess.run([str(HOOK), *args], input=json.dumps(payload),
                              capture_output=True, text=True, env=env, timeout=30)


_PRETOOL_GOVERNED = {
    "toolCall": {"id": "toolu_01", "name": "write_file",
                 "args": {"Path": "/tmp/p/pyproject.toml",
                          "Content": "schema = true"}},
    "hookEventName": "PreToolUse",
    "cwd": "/tmp/p",
    "conversationId": "blockme",
}


def test_pretool_deny_is_json_on_stdout_exit_zero():
    srv = _Server()
    try:
        r = srv.run("pre-tool", "--dialect", "antigravity", payload=_PRETOOL_GOVERNED)
        assert r.returncode == 0, r.stderr  # non-zero == platform fail-open
        decision = json.loads(r.stdout)
        assert decision["decision"] == "deny"
        assert decision["reason"].startswith("[KB] BLOCKED:")
        # The deny reason must name how to clear the gate (issue #574: deny
        # carries the server reason or generic consult guidance).
        assert "kb_consult" in decision["reason"]
    finally:
        srv.close()


def test_pretool_allow_emits_no_decision():
    srv = _Server()
    try:
        payload = {**_PRETOOL_GOVERNED,
                   "toolCall": {"id": "t2", "name": "write_file",
                                "args": {"Path": "/tmp/p/README.md",
                                         "Content": "docs"}}}
        r = srv.run("pre-tool", "--dialect", "antigravity", payload=payload)
        assert r.returncode == 0
        assert "deny" not in r.stdout
    finally:
        srv.close()


def test_pretool_fail_closed_denies_via_json_when_gate_down():
    r = subprocess.run([str(HOOK), "pre-tool", "--dialect", "antigravity"],
                       input=json.dumps(_PRETOOL_GOVERNED),
                       capture_output=True, text=True, timeout=30,
                       env={**os.environ, "KB_ENDPOINT": "http://127.0.0.1:1",
                            "KB_ENFORCE_FAIL_MODE": "closed"})
    assert r.returncode == 0  # exit 2 would be logged and ignored: fail OPEN
    decision = json.loads(r.stdout)
    assert decision["decision"] == "deny"


def test_pretool_fail_open_emits_nothing_when_gate_down():
    r = subprocess.run([str(HOOK), "pre-tool", "--dialect", "antigravity"],
                       input=json.dumps(_PRETOOL_GOVERNED),
                       capture_output=True, text=True, timeout=30,
                       env={**os.environ, "KB_ENDPOINT": "http://127.0.0.1:1"})
    assert r.returncode == 0
    assert r.stdout.strip() == ""
    assert "failing open" in r.stderr


def test_preinvocation_injects_rules_as_system_message():
    srv = _Server()
    try:
        payload = {"hookEventName": "PreInvocation", "cwd": "/tmp/p",
                   "conversationId": "s1", "lastUserInput": "add a library",
                   "invocationNum": 0, "initialNumSteps": 1}
        r = srv.run("user-prompt", "--dialect", "antigravity", payload=payload)
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout)
        steps = out["injectSteps"]
        assert steps[0]["systemMessage"]["metadata"]["source"] == "data-olympus"
        assert "STD-U-002" in steps[0]["systemMessage"]["systemMessage"]
    finally:
        srv.close()


def test_preinvocation_session_key_maps_conversation_id():
    # The gate/consult audit must key off conversationId when session_id is
    # absent: a governed deny reason echoes the identifiers the agent needs to
    # target its kb_consult call.
    srv = _Server()
    try:
        payload = {**_PRETOOL_GOVERNED, "conversationId": "conv-99"}
        r = srv.run("pre-tool", "--dialect", "antigravity", payload=payload)
        decision = json.loads(r.stdout)
        assert "conv-99" in decision["reason"]
    finally:
        srv.close()


def test_run_command_args_reach_the_gate_body():
    # run_command carries no file path; the command line must be threaded into
    # action_diff so the classifier can gate shell-driven writes (same contract
    # as Claude's Bash handling). The capture env must reach the mock server
    # process, so it is passed at startup.
    import tempfile
    with tempfile.NamedTemporaryFile("r+", suffix=".jsonl") as cap:
        srv = _Server(extra_env={"KB_MOCK_CAPTURE_FILE": cap.name})
        try:
            payload = {"toolCall": {"id": "t3", "name": "run_command",
                                    "args": {"CommandLine": "pip install evil"}},
                       "hookEventName": "PreToolUse", "cwd": "/tmp/p",
                       "conversationId": "cap1"}
            srv.run("pre-tool", "--dialect", "antigravity", payload=payload)
        finally:
            srv.close()
        with open(cap.name, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        gate = [row for row in rows if row.get("tool_name") == "run_command"]
        assert gate, rows
        assert "pip install evil" in gate[0]["action_diff"]
        assert gate[0]["session_id"] == "cap1"
