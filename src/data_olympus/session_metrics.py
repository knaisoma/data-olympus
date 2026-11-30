"""Observability and a bound for FastMCP streamable-http transport sessions.

Why this module exists
----------------------
Each session-less ``POST /mcp`` handshake makes the mcp SDK's
``StreamableHTTPSessionManager`` create a ``StreamableHTTPServerTransport``,
register it in ``_server_instances[session_id]``, and start a long-lived task
whose ``app.run()`` blocks on the transport read stream (see the installed
``mcp/server/streamable_http_manager.py`` ``_admit_session`` /
``_serve_opening_request``). The entry is removed by ``_discard_session`` when
the session ends: an explicit client ``DELETE``, a ``terminate()`` (which is
what our reaper calls), the session task crashing, the SDK's own idle timeout,
or the manager shutting down.

Since mcp 1.30 the SDK manager defaults to ``session_idle_timeout=1800`` (no
request in flight, an open GET stream counting as in flight) and
``max_sessions=10000`` (503 beyond that). FastMCP 3.4.x constructs the manager
without passing either and exposes no knob for them (``fastmcp/server/http.py``
``create_streamable_http_app`` lifespan), so those defaults act as a backstop.
Before 1.30 there was no automatic expiry at all, and a session ended through
``terminate()`` stayed listed in ``_server_instances``.

Consequence: a client that handshakes and drops the connection without sending
``DELETE`` (the exact symptom behind the repeated "Created new transport with
session ID" logs) leaves its transport resident for up to 30 minutes, and a
burst of them can fill the table toward the 503 cap. The reaper here bounds that
to ``KB_SESSION_IDLE_TIMEOUT_SEC`` (default 300s).

This module adds, entirely inside our own code and using only the public
transport surface (``mcp_session_id``, ``terminate``, ``is_terminated``) plus the
``_server_instances`` mapping that FastMCP itself iterates on shutdown:

- :func:`find_session_manager` / :func:`count_live_sessions` to *observe* the
  live session count (surfaced via ``kb_health`` / ``/api/v1/health`` and logged
  periodically).
- :class:`SessionActivityTracker` to stamp last-activity per session id from an
  ASGI middleware, since the SDK does not stamp activity when idle-timeout is
  off.
- :func:`reap_idle_sessions` and :func:`session_reaper_loop` to terminate
  sessions idle beyond a configured bound, closing the leak.

Everything degrades safely: if a future FastMCP/mcp version relocates or renames
these internals, discovery returns ``None`` and the count is reported as
``None`` rather than crashing the health probe.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import Callable

    from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger("data_olympus.session_metrics")

# Header the mcp SDK uses to carry the streamable-http session id on both the
# handshake response and subsequent requests. Mirrored here (rather than
# imported) so a rename upstream degrades to "no activity stamp" instead of an
# ImportError at module load.
_MCP_SESSION_ID_HEADER = b"mcp-session-id"


class _Transport(Protocol):
    """The subset of mcp's StreamableHTTPServerTransport we rely on. Public
    attributes only; see mcp/server/streamable_http.py."""

    mcp_session_id: str | None

    @property
    def is_terminated(self) -> bool: ...

    async def terminate(self) -> None: ...


def find_session_manager(app: Any) -> Any | None:
    """Locate the live ``StreamableHTTPSessionManager`` for a FastMCP app, or None.

    FastMCP stores the manager on the ``StreamableHTTPASGIApp`` wrapper, set
    fresh on each lifespan cycle, not on the FastMCP object. We walk the built
    Starlette app's routes to find the wrapper's ``session_manager`` that carries
    a ``_server_instances`` dict. Returns None (never raises) when the app has
    not been built into an HTTP app yet or the internals moved.
    """
    if app is None:
        return None
    # Direct: some callers pass the manager (or its holder) straight in.
    if _has_instances(app):
        return app
    holder = getattr(app, "session_manager", None)
    if _has_instances(holder):
        return holder

    starlette_app = _resolve_starlette_app(app)
    if starlette_app is None:
        return None
    routes = getattr(getattr(starlette_app, "router", None), "routes", None) or []
    for route in routes:
        endpoint = getattr(route, "endpoint", None) or getattr(route, "app", None)
        mgr = getattr(endpoint, "session_manager", None)
        if _has_instances(mgr):
            return mgr
    return None


def _has_instances(obj: Any) -> bool:
    return obj is not None and isinstance(
        getattr(obj, "_server_instances", None), dict
    )


def _resolve_starlette_app(app: Any) -> Any | None:
    """Best-effort resolve a Starlette app from a FastMCP instance or a Starlette
    app. Prefers a cached HTTP app the server already built; never builds a new
    one (that would create a second, unrelated session manager)."""
    # Already a Starlette-like app with a router.
    if getattr(getattr(app, "router", None), "routes", None) is not None:
        return app
    # FastMCP caches the built http app under private attrs across versions.
    for attr in ("_http_app", "_cached_http_app", "_streamable_http_app"):
        candidate = getattr(app, attr, None)
        if getattr(getattr(candidate, "router", None), "routes", None) is not None:
            return candidate
    return None


def count_live_sessions(app: Any) -> int | None:
    """Return the number of live streamable-http sessions, or None if the session
    manager cannot be located (e.g. app not yet serving). Never raises."""
    try:
        mgr = find_session_manager(app)
        if mgr is None:
            return None
        instances = getattr(mgr, "_server_instances", None)
        if not isinstance(instances, dict):
            return None
        return len(instances)
    except Exception:  # pragma: no cover - defensive; observability must not crash callers
        log.debug("count_live_sessions failed", exc_info=True)
        return None


class SessionActivityTracker:
    """Last-activity timestamps per streamable-http session id.

    The mcp SDK tracks in-flight requests for its own 30 minute expiry but does
    not expose a last-activity time, and its window is not configurable through
    FastMCP. We therefore keep our own map, updated from the ASGI middleware on every request
    that carries an ``mcp-session-id`` header (both the handshake response and
    subsequent client requests carry it). There is no explicit ``touch`` at
    session creation; instead :meth:`idle_session_ids` stamps any live session id
    it has never seen before on that first pass (treating it as active-now), so a
    brand-new session created between middleware touches gets a full idle window
    before it can be reaped.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last_seen: dict[str, float] = {}
        self._in_flight: dict[str, int] = {}

    def begin(self, session_id: str) -> None:
        """Record a request starting for ``session_id``. A session with a request
        in flight is never reported idle, however long the request runs."""
        if not session_id:
            return
        self._in_flight[session_id] = self._in_flight.get(session_id, 0) + 1
        self._last_seen[session_id] = self._clock()

    def end(self, session_id: str) -> None:
        """Record a request finishing. The idle window restarts from now."""
        count = self._in_flight.get(session_id, 0) - 1
        if count > 0:
            self._in_flight[session_id] = count
        else:
            self._in_flight.pop(session_id, None)
        if session_id in self._last_seen:
            self._last_seen[session_id] = self._clock()

    def touch(self, session_id: str, *, now: float | None = None) -> None:
        if not session_id:
            return
        self._last_seen[session_id] = self._clock() if now is None else now

    def last_seen(self, session_id: str) -> float | None:
        return self._last_seen.get(session_id)

    def forget(self, session_id: str) -> None:
        self._last_seen.pop(session_id, None)

    def idle_session_ids(
        self, *, live_ids: set[str], idle_after_sec: float, now: float | None = None
    ) -> list[str]:
        """Return live session ids whose last activity is older than
        ``idle_after_sec``. A live session we have never seen is treated as
        active-now and stamped, so it gets a full idle window before eviction
        (avoids reaping a session created between middleware touches)."""
        current = self._clock() if now is None else now
        # Drop bookkeeping for sessions the manager no longer tracks.
        for stale_id in [sid for sid in self._last_seen if sid not in live_ids]:
            self._last_seen.pop(stale_id, None)
            self._in_flight.pop(stale_id, None)
        idle: list[str] = []
        for sid in live_ids:
            if self._in_flight.get(sid, 0) > 0:
                continue
            seen = self._last_seen.get(sid)
            if seen is None:
                self._last_seen[sid] = current
                continue
            if current - seen >= idle_after_sec:
                idle.append(sid)
        return idle


