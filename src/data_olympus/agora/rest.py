"""Authenticated HTTP mirror and bounded, resumable server-sent events."""
from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, Response, StreamingResponse

from data_olympus.agora.access import check_write_budget
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.events import EVENT_TYPES
from data_olympus.agora.preferences import choices, disabled
from data_olympus.agora.render import envelope, error
from data_olympus.agora.safety import new_nonce, quote_untrusted
from data_olympus.agora.sessions import SESSION_TOOLS
from data_olympus.agora.skill_catalog import bundled_guides
from data_olympus.agora.status import participant, status
from data_olympus.agora.transport import local_request
from data_olympus.principals import AGORA_TOOL_CAPABILITY, CAP_AGORA_POST, CAP_AGORA_READ
from data_olympus.rest_api import _authorize, _offload, _read_json_capped

if TYPE_CHECKING:
    from collections import Counter
    from collections.abc import AsyncIterator, Callable, Coroutine

    from fastmcp import FastMCP
    from starlette.requests import Request
    from starlette.types import Receive, Scope, Send

    from data_olympus.agora.bundle import Agora
    from data_olympus.agora.models import Event, Participant
    from data_olympus.index import Index
    from data_olympus.principals import PrincipalRegistry
    from data_olympus.rate_limit import SlidingWindowLimiter

ROOT = "/api/v1/agora/"
HTTP_ERRORS = {
    "unavailable": 503,
    "invalid": 400, "secret_detected": 400, "forbidden": 403, "contact_required": 403,
    "not_found": 404, "conflict": 409, "too_large": 413, "rate_limited": 429,
}
HEARTBEAT_SECONDS = 25
PAGE_SIZE = 256
READ_WAIT_SECONDS = 5
# Replies and pin changes don't create new inbox work. Addressed clients
# still get those events when they opt into both filters.
ACTION_EVENTS = tuple(sorted(EVENT_TYPES - {"message", "pin", "unpin", "subscription"}))


def _argument_errors(exc: ValidationError, operation: str) -> dict[str, Any]:
    # Pydantic's input, context and messages can include submitted values.
    issues = []
    for item in exc.errors(include_url=False, include_context=False, include_input=False)[:8]:
        kind = item["type"]
        parts = item["loc"]
        if kind in {"unexpected_keyword_argument", "extra_forbidden"}:
            parts = ()
        elif "revisions" in parts:
            # Repository IDs are client-supplied mapping keys.
            parts = parts[:parts.index("revisions") + 1]
        field = ".".join(map(str, parts))
        issues.append({"field": field, "type": kind})
    summary = "; ".join(
        f"{issue['field']}: {issue['type']}" if issue["field"] else issue["type"]
        for issue in issues)
    if operation == "agora_session_start" and any(i["field"] == "tool" for i in issues):
        summary += ". Supported tools are " + ", ".join(SESSION_TOOLS)
    return {**error("invalid", summary or "invalid operation arguments"), "details": issues}


class ReadSlots:
    """Limit heavy reads per server, including workers whose clients disconnected."""

    def __init__(self) -> None:
        self._slots = asyncio.Semaphore(2)
        self._running: set[asyncio.Task[Any]] = set()

    async def run[T](self, read: Callable[[], Coroutine[Any, Any, T]]) -> T | None:
        try:
            async with asyncio.timeout(READ_WAIT_SECONDS):
                await self._slots.acquire()
        except TimeoutError:
            return None
        # Cancelling the HTTP task cannot stop a synchronous SQLite worker.
        # Its shielded task owns the slot until the worker actually finishes.
        try:
            task = asyncio.create_task(read())
        except BaseException:
            self._slots.release()
            raise
        self._running.add(task)
        task.add_done_callback(self._finished)
        return await asyncio.shield(task)

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._running.remove(task)
        self._slots.release()
        if not task.cancelled():
            task.exception()  # Observe failures even when the caller has gone.


def _response(data: dict[str, Any]) -> JSONResponse:
    code = 200 if data.get("ok") is True else HTTP_ERRORS.get(data.get("error", ""), 400)
    headers = None
    if code == 429 and "retry_after" in data:
        headers = {"Retry-After": str(data["retry_after"])}
    return JSONResponse(data, status_code=code, headers=headers)


