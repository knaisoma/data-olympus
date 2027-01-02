"""One read-only policy for MCP and HTTP, including indirect calls."""
import dataclasses

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from data_olympus.config import load_config
from data_olympus.server import build_app_from_config
from tests.test_graph_exclusion import _write


def _app(tmp_path, monkeypatch, names, current=False):
    monkeypatch.setenv("KB_READ_ONLY", "true")
    monkeypatch.setenv("KB_REQUIRE_IN_FORCE", "true")
    monkeypatch.setenv("KB_GET_CURRENT_ONLY", str(current))
    if names is not None:
        monkeypatch.setenv("KB_TOOLS", names)
    root = tmp_path / "kb"
    for key, status, extra in [
        ("CUR", "active", "supersedes: ART-OLD\n"),
        ("OLD", "active", ""),
        ("NEXT", "draft", "supersedes: ART-CUR\n"),
        ("WARN", "active", "tags: [safety-warning]\ncontradicts: ART-CLAIM\n"),
        ("CLAIM", "draft", ""), ("PAST", "active", "validity:\n  valid_until: 2000-01-01\n"),
    ]:
        _write(root, f"universal/foundation/{key}.md", id_="ART-" + key, status=status,
               body="widget " + ("pavgb" if key in {"WARN", "CLAIM"} else "warning"), extra=extra)
    cfg = dataclasses.replace(load_config(), kb_main_path=root, kb_index_path=tmp_path / "idx.db",
                              kb_remote_url="", ledger_path=str(tmp_path / "ledger"))
    return build_app_from_config(cfg)


@pytest.mark.parametrize("names", ["", " ", ",", "kb_search,", "kb_typo", "kb_propose_edit",
                                   "kb_search,kb_list", "kb_search,call_tool"])
def test_bad_policy_rejected(tmp_path, monkeypatch, names):
    with pytest.raises(ValueError, match="KB_TOOLS"):
        _app(tmp_path, monkeypatch, names)


@pytest.mark.asyncio
async def test_strict_catalog(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, "kb_search")
    async with Client(app) as c:
        assert {t.name for t in await c.list_tools()} == {"kb_search"}
        for name in ("kb_get", "kb_list", "kb_health", "tool_search", "call_tool"):
            with pytest.raises(ToolError):
                await c.call_tool(name, {})
        assert not await c.list_prompts() and not await c.list_resources()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.http_app()),
                                 base_url="http://test/api/v1/") as c:
        for path in ["health", "list", "get/ART-CUR", "outline", "curate",
                     "onboarding/status", "onboarding/playbook"]:
            assert (await c.get(path)).status_code == 404
        assert (await c.post("onboarding/cleanup-plan", json={})).status_code == 404


def _check(response):
    assert response["in_force_enforced"] is True
    assert [h["id"] for h in response["hits"]] == ["ART-CUR"]
    assert not response["hits"][0].get("superseded_by")
    assert [h["id"] for h in response["warnings"]] == ["ART-WARN"]
    assert response["total_returned"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("current", [True, False])
async def test_policy_transports(tmp_path, monkeypatch, current):
    app = _app(tmp_path, monkeypatch, "kb_search,kb_get,tool_search,call_tool", current)
    async with Client(app) as c:
        assert {t.name for t in await c.list_tools()} == {
            "kb_search", "kb_get", "tool_search", "call_tool"}
        result = await c.call_tool("tool_search", {"query": "list"})
        assert "kb_list" not in str(result)
        with pytest.raises(ToolError):
            await c.call_tool("call_tool", {"name": "kb_list", "arguments": {}})
        args = {"query": "widget", "in_force": False, "include_expired": True}
        _check((await c.call_tool("kb_search", args)).data)
        _check((await c.call_tool("kb_search", {**args, "limit": 1})).data)
        warning = (await c.call_tool("kb_search", {"query": "pavgb", "abstain": True})).data
        assert not warning["hits"] and len(warning["warnings"]) == 1
        alone = (await c.call_tool("kb_search", {"query": "pavgb"})).data
        assert not alone["hits"] and len(alone["warnings"]) == 1
        for key in ["NEXT", "CLAIM", "PAST"]:
            res = (await c.call_tool("kb_get", {"id": "ART-" + key})).data
            assert res["error"] == "not_found"
        res = (await c.call_tool("kb_get", {"id": "ART-OLD"})).data
        if current:
            assert res["error"] == "not_found"
        else:
            assert not res["in_force"] and res["superseded_by"] == ["ART-CUR"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.http_app()),
                                 base_url="http://test/api/v1/") as c:
        _check((await c.get("search?q=widget&in_force=false&verbose=true")).json())
        empty = (await c.get("search?q=widget&validity_state=expired")).json()
        assert empty["in_force_enforced"] and empty["hits"] == []
        assert (await c.get("get/ART-OLD")).status_code == (404 if current else 200)
        assert (await c.get("get/ART-NEXT")).status_code == 404
        assert (await c.get("get/ART-CUR")).status_code == 200


