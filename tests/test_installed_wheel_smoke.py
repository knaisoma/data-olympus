from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from scripts import smoke_installed_wheel

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "smoke_installed_wheel.py"
WORKFLOWS = ROOT / ".github" / "workflows"


def test_installed_wheel_smoke_runner_exists() -> None:
    assert SCRIPT.is_file()


def test_overlapping_installs_keep_separate_environments(tmp_path: Path) -> None:
    artifact = tmp_path / "test.whl"
    artifact.touch()
    scratch_dirs: list[Path] = []

    def start_venv(command: list[str], **_kwargs: object) -> None:
        scratch = Path(command[-1]).parent
        scratch_dirs.append(scratch)
        if len(scratch_dirs) == 1:
            marker = scratch / "in-use"
            marker.touch()
            with pytest.raises(RuntimeError, match="stop install"):
                smoke_installed_wheel.run(artifact, tmp_path, "1", "3.15")
            assert marker.is_file()
        raise RuntimeError("stop install")

    with (
        patch.object(smoke_installed_wheel, "_run", side_effect=start_venv),
        pytest.raises(RuntimeError, match="stop install"),
    ):
        smoke_installed_wheel.run(artifact, tmp_path, "1", "3.13")
    assert len(set(scratch_dirs)) == 2
    assert not any(path.exists() for path in scratch_dirs)


def test_clean_installed_wheel_smoke(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    build = subprocess.run(
        ["uv", "build", "--out-dir", str(dist)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert build.returncode == 0, build.stderr
    wheels = list(dist.glob("*.whl"))
    sdists = list(dist.glob("*.tar.gz"))
    assert len(wheels) == 1
    assert len(sdists) == 1
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["version"]
    # Install on the interpreter line (major.minor) running this suite, so each
    # CI job (3.13, 3.14, 3.15) proves installation on its own Python line, not
    # only on 3.13; uv picks the installed interpreter of that line.
    interpreter = "{}.{}".format(*sys.version_info[:2])
    for artifact in (wheels[0], sdists[0]):
        smoke = subprocess.run(
            [
                "uv", "run", "python", str(SCRIPT),
                "--artifact", str(artifact), "--expected-version", version,
                "--python", interpreter,
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=240,
        )
        assert smoke.returncode == 0, smoke.stdout + smoke.stderr
        assert "installed artifact smoke: ok" in smoke.stdout


def test_packaging_workflows_smoke_both_artifacts_at_the_expected_version() -> None:
    jobs = {
        "publish-python-build.yml": "build",
    }
    for workflow, job in jobs.items():
        doc = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
        commands = "\n".join(
            str(step.get("run", "")) for step in doc["jobs"][job]["steps"]
        )
        assert "scripts/smoke_installed_wheel.py" in commands, workflow
        assert "dist/*.whl dist/*.tar.gz" in commands, workflow
        assert "--artifact" in commands, workflow
        assert "--expected-version" in commands, workflow
