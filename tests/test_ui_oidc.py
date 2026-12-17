"""Browser sign-in with a simulated OIDC provider and real signed ID tokens."""
import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from joserfc import jwk, jwt

from tests.test_agora_mcp import PRINCIPALS, _app
from tests.test_agora_web import UI, client, csrf, login

ISSUER = "https://id.example/realm"
CALLBACK = "/ui/oidc/callback"
OPTIONS = {
    "issuer": ISSUER, "client_id": "olympus", "origin": "https://test",
    "audiences": ["team"], "scopes": ["openid", "profile", "teams"], "client_auth": "none",
    "attributes": {"display_name": "profile.full_name", "principal": "employee.id"},
    "required_claims": {"groups": "engineering", "email_verified": True},
    "accounts": {"subject-7": {"person": "ana", "principal": "E7"}},
}


@pytest.mark.asyncio
async def test_required_auth_without_a_provider(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    # Provider settings inherited from a shared environment do not opt this app in.
    monkeypatch.delenv("KB_OIDC", raising=False)
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "unrelated")
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, auth_required=True)
    async with client(app) as c:
        page = await c.get(UI)
        assert "Personal token" in page.text and "/ui/oidc/start" not in page.text
        for path in ("/ui/oidc/start", CALLBACK):
            assert (await c.get(path)).status_code == 404
        await login(c)
        assert "ana-claude" in (await c.get(UI + "?view=preferences")).text


@pytest.mark.asyncio
async def test_optional_token_login_alongside_oidc(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    monkeypatch.setenv("KB_OIDC", json.dumps({**OPTIONS, "token_login": True}))
    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS, auth_required=True)
    async with client(app) as c:
        page = await c.get(UI)
        assert "Personal token" in page.text and "/ui/oidc/start" in page.text
        await login(c, "t-ben")
        assert "ana-claude" not in (await c.get(UI + "?view=preferences")).text


@pytest.mark.asyncio
async def test_oidc_login(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    monkeypatch.setenv("KB_OIDC", json.dumps(OPTIONS))
    key = jwk.RSAKey.generate_key(auto_kid=True)
    other = jwk.RSAKey.generate_key(auto_kid=True)
    claims = {}
    params = {}
    signing_key = key

    def serve(request):
        url = str(request.url)
        if url == ISSUER + "/.well-known/openid-configuration":
            data = dict(issuer=ISSUER, authorization_endpoint=ISSUER + "/authorize",
                        token_endpoint=ISSUER + "/token", jwks_uri=ISSUER + "/keys")
        elif url == ISSUER + "/keys":
            data = {"keys": [key.as_dict(private=False)]}
        else:
            assert url == ISSUER + "/token"
            form = parse_qs(request.content.decode())
            digest = hashlib.sha256(form["code_verifier"][0].encode()).digest()
            expected = base64.urlsafe_b64encode(digest).decode().strip("=")
            assert params["code_challenge"] == [expected]
            assert form["redirect_uri"] == ["https://test" + CALLBACK]
            data = {"id_token": jwt.encode({"alg": "RS256"}, claims, signing_key)}
        return httpx.Response(200, json=data)

    app = _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)
    async with client(app) as c:
        page = await c.get(UI)
        assert "/ui/oidc/start" in page.text and "Personal token" not in page.text
        assert (await c.post(UI, data=dict(action="login", token="t-ana",
                                            csrf=csrf(page)))).status_code == 403
        monkeypatch.setattr("data_olympus.ui.oidc.http_client",
                            lambda: httpx.AsyncClient(transport=httpx.MockTransport(serve)))

        async def start(**extra):
            nonlocal params, claims
            response = await c.get("/ui/oidc/start")
            assert response.status_code == 303
            parsed = urlsplit(response.headers["location"])
            assert parsed.path == "/realm/authorize"
            params = parse_qs(parsed.query)
            assert params["code_challenge_method"] == ["S256"]
            assert params["scope"] == ["openid profile teams"]
            claims = dict(iss=ISSUER, sub="subject-7", aud=["olympus", "team"], azp="olympus",
                          iat=int(time.time()), exp=int(time.time()) + 600,
                          nonce=params["nonce"][0], employee={"id": "E7"},
                          groups=["engineering"], email_verified=True,
                          profile={"full_name": "Ana <G>"})
            claims.update(extra)
            return dict(code="test-code", state=params["state"][0])

        for invalid in [dict(iss="https://elsewhere"), dict(aud=["team"]),
                        dict(aud=["olympus", "team", "unknown"]), dict(azp="other"),
                        dict(nonce="wrong"), dict(sub="another"), dict(groups=[]),
                        dict(employee={"id": "E1"}), dict(email_verified=1),
                        dict(exp=1), dict(iat=9999999999)]:
            rejected = await c.get(CALLBACK, params=await start(**invalid))
            assert rejected.status_code == 403 and "test-code" not in rejected.text
        signing_key = other
        assert (await c.get(CALLBACK, params=await start())).status_code == 403
        signing_key = key
        query = await start()
        async with client(app) as stranger:
            assert (await stranger.get(CALLBACK, params=query)).status_code == 403
        cookies = dict(c.cookies)
        callback = await c.get(CALLBACK, params=query)
        assert callback.is_success
        assert "Ana &lt;G&gt;" in (await c.get(UI)).text
        assert "ana-claude" in (await c.get(UI + "?view=preferences")).text
        c.cookies.update(cookies)
        assert (await c.get(CALLBACK, params=query)).status_code == 403


@pytest.mark.parametrize("change", [{"issuer": "http://id"}, {"origin": "https://test/path"},
                                    {"accounts": {"sub": {"person": "ana-claude"}}},
                                    {"accounts": {}}, {"unknown": "typo"}])
def test_bad_oidc_fails_closed(tmp_kb, tmp_index_path, tmp_path, monkeypatch, change):
    monkeypatch.setenv("KB_OIDC", json.dumps({**OPTIONS, **change}))
    with pytest.raises(ValueError, match="KB_OIDC"):
        _app(tmp_kb, tmp_index_path, tmp_path, principals=PRINCIPALS)


def test_no_oidc_in_shared_local_mode(tmp_kb, tmp_index_path, tmp_path, monkeypatch):
    monkeypatch.setenv("KB_OIDC", json.dumps(OPTIONS))
    with pytest.raises(ValueError, match="KB_OIDC"):
        _app(tmp_kb, tmp_index_path, tmp_path)


@pytest.mark.asyncio
async def test_busy_provider_preserves_active_signins_and_backs_off(monkeypatch):
    from data_olympus.principals import PrincipalRegistry
    from data_olympus.ui import oidc

    calls = []

    def unavailable(request):
        calls.append(request)
        return httpx.Response(503)

    monkeypatch.setattr(oidc, "http_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(unavailable)))
    provider = oidc.Provider(oidc.Settings.model_validate(OPTIONS), "", PrincipalRegistry())
    for _ in range(2):
        with pytest.raises((httpx.HTTPError, ValueError)):
            await provider.begin("first", UI)
    assert len(calls) == 1
    provider.endpoints = (ISSUER + "/authorize", ISSUER + "/token", ISSUER + "/keys")
    provider.flows.update({str(i): oidc.Flow("other", "", "", "", float("inf"), UI)
                           for i in range(2048)})
    with pytest.raises(ValueError):
        await provider.begin("first", UI)
    assert "0" in provider.flows
    provider.flows["0"] = oidc.Flow("other", "", "", "", 0, UI)
    _, cookie = await provider.begin("first", UI)
    assert cookie in provider.flows and "0" not in provider.flows