def test_policy_requires_replica(monkeypatch):
    monkeypatch.setenv("KB_READ_ONLY", "false")
    monkeypatch.setenv("KB_TOOLS", "kb_search")
    with pytest.raises(ValueError, match="KB_READ_ONLY"):
        load_config()
    monkeypatch.setenv("KB_READ_ONLY", "true")
    monkeypatch.setenv("KB_GET_CURRENT_ONLY", "true")
    with pytest.raises(ValueError, match="KB_REQUIRE_IN_FORCE"):
        load_config()


@pytest.mark.asyncio
async def test_mandatory_defaults_and_indirect(tmp_path, monkeypatch):
    app = _app(tmp_path, monkeypatch, None)
    async with Client(app) as c:
        assert {t.name for t in await c.list_tools()} == {"kb_search", "kb_get", "kb_health"}
    app = _app(tmp_path, monkeypatch, "kb_search,tool_search,call_tool")
    async with Client(app) as c:
        response = await c.call_tool("call_tool", {
            "name": "kb_search", "arguments": {"query": "widget", "in_force": False}})
        assert "ART-CUR" in str(response) and "ART-NEXT" not in str(response)
        assert "in_force_enforced" in str(response) and "ART-OLD" not in str(response)


def test_warning_ids_require_mandatory_read_only(monkeypatch):
    monkeypatch.setenv("KB_WARNING_CONTRADICTS", "maybe")
    with pytest.raises(ValueError, match="KB_WARNING_CONTRADICTS"):
        load_config()
    monkeypatch.setenv("KB_WARNING_CONTRADICTS", "true")
    monkeypatch.setenv("KB_READ_ONLY", "false")
    with pytest.raises(ValueError, match="KB_READ_ONLY"):
        load_config()
    monkeypatch.setenv("KB_READ_ONLY", "true")
    monkeypatch.setenv("KB_REQUIRE_IN_FORCE", "false")
    with pytest.raises(ValueError, match="KB_REQUIRE_IN_FORCE"):
        load_config()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("verbose", [False, True])
async def test_warning_ids_search_only(tmp_path, monkeypatch, enabled, verbose):
    if enabled:
        monkeypatch.setenv("KB_WARNING_CONTRADICTS", "true")
    else:
        monkeypatch.delenv("KB_WARNING_CONTRADICTS", raising=False)
    app = _app(tmp_path, monkeypatch, "kb_search")
    async with (
        Client(app) as c,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app.http_app()),
                          base_url="http://test/api/v1/") as rest,
    ):
        assert {t.name for t in await c.list_tools()} == {"kb_search"}
        for query in ("pavgb", "widget"):
            args = {"in_force": False, "limit": 1, "verbose": verbose}
            mcp = (await c.call_tool("kb_search", {"query": query, **args})).data
            web = (await rest.get("search", params={"q": query, **args,
                                                    "warning_contradicts": "true"})).json()
            for data in (mcp, web):
                assert data["total_returned"] == len(data["hits"]) == int(query == "widget")
                assert all("contradicts" not in hit for hit in data["hits"])
                warning, = data["warnings"]
                assert warning["id"] == "ART-WARN"
                if enabled:
                    assert warning["contradicts"] == ["ART-CLAIM"]
                else:
                    assert "contradicts" not in warning and "ART-CLAIM" not in str(data)
        assert (await rest.get("get/ART-CLAIM")).status_code == 404
        with pytest.raises(ToolError):
            await c.call_tool("kb_get", {"id": "ART-CLAIM"})


