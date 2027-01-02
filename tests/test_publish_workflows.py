"""Syntactic and structural checks on the packaging and release workflows.

Keeps the release wiring honest without needing a live GitHub Actions run:
- the workflow YAML parses;
- the pull request packaging dry run builds, checks and never uploads;
- stable promotion publishes the MCP registry entry last, with OIDC only.
"""

from __future__ import annotations

from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[1]
_WF = _ROOT / ".github" / "workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((_WF / name).read_text())


def test_all_workflow_yaml_parses():
    for wf in _WF.glob("*.y*ml"):
        assert yaml.safe_load(wf.read_text()) is not None, wf.name


def test_reusable_build_runs_twine_check():
    doc = _load("publish-python-build.yml")
    build = doc["jobs"]["build"]
    cmds = " ".join(str(s.get("run", "")) for s in build["steps"])
    assert "twine check" in cmds
    assert "uv build" in cmds


def test_package_dry_run_does_not_upload():
    doc = _load("package-dry-run.yml")
    triggers = doc.get("on", doc.get(True))  # PyYAML 1.1 may parse `on` as true.
    assert set(triggers) == {"pull_request"}
    assert doc["permissions"] == {}
    assert set(doc["jobs"]) == {"dry-run"}
    dry = doc["jobs"]["dry-run"]
    assert dry["uses"] == "./.github/workflows/publish-python-build.yml"
    assert dry["permissions"] == {"contents": "read"}
    # The ref comes from the event's commit, never from event body fields.
    assert dry["with"] == {"ref": "${{ github.sha }}"}
    build_only = _load("publish-python-build.yml")
    assert set(build_only["jobs"]) == {"build"}
    assert "id-token" not in str(build_only)
    assert "pypa/gh-action-pypi-publish" not in str(build_only)


def test_stable_promotion_publishes_the_mcp_registry_entry_last() -> None:
    """Issue #303: the registry entry is published by stable promotion with
    GitHub OIDC, after the GitHub release, from the released source, with a
    pinned and hash-verified publisher and a read-back of the listed version."""
    doc = _load("promote-release.yml")
    job = doc["jobs"]["publish-mcp-registry"]
    # Runs after everything else, so a registry outage cannot block a release.
    assert {"publish-pypi", "release"} <= set(job["needs"])
    assert "publish-mcp-registry" not in str(
        [j.get("needs") for name, j in doc["jobs"].items() if name != "publish-mcp-registry"]
    )
    # OIDC only: no secrets, no token, and nothing beyond read and id-token.
    assert job["permissions"] == {"contents": "read", "id-token": "write"}
    assert "secrets." not in str(job)
    assert "environment" not in job
    checkout = next(s for s in job["steps"] if "actions/checkout" in str(s.get("uses", "")))
    assert checkout["with"]["ref"] == "${{ needs.prove.outputs.source_sha }}"
    commands = "\n".join(str(s.get("run", "")) for s in job["steps"])
    # server.json must describe the released version, in both fields.
    assert "'.version' server.json" in commands
    assert "'.packages[0].version' server.json" in commands
    assert "mcp-name: ${SERVER_NAME}" in commands
    # Pinned publisher, verified by SHA256, never `latest`.
    assert "releases/latest" not in commands
    assert "sha256sum -c" in commands
    assert len(job["env"]["MCP_PUBLISHER_SHA256"]) == 64
    assert job["env"]["MCP_PUBLISHER_VERSION"].startswith("v")
    assert "login github-oidc" in commands
    assert "mcp-publisher publish" in commands
    # Re-runnable and read back: skip an existing version, then confirm it is listed.
    assert "already in the registry" in commands
    assert "registry does not list" in commands
    assert "continue-on-error" not in str(job)


def test_version_guard_allows_only_newly_integrated_release_history() -> None:
    doc = _load("ci.yaml")
    steps = doc["jobs"]["version-free-guard"]["steps"]
    commands = "\n".join(str(step.get("run", "")) for step in steps)

    assert 'TAG="v$HEAD_VERSION"' in commands
    assert 'git show-ref --verify --quiet "refs/tags/$TAG"' in commands
    assert 'git merge-base --is-ancestor "$TAG" HEAD' in commands
    assert '! git merge-base --is-ancestor "$TAG" "origin/$BASE_REF"' in commands
    assert 'git show "$TAG:pyproject.toml"' in commands
    assert 'TAG_VERSION" != "$HEAD_VERSION' in commands
    assert commands.index('git merge-base --is-ancestor "$TAG" HEAD') < (
        commands.index("scripts/check_version_free.py")
    )


