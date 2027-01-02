"""MCP read tool function implementations (decoupled from the FastMCP registration).

The functions below take their dependencies as kwargs so they can be unit-tested
without instantiating a FastMCP server. The server module wires them in.
"""
from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any, Protocol

from data_olympus.health import snapshot
from data_olympus.index import SearchDetails, warning_references
from data_olympus.maintenance import pending_actions_for
from data_olympus.models import (
    CategoryCount,
    GetResponse,
    HealthResponse,
    InForceExclusions,
    ListEntry,
    ListResponse,
    OutlineResponse,
    SearchHitModel,
    SearchResponse,
    TierOutline,
)

if TYPE_CHECKING:
    import sqlite3

    from data_olympus.index import Index


class _CompactDumpable(Protocol):
    def compact_dump(self) -> dict[str, object]: ...
    def model_dump(self) -> dict[str, object]: ...


def shape_response(resp: _CompactDumpable, *, verbose: bool) -> dict[str, object]:
    """Serialize a read-tool response to the wire dict.

    ``verbose=False`` (the default for every read tool) returns the token-compact
    shape; ``verbose=True`` returns the full, byte-for-byte legacy JSON shape. The
    ``verbose`` parameter threads from the MCP tool wrappers in ``server.py`` and
    the REST handlers in ``rest_api.py`` through here into the per-model
    ``compact_dump`` / ``model_dump`` methods, so MCP and REST stay consistent.
    See issue #65.
    """
    return resp.model_dump() if verbose else resp.compact_dump()


def _graph_excluded_ids(idx: Index, today: str) -> set[str]:
    """The graph-excluded doc-id set for the computed ``in_force`` boolean.

    Duck-typed via ``getattr`` (same pattern tools_enforce uses for
    ``maintenance_state``) so a minimal test double exposing only
    ``.search``/``.health``/``.get`` keeps working: absent the method, nothing
    is graph-excluded.
    """
    fn = getattr(idx, "graph_excluded_ids", None)
    return fn(today=today) if fn is not None else set()


def kb_health_fn(
    *,
    idx: Index,
    last_git_pull_at: float | None,
    staleness_degraded_sec: int,
    last_git_push_at: float | None = None,
    pending_count: int = 0,
    push_queue_size: int = 0,
    push_queue_frozen: int = 0,
    last_index_build_status: str = "ok",
    last_index_error: str | None = None,
    last_index_error_at: float | None = None,
    last_index_conflicts: list[dict[str, object]] | None = None,
    path_locks_held: int = 0,
    path_locks: list[dict[str, object]] | None = None,
    last_git_fetch_status: str = "no_change",
    last_git_fetch_error: str | None = None,
    last_git_fetch_at: float | None = None,
    last_successful_refresh_at: float | None = None,
    remote_head_sha: str | None = None,
    live_sessions: int | None = None,
    agora_enabled: bool = False,
    latest_version: str | None = None,
    update_available: bool = False,
) -> HealthResponse:
    state = snapshot(
        idx=idx,
        last_git_pull_at=last_git_pull_at,
        staleness_degraded_sec=staleness_degraded_sec,
        last_git_push_at=last_git_push_at,
        pending_count=pending_count,
        push_queue_size=push_queue_size,
        push_queue_frozen=push_queue_frozen,
        last_index_build_status=last_index_build_status,
        last_index_error=last_index_error,
        last_index_error_at=last_index_error_at,
        last_index_conflicts=last_index_conflicts,
        last_git_fetch_status=last_git_fetch_status,
        last_git_fetch_error=last_git_fetch_error,
        last_git_fetch_at=last_git_fetch_at,
        last_successful_refresh_at=last_successful_refresh_at,
        remote_head_sha=remote_head_sha,
        live_sessions=live_sessions,
        latest_version=latest_version,
        update_available=update_available,
    )
    maintenance = getattr(idx, "maintenance_state", None)
    exempt_paths = list(maintenance.status_exempt_paths) if maintenance else []
    return HealthResponse(
        kb_commit=state.kb_commit,
        index_built_at=state.index_built_at,
        total_rules=state.total_rules,
        last_git_pull_at=state.last_git_pull_at,
        last_git_push_at=state.last_git_push_at,
        staleness_seconds=state.staleness_seconds,
        degraded=state.degraded,
        db_size_bytes=state.db_size_bytes,
        pending_count=state.pending_count,
        push_queue_size=state.push_queue_size,
        push_queue_frozen=state.push_queue_frozen,
        path_locks_held=path_locks_held,
        path_locks=list(path_locks or []),
        last_index_build_status=state.last_index_build_status,
        last_index_error=state.last_index_error,
        last_index_error_at=state.last_index_error_at,
        last_index_conflicts=list(state.last_index_conflicts),
        last_git_fetch_status=state.last_git_fetch_status,
        last_git_fetch_error=state.last_git_fetch_error,
        last_git_fetch_at=state.last_git_fetch_at,
        last_successful_refresh_at=state.last_successful_refresh_at,
        remote_head_sha=state.remote_head_sha,
        live_sessions=state.live_sessions,
        agora_enabled=agora_enabled,
        malformed_frontmatter=state.malformed_frontmatter,
        malformed_validity=state.malformed_validity,
        graph_excluded_docs=state.graph_excluded_docs,
        latest_version=state.latest_version,
        update_available=state.update_available,
        pending_actions=pending_actions_for(getattr(idx, "maintenance_state", None)),
        status_exempt=len(exempt_paths),
        status_exempt_paths=exempt_paths,
    )


