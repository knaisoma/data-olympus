"""Tests for the MCP registry declaration at `server.json` (issue #111).

The registry resolves the entry's `packages[0].version` against PyPI and reads
the `mcp-name` ownership marker out of the description PyPI serves for THAT
version. A version field left behind at an earlier release therefore points the
entry at a description that does not carry the marker, and nothing else in CI
notices: `version-free-guard` only reads `[project].version` from
`pyproject.toml`, and `doc-consistency-guard` only checks the SPEC/adoption
enums. These tests close that gap.

On `release/new` and `hotfix/new` the declared version is the placeholder
`0.0.0+unreleased` (docs/releases/placeholder-version.md), and `main` receives
it through the tree-equal release squash. In those branch contexts the equality
check is waived and `server.json` must instead keep a concrete stable `X.Y.Z`,
the entry the registry currently serves. Elsewhere the placeholder fails these
tests. Whether a pull request may bring the placeholder into `main` is decided
by `version-free-guard` through tree equality, not here.
"""
from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

from scripts.placeholder_version import (
    PLACEHOLDER_VERSION,
    branch_context,
    server_json_placeholder_permitted,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _server_json() -> dict:
    return json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))


def _declared_version() -> str:
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        version: str = tomllib.load(fh)["project"]["version"]
    return version


def test_both_version_fields_track_the_declared_release() -> None:
    """Both `server.json` versions must equal `[project].version`.

    They are two separate fields and the registry uses the package one, so an
    equality check on only the top-level field would miss the case that actually
    breaks verification.
    """
    entry = _server_json()
    _assert_server_versions(entry, _declared_version(), branch_context(os.environ))


_STABLE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def _assert_server_versions(entry: dict, declared: str, branch: str | None) -> None:
    """Apply the server.json version rule for one declared version and branch.

    A concrete declared version must equal both fields, as before. The
    placeholder is accepted only in the release/new, hotfix/new or main context, and
    then both fields must be one identical concrete stable `X.Y.Z`: the
    placeholder itself, a candidate or a range must never reach the registry.
    """
    versions = (entry["version"], entry["packages"][0]["version"])
    if declared != PLACEHOLDER_VERSION:
        assert versions == (declared, declared)
        return
    assert server_json_placeholder_permitted(branch), (
        f"[project].version is the placeholder {PLACEHOLDER_VERSION}, which is only "
        f"accepted on release/new, hotfix/new or main (branch context: {branch!r}); set "
        "GITHUB_BASE_REF=release/new to run locally on a cycle branch"
    )
    assert versions[0] == versions[1]
    assert _STABLE.fullmatch(versions[0]), versions[0]


def _entry(version: str, package_version: str | None = None) -> dict:
    return {
        "version": version,
        "packages": [{"version": version if package_version is None else package_version}],
    }


@pytest.mark.parametrize("branch", ["release/new", "hotfix/new", "main"])
def test_placeholder_waives_equality_on_cycle_branches_and_main(branch: str) -> None:
    _assert_server_versions(_entry("0.11.0"), PLACEHOLDER_VERSION, branch)


@pytest.mark.parametrize(
    "branch",
    [
        "feature/x",
        "release/new-2",
        "hotfix/new/x",
        "Release/New",
        "RELEASE/NEW",
        "hotfix/New",
        "Main",
        "",
        None,
    ],
)
def test_placeholder_is_refused_outside_cycle_branches(branch: str | None) -> None:
    with pytest.raises(AssertionError, match="only accepted"):
        _assert_server_versions(_entry("0.11.0"), PLACEHOLDER_VERSION, branch)


@pytest.mark.parametrize(
    "entry",
    [
        _entry(PLACEHOLDER_VERSION),
        _entry("0.11.0-rc.1"),
        _entry("0.11.0", "0.10.0"),
        _entry("0.11.0+local"),
        _entry("0.11.0\n"),
        _entry("\u0661.11.0"),
    ],
)
def test_placeholder_still_requires_one_concrete_stable_entry(entry: dict) -> None:
    with pytest.raises(AssertionError):
        _assert_server_versions(entry, PLACEHOLDER_VERSION, "release/new")


@pytest.mark.parametrize("branch", ["release/new", "hotfix/new", "main", None])
def test_other_local_versions_never_waive_equality(branch: str | None) -> None:
    with pytest.raises(AssertionError):
        _assert_server_versions(_entry("0.11.0"), "0.0.0+other", branch)
    with pytest.raises(AssertionError):
        _assert_server_versions(_entry("0.11.0"), "0.12.0+unreleased", branch)


