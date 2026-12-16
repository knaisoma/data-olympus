#!/usr/bin/env python3
"""Install one wheel in isolation and exercise its public runtime surface."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

_MCP_PROBE = r"""
import asyncio
import sys

from fastmcp import Client

CORE = {
    "kb_consult", "kb_search", "kb_get", "kb_health", "kb_gate_check",
    "kb_record_event", "kb_session_recap",
}
SEARCH = CORE | {"agora_inbox", "tool_search", "call_tool"}

async def probe() -> None:
    endpoint, mode = sys.argv[1:3]
    async with Client(endpoint + "/mcp", timeout=20) as client:
        names = {tool.name for tool in await client.list_tools()}
        if mode == "search":
            assert names == SEARCH, names
            hidden = await client.call_tool("kb_outline", {})
            assert "tiers" in str(hidden.data), hidden
        else:
            assert names > CORE, names
            assert "kb_outline" in names, names
            assert "tool_search" not in names, names
            assert "call_tool" not in names, names

asyncio.run(probe())
"""

_PACKAGE_PROBE = r"""
from data_olympus import setup_wizard

root = setup_wizard.bin_root()
required = {
    "kb",
    "kb-enforce-hook",
    "_kb_enforce.py",
    "_kb_agora.py",
    "_kb_fallback.py",
    "_kb_detect_workspace.sh",
    "opencode/data-olympus-gate.ts",
}
missing = sorted(name for name in required if not (root / name).is_file())
assert not missing, missing
assert root.name == "_bin", root

# The write pipeline's writing-rule gate (#283) imports its rules from the
# installed package, not from a repository checkout.
from data_olympus.writing_rules import added_line_findings

findings = added_line_findings(preimage="", postimage="a \u2014 b\n")
assert [f.rule for f in findings] == ["em-dash"], findings
"""

_VERSION_PROBE = r"""
from importlib.metadata import version
import sys

actual = version("data-olympus")
expected = sys.argv[1]
if actual != expected:
    raise SystemExit(f"installed version mismatch: expected {expected}, got {actual}")

# The isolated install must run on the requested interpreter line, so a job
# that claims 3.15 installation coverage really exercised 3.15.
running = "{}.{}".format(*sys.version_info[:2])
wanted = sys.argv[2]
if running != wanted and not running.startswith(wanted + "."):
    raise SystemExit(f"interpreter mismatch: expected {wanted}, got {running}")
