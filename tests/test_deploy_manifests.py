"""Sanity checks on the deploy manifests (WP3a container hardening + probe split).

Prefers a real ``kubectl kustomize`` build when the binary is available so the
kustomization actually renders; otherwise falls back to parsing the individual
YAML documents. Both paths assert the security posture is what WP3a set out to
achieve: rootless containers, no gosu/added caps, Ingress excluded from the
default apply, and the readiness probe pointed at /readyz.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

K8S_DIR = Path(__file__).resolve().parents[1] / "deploy" / "k8s"
DOCKER_DIR = Path(__file__).resolve().parents[1] / "deploy" / "docker"


def _load_all(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text()) if isinstance(d, dict)]


def _kustomize_build() -> list[dict] | None:
    """Render `kubectl kustomize deploy/k8s` if kubectl is available, else None."""
    kubectl = shutil.which("kubectl")
    if not kubectl:
        return None
    try:
        out = subprocess.run(
            [kubectl, "kustomize", str(K8S_DIR)],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return [d for d in yaml.safe_load_all(out.stdout) if isinstance(d, dict)]


def _rendered_docs() -> list[dict]:
    docs = _kustomize_build()
    if docs is not None:
        return docs
    # Fallback: parse the resources listed in kustomization.yaml directly.
    kz = yaml.safe_load((K8S_DIR / "kustomization.yaml").read_text())
    docs = []
    for res in kz.get("resources", []):
        docs.extend(_load_all(K8S_DIR / res))
    return docs


def _statefulset() -> dict:
    for d in _rendered_docs():
        if d.get("kind") == "StatefulSet":
            return d
    raise AssertionError("StatefulSet not found in rendered manifests")


def test_kustomization_yaml_parses() -> None:
    kz = yaml.safe_load((K8S_DIR / "kustomization.yaml").read_text())
    assert kz["kind"] == "Kustomization"
    assert "statefulset.yaml" in kz["resources"]


def test_ingress_excluded_from_default_kustomization() -> None:
    """The default apply must NOT include the Ingress (unauthenticated write
    surface). It is opt-in, mirroring how the secret is applied separately."""
    kz = yaml.safe_load((K8S_DIR / "kustomization.yaml").read_text())
    assert "ingress.yaml" not in kz.get("resources", [])
    kinds = {d.get("kind") for d in _rendered_docs()}
    assert "Ingress" not in kinds
    # But the file still exists for opt-in enablement.
    assert (K8S_DIR / "ingress.yaml").exists()


def test_pod_runs_as_nonroot() -> None:
    sts = _statefulset()
    pod_sc = sts["spec"]["template"]["spec"]["securityContext"]
    assert pod_sc["runAsNonRoot"] is True
    assert pod_sc["runAsUser"] == 65534
    assert pod_sc["fsGroup"] == 65534


def test_main_container_drops_all_caps_no_adds() -> None:
    sts = _statefulset()
    container = sts["spec"]["template"]["spec"]["containers"][0]
    sc = container["securityContext"]
    assert sc["runAsNonRoot"] is True
    assert sc["allowPrivilegeEscalation"] is False
    assert sc["readOnlyRootFilesystem"] is True
    caps = sc["capabilities"]
    assert caps["drop"] == ["ALL"]
    # The old manifest added CHOWN/DAC_OVERRIDE/FOWNER/SETGID/SETUID for the
    # root+gosu phase. That phase is gone; no caps may be added back.
    assert "add" not in caps or caps["add"] == []


def test_initcontainer_stages_key_and_clones() -> None:
    sts = _statefulset()
    inits = sts["spec"]["template"]["spec"].get("initContainers", [])
    assert inits, "expected a prepare-git initContainer"
    init = inits[0]
    assert init["name"] == "prepare-git"
    assert init["securityContext"]["runAsNonRoot"] is True
    assert init["securityContext"]["capabilities"]["drop"] == ["ALL"]
    script = " ".join(init.get("args", []))
    assert "/state/git-key" in script  # stages the key
    assert "git clone" in script       # first-boot clone


def test_readiness_probe_points_at_readyz() -> None:
    sts = _statefulset()
    container = sts["spec"]["template"]["spec"]["containers"][0]
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"


def test_image_tag_supports_readyz_and_rootless_flow() -> None:
    """The manifest now depends on /readyz and the rootless /state/git-key flow,
    both introduced in v0.3.0. Applying it against an older image (e.g. the old
    placeholder v0.1.1) would leave the pod NotReady and break the deploy key, so
    both containers must reference a tag >= v0.3.0 and share the same tag."""
    sts = _statefulset()
    spec = sts["spec"]["template"]["spec"]
    main_img = spec["containers"][0]["image"]
    init_img = spec["initContainers"][0]["image"]
    # Both point at the same image (init prepares state the main container reads).
    assert main_img == init_img, (main_img, init_img)
    # Must not be a pre-/readyz tag. Guard against the specific stale placeholder
    # and, generically, any v0.1.x / v0.2.x tag.
    for img in (main_img, init_img):
        tag = img.rsplit(":", 1)[-1]
        assert tag != "v0.1.1", f"stale placeholder image tag: {img}"
        assert not tag.startswith(("v0.1.", "v0.2.")), (
            f"image tag {tag} predates /readyz + rootless flow (need >= v0.3.0)"
        )


RUNTIME_MINIMUMS = (
    "sqlite-libs=3.55.0_p20261216-r1", "busybox>=1.37.0-r35",
    "busybox-binsh>=1.37.0-r35", "ssl_client>=1.37.0-r35",
)
PREVIEW_ARM_EXACT = (
    "sqlite-libs=3.54.1-r0", "busybox=1.37.0-r32",
    "busybox-binsh=1.37.0-r32", "ssl_client=1.37.0-r32",
)


def test_dockerfile_is_digest_pinned_and_rootless() -> None:
    _check_dockerfile((DOCKER_DIR / "Dockerfile").read_text())


@pytest.mark.parametrize("end", [
    "apk upgrade --no-cache", "busybox-binsh ssl_client", "add /fix/sqlite-libs.apk",
])
def test_dockerfile_rejects_untrusted_apk(end: str) -> None:
    text = (DOCKER_DIR / "Dockerfile").read_text()
    assert text.count(end) == 1
    with pytest.raises(AssertionError, match="unexpected apk command"):
        _check_dockerfile(text.replace(end, end + " --allow-untrusted"))


def _check_dockerfile(text: str) -> None:
    # SQLite, application build and runtime, on the same digest-pinned Alpine base of
    # the 3.15 line on Alpine 3.24 (a full 64-hex index digest), so the venv's interpreter
    # symlink resolves identically in the runtime stage.
    froms = [line for line in text.splitlines() if line.startswith("FROM ")]
    assert len(froms) == 3, froms
    pattern = r"FROM (python:3\.15-alpine3\.24@sha256:[0-9a-f]{64}) AS (sqlite|build|runtime)"
    parsed = [re.fullmatch(pattern, line) for line in froms]
    assert all(parsed), froms
    assert [m.group(2) for m in parsed if m] == ["sqlite", "build", "runtime"], froms
    assert len({m.group(1) for m in parsed if m}) == 1, froms
    build, runtime = text.split(froms[2], 1)
    # uv lives in the build stage only: the runtime stage neither copies the uv
    # or uvx binaries nor runs uv, and it takes /app from the build stage.
    runtime_directives = "\n".join(
        line.strip() for line in runtime.splitlines()
        if line.strip() and not line.strip().startswith("#"))
    assert "ghcr.io/astral-sh/uv" in build and "uv sync --frozen --no-dev" in build
    assert "astral-sh/uv" not in runtime_directives
    assert not re.search(r"\buvx?\b", runtime_directives), runtime_directives
    assert "UV_CACHE_DIR" not in text and "uv-cache" not in text
    assert "COPY --from=build /app /app" in runtime_directives
    assert runtime_directives.splitlines()[-1] == 'CMD ["/app/.venv/bin/data-olympus-mcp"]'
    # Alpine packages: security updates first, then the runtime set, no cache
    # left behind; no Debian tooling.
    directives = [line.strip() for line in text.splitlines()
                  if line.strip() and not line.strip().startswith("#")]
    joined = "\n".join(directives)
    install = runtime_directives.replace("\\\n", " ")
    # Check complete commands. A prefix match would allow extra arguments
    # that disable signature verification or substitute the trusted keys.
    commands = [" ".join(cmd.split()) for cmd in re.findall(r"(?<![.])\bapk\b[^;&|\n)]*", install)]
    assert commands == [
        "apk upgrade --no-cache",
        "apk add --no-cache git openssh-client ca-certificates tini "
        "busybox busybox-binsh ssl_client",
        "apk --no-network info -e 'sqlite-libs=3.54.1-r1'",
        "apk --no-network --keys-dir /fix/keys add /fix/sqlite-libs.apk",
    ], f"unexpected apk command: {commands}"
    install = " ".join(install.split())
    assert 'source=pyproject.toml,target=/tmp/pyproject.toml' in install
    assert '["project"]["version"]' in install
    assert "COPY deploy/docker/check-runtime-packages.sh /check-runtime-packages.sh" in install
    assert '/fix/sqlite-libs.apk && sh /check-runtime-packages.sh "$version"' in install
    guard = "find / -xdev -name sqlite3 ! -type d -print"
    assert runtime_directives.rindex("COPY ") < runtime_directives.index(guard)
    assert runtime_directives.index(guard) < runtime_directives.index("USER 65534:65534")
    assert 'test -z "$shells"' in runtime_directives
    assert "&& sh /check-sqlite.sh" in runtime_directives
    smoke = (DOCKER_DIR.parents[1] / "tests/image/runtime_smoke.sh").read_text()
    assert '--entrypoint sh "$image" -s "$dist" < "$policy"' in smoke
    assert "run_once sh /check-sqlite.sh" in smoke
    assert "from=sqlite,source=/fix,target=/fix" in install
    assert "sh /build-sqlite.sh" in build
    assert "python -I /verify-sqlite.py" in runtime_directives
    assert "run_once /app/.venv/bin/python -I /verify-sqlite.py" in smoke
    # PID 1 must be a reaping init: tini wraps the entrypoint so orphaned git
    # descendants are reaped instead of leaking as zombies (issue #434).
    assert 'ENTRYPOINT ["/sbin/tini", "--", "/entrypoint.sh"]' in runtime_directives
    # The CMD reaches the server only through the entrypoint's final exec.
    entrypoint = (DOCKER_DIR / "entrypoint.sh").read_text().rstrip().splitlines()
    assert entrypoint[-1] == 'exec "$@"'
    assert "apt-get" not in joined
    assert "USER 65534:65534" in text          # runs non-root
    assert "KB_SSH_KEYSCAN_HOST" in text       # keyscan host configurable
    # gosu must not be installed or exec'd (a comment may mention it by name to
    # explain its removal, so only inspect non-comment directive lines).
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            continue
        assert "gosu" not in stripped, f"gosu referenced in directive: {line}"


def _runtime_packages(
    tmp_path: Path, arch: str, dist: str, inventory: tuple[str, ...],
) -> bool:
    """Exercise the shipped smoke test up to the next independent SQLite check."""
    apk = tmp_path / "apk"
    apk.write_text("""#!/bin/sh