@pytest.mark.parametrize("branch", ["release/new", "main", None])
def test_concrete_declared_version_requires_equality_everywhere(branch: str | None) -> None:
    _assert_server_versions(_entry("0.12.0"), "0.12.0", branch)
    with pytest.raises(AssertionError):
        _assert_server_versions(_entry("0.11.0"), "0.12.0", branch)
    with pytest.raises(AssertionError):
        _assert_server_versions(_entry("0.12.0", "0.11.0"), "0.12.0", branch)


def test_readme_carries_the_ownership_marker_for_the_declared_name() -> None:
    """The marker in README.md must name exactly the server in `server.json`.

    PyPI serves README.md as the package description; the registry looks for
    `mcp-name: <name>` there to prove ownership. A rename in one file alone
    silently fails verification.
    """
    name = _server_json()["name"]
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert f"<!-- mcp-name: {name} -->" in readme


def test_package_identifier_matches_the_distribution_name() -> None:
    """The declared PyPI identifier must be the distribution we actually publish."""
    entry = _server_json()
    with (REPO_ROOT / "pyproject.toml").open("rb") as fh:
        dist_name = tomllib.load(fh)["project"]["name"]
    assert entry["packages"][0]["identifier"] == dist_name


def test_version_fields_are_concrete_releases() -> None:
    """Guard against a placeholder or range reaching the registry."""
    entry = _server_json()
    semver = re.compile(r"^\d+\.\d+\.\d+([.-][0-9A-Za-z.]+)?$")
    assert semver.match(entry["version"])
    assert semver.match(entry["packages"][0]["version"])


_PUBLISHER_KEY = "io.modelcontextprotocol.registry/publisher-provided"


def _extension() -> dict:
    return _server_json()["_meta"][_PUBLISHER_KEY]["io.github.knaisoma/data-olympus"]


def _adoption() -> str:
    return (REPO_ROOT / "docs" / "adoption.md").read_text(encoding="utf-8")


def test_metadata_states_self_hosted_not_a_hosted_service() -> None:
    ext = _extension()
    assert ext["deployment"] == "self-hosted"
    assert ext["hostedService"] is False
    assert "Self-hosted" in _server_json()["description"]
    assert len(_server_json()["description"]) <= 100


def test_transport_matches_the_setup_documentation() -> None:
    transport = _server_json()["packages"][0]["transport"]
    assert transport["type"] == "streamable-http"
    # The default endpoint must be the one adoption.md documents.
    assert transport["url"] == "http://localhost:8080/mcp"
    assert transport["url"] in _adoption()


def test_metadata_requires_a_git_backed_bundle_path() -> None:
    assert _extension()["requiresGitBackedBundle"] is True
    env = {e["name"]: e for e in _server_json()["packages"][0]["environmentVariables"]}
    assert env["KB_MAIN_PATH"]["isRequired"] is True
    assert "git repository" in env["KB_MAIN_PATH"]["description"]
    assert "must be a git repository" in _adoption()


def test_metadata_states_lookup_propose_and_resolve() -> None:
    assert {"lookup", "propose", "resolve"} <= set(_extension()["capabilities"])
    assert _extension()["readOnlyWithoutRemote"] is True
    assert "read-only mode" in _adoption()


def test_every_declared_variable_is_documented_and_known_to_the_server() -> None:
    docs = _adoption() + (REPO_ROOT / "docs" / "serving.md").read_text(encoding="utf-8")
    config = (REPO_ROOT / "src" / "data_olympus" / "config.py").read_text(encoding="utf-8")
    for var in _server_json()["packages"][0]["environmentVariables"]:
        assert var["name"] in docs, var["name"]
        assert var["name"] in config, var["name"]
    optional = {
        e["name"]
        for e in _server_json()["packages"][0]["environmentVariables"]
        if not e.get("isRequired")
    }
    assert "KB_REMOTE_URL" in optional


# --- Agreement with the setup guide (docs/adoption.md) -----------------------


def _section(text: str, heading: str) -> str:
    """Return a section body, up to the next heading of the same or a higher level."""
    match = re.search(rf"^(#+) {re.escape(heading)}\n", text, re.M)
    assert match, f"adoption.md has no section {heading!r}"
    level = len(match.group(1))
    rest = text[match.end():]
    end = re.search(rf"^#{{1,{level}}} ", rest, re.M)
    return rest[: end.start()] if end else rest