"""


def _run(command: list[str], *, cwd: Path, env: dict[str, str]) -> str:
    completed = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"command failed ({completed.returncode}): {' '.join(command)}\n"
            f"{completed.stdout}{completed.stderr}"
        )
    return completed.stdout


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _wait_for_health(endpoint: str, process: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 45
    url = endpoint + "/api/v1/health"
    last_error = "server did not answer"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"server exited before health check with {process.returncode}")
        try:
            with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310
                if response.status == 200:
                    return
                last_error = f"HTTP {response.status}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"server health timeout: {last_error}")


def _stop(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def _git_init(bundle: Path, env: dict[str, str]) -> None:
    for command in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.name", "Wheel Smoke"],
        ["git", "config", "user.email", "wheel-smoke@localhost"],
        ["git", "add", "."],
        ["git", "commit", "-q", "-m", "test: initialize wheel smoke bundle"],
    ):
        _run(command, cwd=bundle, env=env)


def _server_env(
    base: dict[str, str], scratch: Path, bundle: Path, port: int, mode: str,
) -> dict[str, str]:
    env = dict(base)
    env.update(
        {
            "KB_MAIN_PATH": str(bundle),
            "KB_INDEX_PATH": str(scratch / f"index-{mode}.db"),
            "KB_REMOTE_URL": "",
            "KB_WORKTREE_ROOT": str(scratch / f"worktrees-{mode}"),
            "KB_PENDING_ROOT": str(scratch / f"pending-{mode}"),
            "KB_PUSH_QUEUE_ROOT": str(scratch / f"push-queue-{mode}"),
            "KB_AUDIT_LOG_PATH": str(scratch / f"audit-{mode}.log"),
            "KB_LEDGER_PATH": str(scratch / f"ledger-{mode}.json"),
            "KB_AGORA_STATE_PATH": str(scratch / f"agora-{mode}.db"),
            "KB_AGORA_AUDIT_LOG_PATH": str(scratch / f"agora-{mode}.log"),
            "KB_HTTP_PORT": str(port),
            "KB_TOOL_DISCOVERY_MODE": mode,
            "KB_DISABLE_VERSION_CHECK": "1",
            "KB_SYNC_INTERVAL_SEC": "3600",
        }
    )
    return env


def _probe_server(
    *, python: Path, server: Path, cli: Path, scratch: Path,
    bundle: Path, base_env: dict[str, str], mode: str,
) -> None:
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    env = _server_env(base_env, scratch, bundle, port, mode)
    log_path = scratch / f"server-{mode}.log"
    with log_path.open("w+", encoding="utf-8") as log:
        process = subprocess.Popen(
            [str(server)],
            cwd=scratch,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            _wait_for_health(endpoint, process)
            _run([str(python), "-c", _MCP_PROBE, endpoint, mode], cwd=scratch, env=env)
            if mode == "search":
                doctor = _run(
                    [
                        str(cli), "setup", "--check", "--no-version-check",
                        "--endpoint", endpoint,
                    ],
                    cwd=scratch,
                    env=env,
                )
                if "reachable (HTTP 200)" not in doctor:
                    raise RuntimeError("setup doctor did not confirm the live endpoint")
        except Exception as exc:
            log.flush()
            log.seek(0)
            raise RuntimeError(f"{exc}\nserver log:\n{log.read()}") from exc
        finally:
            _stop(process)


def _probe_writing_rules(
    *, server: Path, scratch: Path, bundle: Path, base_env: dict[str, str],
) -> None:
    """The wheel-installed server refuses an offending write in enforce mode
    (#283): the packaged rules are wired into the running write pipeline, with
    no repository checkout on the path."""
    remote = scratch / "remote.git"
    _run(["git", "clone", "-q", "--bare", str(bundle), str(remote)],
         cwd=scratch, env=base_env)
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    env = _server_env(base_env, scratch, bundle, port, "write")
    env.update({"KB_REMOTE_URL": str(remote), "KB_WRITING_RULES_MODE": "enforce",
                "KB_TOOL_DISCOVERY_MODE": "all"})
    log_path = scratch / "server-write.log"
    with log_path.open("w+", encoding="utf-8") as log:
        process = subprocess.Popen(
            [str(server)], cwd=scratch, env=env, stdout=log,
            stderr=subprocess.STDOUT, text=True,
        )
        try:
            _wait_for_health(endpoint, process)
            body = json.dumps({
                "text": "a memory \u2014 with a dash", "tags": [],
                "source_session": "wheel-smoke", "agent_identity": "smoke",
                "confidence": 0.9,
            }).encode()
            request = urllib.request.Request(
                endpoint + "/api/v1/propose/memory", data=body,
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
                    code, payload = response.status, response.read()
            except urllib.error.HTTPError as exc:
                code, payload = exc.code, exc.read()
            result = json.loads(payload)
            if code != 422 or result.get("status") != "rejected_writing_rule":
                raise RuntimeError(
                    f"writing-rule probe expected 422 rejected_writing_rule, "
                    f"got {code} {result}")
        except Exception as exc:
            log.flush()
            log.seek(0)
            raise RuntimeError(f"{exc}\nserver log:\n{log.read()}") from exc
        finally:
            _stop(process)


# The interpreter the isolated install uses unless --python says otherwise.
# Release workflows build and smoke-test on this floor version; the CI test
# jobs for newer interpreters pass their own version explicitly.
DEFAULT_PYTHON = "3.13"


def run(
    artifact: Path, root: Path, expected_version: str, python: str = DEFAULT_PYTHON,
) -> None:
    artifact = artifact.resolve()
    is_distribution = artifact.suffix == ".whl" or artifact.name.endswith(".tar.gz")
    if not artifact.is_file() or not is_distribution:
        raise ValueError(f"distribution artifact does not exist: {artifact}")
    # Other interpreter and artifact checks can run in this checkout at once.
    parent = root / "to-delete"
    parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="wheel-smoke-", dir=parent))
    try:
        venv = scratch / "venv"
        base_env = dict(os.environ)
        _run(["uv", "venv", "--python", python, str(venv)], cwd=root, env=base_env)
        interpreter = venv / "bin" / "python"
        _run(
            ["uv", "pip", "install", "--python", str(interpreter), str(artifact)],
            cwd=root,
            env=base_env,
        )
        bin_dir = venv / "bin"
        cli = bin_dir / "data-olympus"
        server = bin_dir / "data-olympus-mcp"
        isolated_env = dict(base_env)
        isolated_env["PATH"] = str(bin_dir) + os.pathsep + base_env.get("PATH", "")
        isolated_env["HOME"] = str(scratch / "home")
        _run(
            [str(interpreter), "-c", _VERSION_PROBE, expected_version, python],
            cwd=scratch,
            env=isolated_env,
        )
        _run([str(cli), "--help"], cwd=scratch, env=isolated_env)
        _run([str(server), "--help"], cwd=scratch, env=isolated_env)
        _run([str(interpreter), "-c", _PACKAGE_PROBE], cwd=scratch, env=isolated_env)

        bundle = scratch / "kb"
        shutil.copytree(root / "example-bundle", bundle)
        _git_init(bundle, isolated_env)
        _probe_server(
            python=interpreter,
            server=server,
            cli=cli,
            scratch=scratch,
            bundle=bundle,
            base_env=isolated_env,
            mode="search",
        )
        _probe_server(
            python=interpreter,
            server=server,
            cli=cli,
            scratch=scratch,
            bundle=bundle,
            base_env=isolated_env,
            mode="all",
        )
        _probe_writing_rules(
            server=server, scratch=scratch, bundle=bundle, base_env=isolated_env,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="smoke_installed_wheel")
    parser.add_argument("--artifact", "--wheel", dest="artifact", required=True, type=Path)
    parser.add_argument("--expected-version", required=True)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument(
        "--python", default=DEFAULT_PYTHON,
        help=f"interpreter version for the isolated install (default {DEFAULT_PYTHON})",
    )
    args = parser.parse_args(argv)
    run(args.artifact, args.root.resolve(), args.expected_version, args.python)
    print("installed artifact smoke: ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
