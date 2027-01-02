"""REST mirror at /api/v1/*. Custom routes mounted on the same FastMCP app
so MCP + REST share one Starlette/uvicorn process."""
from __future__ import annotations

import functools
import json
from typing import TYPE_CHECKING, Any

import anyio
from starlette.responses import JSONResponse, PlainTextResponse, Response

from data_olympus.agora.transport import local_request
from data_olympus.consult_scope import ConsultScope
from data_olympus.feedback import Vote
from data_olympus.managed_skills import can_read as can_read_skills
from data_olympus.principals import (
    CAP_BOOTSTRAP,
    CAP_PROPOSE,
    CAP_RECORD_EVENT,
    CAP_RESOLVE,
    Principal,
    PrincipalRegistry,
)
from data_olympus.tools_read import (
    KbNotFoundError,
    kb_get_fn,
    kb_health_fn,
    kb_list_fn,
    kb_outline_fn,
    serve_search,
    shape_response,
)
from data_olympus.writing_rules import policy_from_config

if TYPE_CHECKING:
    from collections.abc import Callable

    from fastmcp import FastMCP
    from starlette.requests import Request

    from data_olympus.models import HealthResponse
    from data_olympus.rate_limit import SlidingWindowLimiter
    from data_olympus.server import ServerState


async def _offload(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    """Run a blocking callable in the anyio worker-thread pool.

    Every REST handler's core is synchronous (SQLite reads, audit/ledger file
    I/O, git worktree ops). Running it inline would block the single asyncio
    event loop, and the k8s readiness probe (``GET /api/v1/health``, 1s timeout)
    is served on that same loop: a stalled loop under load drops the probe, the
    only pod is ejected from the Service, and nginx returns 503. Offloading keeps
    the loop free to answer the probe. SQLite is safe here because ``Index`` opens
    a connection per call; the stateful writers (AuditLog, ConsultationLedger)
    are lock-guarded for concurrent thread access.
    """
    return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))


def _build_health(state: ServerState, *, include_path_locks: bool = True) -> HealthResponse:
    """Compose the HealthResponse from current ServerState. Shared by /health,
    /metrics, /readyz and the degraded-precheck on every other read endpoint.

    ``include_path_locks`` (issue #271): the precheck on a read route only
    needs ``degraded``, computed entirely from staleness/build-status/doc-count
    (see health.snapshot) -- never from path_locks. Unconditionally calling
    ``PendingQueue.locks_held()`` (lists the lock directory) and
    ``held_locks()`` (opens and parses every ``*.lock`` file) on every read
    made cost scale with the pending queue for a value the healthy case (the
    overwhelming common one) discards immediately. Callers that only need
    ``degraded`` pass ``include_path_locks=False``; a caller building the
    actual /health response, or rebuilding after a precheck came back
    degraded, needs the default."""
    return kb_health_fn(
        idx=state.idx,
        last_git_pull_at=state.last_git_pull_at,
        staleness_degraded_sec=state.config.staleness_degraded_sec,
        last_git_push_at=state.last_git_push_at,
        pending_count=state.pending_count,
        push_queue_size=state.push_queue_size,
        push_queue_frozen=state.push_queue_frozen,
        path_locks_held=(
            state.pending.locks_held()
            if (state.pending and include_path_locks) else 0
        ),
        path_locks=(
            state.pending.held_locks()
            if (state.pending and include_path_locks) else []
        ),
        last_index_build_status=state.last_index_build_status,
        last_index_error=state.last_index_error,
        last_index_error_at=state.last_index_error_at,
        last_index_conflicts=state.last_index_conflicts,
        last_git_fetch_status=state.last_git_fetch_status,
        last_git_fetch_error=state.last_git_fetch_error,
        last_git_fetch_at=state.last_git_fetch_at,
        last_successful_refresh_at=state.last_successful_refresh_at,
        remote_head_sha=state.remote_head_sha,
        live_sessions=state.live_session_count(),
        agora_enabled=state.agora is not None,
        latest_version=state.latest_version,
        update_available=state.update_available,
    )


def _degraded_response(
    health: HealthResponse, *, authorized: bool, auth_configured: bool,
) -> JSONResponse:
    """503 + degraded:true body. Used on all read endpoints when the index is
    not healthy, so bin/kb --no-stale rejects stale reads across all subcommands.

    Redacts ``path_locks`` the same way ``/api/v1/health`` does (issue #270):
    this body carries the full health model, so an unauthenticated caller
    reaching it through a degraded read route is exactly as exposed as one
    calling ``/health`` directly."""
    redacted = health.redact_path_locks(authorized=authorized)
    body = redacted.model_dump()
    body["degraded"] = True
    body["error"] = "degraded_index"
    headers = {"Cache-Control": "private", "Vary": "Authorization"} if auth_configured else None
    return JSONResponse(body, status_code=503, headers=headers)


def _query_bool(raw: str | None) -> bool:
    """Parse a boolean query-string flag. True for 1/true/yes/on (case-insensitive);
    everything else (incl. absent/empty) is False, so a missing flag defaults off."""
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _authorize(
    request: Request,
    registry: PrincipalRegistry,
    capability: str | None = None,
) -> tuple[Principal, JSONResponse | None]:
    """Resolve the request's principal and check it against ``capability``.

    Returns ``(principal, None)`` when allowed, or ``(principal, denial)`` where
    ``denial`` is a 401 (unauthenticated) or 403 (authenticated but missing the
    capability) JSONResponse. ``capability=None`` means "any authenticated
    principal", used for the enforcement-plane routes (consult / gate) which do
    not map to a KB write capability but must still be closed to anonymous
    callers when auth is configured.

    With no auth configured the resolver returns the fully-trusted LOCAL_TRUSTED
    principal, so every check passes and behavior matches the pre-auth product.
    """
    principal = registry.resolve(request.headers.get("Authorization"))
    if capability is None:
        allowed = (not registry.auth_configured) or principal.authenticated
    else:
        allowed = principal.has(capability)
    if allowed:
        return principal, None
    if not principal.authenticated:
        return principal, JSONResponse({"error": "unauthorized"}, status_code=401)
    return principal, JSONResponse(
        {"error": "forbidden",
         "message": f"principal '{principal.name}' lacks capability "
                    f"'{capability}'"},
        status_code=403,
    )


