"""Same-origin browser adapter. Only opaque, short-lived IDs go in cookies."""
from __future__ import annotations

import secrets
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlencode

from pydantic import ValidationError
from starlette.responses import HTMLResponse, RedirectResponse, Response

from data_olympus.agora import views, workspaces
from data_olympus.agora.access import check_write_budget
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.preferences import SETTINGS, disabled, save
from data_olympus.agora.rest import HTTP_ERRORS, EventStream, _stream
from data_olympus.agora.status import participant
from data_olympus.agora.transport import local_request
from data_olympus.principals import AGORA_TOOL_CAPABILITY, CAP_AGORA_READ, CAP_READ
from data_olympus.rate_limit import SlidingWindowLimiter
from data_olympus.rest_api import _offload
from data_olympus.ui import HEADERS
from data_olympus.ui.sessions import Session, Sessions

if TYPE_CHECKING:
    from collections import Counter
    from collections.abc import AsyncIterator, Callable

    from fastmcp import FastMCP
    from starlette.requests import Request

    from data_olympus.agora.bundle import Agora
    from data_olympus.agora.rest import ReadSlots
    from data_olympus.index import Index
    from data_olympus.principals import PrincipalRegistry
    from data_olympus.ui import Shell

ROOT = views.SECTION.root


def _busy() -> HTMLResponse:
    return HTMLResponse(views.problem("Agora is busy. Please retry in a few seconds."),
                        status_code=503, headers={**HEADERS, "Retry-After": "2"})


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
        pairs = parse_qsl(buf.decode(), keep_blank_values=True, max_num_fields=4096,
                          strict_parsing=True, errors="strict")
    except ValueError:
        raise AgoraError("invalid") from None
    if ("action", "participation") not in pairs and (
            len(pairs) > 16 or any(k in ("pick", "alert") for k, _ in pairs)):
        raise AgoraError("invalid")
    picks = [v for k, v in pairs if k == "pick"]
    alerts = [v for k, v in pairs if k == "alert"]
    pairs = [(k, v) for k, v in pairs if k not in ("pick", "alert")]
    data = dict(pairs)
    if len(data) != len(pairs) or not secrets.compare_digest(
            data.pop("csrf", "").encode(), session.csrf.encode()):
        raise AgoraError("forbidden")
    if "*" in picks or "*" in alerts or ("selection" in data and (picks or alerts)):
        raise AgoraError("invalid")
    if data.get("action") == "participation" and "selection" not in data:
        data["selection"] = "*" if data.get("save") == "all" else " ".join(picks + alerts)
        if data.get("save") != "all":
            # A stale checked membership must not become consent for open-project alerts.
            data["alert_picks"] = " ".join(alerts)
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
        return action, dict(action="accept", other=data["other"], recipient=data["recipient"]), ROOT
    tid = data["thread_id"]
    target = ROOT + "?" + urlencode({"view": "thread", "thread_id": tid})
    if action in {"accept", "claim"}:
        return "handover_respond", dict(action=action, thread_id=tid,
                                        expected_version=int(data["version"])), target
    if action in {"approve_claim", "reject_claim", "approve_takeover", "reject_takeover"}:
        takeover = action.endswith("_takeover")
        return ("takeover" if takeover else "handover_respond",
                dict(action=action.split("_")[0] if takeover else action, thread_id=tid,
                     expected_version=int(data["version"])),
                target if data.get("from_thread") == "1" else ROOT)
    if action == "mark_seen":
        return action, {"thread_ids": [tid], "expected_version": int(data["version"])}, ROOT
    if action == "answer":
        return "reply", {"thread_id": tid, "body": data["body"], "answer": True}, target
    fields = {"option_add": ("title",), "vote": ("option_id", "rationale"), "reply": ("body",),
              "decide": ("option_id", "rationale", "outcome"), "vote_review": ("agent", "revision")}
    args = {"thread_id": tid, **{k: data[k] for k in fields[action]}}
    if action == "vote_review":
        args["action"] = data["change"]
    return action, args, target