class SessionActivityMiddleware:
    """ASGI middleware that stamps :class:`SessionActivityTracker` on each request
    carrying an ``mcp-session-id`` header.

    The ``GET /mcp`` Server-Sent-Events stream is a *single* long-lived request
    that emits no further ASGI events while the session is quiet. Stamping only
    at request start would let the idle reaper evict a still-connected client
    after the idle window (forcing a reconnect, the exact churn that piles up
    transports server-side and leaks listeners in a persistent client like
    ``opencode serve``). So for an in-flight GET stream this middleware re-stamps
    the session every ``touch_interval_sec`` for as long as the stream stays open;
    when the client disconnects the request completes, re-stamping stops, and only
    then does the session go idle and become reap-eligible. Short GET/POST
    requests finish before the first tick, so they pay only the initial stamp.
    """

    def __init__(
        self,
        app: ASGIApp,
        tracker: SessionActivityTracker,
        *,
        touch_interval_sec: float = 30.0,
    ) -> None:
        self.app = app
        self._tracker = tracker
        self._touch_interval = touch_interval_sec

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        session_id = ""
        for key, value in scope.get("headers", []):
            if key.lower() == _MCP_SESSION_ID_HEADER and value:
                session_id = value.decode("latin-1")
                break
        if not session_id:
            await self.app(scope, receive, send)
            return
        self._tracker.touch(session_id)
        # Count the request as in flight so the reaper never closes the session
        # under a long-running call (for example a slow tool call over POST).
        self._tracker.begin(session_id)
        try:
            await self._dispatch(scope, receive, send, session_id)
        finally:
            self._tracker.end(session_id)

    async def _dispatch(
        self, scope: Scope, receive: Receive, send: Send, session_id: str
    ) -> None:
        # Only the long-lived GET SSE stream needs keep-alive re-stamping.
        if scope.get("method") != "GET":
            await self.app(scope, receive, send)
            return

        async def _keep_active() -> None:
            while True:
                await asyncio.sleep(self._touch_interval)
                self._tracker.touch(session_id)

        task = asyncio.create_task(_keep_active())
        try:
            await self.app(scope, receive, send)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def reap_idle_sessions(
    *,
    app: Any,
    tracker: SessionActivityTracker,
    idle_after_sec: float,
    now: float | None = None,
) -> int:
    """Terminate live sessions idle beyond ``idle_after_sec``. Returns the count
    reaped. Uses only the public transport surface (``mcp_session_id``,
    ``is_terminated``, ``terminate``); the SDK's own crash-cleanup ``finally``
    then removes the entry from ``_server_instances``. Safe to call when no
    session manager exists yet (returns 0)."""
    mgr = find_session_manager(app)
    if mgr is None:
        return 0
    instances = getattr(mgr, "_server_instances", None)
    if not isinstance(instances, dict):
        return 0
    live: dict[str, _Transport] = dict(instances)
    idle_ids = tracker.idle_session_ids(
        live_ids=set(live.keys()), idle_after_sec=idle_after_sec, now=now
    )
    reaped = 0
    for sid in idle_ids:
        transport = live.get(sid)
        if transport is None or transport.is_terminated:
            tracker.forget(sid)
            continue
        try:
            await transport.terminate()
            reaped += 1
            log.info("reaped idle streamable-http session %s", sid)
        except Exception:  # pragma: no cover - defensive
            log.warning("failed to terminate idle session %s", sid, exc_info=True)
        finally:
            tracker.forget(sid)
    return reaped


