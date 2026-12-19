"""Exercise skills over MCP, including the resource-only path."""
import hashlib
import re
import subprocess
import tarfile
import zipfile
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.skills import SkillsClientExtension
from mcp.shared.exceptions import MCPError

from tests.test_agora_mcp import PRINCIPALS, _app, _as

EXTENSION = "io.modelcontextprotocol/skills"
NAMES = {"agora-coordinate", "agora-handover", "agora-decisions"}
URIS = {f"skill://{name}/SKILL.md" for name in NAMES}


def test_distribution_includes_skill_files(tmp_path):
    root = Path(__file__).resolve().parents[1]
    subprocess.run(["uv", "build", "--out-dir", str(tmp_path)], cwd=root, check=True, timeout=240)
    wheel, = tmp_path.glob("*.whl")
    source, = tmp_path.glob("*.tar.gz")
    with zipfile.ZipFile(wheel) as package, tarfile.open(source) as archive:
        for name in NAMES:
            path = f"data_olympus/agora/skills/{name}/SKILL.md"
            expected = (root / "src" / path).read_bytes()
            assert package.read(path) == expected
            member, = [m for m in archive.getmembers() if m.name.endswith(f"/src/{path}")]
            assert archive.extractfile(member).read() == expected


@pytest.mark.asyncio
async def test_workflow_arguments_match_tool_schemas(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path)
    arguments = {
        "agora_catch_up": {"after_seq"},
        "agora_caught_up": {"ack"},
        "agora_thread_get": {"thread_id", "around"},
        "agora_threads": {"scope", "kinds", "open_work"},
        "agora_session_start": {"scope", "host", "tool", "resume"},
        "agora_post": {"scope", "audience", "kind", "title", "body", "decision", "handover",
                       "tickets"},
        "agora_reply": {"thread_id", "body", "refs"},
        "agora_handover_respond": {
            "thread_id", "action", "session", "expected_version", "checkpoint",
        },
        "agora_takeover": {"thread_id", "action", "session"},
        "agora_vote": {"thread_id", "option_id", "confidence", "needs_human", "rationale"},
    }
    for name, required in arguments.items():
        tool = await app.get_tool(name)
        assert required <= tool.parameters["properties"].keys(), name
    takeover = await app.get_tool("agora_takeover")
    assert "request" in takeover.parameters["properties"]["action"]["enum"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["all", "search"])
async def test_skills_catalog_and_digests(tmp_kb, tmp_index_path, tmp_path, mode):
    app = _app(tmp_kb, tmp_index_path, tmp_path, mode=mode)
    async with Client(app, extensions=[SkillsClientExtension()]) as client:
        assert client.protocol_version == "2026-07-28"
        assert EXTENSION in client.server_capabilities.extensions
        assert client.server_capabilities.resources is not None
        entries = await client.list_skills()
        assert {str(entry.uri) for entry in entries} == URIS
        for entry in entries:
            assert await client.get_skill(entry.uri) == entry
            assert entry.frontmatter.name in NAMES
            assert entry.frontmatter.description
            resource, = entry.resources
            assert str(resource.uri) == str(entry.uri)
            content, = await client.read_resource(resource.uri)
            source = files("data_olympus.agora").joinpath(
                "skills", entry.frontmatter.name, "SKILL.md").read_bytes()
            assert content.text.encode() == source
            assert "agora_mark_seen" in content.text and "agora_post" in content.text
            assert "write budget" in content.text and "leaves the thread unread" in content.text
            assert "marks the thread seen" not in content.text
            assert resource.digest == "sha256:" + hashlib.sha256(source).hexdigest()
            for name in set(re.findall(r"\bagora_[a-z_]+", content.text)):
                assert await app.get_tool(name) is not None, name


@pytest.mark.asyncio
async def test_legacy_client_can_read_same_resources(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path)
    async with Client(app, mode="legacy") as client:
        assert {str(resource.uri) for resource in await client.list_resources()} >= URIS
        for uri in URIS:
            content, = await client.read_resource(uri)
            assert content.text.startswith("---")
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("skill://agora-coordinate/other.md")