def _env_by_name() -> dict[str, Any]:
    envs: list[dict[str, Any]] = _server_json()["packages"][0]["environmentVariables"]
    return {str(e["name"]): e for e in envs}


def test_transport_type_and_endpoint_agree_with_the_guide() -> None:
    transport = _server_json()["packages"][0]["transport"]
    wire = _section(_adoption(), "7. Wire an agent")
    assert "streamable HTTP" in wire
    assert transport["type"] == "streamable-http"
    host_port = re.fullmatch(r"http://([a-z]+):(\d+)/mcp", transport["url"])
    assert host_port, transport["url"]
    # The guide documents the same default port and path.
    assert f"http://<host>:{host_port.group(2)}/mcp" in wire
    assert transport["url"] in _adoption()


def test_self_hosted_agrees_with_the_guide() -> None:
    adoption = _adoption()
    ext = _extension()
    assert ext["deployment"] == "self-hosted" and ext["hostedService"] is False
    # The guide has the operator run the server against their own bundle ...
    assert "serve your own bundle" in adoption
    # ... and neither the metadata nor the guide points at a hosted endpoint.
    assert "localhost" in _server_json()["packages"][0]["transport"]["url"]
    serve = _section(adoption, "6. Serve to agents")
    wire = _section(adoption, "7. Wire an agent")
    for text in (serve, wire):
        for url in re.findall(r"https?://(?:<host>|[^\s)>\"'`<])+[^\s)\"'`]*", text):
            assert re.match(r"http://(localhost|<host>)(:\d+)?(/|$)", url), url
    # The guide must not describe the server as hosted or as a SaaS product.
    for word in ("saas", "hosted service", "hosted endpoint", "managed service"):
        assert word not in adoption.lower(), word


def test_declared_capabilities_exist_in_the_guide_and_the_server() -> None:
    adoption = _adoption()
    write = _section(adoption, "Write and push")
    caps = set(_extension()["capabilities"])
    assert caps == {"lookup", "propose", "resolve"}
    # propose and resolve are the write routes the guide says are disabled
    # without a remote; lookup is the read side that keeps working.
    assert "/api/v1/propose/*" in write
    assert "/resolve/{id}" in write
    assert "Read routes work" in write
    server_src = "\n".join(
        p.read_text(encoding="utf-8") for p in (REPO_ROOT / "src" / "data_olympus").rglob("*.py")
    )
    tools = ("kb_search", "kb_get", "kb_propose_memory", "kb_propose_edit", "kb_resolve_pending")
    for tool in tools:
        assert tool in server_src, tool


def test_read_only_without_remote_agrees_with_the_guide() -> None:
    write = _section(_adoption(), "Write and push")
    assert _extension()["readOnlyWithoutRemote"] is True
    assert re.search(r"Without `KB_REMOTE_URL`, the server runs in read-only mode", write)
    assert "write_pipeline_disabled" in write
    remote = _env_by_name()["KB_REMOTE_URL"]
    assert not remote.get("isRequired")
    assert "read-only" in remote["description"]
    assert "write_pipeline_disabled" in remote["description"]
    assert "`KB_REMOTE_URL`: the git remote URL" in write


def test_each_variable_is_documented_with_the_same_meaning_and_default() -> None:
    env = _env_by_name()
    adoption = _adoption()
    serving = (REPO_ROOT / "docs" / "serving.md").read_text(encoding="utf-8")
    config = (REPO_ROOT / "src" / "data_olympus" / "config.py").read_text(encoding="utf-8")
    # KB_MAIN_PATH: required, a git repository, used in the guide's own-bundle recipe.
    assert env["KB_MAIN_PATH"]["isRequired"] is True
    serve = _section(adoption, "6. Serve to agents")
    own = serve.split("To serve your own bundle instead", 1)[1]
    # The own-bundle recipe sets KB_MAIN_PATH as a real, non-empty path ...
    assert re.search(r"^KB_MAIN_PATH=/path/to/your-bundle \\$", own, re.M)
    # ... and states the git requirement as a must, in the same recipe.
    assert "Your bundle must be a git repository" in own
    # Neither the recipe prose nor the variable's description calls it optional.
    prose = re.sub(r"```.*?```", "", own, flags=re.S).lower()
    assert "optional" not in prose and "not required" not in prose
    assert not re.search(r"KB_MAIN_PATH[^.\n]*(optional|not required)", serve, re.I)
    assert "optional" not in env["KB_MAIN_PATH"]["description"].lower()
    # KB_INDEX_PATH: optional, a SQLite file, default read from config.
    assert not env["KB_INDEX_PATH"].get("isRequired")
    assert "SQLite" in env["KB_INDEX_PATH"]["description"]
    assert "KB_INDEX_PATH=" in adoption and "SQLite index" in serving
    assert '"KB_INDEX_PATH", "/index/kb.db"' in config
    # KB_HTTP_PORT: optional, default 8080 in the metadata, the guide and the code.
    assert not env["KB_HTTP_PORT"].get("isRequired")
    assert "Defaults to 8080" in env["KB_HTTP_PORT"]["description"]
    assert "`KB_HTTP_PORT`: TCP port" in serving and "default `8080`" in serving
    assert '"KB_HTTP_PORT", "8080"' in config
    # KB_REMOTE_URL: optional, read from config.
    assert not env["KB_REMOTE_URL"].get("isRequired")
    assert '"KB_REMOTE_URL"' in config
    # No undeclared required variable.
    assert {n for n, e in env.items() if e.get("isRequired")} == {"KB_MAIN_PATH"}