def test_rc_build_concurrency_and_permissions() -> None:
    build = _load("rc-build.yml")
    assert build["concurrency"] == {
        "group": "rc-build-${{ github.ref }}", "cancel-in-progress": True,
    }
    assert build["permissions"] == {"contents": "read"}


def test_preview_requires_manual_publication() -> None:
    """The build may finish only with automatic publication suspended."""
    import subprocess

    steps = _load("rc-build.yml")["jobs"]["build"]["steps"]
    guard = next(step for step in steps if step.get("name") == "Require 0.13.x RC pause")
    assert steps[-2] == guard
    assert steps[-1]["uses"].startswith("actions/upload-artifact@")
    assert sum("upload-artifact" in step.get("uses", "") for step in steps) == 1
    assert set(guard) == {"name", "env", "run"}
    assert guard["env"] == {
        "PIPELINE": "${{ vars.SDLC_PIPELINE }}",
        "CHANNEL": "${{ vars.SDLC_RC_CHANNEL }}",
        "BEFORE": "${{ github.event.before }}",
    }
    env = {
        "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/release/new",
        "GITHUB_RUN_ATTEMPT": "1", "PIPELINE": "disabled", "CHANNEL": "",
        "BEFORE": "e5a8075400095130a164fd3aef0c70ec990b0a66", "RC_VERSION": "0.13.0-rc.22",
    }

    # Supply the output of git show without depending on the test checkout's history.
    env.update(GITHUB_SHA="b" * 40, PARENTS=env["BEFORE"])
    git = """
    git() {
      [[ "$*" == "--no-replace-objects show -s --format=%P $GITHUB_SHA" ]] || return 1
      printf '%s' "$PARENTS"
    }
    """

    def allowed(**changes: str) -> bool:
        result = subprocess.run(["/bin/bash", "-c", git + guard["run"]], env=env | changes)
        return result.returncode == 0

    assert allowed()
    assert not allowed(PIPELINE="enabled")
    assert not allowed(PIPELINE="")
    assert not allowed(CHANNEL="enabled")
    assert not allowed(GITHUB_RUN_ATTEMPT="2")
    assert not allowed(BEFORE="16b948ca5bcdd703fc1b8176edb85bb0a355b6f7")
    assert not allowed(BEFORE="a" * 40)
    assert not allowed(PARENTS="")
    assert not allowed(PARENTS="a" * 40)
    assert not allowed(PARENTS=env["BEFORE"] + " " + "c" * 40)
    assert not allowed(GITHUB_REF="refs/heads/hotfix/new")
    assert not allowed(RC_VERSION="")
    assert not allowed(GITHUB_EVENT_NAME="workflow_dispatch")
    # Keep every other RC22 condition valid. A generic preview pattern
    # would silently accept an unreviewed candidate on the same parent.
    assert not allowed(RC_VERSION="0.13.0-rc.8")
    assert not allowed(RC_VERSION="0.13.0-rc.9")
    assert not allowed(RC_VERSION="0.13.0-rc.10")
    assert not allowed(RC_VERSION="0.13.0-rc.11")
    assert not allowed(RC_VERSION="0.13.0-rc.12")
    assert not allowed(RC_VERSION="0.13.0-rc.13")
    assert not allowed(RC_VERSION="0.13.0-rc.14")
    assert not allowed(RC_VERSION="0.13.0-rc.15")
    assert not allowed(RC_VERSION="0.13.0-rc.16")
    assert not allowed(RC_VERSION="0.13.0-rc.17")
    assert not allowed(RC_VERSION="0.13.0-rc.18")
    assert not allowed(RC_VERSION="0.13.0-rc.19")
    assert not allowed(RC_VERSION="0.13.0-rc.20")
    assert not allowed(RC_VERSION="0.13.0-rc.21")
    assert not allowed(RC_VERSION="0.13.0-rc.23")
    rc20 = "965a82c7b35c858b0a757b7a8b6437336ef02d8a"
    assert not allowed(BEFORE=rc20, PARENTS=rc20)
    assert not allowed(BEFORE=rc20, PARENTS=rc20, RC_VERSION="0.13.0-rc.21")
    rc19 = "605fd17137a2f858b61d520de2cf6fe50aa3eca9"
    assert not allowed(BEFORE=rc19, PARENTS=rc19)
    rc18 = "77824ec31aaabd26e07300ce172b3ed94a2882bd"
    assert not allowed(BEFORE=rc18, PARENTS=rc18)
    assert not allowed(BEFORE=rc18, PARENTS=rc18, RC_VERSION="0.13.0-rc.19")
    rc17 = "dbc8fbeaa3cf851a73d3e2dc17743e7a88090ccd"
    assert not allowed(BEFORE=rc17, PARENTS=rc17)
    assert not allowed(BEFORE=rc17, PARENTS=rc17, RC_VERSION="0.13.0-rc.18")
    rc16 = "74e04c3dd979571ba31c5877774b8409c723e593"
    assert not allowed(BEFORE=rc16, PARENTS=rc16)
    assert not allowed(BEFORE=rc16, PARENTS=rc16, RC_VERSION="0.13.0-rc.17")
    rc15 = "2e0cc7b0b560cdbe76d2ec5672bb984ec0d64307"
    assert not allowed(BEFORE=rc15, PARENTS=rc15, RC_VERSION="0.13.0-rc.16")
    previous = "c8e4fe0f7841cdd2e22c81ddbee639cd6f606d07"
    assert not allowed(BEFORE=previous, PARENTS=previous, RC_VERSION="0.13.0-rc.15")
    assert not allowed(BEFORE=previous, PARENTS=previous)
    assert not allowed(RC_VERSION="0.13.12-rc.12")
    for version in ("0.13.0", "0.13.0-rc.0", "0.13.00-rc.1", "0.13.0-rc.07"):
        assert not allowed(RC_VERSION=version)
    # Each trigger must independently reject an attempt to reuse the cut.
    other = "c" * 40
    cut = env["BEFORE"]
    for version in ("0.14.0-rc.1", "0.12.4-rc.2", "0.13.1-hotfix.rc.1"):
        assert not allowed(RC_VERSION=version)
        assert not allowed(RC_VERSION=version, PARENTS=other)
        for parents in (cut, f"{cut} {other}", f"{other} {cut}"):
            assert not allowed(RC_VERSION=version, BEFORE=other, PARENTS=parents)
            assert not allowed(RC_VERSION=version, BEFORE=other, PARENTS=parents,
                               PIPELINE="enabled", GITHUB_RUN_ATTEMPT="2")
    for version in ("0.13.0-rc.12", "0.13.0-rc.13", "0.13.0-rc.14", "0.13.1-rc.1"):
        assert not allowed(RC_VERSION=version, BEFORE=other, PARENTS=other)
    # A work-branch dispatch for a different line cannot publish (rc_decide preflight).
    assert allowed(RC_VERSION="0.14.0-rc.1", GITHUB_REF="refs/heads/work",
                   GITHUB_EVENT_NAME="workflow_dispatch", BEFORE="")
    # Other release lines on unrelated parents and the real hotfix branch stay independent.
    for version in ("0.14.0-rc.1", "0.12.4-rc.2"):
        assert allowed(RC_VERSION=version, PIPELINE="enabled", BEFORE="c" * 40, PARENTS="c" * 40)
    assert allowed(RC_VERSION="0.13.1-hotfix.rc.1", GITHUB_REF="refs/heads/hotfix/new",
                   PIPELINE="enabled", BEFORE="a" * 40)


