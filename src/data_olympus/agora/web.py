"""Same-origin browser adapter. Only opaque, short-lived IDs go in cookies."""
from __future__ import annotations

import secrets
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode

from pydantic import ValidationError
from starlette.responses import HTMLResponse, RedirectResponse, Response

from data_olympus.agora import views
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.preferences import SETTINGS, disabled, save
from data_olympus.agora.rest import HTTP_ERRORS, EventStream, _stream
from data_olympus.agora.status import participant
from data_olympus.principals import AGORA_TOOL_CAPABILITY, CAP_AGORA_READ, CAP_READ
from data_olympus.rate_limit import SlidingWindowLimiter
from data_olympus.rest_api import _offload
from data_olympus.ui import HEADERS

if TYPE_CHECKING:
    from collections import Counter
    from collections.abc import AsyncIterator, Callable

    from fastmcp import FastMCP
    from starlette.requests import Request

    from data_olympus.agora.bundle import Agora
    from data_olympus.index import Index
    from data_olympus.principals import Principal, PrincipalRegistry
    from data_olympus.ui import Shell

ROOT = views.SECTION.root
TTL = 8 * 3600


@dataclass(frozen=True)
class Session:
    principal: Principal | None
    csrf: str
    expires: float
    challenge_peer: str


class Sessions:
    """Process-local. Anonymous login challenges cannot displace signed-in sessions."""

    def __init__(self, secure: bool):
        self.secure = secure
        self.key = "__Host-agora" if secure else "agora-local"
        self.active: OrderedDict[str, Session] = OrderedDict()
        self.pending: OrderedDict[str, Session] = OrderedDict()

    def get(self, sid: str) -> Session | None:
        session = self.active.get(sid) or self.pending.get(sid)
        if session and session.expires > monotonic():
            return session
        self.discard(sid)
        return None

    def discard(self, sid: str) -> None:
        self.active.pop(sid, None)
        self.pending.pop(sid, None)

    def issue(self, response: Response, principal: Principal | None, peer: str = "") -> Session:
        sid = secrets.token_urlsafe(32)
        ttl = TTL if principal else 600
        now = monotonic()
        if principal is None:
            while self.pending and next(iter(self.pending.values())).expires <= now:
                self.pending.popitem(last=False)
            if (len(self.pending) >= 2048
                    or sum(s.challenge_peer == peer for s in self.pending.values()) >= 64):
                raise AgoraError("rate_limited", "Too many sign-in requests. Try again later.")
        session = Session(principal, secrets.token_urlsafe(32), now + ttl,
                          peer if principal is None else "")
        bucket = self.active if principal else self.pending
        if len(bucket) >= 2048:
            bucket.popitem(last=False)
        bucket[sid] = session
        response.set_cookie(self.key, sid, max_age=ttl, httponly=True, secure=self.secure,
                            samesite="strict", path="/" if self.secure else ROOT)
        return session


async def _form(request: Request, session: Session | None, limit: int) -> dict[str, str]:
    if not session or request.headers.get("sec-fetch-site", "same-origin") != "same-origin":
        raise AgoraError("forbidden")
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise AgoraError("forbidden")
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise AgoraError("forbidden")
    buf = bytearray()
    async for chunk in request.stream():
        if len(buf) + len(chunk) > limit:
            raise AgoraError("too_large")
        buf.extend(chunk)
    try:
        pairs = parse_qsl(buf.decode(), keep_blank_values=True, max_num_fields=16,
                          strict_parsing=True, errors="strict")
    except ValueError:
        raise AgoraError("invalid") from None
    data = dict(pairs)
    if len(data) != len(pairs) or not secrets.compare_digest(
            data.pop("csrf", "").encode(), session.csrf.encode()):
        raise AgoraError("forbidden")
    return data


def _operation(data: dict[str, str]) -> tuple[str, dict[str, Any], str]:
    """Never pass arbitrary form fields (identity, session, etc.) through."""
    action = data["action"]
    if action == "caught_up":
        return action, {"ack": int(data["ack"])}, ROOT
    if action == "membership":
        return action, dict(action=data["change"], project=data["project"],
                            participant=data["participant"], role=data.get("role", "member")), ROOT
    if action == "contact":
        return action, dict(action="accept", other=data["other"]), ROOT
    tid = data["thread_id"]
    target = ROOT + "?" + urlencode({"view": "thread", "thread_id": tid})
    if action in {"approve_claim", "reject_claim", "approve_takeover", "reject_takeover"}:
        takeover = action.endswith("_takeover")
        return ("takeover" if takeover else "handover_respond",
                dict(action=action.split("_")[0] if takeover else action, thread_id=tid,
                     expected_version=int(data["version"])), ROOT)
    if action == "mark_seen":
        return action, {"thread_ids": [tid]}, ROOT
    fields = {"vote": ("option_id", "rationale"), "reply": ("body",),
              "decide": ("option_id", "rationale", "outcome"), "vote_review": ("agent",)}
    args = {"thread_id": tid, **{k: data[k] for k in fields[action]}}
    if action == "vote_review":
        args["action"] = data["change"]
    return action, args, target