def kb_outline_fn(*, idx: Index) -> OutlineResponse:
    outline = idx.outline()
    tiers = [
        TierOutline(
            name=str(t["name"]),
            categories=[
                CategoryCount(name=str(c["name"]), count=int(c["count"]))
                for c in t["categories"]  # type: ignore[attr-defined]
            ],
        )
        for t in outline
    ]
    health = idx.health()
    return OutlineResponse(tiers=tiers, source_commit=str(health["source_commit"]))


def kb_search_fn(
    *,
    idx: Index,
    query: str,
    limit: int = 20,
    tier: str | None = None,
    category: str | None = None,
    status: str | None = None,
    in_force: bool = False,
    doc_type: str | None = None,
    abstain: bool = False,
    include_expired: bool = False,
    validity_state: str | None = None,
    today: str | None = None,
    review_due_after_days: int | None = None,
    receipt: SearchDetails | None = None,
    warning_only: bool | None = None,
    snapshot_conn: sqlite3.Connection | None = None,
) -> SearchResponse:
    from data_olympus.format.validate import compute_freshness, is_in_force, today_iso
    from data_olympus.search_gate import has_signal

    # Clamp to 1..100. Clamping only the upper bound let a negative
    # ``limit`` (e.g. -1) reach SQLite as ``LIMIT -1``, which SQLite treats as
    # "no limit" and dumps the entire corpus in one request. Bound both ends.
    if limit > 100:
        limit = 100
    elif limit < 1:
        limit = 1
    today = today if today is not None else today_iso()
    search_kwargs: dict[str, object] = {
        "tier": tier,
        "category": category,
        "status": status,
        "in_force": in_force,
        "doc_type": doc_type,
        "include_expired": include_expired,
        "validity_state": validity_state,
        "today": today,
    }
    if warning_only is not None:
        search_kwargs.update(warning_only=warning_only, snapshot_conn=snapshot_conn)
    details = receipt
    if in_force and details is None:
        details = SearchDetails(collect_exclusions=True)
    abstained = abstain and not has_signal(idx, query, limit=limit, **search_kwargs)
    hits = [] if abstained else idx.search(
        query, limit=limit, details=details, **search_kwargs,  # type: ignore[arg-type]
    )
    source_commit = details.source_commit if details is not None else None
    if source_commit is None:
        source_commit = str(idx.health()["source_commit"])
    # Graph-exclusion half of the computed per-hit `in_force` (issues #109 +
    # #110 slice 2): the full predicate is status class AND validity window
    # AND not-inbox AND not-graph-excluded, matching the in_force=True SQL
    # filter exactly. Fetched ONCE per search (not per hit).
    graph_excluded = _graph_excluded_ids(idx, today) if hits and not in_force else set()
    hit_models = []
    for h in hits:
        freshness, freshness_reason = compute_freshness(
            valid_from=h.valid_from, valid_until=h.valid_until,
            recheck_by=h.recheck_by, last_verified=h.last_verified,
            today=today, review_due_after_days=review_due_after_days,
        )
        hit_models.append(SearchHitModel(
            id=h.id,
            path=h.path,
            title=h.title,
            snippet=h.snippet,
            score=h.score,
            status=h.status,
            type=h.doc_type,
            freshness=freshness or "",
            freshness_reason=freshness_reason or "",
            in_force=(
                in_force or (
                    h.id not in graph_excluded and is_in_force(
                        h.status, h.valid_from, h.valid_until, today, is_inbox=h.is_inbox,
                    )
                )
            ),
            superseded_by=list(h.superseded_by),
        ))
    return SearchResponse(
        query=query,
        hits=hit_models,
        source_commit=source_commit,
        total_returned=len(hits),
        abstained=abstained,
        abstain_reason="no_signal_match" if abstained else None,
        in_force_exclusions=(
            InForceExclusions(**Counter(details.exclusions.values()))
            if details is not None and details.collect_exclusions and not abstained
            else None
        ),
    )