@pytest.mark.asyncio
async def test_warning_ids_only_declared_safe_references(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_WARNING_CONTRADICTS", "true")
    root = tmp_path / "kb"
    _write(root, "universal/foundation/new.md", id_="ART-NEW", status="active",
           body="refcase", extra="tags: [safety-warning]\n"
           "contradicts: [ART-Z, ART-CLAIM, ART-Z, ../private, 'two words', 123, null]\n")
    _write(root, "universal/foundation/other.md", id_="ART-OTHER", status="active",
           body="refcase", extra="contradicts: ART-NEW\n")
    _write(root, "universal/foundation/hidden.md", id_="ART-HIDDEN", status="draft",
           body="refcase", extra="tags: [safety-warning]\ncontradicts: DO-NOT-SHOW\n")
    app = _app(tmp_path, monkeypatch, "kb_search,kb_get,tool_search,call_tool", current=True)
    async with Client(app) as c:
        data = (await c.call_tool("call_tool", {
            "name": "kb_search", "arguments": {"query": "refcase"},
        })).data
        warning, = data["warnings"]
        assert warning["contradicts"] == ["ART-CLAIM", "ART-Z"]
        assert "contradicts" not in data["hits"][0]
        assert "DO-NOT-SHOW" not in str(data)
        assert (await c.call_tool("kb_get", {"id": "ART-CLAIM"})).data["error"] == "not_found"


@pytest.mark.asyncio
async def test_warning_ids_bounded_and_only_explicitly_active(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_WARNING_CONTRADICTS", "true")
    root = tmp_path / "kb"
    targets = ", ".join(f"REF-{i:02}" for i in reversed(range(40)))
    for status in ("active", "accepted"):
        _write(root, f"universal/foundation/{status}.md", id_=status, status=status,
               body="manyrefs", extra=f"tags: [safety-warning]\ncontradicts: [{targets}]\n")
    app = _app(tmp_path, monkeypatch, "kb_search")
    async with Client(app) as c:
        data = (await c.call_tool("kb_search", {"query": "manyrefs"})).data
        warnings = {h["id"]: h for h in data["warnings"]}
        assert "contradicts" not in warnings["accepted"]
        assert warnings["active"]["contradicts"] == [f"REF-{i:02}" for i in range(32)]
        assert warnings["active"]["contradicts_truncated"] is True


def test_warning_ids_follow_warning_snapshot(tmp_path, monkeypatch):
    from data_olympus import tools_read
    from data_olympus.index import Index

    root = tmp_path / "kb"
    idx = Index(tmp_path / "index.db")

    def build(target):
        _write(root, "universal/foundation/warn.md", id_="W-1", status="active",
               body="snapshotcase", extra=f"tags: [safety-warning]\ncontradicts: {target}\n")
        idx.build(root, source_commit=target)

    build("OLD")
    original = tools_read.warning_references

    def swap(conn, ids):
        build("NEW")
        return original(conn, ids)

    monkeypatch.setattr(tools_read, "warning_references", swap)
    args = dict(idx=idx, query="snapshotcase", verbose=False, in_force=False,
                require_in_force=True, warning_contradicts=True)
    assert tools_read.serve_search(**args)["warnings"][0]["contradicts"] == ["OLD"]
    monkeypatch.setattr(tools_read, "warning_references", original)
    assert tools_read.serve_search(**args)["warnings"][0]["contradicts"] == ["NEW"]