def register_web(app: FastMCP, agora: Agora, registry: PrincipalRegistry,
                 operations: dict[str, Callable[..., dict[str, Any]]], idx: Index,
                 connections: Counter[str], max_body_bytes: int, shell: Shell) -> None:
    from data_olympus.server import _current_principal

    shell.sections.append(views.SECTION)
    auth = registry.auth_configured
    sessions = Sessions(auth)
    attempts = SlidingWindowLimiter(max_per_hour=30)
    limit = min(65536, max_body_bytes) if max_body_bytes > 0 else 65536

    @app.custom_route(ROOT + "board.css", methods=["GET"])
    async def board_css(_request: Request) -> Response:
        return Response(views.CSS, media_type="text/css", headers=HEADERS)

    @app.custom_route(ROOT + "board.js", methods=["GET"])
    async def board_js(_request: Request) -> Response:
        return Response(views.JS, media_type="application/javascript", headers=HEADERS)

    def trusted_transport(request: Request) -> bool:
        if auth and request.url.scheme == "https":
            return True
        # A Host header alone cannot establish that a caller is on this machine.
        return (request.url.hostname in {"localhost", "127.0.0.1", "::1"}
                and request.client is not None
                and request.client.host in {"127.0.0.1", "::1"}
                and "forwarded" not in request.headers and "x-forwarded-for" not in request.headers)

    async def submit(request: Request, sid: str, session: Session | None) -> Response:
        data = await _form(request, session, limit)
        redirect = RedirectResponse(ROOT, status_code=303, headers=HEADERS)
        # Logout or expiry may have occurred while reading the request body.
        if not session or sessions.get(sid) is not session:
            raise AgoraError("forbidden")
        if data.get("action") == "logout":
            sessions.discard(sid)
            redirect.delete_cookie(sessions.key, path="/" if auth else ROOT,
                                   secure=auth, httponly=True, samesite="strict")
            return redirect
        principal = session.principal
        if not principal:
            if data.get("action") != "login" or not auth:
                raise AgoraError("forbidden")
            addr = request.client.host if request.client else "unknown"
            if not attempts.allow(remote_addr=addr, agent_identity="login"):
                raise AgoraError("rate_limited")
            principal = registry.resolve("Bearer " + data.get("token", ""))
            if not (principal.authenticated and principal.kind == "person"
                    and principal.has(CAP_AGORA_READ)):
                raise AgoraError("forbidden", "Sign in with a person token with Agora access.")
            sessions.discard(sid)
            if data.get("destination") == "preferences":
                redirect = RedirectResponse(SETTINGS, status_code=303, headers=HEADERS)
            sessions.issue(redirect, principal)
            return redirect
        if data.get("action") == "preferences":
            actor = participant(agora, principal, "")
            project = data.get("project", "")
            await _offload(save, agora, actor, project, data.get("mode", ""))
            location = SETTINGS + "&" + urlencode({"scope": project, "saved": "1"})
            return RedirectResponse(location, status_code=303, headers=HEADERS)
        try:
            op, args, location = _operation(data)
        except (KeyError, ValueError):
            raise AgoraError("invalid") from None
        name = "agora_" + op
        if not principal.has(AGORA_TOOL_CAPABILITY[name]):
            raise AgoraError("forbidden")
        token = _current_principal.set(principal)
        try:
            result = await _offload(operations[name], **args)
        except ValidationError:
            raise AgoraError("invalid") from None
        finally:
            _current_principal.reset(token)
        if not result.get("ok"):
            raise AgoraError(result["error"], result["message"])
        return RedirectResponse(location, status_code=303, headers=HEADERS)

    @app.custom_route(ROOT, methods=["GET", "POST"])
    async def board(request: Request) -> Response:
        sid = request.cookies.get(sessions.key, "")
        session = sessions.get(sid)
        try:
            if not trusted_transport(request):
                raise AgoraError("forbidden", "Use HTTPS with authentication or trusted localhost.")
            if request.method == "POST":
                return await submit(request, sid, session)
            pending = Response()
            if session is None:
                peer = request.client.host if request.client else "unknown"
                session = sessions.issue(pending, None if auth else registry.resolve(None), peer)
            if session.principal:
                actor = participant(agora, session.principal, "")
                page = await _offload(views.render, agora, actor, session.csrf,
                                      dict(request.query_params), auth,
                                      idx if session.principal.has(CAP_READ) else None, shell)
            else:
                page = views.login(session.csrf, request.query_params.get("view") == "preferences")
            response = HTMLResponse(page, headers=HEADERS)
            if "set-cookie" in pending.headers:
                response.headers["set-cookie"] = pending.headers["set-cookie"]
            return response
        except AgoraError as exc:
            return HTMLResponse(views.problem(exc.message), HTTP_ERRORS.get(exc.code, 400),
                                headers=HEADERS)

    @app.custom_route(ROOT + "events", methods=["GET"])
    async def browser_events(request: Request) -> Response:
        sid = request.cookies.get(sessions.key, "")
        session = sessions.get(sid)
        if (not trusted_transport(request) or not session or not session.principal
                or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
            return Response(status_code=403, headers=HEADERS)
        actor = participant(agora, session.principal, "")
        if await _offload(disabled, agora, actor):
            return Response(status_code=403, headers=HEADERS)
        last = request.headers.get("last-event-id", request.query_params.get("after", "0"))
        if not last.isascii() or not last.isdecimal() or len(last) > 19 or int(last) >= 2**63:
            return Response(status_code=400, headers=HEADERS)
        settings = agora.ctx.settings
        if (connections[actor.name] >= settings.agora_stream_max_per_participant
                or connections.total() >= settings.agora_stream_max_total):
            return Response(status_code=429, headers=HEADERS)

        async def updates() -> AsyncIterator[bytes]:
            async for frame in _stream(agora, actor, int(last), None, set(), set(), False):
                if sessions.get(sid) is not session:
                    return
                # A refresh indicator only. No user-supplied content enters the DOM.
                yield (frame.split(b"\n", 1)[0] + b"\ndata: refresh\n\n"
                       if frame.startswith(b"id:") else frame)

        return EventStream(updates(), connections, actor.name)