# --- Research note and non-goals ---------------------------------------------


def _registry_doc() -> str:
    return (REPO_ROOT / "docs" / "mcp-registry.md").read_text(encoding="utf-8")


def test_research_note_names_the_canonical_format_and_minimum_fields() -> None:
    note = _section(_registry_doc(), "Research answers (issue #111)")
    assert "**Canonical format:**" in note and "`server.json`" in note
    assert "single source of truth" in note
    minimum = note.split("**Minimum fields the registry needs:**", 1)[1].split("- **", 1)[0]
    for field in ("`name`", "`description`", "`version`", "`packages`", "`registryType`",
                  "`identifier`", "`transport`", "mcp-name"):
        assert field in minimum, field
    # Every field the note calls required is present in the file it describes.
    entry = _server_json()
    assert {"name", "description", "version", "packages"} <= set(entry)
    assert {"registryType", "identifier", "version", "transport"} <= set(entry["packages"][0])


def test_non_goals_no_listing_submission_and_no_hosted_service() -> None:
    note = _section(_registry_doc(), "Research answers (issue #111)")
    assert "no directory listing is submitted" in note
    assert "no hosted\n  service is created" in note
    # No hosted endpoint is declared anywhere in the metadata.
    text = (REPO_ROOT / "server.json").read_text(encoding="utf-8")
    hosts = set(re.findall(r"https?://([^/\s\"]+)", text))
    assert hosts <= {"localhost:8080", "github.com", "pypi.org", "static.modelcontextprotocol.io"}
    # No workflow submits to a directory or deploys a hosted service. The only
    # registry publication is the official one, in promote-release.yml.
    workflows = (REPO_ROOT / ".github" / "workflows").glob("*.yml")
    for wf in workflows:
        body = wf.read_text(encoding="utf-8").lower()
        for directory in ("smithery", "pulsemcp", "awesome-mcp-servers", "mcp.so", "glama.ai/api"):
            assert directory not in body, (wf.name, directory)


# --- Agreement with docs/quickstart.md and docs/mcp-registry.md (issue #111) ---


def _doc(name: str) -> str:
    return (REPO_ROOT / "docs" / name).read_text(encoding="utf-8")


def test_endpoint_and_transport_agree_with_quickstart_and_registry_notes() -> None:
    transport = _server_json()["packages"][0]["transport"]
    match = re.fullmatch(r"http://localhost:(\d+)/mcp", transport["url"])
    assert match, transport["url"]
    # quickstart documents the same default port the metadata advertises.
    assert f"http://localhost:{match.group(1)}" in _doc("quickstart.md")
    registry = _doc("mcp-registry.md")
    assert transport["url"] in registry
    assert transport["type"] in registry


def test_self_hosted_and_bundle_requirement_agree_with_quickstart_and_registry_notes() -> None:
    ext = _extension()
    assert ext["hostedService"] is False and ext["deployment"] == "self-hosted"
    quickstart = _doc("quickstart.md")
    assert "KB_MAIN_PATH" in quickstart
    assert "must be a git repository" in quickstart
    registry = _doc("mcp-registry.md")
    assert "self-hosted" in registry and "hostedService: false" in registry
    assert "git-backed bundle" in registry and "KB_MAIN_PATH" in registry
    assert ext["requiresGitBackedBundle"] is True


def test_capabilities_agree_with_registry_notes() -> None:
    registry = _doc("mcp-registry.md")
    for cap in _extension()["capabilities"]:
        assert f"`{cap}`" in registry, cap
    assert "KB_REMOTE_URL" in registry and "read-only" in registry
