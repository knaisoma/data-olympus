"""KB_AUTH_REQUIRED: refuse to start without a usable principal (issue #367)."""
from __future__ import annotations

import os
import subprocess

import httpx
import pytest

from data_olympus.config import Config, load_config
from data_olympus.server import build_app

_TOKEN = "t0k3n-value-for-tests"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("KB_AUTH_TOKEN", "KB_AUTH_PRINCIPALS", "KB_AUTH_REQUIRED"):
        monkeypatch.delenv(name, raising=False)


def test_required_with_no_principals_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "true")
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        load_config()


@pytest.mark.parametrize("token", ["", "   ", "\t\n"])
def test_required_with_blank_token_fails(
    monkeypatch: pytest.MonkeyPatch, token: str,
) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "true")
    monkeypatch.setenv("KB_AUTH_TOKEN", token)
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        load_config()


def test_required_with_blank_token_and_blank_principals_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "1")
    monkeypatch.setenv("KB_AUTH_TOKEN", "  ")
    monkeypatch.setenv("KB_AUTH_PRINCIPALS", "  ")
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        load_config()


def test_required_with_blank_token_and_principal_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "true")
    monkeypatch.setenv("KB_AUTH_TOKEN", "   ")
    monkeypatch.setenv("KB_AUTH_PRINCIPALS", f'[{{"name":"ci","token":"{_TOKEN}"}}]')
    assert load_config().auth_required is True


@pytest.mark.parametrize("principals", [
    '[{"name":"a","token":"   "}]',
    '[{"name":"a"}]',
    "not json",
    "[]",
])
def test_required_with_malformed_principals_names_required(
    monkeypatch: pytest.MonkeyPatch, principals: str,
) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "true")
    monkeypatch.setenv("KB_AUTH_PRINCIPALS", principals)
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED") as info:
        load_config()
    assert "KB_AUTH_PRINCIPALS" in str(info.value)


def test_malformed_principal_json_never_echoes_credentials(monkeypatch) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "true")
    monkeypatch.setenv("KB_AUTH_PRINCIPALS", '[{"token":"' + _TOKEN + '"')
    with pytest.raises(ValueError, match="KB_AUTH_PRINCIPALS") as info:
        load_config()
    assert _TOKEN not in str(info.value)


def test_unset_with_blank_principal_token_keeps_old_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KB_AUTH_PRINCIPALS", '[{"name":"a","token":"   "}]')
    with pytest.raises(ValueError) as info:
        load_config()
    assert "KB_AUTH_REQUIRED" not in str(info.value)


def test_required_error_never_prints_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "true")
    monkeypatch.setenv("KB_AUTH_TOKEN", "   ")
    with pytest.raises(ValueError) as info:
        load_config()
    assert "'   '" not in str(info.value)


def test_required_with_token_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "true")
    monkeypatch.setenv("KB_AUTH_TOKEN", _TOKEN)
    config = load_config()
    assert config.auth_required is True


def test_required_with_principals_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "true")
    monkeypatch.setenv("KB_AUTH_PRINCIPALS", f'[{{"name":"ci","token":"{_TOKEN}"}}]')
    assert load_config().auth_required is True


def test_unset_is_unchanged() -> None:
    config = load_config()
    assert config.auth_required is False
    assert config.auth_token == ""
    assert config.auth_principals == []


def test_explicitly_false_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "false")
    assert load_config().auth_required is False


def test_misspelled_value_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_AUTH_REQUIRED", "ture")
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        load_config()


# ---- health fields -------------------------------------------------------

def _app(tmp_kb, tmp_index_path, tmp_path, **kw):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.com"}
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=tmp_kb, check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(tmp_kb), "commit", "-m", "init"], check=True, env=env)
    return build_app(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path, sync_interval_sec=60,
        staleness_degraded_sec=600, bootstrap_now=True, kb_remote_url="dummy",
        worktree_root=str(tmp_path / "wts"), pending_root=str(tmp_path / "pending"),
        push_queue_root=str(tmp_path / "pq"), write_block_tiers=[],
        write_block_paths=[], **kw,
    )