if [ "$1" = --print-arch ]; then echo "$ARCH"; exit 0; fi
[ "$1 $2 $3" = "--no-network info -e" ] || exit 99
shift 3
for spec do
    case " $SPECS " in
        *" $spec "*) ;;
        *) exit 1 ;;
    esac
done
""")
    apk.chmod(0o755)
    docker = tmp_path / "docker"
    docker.write_text("""#!/bin/sh
case "$*" in
    "rm -f "*) exit 0 ;;
    *"--entrypoint python image --version") echo "Python 3.15.3" ;;
    *"--entrypoint python image -I -c "*) exit 0 ;;
    *"--entrypoint /app/.venv/bin/python image -I -c "*"importlib.metadata"*) echo "$DIST" ;;
    *"--entrypoint apk image "*)
        while [ "$1" != image ]; do shift; done
        shift; exec apk "$@" ;;
    *"--entrypoint sh image -s $DIST") exec /bin/sh -s "$DIST" ;;
    *"--entrypoint sh image /check-sqlite.sh") echo packages-accepted >&2; exit 1 ;;
    *) echo "unexpected docker arguments" >&2; exit 99 ;;
esac
""")
    docker.chmod(0o755)
    smoke = DOCKER_DIR.parents[1] / "tests/image/runtime_smoke.sh"
    result = subprocess.run(
        ["/bin/sh", str(smoke), "image"], capture_output=True, text=True, timeout=10,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "DIST": dist, "ARCH": arch,
             "SPECS": " ".join(inventory)},
    )
    assert result.returncode == 1
    assert "unexpected docker arguments" not in result.stderr
    if "packages-accepted" in result.stderr:
        return True
    assert "runtime package" in result.stderr
    return False


@pytest.mark.parametrize("arch", ["aarch64", "x86_64", "unknown"])
@pytest.mark.parametrize("version", [
    "0.13.0rc1", "0.13.0rc6", "0.13.0rc7", "0.13.0rc60", "0.13.12rc10", "0.13.0rc17",
])
def test_runtime_package_scope(tmp_path: Path, arch: str, version: str) -> None:
    assert _runtime_packages(tmp_path, arch, version, RUNTIME_MINIMUMS)
    assert _runtime_packages(tmp_path, arch, version, PREVIEW_ARM_EXACT) is False


@pytest.mark.parametrize("version", [
    "0.13.0", "0.13.1", "0.14.0rc1", "0.12.3rc7", "0.13.0.dev1", "0.0.0+unreleased",
    "0.13.0rc", "0.13.0rc0", "0.13.00rc1", "0.13.1rc07", "0.13.0rc7+local",
    "0.13.rc1", "0.13.1rc1rc2", "0.13.0rc7\n0.13.0", "0.13.1rc3.post1",
])
def test_runtime_package_scope_exclusions(tmp_path: Path, version: str) -> None:
    assert _runtime_packages(tmp_path, "aarch64", version, RUNTIME_MINIMUMS)
    assert not _runtime_packages(tmp_path, "aarch64", version, PREVIEW_ARM_EXACT)


@pytest.mark.parametrize("arch", ["aarch64", "x86_64"])
def test_rc17_rejects_unpatched_sqlite(tmp_path: Path, arch: str) -> None:
    for old in ("sqlite-libs>=3.54.1-r1", "sqlite-libs=3.55.0-r0"):
        assert not _runtime_packages(tmp_path, arch, "0.13.0rc17", (old, *RUNTIME_MINIMUMS[1:]))


@pytest.mark.parametrize("inventory", [RUNTIME_MINIMUMS, PREVIEW_ARM_EXACT])
@pytest.mark.parametrize("index", range(4))
def test_runtime_smoke_rejects_missing_package(
    tmp_path: Path, inventory: tuple[str, ...], index: int,
) -> None:
    incomplete = inventory[:index] + inventory[index + 1:]
    assert not _runtime_packages(tmp_path, "aarch64", "0.13.0rc6", incomplete)
    assert not _runtime_packages(tmp_path, "x86_64", "0.13.0rc6", incomplete)


@pytest.mark.parametrize("index", range(4))
def test_runtime_packages_reject_mixed_inventory(tmp_path: Path, index: int) -> None:
    mixed = list(PREVIEW_ARM_EXACT)
    mixed[index] = RUNTIME_MINIMUMS[index]
    assert not _runtime_packages(tmp_path, "aarch64", "0.13.0rc6", tuple(mixed))


@pytest.mark.parametrize("revision", ["r33", "r34"])
@pytest.mark.parametrize("index", [1, 2, 3])
def test_runtime_packages_reject_intermediate_busybox(
    tmp_path: Path, revision: str, index: int,
) -> None:
    # Each intermediate revision satisfies the old lower bound but neither
    # the exact exception nor the patched floor. Vary one package at a time.
    matches = [s.replace("=", ">=") for s in PREVIEW_ARM_EXACT]
    matches.extend(s.replace("r32", revision) if i == index else s
                   for i, s in enumerate(PREVIEW_ARM_EXACT))
    assert not _runtime_packages(tmp_path, "aarch64", "0.13.0rc6", tuple(matches))


@pytest.mark.parametrize(("inventory", "code", "allowed"), [
    ("git\nsqlite-libs", 0, True),
    ("sqlite-libs\nsqlite", 0, False),
    ("", 0, False),
    ("sqlite-libs", 2, False),
    ("sqlite-libs", 127, False),
])
def test_sqlite_inventory_fails_closed(
    tmp_path: Path, inventory: str, code: int, allowed: bool,
) -> None:
    apk = tmp_path / "apk"
    apk.write_text(
        f'#!/bin/sh\n[ "$*" = "--no-network info" ] || exit 1\necho "{inventory}"\nexit {code}\n'
    )
    apk.chmod(0o755)
    result = subprocess.run(
        ["/bin/sh", str(DOCKER_DIR / "check-sqlite.sh")], env={"PATH": str(tmp_path)},
    )
    assert (result.returncode == 0) is allowed


def test_sqlite_shell_on_path_rejected_even_with_library_only_inventory(tmp_path: Path) -> None:
    apk = tmp_path / "apk"
    apk.write_text("#!/bin/sh\necho sqlite-libs\n")
    apk.chmod(0o755)
    command = ["/bin/sh", str(DOCKER_DIR / "check-sqlite.sh")]
    env = {"PATH": str(tmp_path)}
    subprocess.run(command, env=env, check=True)

    shell = tmp_path / "sqlite3"
    shell.write_text("#!/bin/sh\nexit 0\n")
    shell.chmod(0o755)
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "shell found on PATH" in result.stderr


def test_entrypoint_has_no_gosu_or_chown() -> None:
    text = (DOCKER_DIR / "entrypoint.sh").read_text()
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            continue
        assert "gosu" not in stripped, f"gosu in entrypoint: {line}"
        # No chown: we run as the target uid already, nothing to re-own.
        assert "chown" not in stripped, f"chown in entrypoint: {line}"


def test_compose_binds_loopback() -> None:
    text = (DOCKER_DIR / "compose.yaml").read_text()
    assert "127.0.0.1:8080:8080" in text


# --- First-boot clone: run the real block, do not grep it --------------------
# The bootstrap block decides which of two variables names the remote and logs a
# line before cloning. Both are behaviours, so they are exercised rather than
# matched as strings: the block is lifted out of entrypoint.sh unmodified and run
# with a stub `git` that records its argv.

BOOTSTRAP_MARKER = "# --- Bootstrap /kb-main on first boot"

# The container mount point cannot exist on the test host, so it is redirected
# into the tmp dir. Nothing else about the block is rewritten.
KB_MAIN_MOUNT = "/kb-main"


def _bootstrap_block() -> str:
    """The first-boot clone block, taken verbatim from entrypoint.sh.

    The surrounding script writes to fixed absolute paths (/tmp/known_hosts) and
    ends in ``exec "$@"``, so running it whole on a test host is not an option.
    """
    text = (DOCKER_DIR / "entrypoint.sh").read_text()
    start = text.index(BOOTSTRAP_MARKER)
    end = text.index('exec "$@"', start)
    return text[start:end]


def _run_bootstrap(tmp_path: Path, env: dict[str, str]) -> tuple[str, list[str]]:
    """Run the block with a stub git; return its output and git's argv.

    The stub prints nothing, so everything captured is the block's own output.
    """
    kb_main = tmp_path / "kb-main"
    kb_main.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv_file = tmp_path / "git-argv"
    git_stub = bin_dir / "git"
    git_stub.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" >> "{argv_file}"\n')
    git_stub.chmod(0o755)

    script = tmp_path / "bootstrap.sh"
    script.write_text("set -e\n" + _bootstrap_block().replace(KB_MAIN_MOUNT, str(kb_main)))

    proc = subprocess.run(
        ["sh", str(script)],
        capture_output=True, text=True, timeout=30,
        env={"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", **env},
    )
    assert proc.returncode == 0, proc.stderr
    argv = argv_file.read_text().splitlines() if argv_file.exists() else []
    return proc.stdout + proc.stderr, argv


requires_sh = pytest.mark.skipif(os.name != "posix", reason="POSIX shell required")


@requires_sh
def test_bootstrap_clones_when_only_kb_remote_url_is_set(tmp_path: Path) -> None:
    """The compose path carries only KB_REMOTE_URL -- it is the documented one,
    and the only remote variable compose.yaml sets. Without the fallback the
    clone never ran there and the server came up read-write on an unbootstrapped
    /kb-main, whose first symptom was the pull loop failing `rev-parse HEAD`."""
    _, argv = _run_bootstrap(tmp_path, {"KB_REMOTE_URL": "ssh://git@example.test/kb.git"})
    assert "clone" in argv
    assert "ssh://git@example.test/kb.git" in argv


@requires_sh
def test_bootstrap_prefers_kb_git_remote_url(tmp_path: Path) -> None:
    """k8s sets both from one secret key and its initContainer has already
    cloned, so the clone source must not change there."""
    _, argv = _run_bootstrap(tmp_path, {
        "KB_GIT_REMOTE_URL": "ssh://git@example.test/clone-source.git",
        "KB_REMOTE_URL": "ssh://git@example.test/push-target.git",
    })
    assert "ssh://git@example.test/clone-source.git" in argv
    assert "ssh://git@example.test/push-target.git" not in argv


@requires_sh
def test_bootstrap_is_a_no_op_with_no_remote_configured(tmp_path: Path) -> None:
    """compose.yaml ships KB_REMOTE_URL empty; the server then runs read-only and
    there is nothing to clone."""
    out, argv = _run_bootstrap(tmp_path, {"KB_REMOTE_URL": ""})
    assert argv == []
    assert out.strip() == ""


@requires_sh
@pytest.mark.parametrize("variable", ["KB_REMOTE_URL", "KB_GIT_REMOTE_URL"])
def test_bootstrap_log_does_not_leak_a_credential(tmp_path: Path, variable: str) -> None:
    """The image refuses git over http(s), but an operator can still set an
    HTTPS URL carrying a token (it was documented as allowed before 0.11.3, and
    the compose path mounts no SSH key). The pre-clone log line must not put it
    in the container log, where no application-level redaction can reach it.

    Both variables carry the case. Either can hold the token, and a log line
    naming whichever one this case leaves unset would still leak: with only the
    compose variable covered, an `echo ... ${KB_GIT_REMOTE_URL}` regression
    expands to nothing here and passes.
    """
    url = f"https://kb-bot:s3cr3t-token@{variable.lower()}.example.test/kb.git"
    out, argv = _run_bootstrap(tmp_path, {variable: url})
    assert url in argv, "sanity: the clone still uses the configured remote"
    assert "s3cr3t-token" not in out
    assert "example.test" not in out
    # Catches URL shapes these cases do not spell out, credential-bearing or not.
    assert "://" not in out


def test_compose_documents_that_kb_remote_url_also_bootstraps() -> None:
    """A reader of compose.yaml should not have to discover the fallback by
    watching the pull loop fail."""
    text = (DOCKER_DIR / "compose.yaml").read_text()
    assert "KB_GIT_REMOTE_URL" in text


def test_sqlite_backport_covers_all_five_fts5_advisories() -> None:
    # The local package revision can sort outside the scanner's affected
    # range even though upstream sqlite_version() still returns 3.55.0.
    script = (DOCKER_DIR / "build-sqlite.sh").read_text()
    for commit in (
        "3504ed01978e059f6cdc1610d91e6ce77b59cd2b",  # 152923
        "2e21a28e8d6f579abceae3e995797a866e83356e",  # 154740 and 154742
        "2f98790dd224128726c92a5771334d50fbab5f3a",  # 154739
        "028c36f0c9d947aae67fe00aa37b7464c6596d7a",  # 154741
    ):
        assert commit in script
    files = re.findall(r"^[0-9a-f]{64}  ext/fts5/(\w+\.[ch])$", script, re.M)
    assert set(files) == {
        "fts5Int.h", "fts5_config.c", "fts5_expr.c", "fts5_index.c",
        "fts5_buffer.c", "fts5_main.c",
    }
    assert "-DSQLITE_MAX_MMAP_SIZE=0x7fff0000" in script
    assert script.index("sha256sum -c") < script.index("unzip -q")
    assert script.index("git apply") < script.rindex("sha256sum -c") < script.index("./configure")