def test_retired_old_path_workflows_stay_absent() -> None:
    """The old release path is retired; its publishers must not come back."""
    for name in (
        "rc-publish.yml", "tag-release.yml", "set-channel.yml", "release-image.yml",
        "release-image-reusable.yml", "publish-pypi.yml", "publish-pypi-reusable.yml",
    ):
        assert not (_WF / name).exists(), name


def test_ci_covers_python_3_15_and_keeps_the_required_3_13_gate() -> None:
    """`test` stays the 3.13 authoritative job (its check name is required by
    the branch rulesets, so it must keep that name and must not become a matrix),
    and a separate `test-python-3-15` job runs ruff, mypy and the full pytest
    suite, which includes the installed wheel and sdist smoke tests, on 3.15."""
    jobs = _load("ci.yaml")["jobs"]

    def runs(job: str) -> list[str]:
        return [str(step.get("run", "")) for step in jobs[job]["steps"]]

    assert "strategy" not in jobs["test"]
    assert "uv venv --python 3.13" in runs("test")
    assert "uv run pytest -v" in runs("test")
    assert "uv pip install -e '.[dev]'" in runs("test")

    assert "test-python-3-14" in jobs
    new = runs("test-python-3-15")
    assert "uv venv --python 3.15" in new
    assert "uv pip install -e '.[dev]'" in new
    for command in (
        "uv run ruff check .", "uv run mypy src",
        "uv run mypy --python-version 3.15 src", "uv run pytest -v",
    ):
        assert command in new, command
    for step in jobs["test-python-3-15"]["steps"]:
        uses = str(step.get("uses", ""))
        if uses:
            ref = uses.split("@", 1)[1].split()[0]
            assert len(ref) == 40 and all(c in "0123456789abcdef" for c in ref), uses