def register_web(app: FastMCP, agora: Agora, registry: PrincipalRegistry,
                 operations: dict[str, Callable[..., dict[str, Any]]], idx: Index,
                 connections: Counter[str], max_body_bytes: int, shell: Shell,
                 oidc_config: str = "", client_secret: str = "", *,
                 limiter: SlidingWindowLimiter | None, read_slots: ReadSlots) -> None:
    from data_olympus.server import _current_principal

    shell.sections.append(views.SECTION)
    auth = registry.auth_configured
    sessions = Sessions(auth, ROOT)
    allow_token = True
    if oidc_config:
        from data_olympus.ui import oidc

        config = oidc.settings(oidc_config, registry, client_secret)
        allow_token = config.token_login
        provider = oidc.Provider(config, client_secret, registry)
        oidc.register(app, provider, sessions, ROOT, SETTINGS)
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
        return local_request(request)

    async def submit(request: Request, sid: str, session: Session | None) -> Response:
        data = await _form(request, session, limit)
        redirect = RedirectResponse(ROOT, status_code=303, headers=HEADERS)
        # Logout or expiry may have occurred while reading the request body.
        if not session or sessions.get(sid) != session:
            raise AgoraError("forbidden")
        if data.get("action") == "logout" and session.principal:
            sessions.discard(sid)
            redirect.delete_cookie(sessions.key, path="/" if auth else ROOT,
                                   secure=auth, httponly=True, samesite="strict")
            return redirect
        principal = session.principal
        if not principal:
            if data.get("action") != "login" or not auth or not allow_token:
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
        # Browser-only actions skip the shared tool wrapper. All other
        # operations consume the same budget there, exactly once.
        if data.get("action") in workspaces.ACTIONS:
            actor = participant(agora, principal, "")
            check_write_budget(limiter, actor)
            await _offload(workspaces.configure, agora, actor, data)
            query = urlencode({"view": "workspaces", "saved": "1",
                               "scope": data.get("scope", data.get("project", ""))})
            return RedirectResponse(ROOT + "?" + query, status_code=303, headers=HEADERS)
        if data.get("action") in {"rename", "preferences"}:
            check_write_budget(limiter, participant(agora, principal, ""))
        if data.get("action") == "rename":
            actor = participant(agora, principal, "")
            if (not principal.has(AGORA_TOOL_CAPABILITY["agora_profile_set"])
                    or await _offload(disabled, agora, actor) or "label" not in data):
                raise AgoraError("forbidden")
            await _offload(agora.core.rename, actor, data.get("agent", ""), data["label"])
            return RedirectResponse(SETTINGS + "&renamed=1", status_code=303, headers=HEADERS)
        if data.get("action") == "preferences":
            actor = participant(agora, principal, "")
            project = data.get("project", "")
            await _offload(save, agora, actor, project, data.get("mode", ""),
                           data.get("revision"))
            if data.get("mode") == "off":
                sessions.reset_activity(principal)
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
            existing = session is not None
            if session is None:
                session = sessions.issue(pending, None if auth else registry.resolve(None))
            if session.principal:
                principal = session.principal
                actor = participant(agora, principal, "")

                async def render_page() -> str:
                    if existing and sessions.get(sid) is not session:
                        raise AgoraError("forbidden", "Session changed. Reload the page.")
                    result: str = await _offload(
                        views.render, agora, actor, session.csrf, dict(request.query_params),
                        auth, idx if principal.has(CAP_READ) else None, shell,
                        session.display_name, activity_id=session.activity_id)
                    return result

                page = await read_slots.run(render_page)
                if page is None:
                    return _busy()
                if existing and sessions.get(sid) is not session:
                    raise AgoraError("forbidden", "Session changed. Reload the page.")
            else:
                page = views.login(session.csrf, request.query_params.get("view") == "preferences",
                                   bool(oidc_config), allow_token)
            response = HTMLResponse(page, headers=HEADERS)
            if "set-cookie" in pending.headers:
                response.headers["set-cookie"] = pending.headers["set-cookie"]
            return response
        except AgoraError as exc:
            headers = dict(HEADERS)
            if exc.retry_after is not None:
                headers["Retry-After"] = str(exc.retry_after)
            return HTMLResponse(views.problem(exc.message), HTTP_ERRORS.get(exc.code, 400),
                                headers=headers)

    @app.custom_route(ROOT + "notifications", methods=["GET"])
    async def notifications(request: Request) -> Response:
        sid = request.cookies.get(sessions.key, "")
        session = sessions.get(sid)
        if (not trusted_transport(request) or not session or not session.principal
                or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
            return Response(status_code=403, headers=HEADERS)
        actor = participant(agora, session.principal, "")
        try:
            async def render_notifications() -> str:
                if sessions.get(sid) is not session or await _offload(disabled, agora, actor):
                    raise AgoraError("forbidden")
                result: str = await _offload(views.notifications, agora, actor, session.csrf,
                                            request.query_params.get("scope", ""),
                                            activity_id=session.activity_id)
                return result

            content = await read_slots.run(render_notifications)
            if content is None:
                return _busy()
            if sessions.get(sid) is not session:
                raise AgoraError("forbidden")
            return HTMLResponse(content, headers=HEADERS)
        except AgoraError:
            return Response(status_code=403, headers=HEADERS)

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
