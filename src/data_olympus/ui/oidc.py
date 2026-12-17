"""Data Olympus browser sign-in. One configured issuer, explicit person bindings."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic, time
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlencode, urlsplit

import httpx
from joserfc import jwk, jwt
from joserfc.errors import JoseError
from pydantic import BaseModel

from data_olympus.principals import CAP_AGORA_READ
from data_olympus.rate_limit import SlidingWindowLimiter
from data_olympus.ui import HEADERS, prompt

if TYPE_CHECKING:
    from fastmcp import FastMCP
    from starlette.requests import Request
    from starlette.responses import Response

    from data_olympus.principals import Principal, PrincipalRegistry
    from data_olympus.ui.sessions import Sessions

CALLBACK = "/ui/oidc/callback"
COOKIE = "__Host-olympus-flow"


class Account(BaseModel, extra="forbid", strict=True):
    person: str
    principal: str | None = None


class Attributes(BaseModel, extra="forbid", strict=True):
    principal: str = "sub"
    display_name: str = "name"


class Settings(BaseModel, extra="forbid", strict=True):
    issuer: str
    origin: str
    client_id: str
    accounts: dict[str, Account]
    attributes: Attributes = Attributes()
    scopes: list[str] = ["openid", "profile"]
    audiences: list[str] = []
    required_claims: dict[str, str | bool | int] = {}
    algorithms: list[Literal["RS256", "PS256", "ES256"]] = ["RS256"]
    token_url: str = ""
    jwks_uri: str = ""
    authorization_url: str = ""
    token_login: bool = False
    client_auth: Literal["basic", "post", "none"] = "basic"


def https(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.fragment or parsed.query or "\\" in value or value.strip() != value):
        raise ValueError
    return value


def settings(raw: str, registry: PrincipalRegistry, secret: str) -> Settings:
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        for key in ("issuer", "client_id", "token_url", "jwks_uri"):
            if value := os.getenv("OIDC_" + key.upper()):
                data.setdefault(key, value)
        if aud := os.getenv("OIDC_AUDIENCE"):
            data.setdefault("audiences", [aud])
        if algorithms := os.getenv("JWT_ALGORITHMS"):
            data.setdefault("algorithms", algorithms.split(","))
        config = Settings.model_validate(data)
        if (not registry.auth_configured or not config.accounts
                or not config.algorithms or not config.client_id
                or "openid" not in config.scopes or not config.attributes.principal
                or urlsplit(https(config.origin)).path or config.origin.endswith(("/", "?", "#"))
                or any(not item or " " in item for item in config.scopes)
                or any(not item for item in config.audiences)
                or (config.client_auth != "none" and not secret)):
            raise ValueError
        for endpoint in (config.issuer, config.token_url,
                         config.authorization_url, config.jwks_uri):
            if endpoint:
                https(endpoint)
        if not config.issuer:
            raise ValueError
        for sub, account in config.accounts.items():
            person = registry.get(account.person)
            if (not sub or not person or person.kind != "person" or not person.has(CAP_AGORA_READ)
                    or (config.attributes.principal != "sub" and not account.principal)):
                raise ValueError
        return config
    except (ValueError, TypeError):
        raise ValueError("Invalid KB_OIDC settings or person binding") from None


def claim(claims: dict[str, Any], path: str) -> Any:
    if path in claims:
        return claims[path]
    result: Any = claims
    for part in path.split("."):
        if not isinstance(result, dict):
            raise ValueError
        result = result.get(part)
    return result


def verify(config: Settings, token: str, keys: jwk.KeySet, nonce: str) -> tuple[str, str, int]:
    claims = jwt.decode(token, keys, algorithms=config.algorithms).claims
    now = int(time())
    aud = claims["aud"]
    if isinstance(aud, str):
        aud = [aud]
    if (claims["iss"] != config.issuer or claims["nonce"] != nonce
            or not isinstance(claims["sub"], str)
            or not isinstance(aud, list) or set(aud) != {config.client_id, *config.audiences}
            or (len(aud) > 1 and "azp" not in claims)
            or claims.get("azp", config.client_id) != config.client_id
            or type(claims["exp"]) is not int or type(claims["iat"]) is not int
            or claims["exp"] <= now or claims["iat"] > now + 30
            or claims["iat"] >= claims["exp"]
            or ("nbf" in claims and (type(claims["nbf"]) is not int or claims["nbf"] > now))):
        raise ValueError
    account = config.accounts[claims["sub"]]
    if claim(claims, config.attributes.principal) != (account.principal or claims["sub"]):
        raise ValueError
    for path, required in config.required_claims.items():
        actual = claim(claims, path)
        values = actual if isinstance(actual, list) else [actual]
        if not any(type(v) is type(required) and v == required for v in values):
            raise ValueError
    try:
        label = claim(claims, config.attributes.display_name)
    except ValueError:
        label = ""
    if not isinstance(label, str) or not label.isprintable() or len(label) > 100:
        label = ""
    return account.person, label, claims["exp"] - now


def http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=5, follow_redirects=False)


@dataclass(frozen=True)
class Flow:
    sid: str
    state: str
    verifier: str
    nonce: str
    expires: float
    destination: str


class Provider:
    def __init__(self, config: Settings, secret: str, registry: PrincipalRegistry):
        self.config = config
        self.secret = secret
        self.registry = registry
        self.flows: OrderedDict[str, Flow] = OrderedDict()
        self.endpoints: tuple[str, str, str] | None = None
        self.discovery_lock = asyncio.Lock()
        self.retry_after = 0.0
        self.keys: jwk.KeySet | None = None
        self.valid_until = 0.0

    async def discover(self, client: httpx.AsyncClient) -> tuple[str, str, str]:
        cfg = self.config
        async with self.discovery_lock:
            if self.endpoints:
                return self.endpoints
            if monotonic() < self.retry_after:
                raise ValueError
            self.retry_after = monotonic() + 15
            data: dict[str, Any] = {}
            if not (cfg.authorization_url and cfg.token_url and cfg.jwks_uri):
                uri = cfg.issuer.rstrip("/") + "/.well-known/openid-configuration"
                data = (await client.get(uri)).raise_for_status().json()
                if data["issuer"] != cfg.issuer:
                    raise ValueError
            self.endpoints = (https(cfg.authorization_url or data["authorization_endpoint"]),
                              https(cfg.token_url or data["token_endpoint"]),
                              https(cfg.jwks_uri or data["jwks_uri"]))
        return self.endpoints

    async def begin(self, sid: str, destination: str) -> tuple[str, str]:
        async with http_client() as client:
            authorize, _, _ = await self.discover(client)
        now = monotonic()
        while self.flows and next(iter(self.flows.values())).expires <= now:
            self.flows.popitem(last=False)
        if len(self.flows) >= 2048 or sum(f.sid == sid for f in self.flows.values()) >= 4:
            raise ValueError
        flow = Flow(sid, secrets.token_urlsafe(), secrets.token_urlsafe(48),
                    secrets.token_urlsafe(), now + 300, destination)
        cookie = secrets.token_urlsafe()
        self.flows[cookie] = flow
        challenge = base64.urlsafe_b64encode(hashlib.sha256(flow.verifier.encode()).digest())
        query = urlencode(dict(client_id=self.config.client_id, response_type="code",
                               redirect_uri=self.config.origin + CALLBACK, state=flow.state,
                               nonce=flow.nonce, scope=" ".join(self.config.scopes),
                               code_challenge=challenge.decode().rstrip("="),
                               code_challenge_method="S256"))
        return authorize + "?" + query, cookie

    async def exchange(self, flow: Flow, code: str) -> tuple[Principal, str, int]:
        cfg = self.config
        body = dict(grant_type="authorization_code", code=code, code_verifier=flow.verifier,
                    client_id=cfg.client_id, redirect_uri=cfg.origin + CALLBACK)
        auth = None
        if cfg.client_auth == "basic":
            auth = httpx.BasicAuth(cfg.client_id, self.secret)
        elif cfg.client_auth == "post":
            body["client_secret"] = self.secret
        async with http_client() as client:
            _, endpoint, jwks = await self.discover(client)
            response = (await client.post(endpoint, data=body, auth=auth) if auth
                        else await client.post(endpoint, data=body))
            result = response.raise_for_status().json()
            if self.keys is None or monotonic() >= self.valid_until:
                data = (await client.get(jwks)).raise_for_status().json()
                self.keys = jwk.KeySet.import_key_set(data)
                self.valid_until = monotonic() + 60
            name, label, ttl = verify(cfg, result["id_token"], self.keys, flow.nonce)
            principal = self.registry.get(name)
            if not principal or principal.kind != "person" or not principal.has(CAP_AGORA_READ):
                raise ValueError
            return principal, label, ttl


def register(app: FastMCP, provider: Provider, sessions: Sessions, home: str,
             preferences: str) -> None:
    from starlette.responses import HTMLResponse, RedirectResponse

    attempts = SlidingWindowLimiter(max_per_hour=240)
    failures = (ValueError, KeyError, TypeError, JoseError, httpx.HTTPError, AttributeError)
    headers = {**HEADERS, "Referrer-Policy": "no-referrer"}

    def denied() -> Response:
        return HTMLResponse(prompt("Sign-in failed", '<a href="/ui/">Try again</a>'),
                            status_code=403, headers=headers)

    @app.custom_route("/ui/oidc/start", methods=["GET"])
    async def start(request: Request) -> Response:
        sid = request.cookies.get(sessions.key, "")
        session = sessions.get(sid)
        addr = request.client.host if request.client else "unknown"
        if (not session or session.principal
                or str(request.base_url) != provider.config.origin + "/"
                or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
                or not attempts.allow(remote_addr=addr, agent_identity="oidc")):
            return denied()
        target = preferences if request.query_params.get("view") == "preferences" else home
        try:
            url, cookie = await provider.begin(sid, target)
        except failures:
            return denied()
        response = RedirectResponse(url, status_code=303, headers=headers)
        response.set_cookie(COOKIE, cookie, max_age=300, secure=True, httponly=True, samesite="lax")
        return response

    @app.custom_route(CALLBACK, methods=["GET"])
    async def callback(request: Request) -> Response:
        query = request.query_params
        flow = provider.flows.pop(request.cookies.get(COOKIE, ""), None)
        if (not flow or flow.expires <= monotonic() or not sessions.get(flow.sid)
                or str(request.base_url) != provider.config.origin + "/"
                or len(query.multi_items()) != len(query) or query.get("state") != flow.state
                or "error" in query or not query.get("code")
                or query.get("iss", provider.config.issuer) != provider.config.issuer):
            return denied()
        try:
            principal, label, ttl = await provider.exchange(flow, query["code"])
        except failures:
            return denied()
        if not sessions.get(flow.sid) or flow.expires <= monotonic():
            return denied()
        sessions.discard(flow.sid)
        # A same-origin landing page lets the Strict session cookie accompany navigation.
        body = (f'<meta http-equiv="refresh" content="0;url={flow.destination}">'
                f'<a href="{flow.destination}">Continue</a>')
        response = HTMLResponse(prompt("Signed in", body), headers=headers)
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="lax")
        sessions.issue(response, principal, lifetime=ttl, display_name=label)
        return response