def test_image_job_smoke_tests_the_runtime_of_the_built_image() -> None:
    """The image job (check name `image-git-protocols`, kept) runs the runtime
    smoke against the image it just built, after the git policy check."""
    job = _load("ci.yaml")["jobs"]["image-git-protocols"]
    commands = [str(step.get("run", "")) for step in job["steps"]]
    joined = "\n".join(commands)
    assert "--tag data-olympus:git-protocols" in joined
    assert "sh tests/image/runtime_smoke.sh data-olympus:git-protocols" in commands
    assert joined.index("git_protocol_policy.sh") < joined.index("runtime_smoke.sh")
    assert "--privileged" not in joined
    assert (_ROOT / "tests" / "image" / "runtime_smoke.sh").is_file()


RELEASE_PATH_WORKFLOWS = (
    "hotfix-cut.yml",
    "recut-release-branch.yml",
    "promote-release.yml",
    "rc-publish-stage.yml",
    "publish-python-build.yml",
    "rc-build.yml",
)


# Every action a release-path workflow uses is listed here, so a new action has
# to be classified before it can run there. The value is the input that turns the
# action's own cache on by default; it must be set to false explicitly. None means
# the action has no cache of its own that is on by default.
RELEASE_PATH_ACTIONS: dict[str, str | None] = {
    "astral-sh/setup-uv": "enable-cache",
    "docker/setup-qemu-action": "cache-image",
    "docker/setup-buildx-action": "cache-binary",
    "actions/setup-python": None,
    "actions/checkout": None,
    "actions/create-github-app-token": None,
    "actions/upload-artifact": None,
    "actions/download-artifact": None,
    "actions/attest-build-provenance": None,
    "actions/attest": None,
    "docker/login-action": None,
    "pypa/gh-action-pypi-publish": None,
}


def _release_path_steps(name: str) -> list[dict]:
    data = yaml.safe_load((_WF / name).read_text())
    return [s for job in data["jobs"].values() for s in job.get("steps", [])]


def test_release_path_workflows_never_restore_a_shared_cache() -> None:
    """Caches written by workflows on main (CI runs the unowned tests there) are
    shared with every workflow on the branch. A release-path job that restored one
    could run code a test planted, so every action there that caches by default
    has that cache turned off explicitly, setup-python is given no package cache,
    and no cache action or build cache backend is used."""
    for name in RELEASE_PATH_WORKFLOWS:
        text = (_WF / name).read_text()
        assert "actions/cache" not in text, name
        assert "type=gha" not in text, name
        steps = _release_path_steps(name)
        assert any(str(s.get("uses", "")).startswith("astral-sh/setup-uv@") for s in steps), name
        for step in steps:
            uses = str(step.get("uses", ""))
            if not uses:
                continue
            action = uses.split("@", 1)[0]
            assert action in RELEASE_PATH_ACTIONS, (name, action)
            inputs = step.get("with") or {}
            cache_input = RELEASE_PATH_ACTIONS[action]
            if cache_input is not None:
                assert inputs.get(cache_input) is False, (name, action, cache_input)
            assert inputs.get("cache") in (None, False, "false", ""), (name, action)