_MAX_WARNING_REFS = 32


def serve_search(
    *, idx: Index, query: str, verbose: bool, require_in_force: bool,
    in_force: bool, warning_contradicts: bool = False, **kwargs: Any,
) -> dict[str, object]:
    """Apply the same mandatory search and warning policy to both transports."""
    if not require_in_force:
        resp = kb_search_fn(idx=idx, query=query, in_force=in_force, **kwargs)
        return shape_response(resp, verbose=verbose)

    from data_olympus.format.validate import today_iso

    # Apply limits independently. A warning remains discoverable even if
    # ordinary guidance abstains or outranks it. Never fall back to drafts.
    with idx.search_snapshot() as conn:
        today = today_iso()
        resp = kb_search_fn(idx=idx, query=query, in_force=True, today=today,
                            warning_only=False, snapshot_conn=conn, **kwargs)
        kwargs["abstain"] = False
        warnings = kb_search_fn(idx=idx, query=query, in_force=True, today=today,
                                warning_only=True, snapshot_conn=conn, **kwargs)
        refs = (warning_references(conn, [h.id for h in warnings.hits])
                if warning_contradicts else {})
    result = shape_response(resp, verbose=verbose)
    result["in_force_enforced"] = True
    items = []
    for warning in warnings.hits:
        item = shape_response(warning, verbose=verbose)
        if targets := refs.get(warning.id):
            item["contradicts"] = targets[:_MAX_WARNING_REFS]
            if len(targets) > _MAX_WARNING_REFS:
                item["contradicts_truncated"] = True
        items.append(item)
    result["warnings"] = items
    return result


class KbNotFoundError(Exception):
    """Raised when kb_get_fn is asked for an id that does not exist."""