def _health_authorized(request: Request, registry: PrincipalRegistry) -> bool:
    """Whether this caller may see pending ids in a health-derived response
    (issue #270).

    Mirrors the "no auth configured OR authenticated" rule ``_authorize`` uses
    for ``capability=None`` routes, without its 401/403 branching: health and
    read routes stay open to every caller regardless of auth. Only the
    ``path_locks`` payload differs by caller."""
    principal = registry.resolve(request.headers.get("Authorization"))
    return (not registry.auth_configured) or principal.authenticated


def _missing_fields_response(body: object, required: list[str]) -> JSONResponse | None:
    """Return a 400 JSONResponse naming the missing/null required field(s), or
    None when all are present and non-null.

    Without this guard a missing field raised KeyError inside the handler,
    surfacing as a plain-text HTTP 500 "Internal Server Error". The kb CLI fed
    that non-JSON body to jq and aborted with a parse error, so a client that
    forgot a field got an opaque crash instead of an actionable 400. An explicit
    JSON null is treated the same as absent, since the handlers would otherwise
    pass None straight into the write functions.
    """
    if not isinstance(body, dict):
        return JSONResponse(
            {"error": "bad_request", "message": "request body must be a JSON object"},
            status_code=400,
        )
    missing = [f for f in required if body.get(f) is None]
    if missing:
        return JSONResponse(
            {"error": "missing_field",
             "message": f"missing or null required field(s): {', '.join(missing)}"},
            status_code=400,
        )
    return None


def _string_fields_response(
    body: dict[str, Any], fields: list[str], *, nullable: tuple[str, ...] = (),
) -> JSONResponse | None:
    """Return a 400 JSONResponse naming every listed field whose value is not a
    string, or None when all are acceptable (issue #310).

    An absent field is acceptable; the handler applies its default. A field in
    ``nullable`` may also be an explicit null, which is the same set the MCP
    tools type as optional. Without this check a non-string value either raised
    inside the handler (an opaque HTTP 500, the class _missing_fields_response
    closed for absent fields) or, worse, was accepted and written to the audit
    log, after which the audit and compliance readers failed while that line
    stayed in their read window. The MCP surface never had the gap because its
    typed parameters reject such values; this gives REST the same contract.
    Presence of required fields is checked first by _missing_fields_response.
    """
    bad = [
        f for f in fields
        if f in body and not isinstance(body[f], str)
        and not (body[f] is None and f in nullable)
    ]
    if bad:
        return JSONResponse(
            {"error": "bad_request",
             "message": f"field(s) must be a string: {', '.join(bad)}"},
            status_code=400,
        )
    return None


def _bootstrap_files_response(files: object) -> JSONResponse | None:
    """Return a 400 JSONResponse unless ``files`` is a list of objects that each
    carry a string ``target_path`` and ``postimage`` (issue #310), the shape the
    MCP bootstrap tool's typed parameter enforces. An empty list passes here and
    is refused by the bootstrap itself as ``rejected_empty_bundle``."""
    ok = isinstance(files, list) and all(
        isinstance(f, dict)
        and isinstance(f.get("target_path"), str)
        and isinstance(f.get("postimage"), str)
        for f in files
    )
    if not ok:
        return JSONResponse(
            {"error": "bad_request",
             "message": "files must be a list of objects with string "
                        "target_path and postimage"},
            status_code=400,
        )
    return None


def _parse_confidence(body: dict[str, Any]) -> tuple[float, JSONResponse | None]:
    """Coerce body['confidence'] to float, returning a 400 JSONResponse instead
    of letting a non-numeric value raise ValueError/TypeError -> HTTP 500 (the
    same opaque-crash class as a missing field). Presence/non-null is enforced
    separately by _missing_fields_response, so the key is assumed present here.
    """
    try:
        return float(body["confidence"]), None
    except (TypeError, ValueError):
        return 0.0, JSONResponse(
            {"error": "bad_request", "message": "confidence must be a number"},
            status_code=400,
        )


def _parse_numeric_qp(
    qp: Any, name: str, kind: type, *, default: Any = None,
) -> tuple[Any, JSONResponse | None]:
    """Coerce query param ``name`` to ``kind`` (float/int), returning a 400
    JSONResponse instead of letting a non-numeric value raise ValueError -> HTTP
    500 (item 9). The file's own 400-vs-500 rationale (see _missing_fields_response)
    demands that malformed client input surface as an actionable 400, not an
    opaque crash. A missing/empty param yields ``default``."""
    raw = qp.get(name)
    if raw is None or raw == "":
        return default, None
    try:
        return kind(raw), None
    except (TypeError, ValueError):
        return default, JSONResponse(
            {"error": "bad_request",
             "message": f"query param '{name}' must be a {kind.__name__}"},
            status_code=400,
        )


def _write_pipeline_ready(state: ServerState) -> JSONResponse | None:
    """Return a structured 503 when the write pipeline is disabled (the server
    runs read-only because ``KB_REMOTE_URL`` is unset), else None.

    Previously the write handlers asserted ``state.worktrees is not None`` and a
    read-only deployment turned every write call into an opaque plain-text HTTP
    500. This returns an actionable JSON body and the correct 503 status instead.
    """
    if state.worktrees is None or state.push_queue is None or state.pending is None:
        return JSONResponse(
            {"error": "write_pipeline_disabled",
             "message": "server is read-only (KB_REMOTE_URL is not set)"},
            status_code=503,
        )
    return None


def _propose_status(status: str) -> int:
    """Map a propose/bootstrap response status to an HTTP status code."""
    if status == "committed":
        return 201
    if status == "pending_confirmation":
        return 202
    if status in ("rejected_payload_too_large", "rejected_too_many_files"):
        return 413
    if status in ("rejected_rate_limited", "rejected_pending_queue_full"):
        return 429
    if status in ("rejected_stale_base", "rejected_path_lock_busy",
                  "rejected_already_in_progress"):
        # Optimistic-concurrency / lock contention: the caller's base moved, a
        # concurrent write holds the path, or a bootstrap for this workspace is
        # already in progress. 409 Conflict.
        return 409
    if status == "rejected_path_locked":
        # The target path is held by an advisory lock; retry after it clears.
        # 423 Locked.
        return 423
    if status == "rejected_contest_index_unavailable":
        return 503
    if status in ("rejected_invalid_document", "rejected_secret_detected",
                  "rejected_writing_rule"):
        # The postimage failed the content-validation, secret-scanning (issue
        # #71) or writing-rule (issue #283) gate. 422 Unprocessable.
        return 422
    if status in ("rejected_invalid_contest", "rejected_empty_bundle",
                  "rejected_invalid_capture"):
        # Client input errors: a malformed contest, a bootstrap with no files
        # (issue #311) or a malformed capture envelope (issue #141), refused
        # before anything was claimed or written.
        return 400
    # Fail closed: any other status, including an unmapped future rejected_*
    # one, is an error code and never a 2xx.
    return 400