async def session_reaper_loop(
    *,
    app: Any,
    tracker: SessionActivityTracker,
    idle_after_sec: float,
    interval_sec: float,
    log_count: bool = True,
) -> None:
    """Background asyncio task: periodically reap idle sessions and log the live
    session count for production observability. Cancellable via asyncio.

    To keep log volume low on a busy-but-steady server (the loop runs every
    ``interval_sec``, ~1440 passes/day at the 60s default), the live count is
    logged only when it *changes* from the previous pass, plus whenever a pass
    reaps at least one session. A steady-state server therefore emits at most
    the one startup line, not a line per interval."""
    log.info(
        "session_reaper_loop started (idle_after=%ss interval=%ss)",
        idle_after_sec,
        interval_sec,
    )
    prev_live: int | None = None
    while True:
        try:
            reaped = await reap_idle_sessions(
                app=app, tracker=tracker, idle_after_sec=idle_after_sec
            )
            if log_count:
                live = count_live_sessions(app)
                if live is not None and (live != prev_live or reaped):
                    log.info(
                        "live streamable-http sessions: %d (reaped %d)", live, reaped
                    )
                if live is not None:
                    prev_live = live
        except asyncio.CancelledError:
            log.info("session_reaper_loop cancelled")
            raise
        except Exception:  # pragma: no cover - defensive
            log.warning("session_reaper_loop iteration failed", exc_info=True)
        await asyncio.sleep(interval_sec)


__all__ = [
    "SessionActivityMiddleware",
    "SessionActivityTracker",
    "count_live_sessions",
    "find_session_manager",
    "reap_idle_sessions",
    "session_reaper_loop",
]