def kb_get_fn(
    *, idx: Index, id: str, today: str | None = None,
    review_due_after_days: int | None = None,
    require_in_force: bool = False, current_only: bool = False,
) -> GetResponse:
    from data_olympus.format.validate import compute_freshness, is_in_force, today_iso

    today = today if today is not None else today_iso()
    doc = idx.get(id, today=today)
    if doc is None:
        raise KbNotFoundError(f"no document with id={id!r}")
    validity: dict[str, str] | None = None
    has_validity = (
        doc.valid_from or doc.valid_until or doc.last_verified
        or doc.recheck_by or doc.verification_source
    )
    if has_validity:
        validity = {
            "valid_from": doc.valid_from,
            "valid_until": doc.valid_until,
            "last_verified": doc.last_verified,
            "recheck_by": doc.recheck_by,
            "verification_source": doc.verification_source,
        }
    freshness, freshness_reason = compute_freshness(
        valid_from=doc.valid_from, valid_until=doc.valid_until,
        recheck_by=doc.recheck_by, last_verified=doc.last_verified,
        today=today, review_due_after_days=review_due_after_days,
    )
    freshness = freshness or ""
    freshness_reason = freshness_reason or ""
    # Full computed in-force predicate (issues #109 + #110 slice 2): status
    # class AND validity window AND not-inbox AND not-graph-excluded, matching
    # the in_force=True retrieval filter exactly.
    graph_excluded = _graph_excluded_ids(idx, today)
    graph_retired = doc.graph_retired if doc.graph_retired is not None else doc.id in graph_excluded
    in_force = not graph_retired and is_in_force(
        doc.status, doc.valid_from, doc.valid_until, today, is_inbox=doc.is_inbox,
    )
    if require_in_force and not in_force:
        from data_olympus.format.validate import IN_FORCE_STATUSES
        historical = not doc.is_inbox and (
            doc.status in {"deprecated", "superseded"}
            or (graph_retired and doc.status in IN_FORCE_STATUSES)
        )
        if current_only or not historical:
            raise KbNotFoundError(f"no document with id={id!r}")
    derived_from_retired, dependents_to_review = _derivation_review(
        idx, doc, today=today, graph_excluded=graph_excluded, in_force=in_force,
    )
    return GetResponse(
        id=doc.id,
        path=doc.path,
        title=doc.title,
        tier=doc.tier,
        category=doc.category,
        status=doc.status,
        type=doc.doc_type,
        tags=list(doc.tags),
        applies_when=list(doc.applies_when),
        description=doc.description,
        content_markdown=doc.content_markdown,
        last_modified=doc.last_modified,
        last_modified_source=doc.last_modified_source,
        source_commit=doc.source_commit,
        git_remote_url=doc.git_remote_url,
        validity=validity,
        freshness=freshness,
        freshness_reason=freshness_reason,
        in_force=in_force,
        superseded_by=list(doc.superseded_by),
        contradicts=list(doc.contradicts),
        contradicted_by=list(doc.contradicted_by),
        derived_from=list(getattr(doc, "derived_from", ())),
        derived_from_retired=derived_from_retired,
        dependents_to_review=dependents_to_review,
    )


def _derivation_review(
    idx: Index,
    doc: object,
    *,
    today: str,
    graph_excluded: set[str],
    in_force: bool,
) -> tuple[list[str], list[str]]:
    """``(derived_from_retired, dependents_to_review)`` for one document
    (issue #300). Reads only; never filters, demotes or writes anything.

    The retired test is :func:`format.validate.is_retired` and the in-force
    test is the same full predicate as ``in_force`` above (status class AND
    validity window AND not-inbox AND not-graph-excluded), evaluated with the
    request's ``today`` and the graph-excluded set already fetched, so the
    wall-clock logic stays in one place. Duck-typed: a test double without the
    relationship attributes or ``lifecycle_states`` surfaces nothing.
    """
    from data_olympus.format.validate import is_in_force, is_retired

    sources = list(getattr(doc, "derived_from", ()))
    dependents = list(getattr(doc, "derived_by", ()))
    retired_self = is_retired(
        getattr(doc, "status", ""), getattr(doc, "valid_until", ""), today,
        graph_excluded=getattr(doc, "id", "") in graph_excluded,
    )
    wanted = (sources if in_force else []) + (dependents if retired_self else [])
    states_fn = getattr(idx, "lifecycle_states", None)
    if not wanted or states_fn is None:
        return [], []
    states = states_fn(sorted(set(wanted)))
    retired_sources = sorted({
        s for s in sources if in_force and s in states and is_retired(
            states[s].status, states[s].valid_until, today,
            graph_excluded=s in graph_excluded,
        )
    })
    to_review = sorted({
        d for d in dependents if retired_self and d in states
        and d not in graph_excluded and is_in_force(
            states[d].status, states[d].valid_from, states[d].valid_until, today,
            is_inbox=states[d].is_inbox,
        )
    })
    return retired_sources, to_review


def kb_list_fn(*, idx: Index, tier: str, category: str | None = None) -> ListResponse:
    entries = idx.list(tier=tier, category=category)
    list_entries = [ListEntry(id=e["id"], title=e["title"], path=e["path"]) for e in entries]
    health = idx.health()
    return ListResponse(
        tier=tier,
        category=category,
        entries=list_entries,
        source_commit=str(health["source_commit"]),
        total=len(list_entries),
    )