class EventStream(StreamingResponse):
    """Count from admission to disconnect, even if sending the headers fails."""

    def __init__(self, content: AsyncIterator[bytes], counts: Counter[str], name: str):
        super().__init__(content, media_type="text/event-stream",
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self.counts = counts
        self.name = name
        counts[name] += 1

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def bounded_send(message: Any) -> None:
            async with asyncio.timeout(HEARTBEAT_SECONDS):
                await send(message)
        try:
            await super().__call__(scope, receive, bounded_send)
        except (TimeoutError, ClientDisconnect):
            # Drop a stalled reader. It can replay from its last received id.
            return
        finally:
            self.counts[self.name] -= 1
            if not self.counts[self.name]:
                del self.counts[self.name]


def _frame(agora: Agora, actor: Participant, event: Event, kinds: set[str], *,
           needs_me: bool = False, actionable: bool = False) -> bytes | None:
    # Release the reader before the stream waits on the client.
    with agora.ctx.store.read_batch():
        return _render_frame(agora, actor, event, kinds, needs_me=needs_me, actionable=actionable)


def _render_frame(agora: Agora, actor: Participant, event: Event, kinds: set[str], *,
                  needs_me: bool = False, actionable: bool = False) -> bytes | None:
    store = agora.ctx.store
    thread = store.get_thread(event.thread_id) if event.thread_id else None
    if kinds and (not thread or thread.kind not in kinds):
        return None
    highlight = store.get_highlight(event.highlight_id) if event.highlight_id else None
    title = ""
    if highlight:
        title = quote_untrusted(highlight.headline, author=highlight.actor, scope=event.scope,
                                nonce=new_nonce())
    elif thread:
        title = quote_untrusted(thread.title, author=thread.originator, scope=event.scope,
                                nonce=new_nonce())
    # Page selection may precede a revocation. Check again on every send.
    if disabled(agora, actor) or not agora.events.visible(actor, event):
        return None
    if (actionable and not (needs_me and agora.events.addressed(actor, event))
            and (event.type not in ACTION_EVENTS
                 or not agora.threads.actionable(actor, event, thread))):
        return None
    # Scope-wide membership changes can signal a refresh to other readers.
    # Only identify the parties in addressed or private notices and readable threads.
    sender = (agora.ctx.source(event.actor) if thread or event.private
              or actor.name in event.addressed or actor.name == event.actor else None)
    recorded = (thread.party_source(event.actor, opening=event.type == "thread_opened")
                if thread else None)
    sender = recorded or sender
    if event.type == "membership" and event.reason == "refresh":
        sender = None
    basis = "recorded" if recorded else "current_directory"
    payload = envelope(seq=event.seq, type=event.type, scope=event.scope,
                       thread_id=event.thread_id, kind=thread.kind if thread else None,
                       title=title, source=thread.source if thread else sender, sender=sender,
                       sender_basis=basis if sender else None,
                       source_basis=("recorded" if thread.source else None) if thread
                       else ("current_directory" if sender else None))
    return f"id: {event.seq}\ndata: {json.dumps(payload)}\n\n".encode()


async def _stream(agora: Agora, actor: Participant, cursor: int, session: str | None,
                  scopes: set[str], kinds: set[str], needs_me: bool,
                  limiter: SlidingWindowLimiter | None = None, *,
                  actionable: bool = False) -> AsyncIterator[bytes]:
    # Pull one bounded page only when the previous send drained. SQLite is the
    # durable backlog, so a reconnect does not depend on an in-memory queue.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + HEARTBEAT_SECONDS
    initial = await _offload(choices, agora, actor)
    if initial.get("") == "off":
        return
    yield b": connected\n\n"
    while True:
        high = await _offload(agora.ctx.store.max_event_seq)
        if ((high > cursor or loop.time() >= deadline)
                and await _offload(choices, agora, actor) != initial):
            return
        page = []
        scanned = None
        if high > cursor:
            try:
                page, scanned = await _offload(
                    agora.events.stream_page, actor, after_seq=cursor, limit=PAGE_SIZE,
                    needs_me=needs_me and not actionable,
                    types=ACTION_EVENTS if actionable and not needs_me else (),
                    scope=next(iter(scopes)) if len(scopes) == 1 else None)
            except AgoraError:
                return
        for event in page:
            cursor = event.seq
            if scopes and event.scope not in scopes:
                continue
            frame = await _offload(_frame, agora, actor, event, kinds,
                                   needs_me=needs_me, actionable=actionable)
            if frame:
                yield frame
        if loop.time() >= deadline:
            if session:
                try:
                    check_write_budget(limiter, actor)
                    await _offload(agora.sessions.heartbeat, actor, session)
                except AgoraError:
                    return
            yield b": heartbeat\n\n"
            deadline = loop.time() + HEARTBEAT_SECONDS
        if scanned is None:
            cursor = max(high, cursor)
            await asyncio.sleep(0.5)
        else:
            cursor = scanned


def register_agora_routes(
    app: FastMCP, agora: Agora, registry: PrincipalRegistry,
    operations: dict[str, Callable[..., dict[str, Any]]], idx: Index, max_body_bytes: int,
    connections: Counter[str], *, limiter: SlidingWindowLimiter | None,
    read_slots: ReadSlots,
) -> None:
    from data_olympus.server import _current_principal

    if operations.keys() != AGORA_TOOL_CAPABILITY.keys():
        raise RuntimeError("Agora operation and capability sets differ")

    def register(name: str, operation: Callable[..., dict[str, Any]]) -> None:
        @app.custom_route(ROOT + name.removeprefix("agora_"), methods=["POST"], name=name)
        async def invoke(request: Request) -> JSONResponse:
            principal, denied = _authorize(request, registry, AGORA_TOOL_CAPABILITY[name])
            if denied is not None:
                return denied
            if not principal.has(CAP_AGORA_READ) or (
                    not registry.auth_configured and not local_request(request)):
                return _response(error("forbidden", "Agora requires trusted access and agora_read"))
            media = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if media != "application/json":
                return JSONResponse(error("invalid", "expected application/json"), status_code=415)
            args, bad = await _read_json_capped(request, max_body_bytes)
            if bad is not None:
                return bad
            if not isinstance(args, dict):
                return _response(error("invalid", "expected a JSON object"))
            token = _current_principal.set(principal)
            try:
                result = await _offload(operation, **args)
                if name == "agora_session_start" and result.get("ok"):
                    result["guides_url"] = ROOT + "guides"
                return _response(result)
            except ValidationError as exc:
                return _response(_argument_errors(exc, name))
            finally:
                _current_principal.reset(token)

    for name, operation in operations.items():
        register(name, operation)

    @app.custom_route(ROOT + "guides", methods=["GET"])
    async def agora_guides(request: Request) -> JSONResponse:
        principal, denied = _authorize(request, registry, CAP_AGORA_READ)
        if denied is not None:
            return denied
        if not registry.auth_configured and not local_request(request):
            return _response(error("forbidden", "local Agora requires a loopback connection"))
        try:
            actor = participant(agora, principal, request.query_params.get("agent_identity", ""))
            if await _offload(disabled, agora, actor):
                raise AgoraError("forbidden", "Agora is off for you.")
            return _response(envelope(guides=await _offload(bundled_guides)))
        except AgoraError as exc:
            return _response(error(exc.code, exc.message, exc.retry_after))

    @app.custom_route(ROOT + "status", methods=["GET"])
    async def agora_status(request: Request) -> JSONResponse:
        principal, denied = _authorize(request, registry, CAP_AGORA_READ)
        if denied is not None:
            return denied
        if not registry.auth_configured and not local_request(request):
            return _response(error("forbidden", "local Agora requires a loopback connection"))
        q = request.query_params
        try:
            actor = participant(agora, principal, q.get("agent_identity", ""))
            result = await read_slots.run(lambda: _offload(
                status, agora, actor, idx, q.get("remote_url", ""), q.get("session")))
            if result is None:
                return JSONResponse(error("unavailable", "Agora is busy. Retry shortly."),
                                    status_code=503, headers={"Retry-After": "2"})
            return _response(result)
        except AgoraError as exc:
            return _response(error(exc.code, exc.message, exc.retry_after))

    @app.custom_route(ROOT + "events", methods=["GET"])
    async def agora_events(request: Request) -> Response:
        principal, denied = _authorize(request, registry, CAP_AGORA_READ)
        if denied is not None:
            return denied
        if not registry.auth_configured and not local_request(request):
            return _response(error("forbidden", "local Agora requires a loopback connection"))
        q = request.query_params
        session = q.get("session")
        try:
            actor = participant(agora, principal, q.get("agent_identity", ""))
            if await _offload(disabled, agora, actor):
                raise AgoraError("forbidden", "Agora is off for you.")
            last = request.headers.get("last-event-id", "0")
            if not last.isascii() or not last.isdecimal() or len(last) > 19 or int(last) >= 2**63:
                raise AgoraError("invalid", "invalid event cursor")
            scopes = {s for key in ("scope", "scopes") for v in q.getlist(key)
                      for s in v.split(",") if s}
            kinds = {s for v in q.getlist("kinds") for s in v.split(",") if s}
            needs = q.get("needs_me", "false").lower()
            if needs not in {"0", "1", "true", "false"}:
                raise AgoraError("invalid", "invalid needs_me")
            actionable = q.get("actionable", "false").lower()
            if actionable not in {"0", "1", "true", "false"}:
                raise AgoraError("invalid", "invalid actionable")
            for scope in scopes:
                await _offload(agora.events.list_for, actor, limit=1, scope=scope)
            if session:
                if not principal.has(CAP_AGORA_POST):
                    raise AgoraError("forbidden", "session heartbeats require agora_post")
                check_write_budget(limiter, actor)
                await _offload(agora.sessions.require, actor, session)
            settings = agora.ctx.settings
            if (connections[actor.name] >= settings.agora_stream_max_per_participant
                    or connections.total() >= settings.agora_stream_max_total):
                raise AgoraError("rate_limited", "stream connection limit reached")
            content = _stream(agora, actor, int(last), session, scopes, kinds,
                              needs in {"1", "true"}, limiter=limiter,
                              actionable=actionable in {"1", "true"})
            return EventStream(content, connections, actor.name)
        except AgoraError as exc:
            return _response(error(exc.code, exc.message, exc.retry_after))

    @app.custom_route(ROOT + "{operation}", methods=["POST"])
    async def unknown_operation(request: Request) -> JSONResponse:
        _, denied = _authorize(request, registry, CAP_AGORA_READ)
        if denied is not None:
            return denied
        if not registry.auth_configured and not local_request(request):
            return _response(error("forbidden", "local Agora requires a loopback connection"))
        return _response(error("not_found", "unknown Agora operation"))
