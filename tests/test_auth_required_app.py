"""KB_AUTH_REQUIRED through build_app and the health surfaces (issue #367)."""
from __future__ import annotations

import os
import subprocess
from unittest.mock import Mock

import httpx
import pytest

from data_olympus.config import check_auth_required, load_config
from data_olympus.server import build_app

TOKEN = "required-health-token-abc123"


@pytest.fixture(autouse=True)
def _git_env(monkeypatch):
    for k, v in (("NAME", "t"), ("EMAIL", "t@e.com")):
        monkeypatch.setenv(f"GIT_AUTHOR_{k}", v)
        monkeypatch.setenv(f"GIT_COMMITTER_{k}", v)


def _app(tmp_kb, tmp_index_path, tmp_path, **kw):
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=tmp_kb, check=True,
                   capture_output=True)
    subprocess.run(["git", "-C", str(tmp_kb), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_kb), "commit", "-m", "init"], check=True,
                   capture_output=True, env=os.environ)
    return build_app(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path, sync_interval_sec=60,
        staleness_degraded_sec=600, bootstrap_now=True, kb_remote_url="dummy",
        worktree_root=str(tmp_path / "wts"), pending_root=str(tmp_path / "pending"),
        push_queue_root=str(tmp_path / "pq"), write_block_tiers=[],
        write_block_paths=[], **kw,
    )


def test_non_string_token_is_refused() -> None:
    with pytest.raises(ValueError, match="KB_AUTH_PRINCIPALS entry 1"):
        check_auth_required("", [{"name": "a", "token": None}])
    with pytest.raises(ValueError, match="KB_AUTH_TOKEN"):
        check_auth_required(None, [])  # type: ignore[arg-type]


def test_build_app_refuses_null_principal_token(tmp_kb, tmp_index_path, tmp_path) -> None:
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True,
             auth_principals=[{"name": "a", "token": None}])


def test_build_app_refuses_blank_token(tmp_kb, tmp_index_path, tmp_path) -> None:
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True, auth_token="  ")


def test_blank_token_is_not_registered_beside_named_principal(
    tmp_kb, tmp_index_path, tmp_path,
) -> None:
    app = _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True, auth_token="   ",
               auth_principals=[{"name": "ci", "token": TOKEN}])
    state = app._dolympus_state  # type: ignore[attr-defined]
    assert state.config.auth_token == ""


def test_invalid_required_value_is_not_echoed(monkeypatch) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "s3cr3t-typo")
    with pytest.raises(ValueError) as info:
        load_config()
    assert "KB_AUTH_REQUIRED" in str(info.value)
    assert "s3cr3t-typo" not in str(info.value)


async def _health(app, headers=None, verbose=True):
    transport = httpx.ASGITransport(app=app.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        return (await c.get(f"/api/v1/health?verbose={str(verbose).lower()}",
                            headers=headers)).json()


@pytest.mark.asyncio
async def test_rest_health_reports_posture_to_authenticated(
    tmp_kb, tmp_index_path, tmp_path,
) -> None:
    app = _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True, auth_token=TOKEN)
    body = await _health(app, {"Authorization": f"Bearer {TOKEN}"})
    assert body["auth_required"] is True
    assert body["auth_configured"] is True
    compact = await _health(app, {"Authorization": f"Bearer {TOKEN}"}, verbose=False)
    assert compact["auth_required"] is True


@pytest.mark.asyncio
async def test_rest_health_anonymous_omits_posture(tmp_kb, tmp_index_path, tmp_path) -> None:
    app = _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True, auth_token=TOKEN)
    for verbose in (True, False):
        body = await _health(app, verbose=verbose)
        assert "auth_required" not in body
        assert "auth_configured" not in body


@pytest.mark.asyncio
async def test_rest_health_open_app_reports_false(tmp_kb, tmp_index_path, tmp_path) -> None:
    app = _app(tmp_kb, tmp_index_path, tmp_path)
    body = await _health(app)
    assert body["auth_required"] is False
    assert body["auth_configured"] is False


@pytest.mark.asyncio
async def test_mcp_health_posture(tmp_kb, tmp_index_path, tmp_path, monkeypatch) -> None:
    from fastmcp import Client

    app = _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True, auth_token=TOKEN)
    for headers, expect in (({"authorization": f"Bearer {TOKEN}"}, True), ({}, False)):
        monkeypatch.setattr("fastmcp.server.dependencies.get_http_headers",
                            lambda *_a, _h=headers, **_k: _h)
        async with Client(app) as client:
            result = await client.call_tool("kb_health", {"verbose": True})
        assert ("auth_required" in result.data) is expect
        assert ("auth_configured" in result.data) is expect
        if expect:
            assert result.data["auth_required"] is True
            assert result.data["auth_configured"] is True


def test_required_auth_refuses_one_shot_principals(tmp_kb, tmp_index_path, tmp_path) -> None:
    with pytest.raises(ValueError, match="KB_AUTH_PRINCIPALS") as failure:
        _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True,
             auth_principals=iter([{"name": "ci", "token": TOKEN}]))
    assert TOKEN not in str(failure.value)


def test_required_auth_checks_loaded_principal_type(tmp_kb, tmp_index_path) -> None:
    from data_olympus.config import Config
    from data_olympus.server import build_app_from_config

    config = Config(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path, kb_remote_url="dummy",
        sync_interval_sec=60, staleness_degraded_sec=600, confidence_threshold=0.5,
        http_port=8080, auth_required=True,
        auth_principals=iter([{"name": "ci", "token": TOKEN}]),  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="KB_AUTH_PRINCIPALS"):
        build_app_from_config(config, bootstrap_now=False)


@pytest.mark.parametrize("from_config", [False, True])
def test_required_auth_refuses_empty_registry_before_server_construction(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch, from_config,
) -> None:
    from data_olympus.config import Config
    from data_olympus.principals import PrincipalRegistry
    from data_olympus.server import build_app_from_config

    constructor = Mock()
    monkeypatch.setattr("data_olympus.server.FastMCP", constructor)
    monkeypatch.setattr(PrincipalRegistry, "auth_configured", property(lambda _self: False))
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        if from_config:
            config = Config(
                kb_main_path=tmp_kb, kb_index_path=tmp_index_path, kb_remote_url="dummy",
                sync_interval_sec=60, staleness_degraded_sec=600, confidence_threshold=0.5,
                http_port=8080, auth_required=True, auth_token=TOKEN,
            )
            build_app_from_config(config, bootstrap_now=False)
        else:
            _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True, auth_token=TOKEN)
    constructor.assert_not_called()