@pytest.mark.asyncio
@pytest.mark.parametrize("settings", [{"agora_enabled": False}, {"read_only": True}])
async def test_no_catalog_when_unavailable(tmp_kb, tmp_index_path, tmp_path, settings):
    app = _app(tmp_kb, tmp_index_path, tmp_path, **settings)
    async with Client(app, extensions=[SkillsClientExtension()]) as client:
        assert EXTENSION not in (client.server_capabilities.extensions or {})
        assert URIS.isdisjoint(str(r.uri) for r in await client.list_resources())
        with pytest.raises(MCPError, match="Resource not found"):
            await client.read_resource("skill://agora-handover/SKILL.md")


@pytest.mark.asyncio
async def test_catalog_follows_caller_permissions(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    monkeypatch.setenv("KB_AGORA_IMPLICIT_CAPS", "off")
    principals = [PRINCIPALS[0], {**PRINCIPALS[2], "owner": None, "capabilities": ["agora_read"]},
                  {**PRINCIPALS[2], "name": "linked", "token": "t-linked",
                   "capabilities": ["agora_read"]}]
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=principals)
    uri = "skill://agora-decisions/SKILL.md"
    for token in ("t-ac", "t-linked", "t-ana", None):
        _as(monkeypatch, token)
        async with Client(app, extensions=[SkillsClientExtension()]) as client:
            if token == "t-ac":
                assert len(await client.list_skills()) == 3
                assert await client.read_resource(uri)
                with pytest.raises(ToolError, match="agora_post"):
                    await client.call_tool("agora_vote", {"thread_id": "th_x", "option_id": "x"})
            else:
                assert not await client.list_skills()
                assert URIS.isdisjoint(str(r.uri) for r in await client.list_resources())
                with pytest.raises(MCPError, match="Resource not found"):
                    await client.read_resource(uri)
                with pytest.raises(MCPError):
                    await client.get_skill(uri)


@pytest.mark.asyncio
async def test_stateless_http_discovery_and_resource_access(tmp_kb, tmp_index_path, tmp_path):
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    http = app.http_app(transport="streamable-http", json_response=True)
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "skill-test", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    async with http.router.lifespan_context(http), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=http), base_url="http://localhost"
    ) as client:
        async def rpc(method, auth=True, expected=200, **args):
            headers = {"Accept": "application/json, text/event-stream",
                       "Mcp-Protocol-Version": "2026-07-28", "Mcp-Method": method}
            if method == "resources/read":
                headers["Mcp-Name"] = args["uri"]
            if auth:
                headers["Authorization"] = "Bearer t-ac"
            payload = {"jsonrpc": "2.0", "id": 1, "method": method,
                       "params": {"_meta": meta, **args}}
            response = await client.post("/mcp", headers=headers, json=payload)
            assert response.status_code == expected, response.text
            assert "mcp-session-id" not in response.headers
            return response.json()

        discovery = await rpc("server/discover")
        caps = discovery["result"]["capabilities"]
        assert EXTENSION in caps["extensions"] and "resources" in caps
        catalog = (await rpc("skills/list"))["result"]["skills"]
        assert {entry["uri"] for entry in catalog} == URIS
        uri = catalog[0]["uri"]
        assert (await rpc("skills/get", uri=uri))["result"]["skill"] == catalog[0]
        read = await rpc("resources/read", uri=uri)
        assert read["result"]["contents"][0]["text"].startswith("---")
        assert (await rpc("skills/list", auth=False))["result"]["skills"] == []
        # MCP 2.4 delivers handler errors in HTTP 200 responses. The locked
        # 2.3 transport maps invalid params to 400 even for a valid envelope.
        expected = 400 if version("mcp").startswith("2.3.") else 200
        refused = await rpc("resources/read", auth=False, expected=expected, uri=uri)
        assert refused["id"] == 1 and "contents" not in str(refused)
        assert refused["error"]["code"] == -32602 and "result" not in refused