def _resolve_status(status: str) -> int:
    """Map a resolve response status to an HTTP status code (item 5, item 3/4)."""
    if status == "committed":
        return 200
    if status == "rejected_edited_text_too_large":
        return 413
    if status == "already_resolved":
        # Lost the double-resolve race: the id was already decided. 409 Conflict.
        return 409
    if status == "rejected_stale_base":
        return 409
    if status in ("rejected_invalid_document", "rejected_secret_detected",
                  "rejected_writing_rule"):
        return 422
    if status in ("rejected_invalid_encoding", "rejected_bad_decision",
                  "rejected_symlink_escape", "rejected_invalid_capture"):
        # A client input error, refused before the claim. It must not share the
        # fall-through 200 below, or a caller checking only the status code
        # reads a refused decision as an applied one. An unknown decision (for
        # example a typo of "approve") is the same class, and so is a target
        # that escapes the knowledge base through a symlink: nothing was
        # committed, so it answers 400 here as it does on propose.
        return 400
    if status == "rejected":
        # The caller's own "reject" decision was recorded: a successful outcome.
        return 200
    if status.startswith("rejected_"):
        # Fail closed: a refusal status with no mapping above must never read
        # as success. It answers 400 until it is given a code on purpose.
        return 400
    return 200


async def _read_json_capped(
    request: Request, max_body_bytes: int,
) -> tuple[Any, JSONResponse | None]:
    """Read and JSON-parse the request body, enforcing a hard byte cap.

    Reads the body stream incrementally and returns a 413 the moment the running
    byte count exceeds ``max_body_bytes`` (0 = unlimited). Unlike a Content-Length
    precheck this also bounds chunked or Content-Length-omitting clients, so the
    cap is real rather than advisory. Returns ``(data, None)`` on success or
    ``(None, response)`` for a 413 (too large) or 400 (invalid JSON)."""
    if max_body_bytes <= 0:
        try:
            return await request.json(), None
        except (json.JSONDecodeError, ValueError):
            return None, JSONResponse(
                {"error": "bad_request", "message": "invalid JSON body"},
                status_code=400,
            )
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > max_body_bytes:
            return None, JSONResponse(
                {"error": "payload_too_large",
                 "message": f"request body exceeds {max_body_bytes} bytes"},
                status_code=413,
            )
    try:
        return json.loads(buf), None
    except (json.JSONDecodeError, ValueError):
        return None, JSONResponse(
            {"error": "bad_request", "message": "invalid JSON body"},
            status_code=400,
        )


_USE_WRITE_LIMITER: Any = object()


def _rate_limited(
    state: ServerState, request: Request, principal: Principal,
    *, limiter: SlidingWindowLimiter | None = _USE_WRITE_LIMITER,
) -> JSONResponse | None:
    """Apply a sliding-window limiter to an enforcement-plane route.

    The consult / cleanup-plan routes were previously unthrottled (item 6), so an
    anonymous or authenticated caller could hammer the classifier and ledger
    without bound. They reuse the write limiter (``state.rate_limiter``), keyed by
    (remote_addr, principal name). Returns a 429 JSONResponse when over quota, else
    None.

    ``limiter`` overrides which limiter to consult. The high-frequency
    /api/v1/gate/check route passes ``state.gate_rate_limiter`` (None by default),
    so it is unthrottled unless an operator sets an explicit ceiling: it is a
    mandatory once-per-tool-action probe, and any fixed quota shared across a
    fleet (all clients collapse to one bucket behind ingress) self-DoSes with 429s.

    When the resolved limiter is absent (a read-only deployment, or gate/check with
    no ceiling configured) throttling is skipped.
    """
    # Distinguish "no limiter arg" (use the write limiter) from an explicit None
    # (the gate-check limiter with no ceiling: throttling is genuinely off).
    limiter = state.rate_limiter if limiter is _USE_WRITE_LIMITER else limiter
    if limiter is None:
        return None
    remote_addr = request.client.host if request.client else "unknown"
    if not limiter.allow(remote_addr=remote_addr, agent_identity=principal.name):
        return JSONResponse(
            {"error": "rate_limited",
             "message": "too many requests; retry later"},
            status_code=429,
        )
    return None