async def _health(app, headers=None):
    transport = httpx.ASGITransport(app=app.http_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        return (await c.get("/api/v1/health", headers=headers)).json()


@pytest.mark.asyncio
async def test_health_reports_auth_state_to_authenticated_caller(
    tmp_kb, tmp_index_path, tmp_path,
) -> None:
    app = _app(tmp_kb, tmp_index_path, tmp_path, auth_token=_TOKEN, auth_required=True)
    body = await _health(app, {"Authorization": f"Bearer {_TOKEN}"})
    assert body["auth_required"] is True
    assert body["auth_configured"] is True


@pytest.mark.asyncio
async def test_health_hides_auth_state_from_anonymous_caller(
    tmp_kb, tmp_index_path, tmp_path,
) -> None:
    app = _app(tmp_kb, tmp_index_path, tmp_path, auth_token=_TOKEN, auth_required=True)
    body = await _health(app)
    assert "auth_required" not in body
    assert "auth_configured" not in body


@pytest.mark.asyncio
async def test_health_unset_reports_false_false(
    tmp_kb, tmp_index_path, tmp_path,
) -> None:
    app = _app(tmp_kb, tmp_index_path, tmp_path)
    body = await _health(app)
    assert body["auth_required"] is False
    assert body["auth_configured"] is False


@pytest.mark.asyncio
async def test_mcp_kb_health_reports_auth_state(
    tmp_kb, tmp_index_path, tmp_path, monkeypatch,
) -> None:
    from fastmcp import Client

    app = _app(tmp_kb, tmp_index_path, tmp_path, auth_token=_TOKEN, auth_required=True)
    monkeypatch.setattr(
        "fastmcp.server.dependencies.get_http_headers",
        lambda *_a, **_k: {"authorization": f"Bearer {_TOKEN}"},
    )
    async with Client(app) as client:
        result = await client.call_tool("kb_health", {})
    assert result.data["auth_required"] is True
    assert result.data["auth_configured"] is True


# ---- app builders must enforce the requirement too -----------------------

def test_build_app_required_without_principal_fails(
    tmp_kb, tmp_index_path, tmp_path,
) -> None:
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True)


def test_build_app_required_with_blank_token_fails(
    tmp_kb, tmp_index_path, tmp_path,
) -> None:
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        _app(tmp_kb, tmp_index_path, tmp_path, auth_required=True, auth_token="  ")


def test_build_app_from_config_required_without_principal_fails(
    tmp_kb, tmp_index_path,
) -> None:
    from data_olympus.server import build_app_from_config

    config = Config(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path, kb_remote_url="dummy",
        sync_interval_sec=60, staleness_degraded_sec=600, http_port=8080,
        confidence_threshold=0.85, auth_required=True,
    )
    with pytest.raises(ValueError, match="KB_AUTH_REQUIRED"):
        build_app_from_config(config, bootstrap_now=False)


def test_compact_health_keeps_false_auth_fields_and_omits_none() -> None:
    from data_olympus.models import HealthResponse

    shown = HealthResponse.with_auth_state(
        _health_model(),
        required=False, configured=False, authorized=True,
    ).compact_dump()
    assert shown["auth_required"] is False
    assert shown["auth_configured"] is False
    hidden = _health_model().with_auth_state(
        required=True, configured=True, authorized=False,
    ).compact_dump()
    assert "auth_required" not in hidden
    assert "auth_configured" not in hidden


def _health_model():
    from data_olympus.models import HealthResponse

    fields = {
        n: f for n, f in HealthResponse.model_fields.items() if f.is_required()
    }
    defaults = {n: (0 if f.annotation is int else "x" if f.annotation is str
                    else 0.0 if f.annotation is float else False)
                for n, f in fields.items()}
    return HealthResponse(**defaults)


@pytest.mark.asyncio
async def test_explicit_flag_is_reported_when_loaded_config_disagrees(
    tmp_kb, tmp_index_path, tmp_path,
) -> None:
    cfg = Config(
        kb_main_path=tmp_kb, kb_index_path=tmp_index_path, kb_remote_url="dummy",
        sync_interval_sec=60, staleness_degraded_sec=600, confidence_threshold=0.5,
        http_port=8080, auth_token=_TOKEN, auth_required=False,
        agora_state_path=str(tmp_path / "agora.db"),
        agora_audit_log_path=str(tmp_path / "agora.log"),
        worktree_root=str(tmp_path / "wts"), pending_root=str(tmp_path / "pending"),
        push_queue_root=str(tmp_path / "pq"),
    )
    app = _app(
        tmp_kb, tmp_index_path, tmp_path,
        auth_token=_TOKEN, auth_required=True, loaded_config=cfg,
    )
    body = await _health(app, {"Authorization": f"Bearer {_TOKEN}"})
    assert body["auth_required"] is True


@pytest.mark.parametrize("token", ["abc\n", "ab\ncd", "ab cd", "ab\tcd", "tökén"])
def test_unsendable_operator_token_is_refused(token: str) -> None:
    from data_olympus.config import check_auth_required
    with pytest.raises(ValueError, match="KB_AUTH_TOKEN") as info:
        check_auth_required(token, [])
    assert token not in str(info.value)


@pytest.mark.parametrize("token", ["ab\ncd", "ab cd"])
def test_unsendable_principal_token_is_refused(token: str) -> None:
    from data_olympus.config import check_auth_required
    with pytest.raises(ValueError, match="KB_AUTH_PRINCIPALS"):
        check_auth_required("", [{"name": "a", "token": token}])


def test_principal_token_with_trailing_newline_is_usable() -> None:
    # The registry strips principal tokens, so the stripped value is sendable.
    from data_olympus.config import check_auth_required
    check_auth_required("", [{"name": "a", "token": "abc\n"}])


def test_operator_token_with_trailing_newline_beside_principal_is_refused() -> None:
    from data_olympus.config import check_auth_required
    with pytest.raises(ValueError, match="KB_AUTH_TOKEN"):
        check_auth_required("abc\n", [{"name": "a", "token": "good"}])