def register_routes(
    app: FastMCP,
    state: ServerState,
    registry: PrincipalRegistry,
    *,
    read_only: bool = False,
) -> None:
    """Mount REST routes under /api/v1/ on the FastMCP app.

    Write and enforcement-plane routes are authorized against ``registry``
    (see ``_authorize``). When no auth is configured every caller is trusted and
    behavior matches the pre-auth product. Read routes are always open.

    When ``read_only`` is True (a scaling replica, issue #44) the write and
    enforcement-write routes (propose / resolve / bootstrap / consult / gate /
    record-event and the observability mirrors) are not registered at all, so
    they return 404. Only the pure-read routes are mounted.
    """

    def read_route(
        name: str, path: str, *, methods: list[str],
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        if state.config.permits_read(name):
            return app.custom_route(path, methods=methods)
        return lambda handler: handler

    @read_route("kb_health", "/api/v1/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        # Served INLINE, not via _offload(): the readiness probe must never queue
        # behind the shared anyio worker pool it exists to outlive. _build_health
        # reads the cached Index.health() snapshot (memory in steady state; the
        # rare cache-miss SQLite read is sub-millisecond on the loop), so keeping
        # it off the limiter is the right trade for probe responsiveness.
        resp = _build_health(state)
        # Degraded health responses MUST return 503 so the
        # CLI's --no-stale contract (exit 2 on HTTP 200 or 503 degraded) is meaningful.
        # NOTE: /api/v1/health is DELIBERATELY not the k8s readiness probe target
        # (that is /readyz). Data staleness (a >KB_STALENESS_DEGRADED_SEC git-remote
        # outage) flips degraded here, and if this route drove readiness a stale-but-
        # serviceable single pod would be ejected from the Service, turning "reads are
        # a bit old" into a hard 503. Alert on this route's degraded flag instead
        # (see docs/operations.md). The CLI --no-stale contract still depends on the
        # 503-on-degraded behaviour, so it stays here.
        status = 503 if resp.degraded else 200
        verbose = _query_bool(request.query_params.get("verbose"))
        authorized = _health_authorized(request, registry)
        resp = resp.redact_path_locks(authorized=authorized).with_auth_state(
            required=state.config.auth_required,
            configured=registry.auth_configured,
            authorized=authorized,
        )
        headers = (
            {"Cache-Control": "private", "Vary": "Authorization"}
            if registry.auth_configured else None
        )
        return JSONResponse(
            shape_response(resp, verbose=verbose), status_code=status, headers=headers,
        )

    @app.custom_route("/readyz", methods=["GET"])
    async def readyz(_request: Request) -> JSONResponse:
        # Kubernetes READINESS probe target. Ready == the process is up and the
        # index is loaded and serviceable, INDEPENDENT of data staleness. This is
        # the split from /api/v1/health: a git-remote outage makes the KB stale
        # (health degraded -> 503) but the last-good index still answers reads
        # perfectly, so readiness must stay 200 and keep the pod in the Service.
        # We report NOT-ready only when reads genuinely cannot be served: no index
        # built yet (cold start / never-successful build) or the last index build
        # failed (a corrupt/duplicate-id rebuild left no swap-in). Served inline
        # (like /api/v1/health) so the probe never queues behind the worker pool.
        # Lock-free (issue #271): the body below reads only index_built_at,
        # total_rules and last_index_build_status, none of them the lock list.
        resp = _build_health(state, include_path_locks=False)
        ready = resp.index_built_at is not None and resp.last_index_build_status == "ok"
        body = {
            "ready": ready,
            "index_built_at": resp.index_built_at,
            "total_rules": resp.total_rules,
            "last_index_build_status": resp.last_index_build_status,
        }
        if not ready:
            body["error"] = "not_ready"
        return JSONResponse(body, status_code=200 if ready else 503)

    @app.custom_route("/livez", methods=["GET"])
    async def livez(_request: Request) -> JSONResponse:
        # Kubernetes LIVENESS probe target. Liveness answers "is the process
        # responsive?" only: if this handler runs at all, the event loop is alive,
        # so it is always 200. Deliberately independent of index/git/staleness
        # state so a degraded-but-running pod is NOT killed and restarted (a
        # restart cannot fix an upstream git-remote outage and only drops the
        # last-good index). The existing tcpSocket liveness probe is equivalent;
        # this HTTP variant is offered for operators who prefer an explicit route.
        return JSONResponse({"alive": True}, status_code=200)

    @app.custom_route("/metrics", methods=["GET"])
    async def metrics(_request: Request) -> Response:
        # Prometheus scrape target (issue #69). prometheus-client is an OPTIONAL
        # extra: when it is not installed the metric handles are no-ops and there
        # is nothing to expose, so we answer 501 Not Implemented rather than 404
        # (the route exists; the capability is simply not built into this image).
        # Served inline (like the health probes) so a scrape never queues behind
        # the worker pool. The gauge-style metrics are refreshed from the refresh
        # loop; here we take a final best-effort snapshot so a scrape reflects the
        # live queue depths / freshness even if a tick has not fired recently.
        from data_olympus.metrics import get_metrics

        m = get_metrics()
        if not m.available:
            return PlainTextResponse(
                "prometheus-client not installed; reinstall data-olympus with the "
                "'metrics' extra to enable /metrics\n",
                status_code=501,
            )
        # Lock-free (issue #271): sync_from_state below reads only counters and
        # staleness, never the lock list, and a scrape pays this on every hit.
        h = _build_health(state, include_path_locks=False)
        m.sync_from_state(
            pending_count=h.pending_count,
            push_queue_size=h.push_queue_size,
            push_queue_frozen=h.push_queue_frozen,
            staleness_seconds=h.staleness_seconds,
            live_sessions=h.live_sessions,
        )
        body, content_type = m.render()
        return Response(body, media_type=content_type)

    @read_route("kb_outline", "/api/v1/outline", methods=["GET"])
    async def outline(request: Request) -> JSONResponse:
        h = await _offload(_build_health, state, include_path_locks=False)
        if h.degraded:
            # Rare path: rebuild WITH the lock list for the full 503 envelope.
            h = await _offload(_build_health, state)
            return _degraded_response(
                h, authorized=_health_authorized(request, registry),
                auth_configured=registry.auth_configured,
            )
        verbose = _query_bool(request.query_params.get("verbose"))
        resp = await _offload(kb_outline_fn, idx=state.idx)
        return JSONResponse(shape_response(resp, verbose=verbose))

    @read_route("kb_curate", "/api/v1/curate", methods=["GET"])
    async def curate(request: Request) -> JSONResponse:
        h = await _offload(_build_health, state, include_path_locks=False)
        if h.degraded:
            # Rare path: rebuild WITH the lock list for the full 503 envelope.
            h = await _offload(_build_health, state)
            return _degraded_response(
                h, authorized=_health_authorized(request, registry),
                auth_configured=registry.auth_configured,
            )
        verbose = _query_bool(request.query_params.get("verbose"))
        try:
            limit = int(request.query_params.get("limit", "50"))
        except ValueError:
            return JSONResponse({"error": "bad_limit"}, status_code=400)
        from data_olympus.tools_curate import kb_curate_fn
        resp = await _offload(
            kb_curate_fn, idx=state.idx,
            review_due_after_days=state.config.review_due_after_days,
            limit=limit,
        )
        return JSONResponse(shape_response(resp, verbose=verbose))

    @read_route("kb_search", "/api/v1/search", methods=["GET"])
    async def search(request: Request) -> JSONResponse:
        h = await _offload(_build_health, state, include_path_locks=False)
        if h.degraded:
            # Rare path: rebuild WITH the lock list for the full 503 envelope.
            h = await _offload(_build_health, state)
            return _degraded_response(
                h, authorized=_health_authorized(request, registry),
                auth_configured=registry.auth_configured,
            )
        q = request.query_params.get("q", "")
        if not q:
            return JSONResponse({"error": "missing_q"}, status_code=400)
        try:
            limit = int(request.query_params.get("limit", "20"))
        except ValueError:
            return JSONResponse({"error": "bad_limit"}, status_code=400)
        tier = request.query_params.get("tier") or None
        category = request.query_params.get("category") or None
        in_force = _query_bool(request.query_params.get("in_force"))
        abstain = _query_bool(request.query_params.get("abstain"))
        include_expired = _query_bool(request.query_params.get("include_expired"))
        validity_state = request.query_params.get("validity_state") or None
        verbose = _query_bool(request.query_params.get("verbose"))
        try:
            resp = await _offload(
                serve_search, idx=state.idx, query=q, limit=limit, tier=tier,
                require_in_force=state.config.require_in_force, verbose=verbose,
                warning_contradicts=state.config.warning_contradicts,
                category=category, in_force=in_force, abstain=abstain,
                include_expired=include_expired, validity_state=validity_state,
                review_due_after_days=state.config.review_due_after_days,
            )
        except ValueError as e:
            # A malformed validity_state (e.g. 'bogus' or 'expiring_within:abc')
            # is a client error: surface an actionable 400, not an opaque 500
            # (same rationale as _missing_fields_response).
            return JSONResponse(
                {"error": "bad_request", "message": str(e)}, status_code=400,
            )
        return JSONResponse(resp)

    @read_route("kb_get", "/api/v1/get/{id}", methods=["GET"])
    async def get(request: Request) -> JSONResponse:
        h = await _offload(_build_health, state, include_path_locks=False)
        if h.degraded:
            # Rare path: rebuild WITH the lock list for the full 503 envelope.
            h = await _offload(_build_health, state)
            return _degraded_response(
                h, authorized=_health_authorized(request, registry),
                auth_configured=registry.auth_configured,
            )
        id_ = request.path_params["id"]
        verbose = _query_bool(request.query_params.get("verbose"))
        try:
            resp = await _offload(
                kb_get_fn, idx=state.idx, id=id_,
                require_in_force=state.config.require_in_force,
                current_only=state.config.get_current_only,
                review_due_after_days=state.config.review_due_after_days,
            )
        except KbNotFoundError as e:
            return JSONResponse({"error": "not_found", "message": str(e)}, status_code=404)
        return JSONResponse(shape_response(resp, verbose=verbose))

    @read_route("kb_list", "/api/v1/list", methods=["GET"])
    async def list_(request: Request) -> JSONResponse:
        h = await _offload(_build_health, state, include_path_locks=False)
        if h.degraded:
            # Rare path: rebuild WITH the lock list for the full 503 envelope.
            h = await _offload(_build_health, state)
            return _degraded_response(
                h, authorized=_health_authorized(request, registry),
                auth_configured=registry.auth_configured,
            )
        tier = request.query_params.get("tier")
        if not tier:
            return JSONResponse({"error": "missing_tier"}, status_code=400)
        category = request.query_params.get("category") or None
        verbose = _query_bool(request.query_params.get("verbose"))
        resp = await _offload(kb_list_fn, idx=state.idx, tier=tier, category=category)
        return JSONResponse(shape_response(resp, verbose=verbose))

    if not read_only:
        # Write + enforcement-write REST surface. A read-only replica
        # (issue #44) mounts none of these, so they return 404.
        @app.custom_route("/api/v1/propose/memory", methods=["POST"])
        async def propose_memory(request: Request) -> JSONResponse:
            principal, denied = _authorize(request, registry, CAP_PROPOSE)
            if denied is not None:
                return denied
            if (off := _write_pipeline_ready(state)) is not None:
                return off
            body, big = await _read_json_capped(request, state.config.max_body_bytes)
            if big is not None:
                return big
            if (bad := _missing_fields_response(
                body, ["text", "source_session", "agent_identity", "confidence"],
            )) is not None:
                return bad
            if (bad := _string_fields_response(
                body, ["text", "source_session", "agent_identity"],
            )) is not None:
                return bad
            confidence, bad = _parse_confidence(body)
            if bad is not None:
                return bad
            if "contest" in body:
                return JSONResponse(
                    {
                        "status": "rejected_invalid_contest",
                        "reason": "contest is not supported for memory proposals",
                    },
                    status_code=400,
                )
            assert state.worktrees is not None
            assert state.push_queue is not None
            assert state.pending is not None
            assert state.rate_limiter is not None
            assert state.blocklist is not None
            from data_olympus.tools_write import kb_propose_memory_fn
            resp = await _offload(
                kb_propose_memory_fn,
                text=body["text"], tags=body.get("tags", []),
                source_session=body["source_session"],
                agent_identity=body["agent_identity"],
                confidence=confidence,
                confidence_threshold=state.config.confidence_threshold,
                worktrees=state.worktrees, push_queue=state.push_queue,
                pending=state.pending, rate_limiter=state.rate_limiter,
                blocklist=state.blocklist,
                remote_addr=request.client.host if request.client else "unknown",
                audit_log=state.audit_log,
                can_auto_commit=principal.can_auto_commit,
                proposer_principal=principal.name,
                max_text_bytes=state.config.max_text_bytes,
                serializer=state.write_serializer, idx=state.idx,
                writing_rules=policy_from_config(state.config),
                evidence=body.get("evidence", []),
                capture=body.get("capture"),
            )
            status = _propose_status(resp.status)
            return JSONResponse(resp.model_dump(), status_code=status)

        @app.custom_route("/api/v1/propose/edit", methods=["POST"])
        async def propose_edit(request: Request) -> JSONResponse:
            principal, denied = _authorize(request, registry, CAP_PROPOSE)
            if denied is not None:
                return denied
            if (off := _write_pipeline_ready(state)) is not None:
                return off
            body, big = await _read_json_capped(request, state.config.max_body_bytes)
            if big is not None:
                return big
            if (bad := _missing_fields_response(
                body,
                ["target_path", "postimage", "base_commit",
                 "source_session", "agent_identity", "confidence"],
            )) is not None:
                return bad
            # base_blob_sha and target_file_hash are left to the write path's
            # base-marker validation, which already refuses a malformed value
            # as rejected_invalid_base without echoing it (issue #263).
            if (bad := _string_fields_response(
                body,
                ["target_path", "postimage", "base_commit", "reason",
                 "source_session", "agent_identity"],
            )) is not None:
                return bad
            confidence, bad = _parse_confidence(body)
            if bad is not None:
                return bad
            if "capture" in body:
                # issue #141: provenance labels a NEW memory; an edit has no
                # capture envelope. Refused rather than silently ignored.
                return JSONResponse(
                    {
                        "status": "rejected_invalid_capture",
                        "reason": "capture is not supported for edit proposals",
                    },
                    status_code=400,
                )
            assert state.worktrees is not None
            assert state.push_queue is not None
            assert state.pending is not None
            assert state.rate_limiter is not None
            assert state.blocklist is not None
            from data_olympus.tools_write import kb_propose_edit_fn
            resp = await _offload(
                kb_propose_edit_fn,
                target_path=body["target_path"], postimage=body["postimage"],
                base_commit=body["base_commit"],
                base_blob_sha=body.get("base_blob_sha"),
                target_file_hash=body.get("target_file_hash"),
                reason=body.get("reason", ""),
                source_session=body["source_session"],
                agent_identity=body["agent_identity"],
                confidence=confidence,
                confidence_threshold=state.config.confidence_threshold,
                worktrees=state.worktrees, push_queue=state.push_queue,
                pending=state.pending, rate_limiter=state.rate_limiter,
                blocklist=state.blocklist,
                remote_addr=request.client.host if request.client else "unknown",
                audit_log=state.audit_log,
                can_auto_commit=principal.can_auto_commit,
                proposer_principal=principal.name,
                max_postimage_bytes=state.config.max_postimage_bytes,
                serializer=state.write_serializer, idx=state.idx,
                writing_rules=policy_from_config(state.config),
                evidence=body.get("evidence", []),
                contest=body.get("contest"),
            )
            status = _propose_status(resp.status)
            return JSONResponse(resp.model_dump(), status_code=status)

        @app.custom_route("/api/v1/resolve/{pending_id}", methods=["POST"])
        async def resolve_pending(request: Request) -> JSONResponse:
            principal, denied = _authorize(request, registry, CAP_RESOLVE)
            if denied is not None:
                return denied
            if (off := _write_pipeline_ready(state)) is not None:
                return off
            pid = request.path_params["pending_id"]
            body, big = await _read_json_capped(request, state.config.max_body_bytes)
            if big is not None:
                return big
            if (bad := _missing_fields_response(body, ["decision"])) is not None:
                return bad
            override = body.get("override_secret_scan", False)
            if not isinstance(override, bool):
                return JSONResponse({"error": "invalid_override_secret_scan"}, status_code=400)
            assert state.worktrees is not None
            assert state.push_queue is not None
            assert state.pending is not None
            from data_olympus.pending import PendingNotFoundError
            from data_olympus.tools_write import kb_resolve_pending_fn
            try:
                resp = await _offload(
                    kb_resolve_pending_fn,
                    pending_id=pid, decision=body["decision"],
                    edited_text=body.get("edited_text"),
                    worktrees=state.worktrees, push_queue=state.push_queue,
                    pending=state.pending,
                    source_session=body.get("source_session", "operator"),
                    agent_identity=body.get("agent_identity", "operator"),
                    audit_log=state.audit_log,
                    max_postimage_bytes=state.config.max_postimage_bytes,
                    serializer=state.write_serializer, idx=state.idx,
                    writing_rules=policy_from_config(state.config),
                    override_secret_scan=override,
                    principal=principal.name,
                )
            except PendingNotFoundError:
                # Unknown or already-resolved/expired pending_id: a client-side
                # mistake, not a server fault. 404, not the opaque 500 the raw
                # FileNotFoundError produced (item 9).
                return JSONResponse(
                    {"error": "not_found",
                     "message": f"no pending proposal with id '{pid}'"},
                    status_code=404,
                )
            status = _resolve_status(resp.status)
            return JSONResponse(resp.model_dump(), status_code=status)

        @app.custom_route("/api/v1/pending", methods=["GET"])
        async def list_pending(request: Request) -> JSONResponse:
            # Observability routes leak target paths / agent identities, so when auth
            # is configured they require an authenticated principal (open otherwise).
            _principal, denied = _authorize(request, registry)
            if denied is not None:
                return denied
            if state.pending is None:
                return JSONResponse({"pending": []})
            from data_olympus.tools_write import kb_list_pending_fn
            resp = await _offload(kb_list_pending_fn, pending=state.pending)
            return JSONResponse(resp.model_dump())

        @app.custom_route("/api/v1/pending/{pending_id}", methods=["GET"])
        async def get_pending(request: Request) -> JSONResponse:
            # Requires an authenticated principal when auth is configured, like
            # the listing route above, because this returns the actual proposed
            # CONTENT rather than only its metadata. Which entry a caller may
            # see is then decided by kb_get_pending_fn from the AUTHENTICATED
            # principal: the one that made the proposal, or one holding
            # `resolve`.
            principal, denied = _authorize(request, registry)
            if denied is not None:
                return denied
            if state.pending is None:
                return JSONResponse({"error": "not_found"}, status_code=404)
            from data_olympus.tools_write import kb_get_pending_fn
            resp = await _offload(
                kb_get_pending_fn,
                pending=state.pending,
                pending_id=request.path_params["pending_id"],
                principal_name=principal.name,
                can_resolve=principal.has(CAP_RESOLVE),
            )
            code = {"ok": 200, "not_found": 404}.get(resp.status, 403)
            return JSONResponse(resp.model_dump(), status_code=code)

        @app.custom_route("/api/v1/audit", methods=["GET"])
        async def audit(request: Request) -> JSONResponse:
            _principal, denied = _authorize(request, registry)
            if denied is not None:
                return denied
            if state.audit_log is None:
                return JSONResponse(
                    {"events": [], "returned": 0, "limit_hit": False, "skipped": 0})
            from data_olympus.tools_audit import kb_audit_fn
            qp = request.query_params
            since, bad = _parse_numeric_qp(qp, "since", float)
            if bad is not None:
                return bad
            agent = qp.get("agent")
            status_filter = qp.get("status")
            limit, bad = _parse_numeric_qp(qp, "limit", int, default=100)
            if bad is not None:
                return bad
            resp = await _offload(kb_audit_fn, audit_log=state.audit_log, since=since,
                                  agent=agent, status=status_filter, limit=limit)
            return JSONResponse(resp.model_dump())

        @app.custom_route("/api/v1/audit/verify", methods=["GET"])
        async def audit_verify(request: Request) -> JSONResponse:
            _principal, denied = _authorize(request, registry)
            if denied is not None:
                return denied
            if state.audit_log is None:
                return JSONResponse({"ok": True, "first_broken_index": -1})
            ok, idx = await _offload(state.audit_log.verify)
            return JSONResponse({"ok": ok, "first_broken_index": idx})

        @app.custom_route("/api/v1/consult", methods=["POST"])
        async def consult(request: Request) -> JSONResponse:
            principal, denied = _authorize(request, registry)
            if denied is not None:
                return denied
            if (throttled := _rate_limited(state, request, principal)) is not None:
                return throttled
            import time as _time

            from data_olympus.tools_enforce import kb_consult_fn
            body, big = await _read_json_capped(request, state.config.max_body_bytes)
            if big is not None:
                return big
            if (bad := _missing_fields_response(
                body, ["workspace", "source_session"],
            )) is not None:
                return bad
            if (bad := _string_fields_response(
                body,
                ["workspace", "intent", "source_session", "agent_identity", "trigger"],
            )) is not None:
                return bad
            try:
                scope = (ConsultScope.model_validate(body["scope"])
                         if body.get("scope") is not None else None)
            except ValueError:
                return JSONResponse({"error": "Invalid consult scope"}, status_code=400)
            resp = await _offload(
                kb_consult_fn,
                skill_pins=(state.config.managed_skills if can_read_skills(
                    principal, local_request(request)) else ()),
                scope=scope, policy=state.config.consult_scopes, feedback=state.feedback,
                idx=state.idx, classifier=state.classifier, ledger=state.ledger,
                workspace=body["workspace"], intent=body.get("intent", ""),
                source_session=body["source_session"],
                agent_identity=body.get("agent_identity", "unknown"),
                ttl_sec=state.config.consult_ttl_sec, now=_time.time(),
                audit_log=state.audit_log,
                # KNA-72 / gh #137: reconcile the demoted_writes CTA against the
                # live pending queue so a resolved demotion stops surfacing.
                pending_queue=state.pending,
                # Optional: installers mark prompt-hook auto-consults so they are
                # audited but never clear the gate. Omitted -> explicit (old
                # clients are real agent calls).
                trigger=body.get("trigger", "explicit"),
                agora=(state.agora if state.agora is not None and
                       (state.agora.ctx.settings.auth_on or local_request(request)) else None),
                principal=principal,
            )
            return JSONResponse(resp.model_dump(exclude_none=True))

        if state.feedback is not None:
            feedback_store = state.feedback

            @app.custom_route("/api/v1/consult/feedback", methods=["POST"])
            async def consult_feedback(request: Request) -> JSONResponse:
                import time

                principal, denied = _authorize(request, registry, CAP_RECORD_EVENT)
                if denied is not None:
                    return denied
                if (throttled := _rate_limited(state, request, principal)) is not None:
                    return throttled
                body, big = await _read_json_capped(request, state.config.max_body_bytes)
                if big is not None:
                    return big
                try:
                    vote = Vote.model_validate(body)
                except ValueError:
                    return JSONResponse({"error": "Invalid vote"}, status_code=400)
                recorded = await _offload(feedback_store.submit, principal, vote, time.time())
                return JSONResponse({"recorded": recorded})

            @app.custom_route("/api/v1/consult/feedback", methods=["GET"])
            async def feedback_summary(request: Request) -> JSONResponse:
                principal, denied = _authorize(request, registry, CAP_RESOLVE)
                if denied is not None:
                    return denied
                if (throttled := _rate_limited(state, request, principal)) is not None:
                    return throttled
                return JSONResponse(await _offload(feedback_store.summary, principal))

        @app.custom_route("/api/v1/gate/check", methods=["POST"])
        async def gate_check(request: Request) -> JSONResponse:
            principal, denied = _authorize(request, registry)
            if denied is not None:
                return denied
            # gate/check uses its own limiter (unthrottled by default): it is the
            # hook's once-per-tool-action probe, so it must not share the write /
            # consult quota (that self-DoSes a fleet, see _rate_limited).
            if (throttled := _rate_limited(
                state, request, principal, limiter=state.gate_rate_limiter
            )) is not None:
                return throttled
            import time as _time

            from data_olympus.tools_enforce import kb_gate_check_fn
            body, big = await _read_json_capped(request, state.config.max_body_bytes)
            if big is not None:
                return big
            if (bad := _missing_fields_response(
                body, ["workspace", "session_id"],
            )) is not None:
                return bad
            if (bad := _string_fields_response(
                body,
                ["workspace", "session_id", "tool_name", "action_path", "action_diff"],
                nullable=("action_path",),
            )) is not None:
                return bad
            resp = await _offload(
                kb_gate_check_fn,
                classifier=state.classifier, ledger=state.ledger,
                workspace=body["workspace"], session_id=body["session_id"],
                tool_name=body.get("tool_name", ""),
                action_path=body.get("action_path"),
                action_diff=body.get("action_diff", ""),
                now=_time.time(), ttl_sec=state.config.consult_ttl_sec,
                audit_log=state.audit_log, clearance=state.config.gate_clearance,
            )
            return JSONResponse(resp.model_dump())

        @app.custom_route("/api/v1/compliance", methods=["GET"])
        async def compliance(request: Request) -> JSONResponse:
            # Enforcement aggregates are observability data; gate like /pending,
            # /audit, /consult, /gate when auth is configured.
            _principal, denied = _authorize(request, registry)
            if denied is not None:
                return denied
            if state.audit_log is None:
                return JSONResponse({"counts": {}, "by_agent": {}, "skipped": 0})
            from data_olympus.tools_enforce import kb_compliance_fn
            qp = request.query_params
            since, bad = _parse_numeric_qp(qp, "since", float)
            if bad is not None:
                return bad
            agent = qp.get("agent")
            resp = await _offload(
                kb_compliance_fn, audit_log=state.audit_log, since=since, agent=agent)
            return JSONResponse(resp.model_dump())

        @app.custom_route("/api/v1/session-recap", methods=["GET"])
        async def session_recap(request: Request) -> JSONResponse:
            # Observability route (issue #112 feedback loop): same auth posture
            # as /pending, /audit, /compliance.
            _principal, denied = _authorize(request, registry)
            if denied is not None:
                return denied
            qp = request.query_params
            source_session = qp.get("source_session", "")
            if not source_session:
                return JSONResponse(
                    {"error": "missing_field", "message": "source_session is required"},
                    status_code=400,
                )
            if state.audit_log is None:
                from data_olympus.models import SessionRecapResponse
                return JSONResponse(
                    SessionRecapResponse(source_session=source_session).model_dump()
                )
            from data_olympus.tools_recap import kb_session_recap_fn
            resp = await _offload(
                kb_session_recap_fn, audit_log=state.audit_log,
                source_session=source_session,
            )
            return JSONResponse(resp.model_dump())

        @app.custom_route("/api/v1/audit/event", methods=["POST"])
        async def record_event(request: Request) -> JSONResponse:
            _principal, denied = _authorize(request, registry, CAP_RECORD_EVENT)
            if denied is not None:
                return denied
            if state.audit_log is None:
                return JSONResponse({"recorded": False}, status_code=503)
            import time as _time

            body, big = await _read_json_capped(request, state.config.max_body_bytes)
            if big is not None:
                return big
            if (bad := _missing_fields_response(body, ["event_type", "workspace"])) is not None:
                return bad
            if (bad := _string_fields_response(
                body,
                ["event_type", "workspace", "agent_identity", "source_session", "reason"],
            )) is not None:
                return bad
            from data_olympus.tools_enforce import kb_record_event_fn
            try:
                resp = await _offload(
                    kb_record_event_fn,
                    audit_log=state.audit_log, event_type=body["event_type"],
                    workspace=body["workspace"],
                    agent_identity=body.get("agent_identity", "unknown"),
                    source_session=body.get("source_session", ""),
                    reason=body.get("reason", ""), now=_time.time())
            except ValueError as e:
                return JSONResponse({"recorded": False, "error": str(e)}, status_code=400)
            return JSONResponse(resp.model_dump())

    @read_route("kb_onboarding_status", "/api/v1/onboarding/status", methods=["GET"])
    async def onboarding_status(request: Request) -> JSONResponse:
        from data_olympus.tools_onboarding import kb_onboarding_status_fn
        qp = request.query_params
        resp = await _offload(
            kb_onboarding_status_fn,
            idx=state.idx,
            workspace=qp.get("workspace", ""),
            component=qp.get("component") or None,
            workspace_remote_url=qp.get("workspace_remote_url") or None,
            component_remote_url=qp.get("component_remote_url") or None,
        )
        return JSONResponse(resp.model_dump())

    if not read_only:
        # Write route: bootstrapping a workspace is a commit. Absent on a
        # read-only replica (issue #44).
        @app.custom_route("/api/v1/onboarding/bootstrap", methods=["POST"])
        async def onboarding_bootstrap(request: Request) -> JSONResponse:
            principal, denied = _authorize(request, registry, CAP_BOOTSTRAP)
            if denied is not None:
                return denied
            if (off := _write_pipeline_ready(state)) is not None:
                return off
            body, big = await _read_json_capped(request, state.config.max_body_bytes)
            if big is not None:
                return big
            if (bad := _missing_fields_response(
                body, ["workspace", "files", "source_session",
                       "agent_identity", "confidence"],
            )) is not None:
                return bad
            if (bad := _string_fields_response(
                body,
                ["workspace", "component", "workspace_remote_url",
                 "component_remote_url", "source_session", "agent_identity"],
                nullable=("component", "workspace_remote_url", "component_remote_url"),
            )) is not None:
                return bad
            if (bad := _bootstrap_files_response(body["files"])) is not None:
                return bad
            confidence, bad = _parse_confidence(body)
            if bad is not None:
                return bad
            assert state.worktrees is not None
            assert state.push_queue is not None
            assert state.pending is not None
            assert state.rate_limiter is not None
            assert state.blocklist is not None
            from data_olympus.tools_onboarding import kb_bootstrap_project_fn
            resp = await _offload(
                kb_bootstrap_project_fn,
                idx=state.idx,
                workspace=body["workspace"],
                component=body.get("component"),
                workspace_remote_url=body.get("workspace_remote_url"),
                component_remote_url=body.get("component_remote_url"),
                files=body["files"],
                source_session=body["source_session"],
                agent_identity=body["agent_identity"],
                confidence=confidence,
                confidence_threshold=state.config.confidence_threshold,
                worktrees=state.worktrees, push_queue=state.push_queue,
                pending=state.pending, rate_limiter=state.rate_limiter,
                blocklist=state.blocklist, audit_log=state.audit_log,
                remote_addr=request.client.host if request.client else "unknown",
                can_auto_commit=principal.can_auto_commit,
                proposer_principal=principal.name,
                max_postimage_bytes=state.config.max_postimage_bytes,
                max_files=state.config.max_bootstrap_files,
                serializer=state.write_serializer,
                writing_rules=policy_from_config(state.config),
            )
            status = _propose_status(resp.status)
            return JSONResponse(resp.model_dump(), status_code=status)

    @read_route("kb_playbook", "/api/v1/onboarding/playbook", methods=["GET"])
    async def onboarding_playbook(request: Request) -> JSONResponse:
        from data_olympus.onboarding_playbook import render_playbook
        qp = request.query_params
        kind = qp.get("kind", "dispatch")
        try:
            text = render_playbook(
                kind,
                workspace=qp.get("workspace") or None,
                component=qp.get("component") or None,
                workspace_remote_url=qp.get("workspace_remote_url") or None,
                component_remote_url=qp.get("component_remote_url") or None,
            )
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse({"kind": kind, "text": text})

    @read_route("kb_cleanup_plan", "/api/v1/onboarding/cleanup-plan", methods=["POST"])
    async def onboarding_cleanup_plan(request: Request) -> JSONResponse:
        # Was anonymous-allowed even with auth configured, and unthrottled (item 6).
        # Close it to anonymous callers when auth is on (no-auth deployments still
        # resolve LOCAL_TRUSTED and pass) and apply the shared limiter.
        principal, denied = _authorize(request, registry)
        if denied is not None:
            return denied
        if (throttled := _rate_limited(state, request, principal)) is not None:
            return throttled
        body, big = await _read_json_capped(request, state.config.max_body_bytes)
        if big is not None:
            return big
        if (bad := _missing_fields_response(body, ["workspace", "local_files"])) is not None:
            return bad
        if (bad := _string_fields_response(
            body, ["workspace", "component"], nullable=("component",),
        )) is not None:
            return bad
        from data_olympus.tools_onboarding import CleanupInputError, kb_cleanup_plan_fn
        try:
            resp = kb_cleanup_plan_fn(
                idx=state.idx,
                workspace=body["workspace"],
                component=body.get("component"),
                local_files=body["local_files"],
                jaccard_threshold=body.get("jaccard_threshold", 0.6),
                max_files=state.config.max_bootstrap_files,
                max_content_bytes=state.config.max_postimage_bytes,
            )
        except CleanupInputError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        return JSONResponse(resp.model_dump())
