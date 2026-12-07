"""4 MCP write tool functions."""
from __future__ import annotations

import contextlib
import datetime
import logging
import os
import re
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from data_olympus.audit_trailers import build_commit_message
from data_olympus.auth import (
    PathBlocklist,
    is_writable_path,
    normalize_target_path,
    path_rejection_reason,
    safe_join_under_root,
)
from data_olympus.capture import project_capture, reattach_capture, validate_capture
from data_olympus.format.frontmatter import parse_frontmatter
from data_olympus.governed_lane import (
    GovernedLaneVerdict,
    evaluate_governed_lane,
    governed_lane_protection_enabled,
)
from data_olympus.models import (
    CaptureEnvelope,
    ContestDetail,
    PendingDetailResponse,
    PendingEntry,
    PendingListResponse,
    ProposeResponse,
    ResolvePendingResponse,
)
from data_olympus.pending import (
    PathLockBusyError,
    PendingNotFoundError,
    PendingQueue,
    PendingQueueFullError,
    _render_safe,
)
from data_olympus.write_gate import (
    SNAPSHOT_DEPENDENT_CODES,
    SecretMatch,
    WriteSerializer,
    check_cas,
    reset_worktree,
    scan_postimage_for_secrets,
    validate_postimage,
)
from data_olympus.writing_rules import WritingRulesPolicy, added_line_findings

if TYPE_CHECKING:
    from data_olympus.audit_log import AuditLog
    from data_olympus.index import Index
    from data_olympus.push_queue import PushQueue
    from data_olympus.rate_limit import SlidingWindowLimiter
    from data_olympus.worktrees import WorktreeRegistry


# A shared write serializer used when a caller does not supply one. The
# production server constructs a single instance and threads it into every write
# call so they share one lock; tests that call the write functions directly get
# this module-level default (each call still serializes correctly within a
# process). Threading one explicit instance from the server is what makes the
# guarantee hold across REST + MCP surfaces.
_DEFAULT_SERIALIZER = WriteSerializer()

_log = logging.getLogger("data_olympus.tools_write")

# Placeholder used wherever a caller-supplied target_path matched a secret
# pattern (issue #71, codex round-3 Blocker 2): the path is echoed in
# responses, audit events, commit subjects/trailers, and would be committed
# as a git path, so a credential-shaped FILENAME is itself a leak and must
# never be repeated back anywhere once flagged.
_REDACTED_PATH = "[target_path redacted: matched a secret pattern]"


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", text.lower()).strip("-")
    return s[:50] or "memory"


def _memory_uniquifier(source_session: str, text: str) -> str:
    """Short deterministic suffix so two same-day, same-slug memories do not
    collide on ``<date>-<slug>.md`` and silently overwrite (scope item 6).

    Derived from the session id + body so the same logical memory maps to the
    same filename (idempotent re-proposal) while a different memory gets a
    different name. 6 hex chars is enough entropy for the per-day, per-slug
    bucket and keeps the filename readable."""
    import hashlib
    h = hashlib.sha256(f"{source_session}\0{text}".encode())
    return h.hexdigest()[:6]


def _memory_inbox_prefix() -> str:
    """Directory prefix new memory proposals are written under.

    Defaults to the generic ``memory/inbox/``; a deployment with a different
    layout overrides it via KB_MEMORY_INBOX_PREFIX (a trailing slash is
    normalized in). Delegates to format.validate.memory_inbox_prefix, the
    single source shared with index.py's memory-inbox in-force floor (issue
    #109) -- this wrapper is kept only so existing callers/tests importing
    ``tools_write._memory_inbox_prefix`` are unaffected.
    """
    from data_olympus.format.validate import memory_inbox_prefix
    return memory_inbox_prefix()


# ``evidence`` validation (issue #109): optional supporting-context list on
# kb_propose_memory / kb_propose_edit. Fixed limits (not config-driven, unlike
# max_text_bytes/max_postimage_bytes): a small, cheap-to-review list of short
# strings, not a payload-sizing concern.
_MAX_EVIDENCE_ITEMS = 10
_MAX_EVIDENCE_ITEM_CHARS = 500


def _is_json_renderable(value: str) -> bool:
    """Whether ``value`` survives the response encoder.

    The propose path persists with ``ensure_ascii=True`` (see
    ``durable.atomic_write_json``), which escapes anything, but the REST layer
    renders with ``ensure_ascii=False`` and then encodes strictly as UTF-8. A
    string holding an unpaired surrogate therefore stores fine and only fails
    much later, on a read by an unrelated caller. Test ENCODABILITY rather than
    the surrogate code-point range, so a correctly-paired astral character
    (stored by Python as one code point) is untouched.
    """
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


_UNENCODABLE_NOTE = "[reason omitted: not encodable as UTF-8]"


def _reject_unencodable_text(**fields: object) -> str | None:
    """Rejection reason if a field is a string the encoder cannot render.

    Lenient about TYPE: a non-string is somebody else's error to report, with
    the status that fits it. Use this for a field that already has its own
    type validator, so this one does not steal its rejection status.
    """
    for name, value in fields.items():
        if isinstance(value, str) and not _is_json_renderable(value):
            return f"{name} is not encodable as UTF-8"
    return None


def _reject_unencodable_identity(**fields: object) -> str | None:
    """Rejection reason if any IDENTITY or ROUTING field cannot be encoded.

    These are rejected outright rather than replaced, unlike ``reason``,
    because they are not advisory: they name the principal, the session and
    the target, they are hashed into the audit chain, and they are echoed in
    error responses. An unencodable one is not a cosmetic problem.

    It silently SUPPRESSED THE AUDIT EVENT. ``_emit_audit`` wraps the append
    in ``contextlib.suppress(Exception)`` so that audit trouble never fails a
    write, and ``AuditLog._canonical`` serializes with ``ensure_ascii=False``
    before ``_digest`` encodes strictly. An unpaired surrogate in
    ``agent_identity`` therefore raised inside the suppressed block: the write
    proceeded and no audit record was written for it. Rejecting here, BEFORE
    the first side effect and before any audit emission, closes that.

    The message names the field but never echoes its value.
    """
    for name, value in fields.items():
        if value is None:
            continue
        if not isinstance(value, str):
            # A non-string is not merely the wrong type here, it is a BYPASS:
            # the REST routes check presence rather than type, so a nested
            # object such as {"nested": "\ud800"} would skip an isinstance-
            # guarded encodability check entirely and still reach the audit
            # digest, which is the sink that fails silently.
            return f"{name} must be a string"
        if not _is_json_renderable(value):
            return f"{name} is not encodable as UTF-8"
    return None


def _safe_advisory_text(value: str) -> str:
    """Replace advisory text that the response encoder cannot render.

    Mirrors the existing secret-scan treatment of ``reason`` rather than
    inventing a second policy for the same field: advisory metadata is not
    committed content, so it is REPLACED and the operation proceeds, instead
    of failing a write whose actual payload is fine. Replacement is wholesale,
    so no caller-controlled fragment is carried forward.

    """
    return value if _is_json_renderable(value) else _UNENCODABLE_NOTE


def _validate_evidence(evidence: object) -> str | None:
    """Return a rejection reason string if ``evidence`` is invalid, else None.

    Rejects (rather than truncating/coercing) so a caller sees exactly why its
    proposal did not go through, instead of a silently-shortened evidence list.

    The OUTER type is checked first (codex review blocker): the REST routes
    pass ``body.get("evidence", ...)`` straight through, and a JSON string is
    itself iterable (every char a 1-char str), so without this check a short
    string would silently pass the per-item validation below as a "list" of
    characters. MCP is schema-validated upstream, but this function is the
    single authoritative gate for every surface.
    """
    if not isinstance(evidence, list):
        return (
            f"evidence must be a list of strings "
            f"(got {type(evidence).__name__})"
        )
    if len(evidence) > _MAX_EVIDENCE_ITEMS:
        return (
            f"evidence exceeds max {_MAX_EVIDENCE_ITEMS} items "
            f"(got {len(evidence)})"
        )
    for item in evidence:
        if not isinstance(item, str):
            return "evidence items must be strings"
        if not _is_json_renderable(item):
            # Rejected rather than replaced, unlike ``reason``: this validator's
            # contract is to reject and tell the caller exactly what was wrong.
            # The message deliberately carries no fragment of the bad item, or
            # the error response becomes the next poisoned payload.
            return "evidence items must be encodable as UTF-8"
        if len(item) > _MAX_EVIDENCE_ITEM_CHARS:
            return (
                f"evidence item exceeds max {_MAX_EVIDENCE_ITEM_CHARS} chars "
                f"(got {len(item)})"
            )
    return None


# issue #263: CAS compares ``base_blob_sha`` with the git blob id of the current
# file (SHA-1, 40 lowercase hex) and ``target_file_hash`` with its sha256 (64
# lowercase hex), literally. A value in any other form, most often a blob id in
# the file-hash field, parks a proposal that can never be approved. Reject it
# up front instead. Absent (None or "") keeps meaning "no marker".
_BLOB_SHA_RE = re.compile(r"[0-9a-f]{40}")
_FILE_HASH_RE = re.compile(r"[0-9a-f]{64}")
# ``base_commit`` names the commit the caller read the target from: a full or
# abbreviated commit id (SHA-1 or SHA-256 object format), or the advisory
# ``HEAD``. Refs and revision expressions are not accepted.
_BASE_COMMIT_RE = re.compile(r"[0-9a-f]{7,64}")


def _validate_base_markers(
    base_blob_sha: object, target_file_hash: object, *, base_commit: object = None,
) -> str | None:
    """Return a rejection reason naming the malformed field, else None.

    The reason never includes the submitted value. A rejected marker is
    therefore never stored: this runs before the pending enqueue and before
    the compare-and-swap check, whose reasons quote ``base_commit``."""
    base_commit_ok = (
        base_commit is None or base_commit == ""
        or (isinstance(base_commit, str) and (
            base_commit in ("HEAD", "head") or _BASE_COMMIT_RE.fullmatch(base_commit)))
    )
    if not base_commit_ok:
        return ("base_commit must be HEAD or a commit id: 7 to 64 lowercase "
                "hex characters")
    checks = (
        ("base_blob_sha", base_blob_sha, _BLOB_SHA_RE,
         "the file's git blob id: 40 lowercase hex characters"),
        ("target_file_hash", target_file_hash, _FILE_HASH_RE,
         "the sha256 of the file's current bytes: 64 lowercase hex characters"),
    )
    for field, value, pattern, expected in checks:
        if value is None or value == "":
            continue
        if not isinstance(value, str) or not pattern.fullmatch(value):
            return f"{field} must be {expected}"
    return None


def _redact_evidence(evidence: list[str]) -> list[str]:
    """Scan each evidence item for a secret pattern, replacing a flagged item
    with a redacted placeholder (pattern name only) before it is persisted to
    pending meta or echoed in an audit event -- the same treatment `tags`
    already gets in kb_propose_memory_fn. For a memory proposal the RAW
    evidence still reaches the committed/reviewed postimage via `_render_memory`
    (needed for operator review, same rationale as tags in the body); only this
    separate meta/audit copy is redacted."""
    out: list[str] = []
    for item in evidence:
        scan = scan_postimage_for_secrets(postimage=str(item))
        if scan.match is not None:
            out.append(
                f"[evidence redacted: secret pattern '{scan.match.pattern_name}' "
                f"detected]"
            )
        else:
            out.append(str(item))
    return out


_MAX_CONTRADICTS_ITEMS = 10
_MAX_CONTRADICTS_ITEM_CHARS = 200
_MAX_CONTEST_REASON_CHARS = 500


def _validate_contest(contest: object) -> tuple[dict[str, Any] | None, ProposeResponse | None]:
    """Stage 1: Pre-Rate-Limiter In-Memory Contest Validation (issue #241, PR 1).

    Enforces error precedence:
    Secret Check > Shape > Bounds/Types.
    Never echoes submitted values.
    """
    if contest is None:
        return None, None
    if not isinstance(contest, Mapping):
        return None, ProposeResponse(
            status="rejected_invalid_contest",
            reason="contest must be an object",
        )

    raw_contradicts = contest.get("contradicts")
    raw_reason = contest.get("reason")

    # Secret scanning runs FIRST, before structural validation, so a credential
    # sent in the wrong field is reported as a secret rather than as a shape
    # error that echoes nothing about why. It covers the two fields this
    # function accepts, in the shapes it accepts them: `contradicts` items when
    # it is a list of strings, and `reason` when it is a string. A string under
    # an UNKNOWN key, or a scalar `contradicts`, is not scanned -- it is
    # rejected below without being echoed, persisted or logged, so nothing
    # reaches a downstream surface either way.
    if isinstance(raw_contradicts, list):
        for item in raw_contradicts:
            if isinstance(item, str):
                s_res = scan_postimage_for_secrets(postimage=item)
                if not s_res.ok:
                    assert s_res.match is not None
                    return None, ProposeResponse(
                        status="rejected_secret_detected",
                        reason=f"secret pattern '{s_res.match.pattern_name}' detected in contest",
                        matching_pattern=s_res.match.pattern_name,
                    )
    if isinstance(raw_reason, str):
        s_res = scan_postimage_for_secrets(postimage=raw_reason)
        if not s_res.ok:
            assert s_res.match is not None
            return None, ProposeResponse(
                status="rejected_secret_detected",
                reason=f"secret pattern '{s_res.match.pattern_name}' detected in contest",
                matching_pattern=s_res.match.pattern_name,
            )

    valid_keys = {"contradicts", "reason"}
    extra_keys = set(contest.keys()) - valid_keys
    if extra_keys:
        return None, ProposeResponse(
            status="rejected_invalid_contest",
            reason="unexpected key in contest",
        )

    if "contradicts" not in contest:
        return None, ProposeResponse(
            status="rejected_invalid_contest",
            reason="missing required field 'contradicts' in contest",
        )

    if not isinstance(raw_contradicts, list):
        return None, ProposeResponse(
            status="rejected_invalid_contest",
            reason="contest.contradicts must be a list",
        )

    if not (1 <= len(raw_contradicts) <= _MAX_CONTRADICTS_ITEMS):
        return None, ProposeResponse(
            status="rejected_invalid_contest",
            reason=f"contest.contradicts must contain between 1 and {_MAX_CONTRADICTS_ITEMS} items",
        )

    clean_contradicts: list[str] = []
    for item in raw_contradicts:
        if not isinstance(item, str):
            return None, ProposeResponse(
                status="rejected_invalid_contest",
                reason="contest.contradicts items must be strings",
            )
        if not (1 <= len(item) <= _MAX_CONTRADICTS_ITEM_CHARS) or not item.strip():
            return None, ProposeResponse(
                status="rejected_invalid_contest",
                reason=(
                    f"contest.contradicts items must be non-empty strings of "
                    f"at most {_MAX_CONTRADICTS_ITEM_CHARS} characters"
                ),
            )
        if not _is_json_renderable(item):
            # Same policy as evidence: reject, and never echo the value.
            return None, ProposeResponse(
                status="rejected_invalid_contest",
                reason="contest.contradicts items must be encodable as UTF-8",
            )
        clean_contradicts.append(item)

    if len(set(clean_contradicts)) != len(clean_contradicts):
        return None, ProposeResponse(
            status="rejected_invalid_contest",
            reason="contest.contradicts contains duplicate items",
        )

    clean_reason: str | None = None
    if raw_reason is not None:
        if not isinstance(raw_reason, str):
            return None, ProposeResponse(
                status="rejected_invalid_contest",
                reason="contest.reason must be a string",
            )
        if len(raw_reason) > _MAX_CONTEST_REASON_CHARS:
            return None, ProposeResponse(
                status="rejected_invalid_contest",
                reason=f"contest.reason exceeds {_MAX_CONTEST_REASON_CHARS} characters",
            )
        if not raw_reason.strip():
            return None, ProposeResponse(
                status="rejected_invalid_contest",
                reason="contest.reason cannot be empty or whitespace-only",
            )
        if not _is_json_renderable(raw_reason):
            return None, ProposeResponse(
                status="rejected_invalid_contest",
                reason="contest.reason must be encodable as UTF-8",
            )
        clean_reason = raw_reason

    return {
        "contradicts": clean_contradicts,
        "reason": clean_reason,
    }, None


def _check_contest_index(
    contradicts: list[str], target_path: str, idx: Index | None,
) -> ProposeResponse | None:
    """Stage 2: Post-Rate-Limiter Index Check (issue #241, PR 1).

    Ensures contradicted IDs exist in the index, target document does not
    contradict itself, and verifies index accessibility.
    """
    if idx is None:
        return ProposeResponse(
            status="rejected_contest_index_unavailable",
            reason="contest index resolution unavailable",
        )
    try:
        id_path_map = idx.id_to_path_map()
    except Exception:
        return ProposeResponse(
            status="rejected_contest_index_unavailable",
            reason="contest index resolution unavailable",
        )

    for cid in contradicts:
        if cid not in id_path_map:
            return ProposeResponse(
                status="rejected_invalid_contest",
                reason="contradicted document not found in index",
            )
        if id_path_map[cid] == target_path:
            return ProposeResponse(
                status="rejected_invalid_contest",
                reason="target document cannot contradict itself",
            )
    return None


def _classify(target_path: str) -> tuple[str, str]:
    """Reuse index.py's path classification."""
    from data_olympus.index import _classify_by_path
    return _classify_by_path(target_path)


def _committed_blob(worktree_path: str, sha: str, target_path: str) -> str | None:
    """The blob id git recorded for ``target_path`` in commit ``sha``, or None.

    Read from the commit itself (not recomputed from the postimage), so the audit
    event carries what git actually committed (issue #516).
    """
    try:
        return subprocess.check_output(
            ["git", "-C", worktree_path, "rev-parse", f"{sha}:{target_path}"],
            text=True, timeout=30, stderr=subprocess.DEVNULL,
        ).strip() or None
    except Exception:  # noqa: BLE001 - never fail a commit that already happened
        # The audit event then records ``blob_sha: null`` and verify reports it.
        # No path or exception text: both can carry credential-shaped input.
        _log.warning("could not read blob sha for commit %s", sha[:12])
        return None


def _emit_audit(
    audit_log: AuditLog | None,
    *,
    event_type: str,
    status: str,
    agent_identity: str | None = None,
    source_session: str | None = None,
    target_path: str | None = None,
    target_tier: str | None = None,
    confidence: float | None = None,
    pending_id: str | None = None,
    commit_sha: str | None = None,
    blob_sha: str | None = None,
    reason: str | None = None,
    remote_addr: str | None = None,
    matching_pattern: str | None = None,
    secret_scan_override: bool | None = None,
    evidence: list[str] | None = None,
    demotion_reason: str | None = None,
    injection_suspect: bool | None = None,
    writing_rules: str | None = None,
    capture: dict[str, str] | None = None,
    principal: str | None = None,
) -> None:
    if audit_log is None:
        return
    # Capture provenance (issue #141) is added only when present, so an event
    # without an envelope keeps exactly the shape it had before.
    extra: dict[str, Any] = {} if capture is None else {"capture": capture}
    # The authenticated principal is the trusted attribution; ``agent_identity``
    # is the caller's own claim and is recorded as a label only (issue #517).
    if principal:
        extra["principal"] = principal
    # Audit emission is best-effort: it never fails the write, but a failure is
    # counted (kb_health ``audit_append_failures``) so it is not silent (#516).
    audit_log.append_best_effort({
        "ts": time.time(),
        "event_type": event_type,
        "status": status,
        "agent_identity": agent_identity,
        "source_session": source_session,
        "target_path": target_path,
        "target_tier": target_tier,
        "confidence": confidence,
        "pending_id": pending_id,
        "commit_sha": commit_sha,
        # A committed write always records the key; null marks a failed lookup.
        **({"blob_sha": blob_sha or None}
           if blob_sha or (status == "committed" and commit_sha) else {}),
        "reason": reason,
        "remote_addr": remote_addr,
        "matching_pattern": matching_pattern,
        "secret_scan_override": secret_scan_override,
        "evidence": evidence,
        "demotion_reason": demotion_reason,
        "injection_suspect": injection_suspect,
        "writing_rules": writing_rules,
        **extra,
    })


def _rule_audit(findings: list[str] | None, outcome: str) -> str | None:
    """Audit form of writing-rule findings: rule names and line numbers only.
    Excerpts stay out of the audit log, so it never accumulates rejected prose
    (issue #283)."""
    if not findings:
        return None
    marks = []
    for f in findings:
        m = re.match(r"(?:[^:]+: )?line (\d+): ([^:\s]+):", f)
        marks.append(f"{m.group(2)}@{m.group(1)}" if m else "check-failed")
    return f"{outcome}:" + ",".join(marks)


def _governed_lane_check(
    *,
    postimage: str,
    target_path: str,
    idx: Index | None,
    check_governed_target: bool,
    confidence: float,
    confidence_threshold: float,
    can_auto_commit: bool,
) -> GovernedLaneVerdict:
    """Evaluate the governed-lane rules (issue #112) for one candidate write,
    applying the secret-scan-precedence ordering rule.

    Returns a verdict with ``demotion_reason=None`` when
    ``KB_GOVERNED_LANE_PROTECTION=off``, so callers can unconditionally branch
    on ``verdict.demoted`` without their own feature-flag check (this
    restores the pre-#112 behavior exactly, per the issue's rollout
    contract).

    Ordering rule: when this proposal would otherwise auto-commit (high
    confidence AND authorized) and the postimage or target_path itself
    matches a secret pattern, OR the postimage otherwise fails the issue #4
    content-validation gate (malformed frontmatter, an invalid enum value, or
    a forged/duplicate id), any demotion verdict is CANCELLED so the existing
    high-confidence branch reaches ``_commit_in_worktree``'s own gates and
    rejects outright instead of silently parking bad content as pending: a
    HARD rejection always takes precedence over a SOFT demotion. A
    low-confidence proposal is unaffected (its secret/validation decision is
    already deferred to operator resolve time, unchanged by this feature).

    The cancel decision must be a SOUND prediction of the commit path's own
    gates -- cancelling on a pre-check failure the commit path will NOT
    reproduce would turn the cancel into a demotion bypass (the write would
    sail through ``_commit_in_worktree`` and commit). Secret-scan results
    are deterministic (same pure function, same inputs) and the
    frontmatter/enum/duplicate-id validation errors are stable between this
    pre-check and the commit path (the commit path's extra worktree scan
    only ever finds MORE collisions, never fewer). The one exception is the
    issue #114 ``missing_status`` code: its new-vs-existing classification
    consults the index/worktree, and this pre-check runs WITHOUT the
    worktree (``worktree_path=None``), so with a missing/unhealthy index an
    EXISTING doc can be misclassified as new here while the commit path
    (which sees the worktree) passes it. ``missing_status`` is therefore
    excluded from the cancel decision: when in doubt the demotion STANDS
    (fail closed), and a genuinely status-less NEW document parked this way
    is still rejected by the full gate at operator resolve time.
    """
    if not governed_lane_protection_enabled():
        return GovernedLaneVerdict(demotion_reason=None)
    verdict = evaluate_governed_lane(
        postimage=postimage, target_path=target_path, idx=idx,
        check_governed_target=check_governed_target,
    )
    would_auto_commit = confidence >= confidence_threshold and can_auto_commit
    if verdict.demoted and would_auto_commit:
        vr = validate_postimage(
            target_path=target_path, postimage=postimage, idx=idx,
        )
        # Snapshot-dependent codes (missing_status and the issue #259
        # supersession codes) can only be decided against the committed tree,
        # which this index-only prediction does not read.
        validation_would_reject = (not vr.ok) and any(
            e.get("code") not in SNAPSHOT_DEPENDENT_CODES for e in vr.errors
        )
        secret_flagged = (
            not scan_postimage_for_secrets(postimage=target_path).ok
            or not scan_postimage_for_secrets(postimage=postimage).ok
        )
        if secret_flagged or validation_would_reject:
            return GovernedLaneVerdict(
                demotion_reason=None, injection_matches=verdict.injection_matches,
            )
    return verdict


class _WriteRejected(Exception):
    """Internal control-flow signal: a gate (symlink / CAS / validation) rejected
    the write inside the locked critical section. Carries the ProposeResponse to
    return. Never escapes the module."""

    def __init__(self, response: ProposeResponse) -> None:
        self.response = response
        super().__init__(response.status)


def _read_preimage(full_path: str) -> str:
    """The target's current text, or "" for a new file. An existing target that
    is not valid UTF-8 raises, so it can never pass as an empty preimage that
    would treat the whole postimage as added (issue #283)."""
    if not os.path.isfile(full_path):
        return ""
    with open(full_path, encoding="utf-8") as f:
        return f.read()


def _writing_rule_gate(
    *,
    policy: WritingRulesPolicy | None,
    target_path: str,
    full_path: str,
    postimage: str,
) -> list[str]:
    """Apply the writing rules to the lines ``postimage`` adds (issue #283).

    Returns the rendered findings to report alongside a ``warn``-mode commit
    (empty when clean, off, unconfigured or excluded). In ``enforce`` mode a
    finding raises :class:`_WriteRejected` with ``rejected_writing_rule``.

    The gate itself failing is never suppressed: an exception (an undecodable
    target, a regex pathology, anything else) rejects in ``enforce`` and is
    reported as a warning in ``warn``, so a broken gate cannot become a silently
    absent one.
    """
    if policy is None or policy.mode == "off" or policy.excludes(target_path):
        return []
    try:
        findings = [f.render() for f in added_line_findings(
            preimage=_read_preimage(full_path), postimage=postimage)]
    except Exception as exc:  # noqa: BLE001 - classified by mode below, never dropped
        reason = f"writing-rule check failed: {type(exc).__name__}: {exc}"
        if policy.mode == "enforce":
            raise _WriteRejected(ProposeResponse(
                status="rejected_writing_rule", target_path=target_path,
                reason=reason)) from exc
        # The log names neither the path nor the exception text: both can carry
        # caller content (a decode error quotes bytes). The audit event records
        # the path and the response carries the reason.
        _log.warning("writing-rule check failed (%s); committing in warn mode",
                     type(exc).__name__)
        return [reason]
    if not findings:
        return []
    if policy.mode == "enforce":
        raise _WriteRejected(ProposeResponse(
            status="rejected_writing_rule", target_path=target_path,
            reason=(f"{len(findings)} writing-rule finding(s) on added lines; "
                    "rewrite them, or end a genuine quotation with "
                    "<!-- prose-lint: allow -->"),
            writing_rule_findings=findings))
    _log.warning("writing-rule findings committed in warn mode: %d", len(findings))
    return findings


class _WriteDemoted(Exception):
    """Internal control-flow signal (issue #112, codex round-2 blocker): the
    in-worktree governed-target backstop found the edit's target IN FORCE on
    the refreshed commit base, so the write must be DEMOTED to pending
    instead of committed. Raised only from :func:`_commit_in_worktree` when
    ``governed_target_check=True`` (the propose-edit auto-commit path);
    :func:`kb_propose_edit_fn` catches it and parks the proposal. Never
    escapes the module. Deliberately raised AFTER the hard gates (secret
    scan, content validation), preserving the reject-before-demote ordering
    authoritatively rather than by prediction."""

    def __init__(self, demotion_reason: str) -> None:
        self.demotion_reason = demotion_reason
        super().__init__(demotion_reason)


def _commit_in_worktree(
    *,
    worktrees: WorktreeRegistry,
    push_queue: PushQueue,
    pending: PendingQueue,
    serializer: WriteSerializer,
    idx: Index | None,
    source_session: str,
    agent_identity: str,
    target_path: str,
    postimage: str,
    proposal_type: Literal["memory", "edit"],
    subject: str,
    target_tier: str,
    confidence: float,
    operator_confirmed: bool,
    base_commit: str | None = None,
    base_blob_sha: str | None = None,
    target_file_hash: str | None = None,
    push_meta: dict[str, Any] | None = None,
    lock_owner: str | None = None,
    hold_path_lock: bool = False,
    secret_scan_override: bool = False,
    governed_target_check: bool = False,
    claim_recorder: _ClaimRecorder | None = None,
    writing_rules: WritingRulesPolicy | None = None,
    writing_rule_sink: list[str] | None = None,
    principal: str = "",
) -> tuple[str, str, SecretMatch | None, str | None]:
    """Serialized write -> git add -> commit -> enqueue critical section.

    Shared by the auto-commit (propose) path and the operator-resolve path so both
    honor identical integrity gates (scope items 1, 3, 4, 8, and the issue #71
    secret-scanning gate). Returns ``(commit_sha, push_state, secret_override, blob_sha)``
    where push_state is ``"queued"`` or ``"enqueue_failed_recovery_pending"``
    (see _enqueue_after_commit), and ``secret_override`` is the
    :class:`~data_olympus.write_gate.SecretMatch` the scanner found IF
    ``secret_scan_override`` was True and a pattern actually matched (else
    ``None``) -- so the resolve caller can audit that an override was
    exercised, without this shared helper needing to know about audit at all.
    Raises :class:`_WriteRejected` (carrying the ProposeResponse) when a gate
    rejects, or :class:`PathLockBusyError` when the per-path advisory lock is
    held.

    ``secret_scan_override`` is ONLY ever passed True by the operator
    resolve path (:func:`kb_resolve_pending_fn`). Neither
    :func:`kb_propose_memory_fn` nor :func:`kb_propose_edit_fn` expose a
    parameter that can reach it, so an agent can never self-authorize past a
    flagged auto-commit -- only a human resolving a pending entry can.

    ``hold_path_lock`` (resolve path): when True the caller ALREADY holds the
    per-path advisory lock (the one acquired at ``enqueue`` time and kept through
    ``claim_for_resolve``), so this does not re-acquire it. Re-acquiring the same
    file-based lock would self-deadlock / raise PathLockBusyError (Codex round-2
    Blocker B). When False (the propose path) the lock is acquired here.

    ``governed_target_check`` (issue #112, codex round-2 blocker): passed True
    ONLY by :func:`kb_propose_edit_fn`'s auto-commit path when governed-lane
    protection is enabled. After every hard gate passes, the target's
    CURRENT content on the refreshed base is checked with
    ``governed_lane.is_base_content_in_force``; an in-force target raises
    :class:`_WriteDemoted` so the caller parks the proposal as pending. This
    closes the index-lag window the index-based tool-layer check cannot see
    (a doc pushed as in-force but not yet re-indexed), because it judges the
    SAME bytes the commit would sit on. Never set by the resolve path
    (operator resolve IS the promotion), the memory path (a brand-new inbox
    file), or bootstrap (absent/partial workspaces only).

    Order of operations, all under the process-wide write lock AND the per-path
    advisory lock (shared with the pending queue):

    1. Refresh the worktree base onto the upstream trunk (so CAS compares against, and the
       commit sits on, current content).
    2. Build the commit message FIRST (trailer validation can raise; doing it
       before any disk side effect means a late rejection leaves nothing staged --
       scope item 8).
    3. Symlink-escape containment on the join.
    4. CAS: if the caller supplied a base marker and the refreshed target content
       differs, reject rejected_stale_base without committing (item 3).
    5. Content-validation gate on the postimage (item 4).
    6. Write + git add + commit + enqueue. On ANY failure after the add, hard-reset
       the worktree so no staged leftovers are swept into the next commit (item 8).
    """
    with serializer:
        owner = lock_owner or f"auto-commit:{source_session}"
        path_lock_ctx = (
            contextlib.nullcontext() if hold_path_lock
            else pending.path_lock(target_path, owner=owner)
        )
        with path_lock_ctx:
            wt = worktrees.get_or_create(
                source_session=source_session, agent_identity=agent_identity
            )
            # 1. Refresh the session branch base onto the upstream trunk so CAS compares
            # against, and the commit sits on, current content.
            #
            # A refresh failure (network down, or a rebase conflict) is handled by
            # whether the caller opted into CAS: when an ENFORCEABLE base marker was
            # supplied, we CANNOT verify it against a stale base, so a failed
            # refresh must reject rejected_stale_base rather than commit a possibly
            # stale write against an unrefreshed tree (Codex round-5: the push
            # path's rebase recovery is NOT equivalent, since a compatible rebase
            # would still publish the stale write). When no marker was supplied CAS
            # is a no-op, so a refresh failure stays non-fatal and the commit sits
            # on the unrefreshed base (the push path's non-FF recovery publishes).
            from data_olympus.write_gate import _is_enforceable_base_commit
            cas_enforceable = bool(base_blob_sha) or bool(target_file_hash) or \
                _is_enforceable_base_commit(base_commit)
            refresh_ok = True
            try:
                worktrees.git.refresh_base(wt.path)
            except Exception as exc:  # noqa: BLE001 - classified by cas_enforceable
                refresh_ok = False
                refresh_err = str(exc)
            if cas_enforceable and not refresh_ok:
                raise _WriteRejected(ProposeResponse(
                    status="rejected_stale_base", target_path=target_path,
                    reason=(f"base could not be refreshed onto "
                            f"{worktrees.git.upstream}, so the "
                            f"supplied base marker cannot be verified: "
                            f"{refresh_err}")))

            # 2. Build the commit message BEFORE any disk write (item 8).
            msg = build_commit_message(
                subject=subject,
                source_session=source_session,
                agent_identity=agent_identity,
                confidence_original=confidence,
                operator_confirmed=operator_confirmed,
                proposal_type=proposal_type,
                target_tier=target_tier,
                target_path=target_path,
                pending_id=(
                    claim_recorder.pending_id if claim_recorder else None
                ),
                principal=principal or None,
            )

            # 3. Symlink-escape containment.
            full_path = safe_join_under_root(wt.path, target_path)
            if full_path is None:
                raise _WriteRejected(ProposeResponse(
                    status="rejected_symlink_escape", target_path=target_path))

            # 4. CAS against the refreshed base (item 3).
            cas = check_cas(
                worktree_path=wt.path, target_path=target_path,
                base_commit=base_commit, base_blob_sha=base_blob_sha,
                target_file_hash=target_file_hash,
            )
            if not cas.ok:
                raise _WriteRejected(ProposeResponse(
                    status="rejected_stale_base", target_path=target_path,
                    reason=cas.reason))

            # 5. Secret-scanning gate (issue #71): reject a postimage carrying
            # credential-shaped content BEFORE it is committed. Only the
            # pattern name + an approximate line number are ever surfaced (see
            # write_gate.scan_postimage_for_secrets); the matched value itself
            # never reaches the response, a log line, or (below) the audit
            # event. ``secret_scan_override`` lets the operator resolve path
            # consciously commit anyway; it is never available here from the
            # auto-commit paths (see the docstring above).
            #
            # This gate runs BEFORE content-validation (step 5a below) on
            # purpose: ``validate_postimage`` echoes the offending value
            # verbatim in an ``invalid_enum`` rejection message (e.g. a
            # postimage with ``status: AKIA...`` in the frontmatter), so if a
            # postimage is BOTH malformed AND carries a credential-shaped
            # value, checking validation first would leak the secret through
            # that message. Scanning first means such a postimage is always
            # rejected as the redacted ``rejected_secret_detected``, never as
            # ``rejected_invalid_document``.
            secret_override: SecretMatch | None = None
            # 5-pre. Defense-in-depth path scan (codex round-3 Blocker 2):
            # the propose paths already reject a credential-shaped
            # target_path before it reaches here, but the RESOLVE path
            # commits pending entries that may predate that check (or were
            # demoted from a push conflict), and the path lands in the commit
            # subject, trailers, and the git tree. The rejection deliberately
            # does NOT echo the path. The operator resolve override applies
            # here exactly as it does to a flagged postimage.
            path_scan = scan_postimage_for_secrets(postimage=target_path)
            if not path_scan.ok:
                assert path_scan.match is not None
                if secret_scan_override:
                    secret_override = path_scan.match
                else:
                    raise _WriteRejected(ProposeResponse(
                        status="rejected_secret_detected",
                        reason=(
                            f"secret pattern '{path_scan.match.pattern_name}' "
                            f"detected in target_path"
                        ),
                        matching_pattern=path_scan.match.pattern_name,
                    ))
            secret_result = scan_postimage_for_secrets(postimage=postimage)
            if not secret_result.ok:
                assert secret_result.match is not None
                if secret_scan_override:
                    secret_override = secret_override or secret_result.match
                else:
                    raise _WriteRejected(ProposeResponse(
                        status="rejected_secret_detected", target_path=target_path,
                        reason=(
                            f"secret pattern '{secret_result.match.pattern_name}' "
                            f"detected near line {secret_result.match.line}"
                        ),
                        matching_pattern=secret_result.match.pattern_name,
                    ))

            # 5-post. Writing rules on the lines this write ADDS (issue #283).
            # After the secret scan, because a writing-rule rejection echoes the
            # offending lines and a postimage that also carries a credential
            # must still be rejected as the redacted rejected_secret_detected;
            # before content validation, so the rejection names the rule rather
            # than a schema complaint. The preimage is the target on the
            # refreshed base, read here rather than borrowed from the governed
            # backstop below, which not every caller runs. Warn-mode findings
            # go to the caller through ``writing_rule_sink``.
            rule_warnings = _writing_rule_gate(
                policy=writing_rules, target_path=target_path,
                full_path=full_path, postimage=postimage)
            if writing_rule_sink is not None:
                writing_rule_sink.extend(rule_warnings)

            # 5a. Content-validation gate (item 4). Pass the worktree so the
            # duplicate-id check also scans the committed tree (catches a
            # same-new-id race between two serialized commits before the index
            # rebuilds).
            vr = validate_postimage(
                target_path=target_path, postimage=postimage, idx=idx,
                worktree_path=wt.path)
            if not vr.ok:
                raise _WriteRejected(ProposeResponse(
                    status="rejected_invalid_document", target_path=target_path,
                    reason="; ".join(e["message"] for e in vr.errors)))

            # 5b. Governed-target backstop (issue #112, codex round-2
            # blocker): judge the target's in-force state from its CURRENT
            # bytes on the refreshed base -- the exact content this commit
            # would replace -- so an index that lags the upstream trunk can never
            # be used to slip an edit past the governed-target rule.
            # Deliberately AFTER the hard gates above (reject-before-demote,
            # enforced authoritatively here rather than predicted at the
            # tool layer) and BEFORE any disk side effect. The check
            # deliberately consults NOTHING from the index (codex round-3
            # blocker: a stale graph-exclusion edge would otherwise remove
            # protection the base's own bytes assert).
            if governed_target_check and os.path.isfile(full_path):
                from data_olympus.governed_lane import is_base_content_in_force
                with open(full_path, encoding="utf-8") as bf:
                    base_content = bf.read()
                if is_base_content_in_force(base_content, target_path):
                    raise _WriteDemoted("governed_target")

            # 6. Write + add + commit + enqueue; reset on any post-add failure.
            #
            # The three git calls below are deliberately NOT one try block any
            # more (issues #253, #254). They fail with different meanings, and
            # collapsing them made every failure look like "nothing committed",
            # which is exactly the misclassification that would restore an
            # already-applied decision:
            #
            #   add fails                     -> nothing committed, provably
            #   commit exits non-zero         -> nothing committed, provably
            #   commit fails any other way    -> UNKNOWN, a commit may exist
            #   rev-parse fails               -> UNKNOWN, the commit is made
            #
            # Record the write context first, so a crash from here on still
            # leaves recovery something to search from.
            if claim_recorder is not None:
                try:
                    claim_recorder.context(
                        session_ref=_session_ref(wt.path),
                        pre_write_ref_sha=_head_sha(wt.path),
                    )
                except Exception as exc:
                    # Nothing has been written, so this IS a provable
                    # non-commit and the entry is safely restorable.
                    claim_recorder.failed(f"write context unavailable: {exc}")
                    raise _WriteContextUnavailable(str(exc)) from exc
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            with open(full_path, "w", encoding="utf-8") as f:
                f.write(postimage)
            try:
                subprocess.run(
                    ["git", "-C", wt.path, "add", target_path], check=True)
            except Exception as exc:
                with contextlib.suppress(Exception):
                    reset_worktree(wt.path)
                if claim_recorder is not None:
                    claim_recorder.failed(f"git add failed: {exc}")
                raise
            try:
                subprocess.run(
                    ["git", "-C", wt.path, "commit", "-m", msg], check=True)
            except subprocess.CalledProcessError as exc:
                with contextlib.suppress(Exception):
                    reset_worktree(wt.path)
                if _classify_commit_error(exc) == "unknown":
                    # The child was killed by a signal, and git can update the
                    # ref and then be killed before it exits. Treating that as a
                    # failed commit would record a proven non-commit for a write
                    # that may well have landed, and the sweep would then
                    # restore an already-applied decision.
                    if claim_recorder is not None:
                        claim_recorder.unknown(
                            f"git commit killed by signal {-exc.returncode}"
                        )
                    raise _WriteOutcomeUnknown(str(exc)) from exc
                # A POSITIVE exit is git telling us it declined to commit.
                if claim_recorder is not None:
                    claim_recorder.failed(f"git commit exited {exc.returncode}")
                raise
            except Exception as exc:
                # Anything else (a timeout, a failure to spawn observed after
                # the child may have run) leaves the outcome unobserved.
                with contextlib.suppress(Exception):
                    reset_worktree(wt.path)
                if claim_recorder is not None:
                    claim_recorder.unknown(f"git commit outcome unobserved: {exc}")
                raise _WriteOutcomeUnknown(str(exc)) from exc
            try:
                sha = subprocess.check_output(
                    ["git", "-C", wt.path, "rev-parse", "HEAD"], text=True,
                ).strip()
            except Exception as exc:
                # The commit is made; only reading its sha failed. Never a
                # failure outcome.
                if claim_recorder is not None:
                    claim_recorder.unknown(f"commit sha lookup failed: {exc}")
                raise _WriteOutcomeUnknown(str(exc)) from exc
            if claim_recorder is not None:
                # Persist the outcome and consume the claim ADJACENTLY, before
                # enqueue or any other post-commit work. Both are inside this
                # `with serializer`, so no reconciliation can observe a
                # committed-but-unconsumed claim and finish it on the owner's
                # behalf: the owner would then fail fenced and its caller would
                # lose a truthful success and its committed audit event.
                claim_recorder.committed(sha)
                # Consuming the claim must not gate PUBLICATION. The commit is
                # durable and its outcome is recorded, so the write succeeded;
                # if only the finalize fails, skipping the enqueue below would
                # leave a good commit waiting for branch recovery instead of the
                # push queue that exists for it. The claim then stays claimed
                # carrying its committed sha, and reconciliation closes it from
                # that record without needing to search git.
                try:
                    claim_recorder.finalize(target_path)
                except Exception:
                    _log.warning(
                        "resolve %s committed %s but could not consume its "
                        "claim; publication continues and reconciliation will "
                        "close it", claim_recorder.pending_id, sha,
                        exc_info=True,
                    )
            # Enqueue AFTER the commit is durable. It must not turn a made commit
            # into an exception path (that would drop the bootstrap in-flight guard
            # and lose the resolve claim -- Codex round-2 Blocker C), so a failure
            # is not raised; but the push_state returned to the caller is TRUTHFUL
            # (Codex round-3): "queued" only when the queue entry actually landed,
            # else "enqueue_failed_recovery_pending", and an in-process recovery
            # pass on THIS worktree re-enqueues the orphan so the running push loop
            # picks it up without waiting for a restart.
            push_state = _enqueue_after_commit(push_queue, sha, wt.path, push_meta)
            return sha, push_state, secret_override, _committed_blob(
                wt.path, sha, target_path)


def _classify_commit_error(exc: subprocess.CalledProcessError) -> str:
    """Did a failed ``git commit`` prove that nothing was committed?

    Only a POSITIVE return code does. A negative one means the child was killed
    by a signal, and git can update the ref and then be killed before it exits,
    so the outcome is unobserved rather than known (issue #254).
    """
    if exc.returncode is not None and exc.returncode < 0:
        return "unknown"
    return "failed"


def _session_ref(worktree_path: str) -> str:
    """The branch the session worktree commits onto, or "" if unreadable."""
    try:
        return subprocess.check_output(
            ["git", "-C", worktree_path, "rev-parse", "--abbrev-ref", "HEAD"],
            text=True,
        ).strip()
    except Exception:  # noqa: BLE001 - an unreadable ref only costs a search hint
        return ""


def _head_sha(worktree_path: str) -> str:
    """The session ref's tip BEFORE the write, or "" if unreadable."""
    try:
        return subprocess.check_output(
            ["git", "-C", worktree_path, "rev-parse", "HEAD"], text=True,
        ).strip()
    except Exception:  # noqa: BLE001 - same
        return ""


class _WriteContextUnavailable(Exception):
    """Recovery context could not be recorded, so the write must not start.

    Raised BEFORE anything is written, which makes it a provable non-commit: the
    entry can be restored safely. Writing without it would leave recovery unable
    to search for the commit and unable to protect it from a rewrite.
    """


class _WriteOutcomeUnknown(Exception):
    """The write may or may not have committed, and nothing observed which.

    Raised when git's own exit status could not be established, or when the
    subsequent ``rev-parse HEAD`` failed. Distinct from an ordinary failure on
    purpose: a caller must never treat this as proof that nothing committed,
    because restoring the entry would re-present a decision that had already
    been applied (issue #254).
    """


@dataclass
class _ClaimRecorder:
    """Persists what a resolve's write actually did, into the claim record.

    This is the durable positive evidence recovery runs on. Without it the only
    thing left after a crash is a branch, and a branch cannot distinguish "never
    committed" from "committed and then rewritten".
    """

    pending: PendingQueue
    pending_id: str
    claim_token: str
    last_outcome: str = ""
    finalized: bool = False
    finalize_attempted: bool = False

    def context(self, *, session_ref: str, pre_write_ref_sha: str) -> None:
        """Record where the commit will land. A PRECONDITION of writing.

        This used to swallow every failure, which made the invariant "no
        recorded context means no write began" untrue: the write proceeded, and
        if the outcome record then also failed, recovery had neither a search
        reference nor a guard protecting the evidence. It now raises, and the
        caller aborts before touching the worktree. Failing here is safe
        precisely because nothing has been written yet, so it is a PROVABLE
        non-commit.
        """
        if not session_ref or not pre_write_ref_sha:
            raise _WriteContextUnavailable(
                "cannot identify the session ref or its pre-write tip"
            )
        self.pending.record_write_context(
            self.pending_id, claim_token=self.claim_token,
            session_ref=session_ref, pre_write_ref_sha=pre_write_ref_sha,
        )

    def committed(self, sha: str) -> None:
        self.last_outcome = "committed"
        self.pending.record_outcome(
            self.pending_id, claim_token=self.claim_token, commit_sha=sha,
        )

    def failed(self, reason: str) -> None:
        self.last_outcome = "failed"
        with contextlib.suppress(Exception):
            self.pending.record_outcome(
                self.pending_id, claim_token=self.claim_token, failure=reason,
            )

    def unknown(self, reason: str) -> None:
        self.last_outcome = "unknown"
        with contextlib.suppress(Exception):
            self.pending.record_outcome(
                self.pending_id, claim_token=self.claim_token, unknown=reason,
            )

    def finalize(self, target_path: str) -> None:
        """Consume the claim while the commit still holds the serializer.

        Finalizing after the commit released the lock left a gap in which a
        guard or sweep reconciliation could consume the durable committed
        record first. The write still landed, but this resolver then failed
        fenced and its caller lost a truthful success response and its
        committed audit event. Age thresholds only make that gap smaller; doing
        it inside the same acquisition removes it.
        """
        self.finalize_attempted = True
        self.pending.finalize_resolve(
            self.pending_id, target_path, claim_token=self.claim_token,
        )
        self.finalized = True


def _enqueue_after_commit(
    push_queue: PushQueue, sha: str, worktree_path: str,
    push_meta: dict[str, Any] | None,
) -> str:
    """Enqueue a committed sha for push and return a truthful push_state.

    Returns:
    - ``"queued"`` when the queue entry landed durably.
    - ``"enqueue_failed_recovery_pending"`` when the initial enqueue AND an
      in-process recovery retry both failed. The commit is durable on the session
      branch, so it is still recoverable (an operator / a restart's init_recovery
      re-enqueues it), but the caller must not claim it is queued.

    The recovery retry re-runs the same durable enqueue once. This lands the
    orphan in the live queue so the running push loop drains it without a restart
    (closing the "silently unpublished until restart" gap Codex round-3 raised)."""
    try:
        push_queue.enqueue(sha=sha, worktree_path=worktree_path,
                           meta=push_meta or {})
        return "queued"
    except Exception:
        _log.exception(
            "push-queue enqueue failed after commit %s; attempting in-process "
            "recovery re-enqueue", sha)
    # In-process recovery: retry the durable enqueue once more. If it lands, the
    # live push loop will drain it; if not, the commit is still on the branch and
    # startup init_recovery is the backstop.
    try:
        push_queue.enqueue(sha=sha, worktree_path=worktree_path,
                           meta={**(push_meta or {}), "recovered_in_process": True})
        _log.warning("in-process recovery re-enqueued orphaned commit %s", sha)
        return "queued"
    except Exception:
        _log.exception(
            "in-process recovery re-enqueue ALSO failed for commit %s; the commit "
            "is durable on the session branch and will be recovered by startup "
            "init_recovery, but is NOT queued in this process", sha)
        return "enqueue_failed_recovery_pending"


def commit_multifile_in_worktree(
    *,
    worktrees: WorktreeRegistry,
    push_queue: PushQueue,
    pending: PendingQueue,
    serializer: WriteSerializer,
    idx: Index | None,
    source_session: str,
    agent_identity: str,
    files: list[dict[str, str]],
    subject: str,
    target_tier: str,
    target_path_for_msg: str,
    confidence: float,
    push_meta: dict[str, Any] | None = None,
    writing_rules: WritingRulesPolicy | None = None,
    writing_rule_sink: list[str] | None = None,
    writing_rule_exempt: bool = False,
    new_files_only: bool = False,
    blobs_out: dict[str, str | None] | None = None,
) -> tuple[str, str]:
    """Serialized multi-file write -> add -> ONE commit -> enqueue (Codex Blocker 2).

    The bootstrap path writes several files in a single atomic commit. It now goes
    through the SAME integrity discipline as the single-file path: the process-wide
    write serializer, per-path advisory locks on every target (shared with the
    pending queue), the content-validation gate on every postimage, and a hard
    reset on any post-add failure so a partial bundle never leaks into the next
    commit. Rejection order: secret scan of the whole bundle, then intra-bundle
    duplicate ids, then per-file containment and content validation (issue
    #259). CAS is not applied here (bootstrap creates NEW files under a
    not-yet-onboarded workspace; there is no base to compare).

    ``new_files_only`` makes that assumption a check: a target that already
    exists in the refreshed worktree refuses the whole bundle as
    ``rejected_already_onboarded`` during per-file containment, before
    anything is written. It is passed True ONLY by onboarding bootstrap and is
    on no MCP or REST surface. The maintenance ledger, which rewrites its own
    existing file, leaves it False.

    Writing rules (issue #283) apply after the secret scan, per file, against
    what the worktree holds now (an absent file is an empty preimage). That is
    only safe for today's callers, whose files are new or machine-rendered: a
    future caller that edits an EXISTING file must move to the CAS-validated
    single-file basis first. ``writing_rule_exempt`` skips them for a
    machine-rendered bundle; it is passed True ONLY by
    ``maintenance.maybe_update_ledger`` and is on no MCP or REST surface, so no
    client can reach it. The identity assertion beside it is a tripwire for a
    future in-tree misuse, not a control. Returns
    ``(commit_sha, push_state)``. Raises :class:`_WriteRejected` on a gate failure
    or :class:`PathLockBusyError` when any target path is already locked.
    """
    with serializer, contextlib.ExitStack() as stack:
        owner = f"bootstrap:{source_session}"
        # Lock every target path up front (all-or-nothing): if any is busy the
        # whole bundle is rejected, matching the atomic-commit contract.
        for f in files:
            stack.enter_context(pending.path_lock(f["target_path"], owner=owner))
        wt = worktrees.get_or_create(
            source_session=source_session, agent_identity=agent_identity)
        with contextlib.suppress(Exception):
            worktrees.git.refresh_base(wt.path)

        # Build the commit message first (trailer validation can raise).
        msg = build_commit_message(
            subject=subject, source_session=source_session,
            agent_identity=agent_identity, confidence_original=confidence,
            operator_confirmed=False, proposal_type="edit",
            target_tier=target_tier, target_path=target_path_for_msg,
        )

        # Rejection precedence (issue #259, explicit and tested):
        #   1. batch-wide secret scan of every path and postimage, in file order;
        #      the first flagged file rejects the whole bundle. Scanning first
        #      means no later diagnostic can echo credential-shaped content, and
        #      bootstrap has no operator override (no human in the loop).
        #   2. intra-bundle duplicate ids (Codex round-2 Blocker A): the committed
        #      tree does not yet contain this bundle, so two files claiming the
        #      same effective id would both pass validation and then poison the
        #      next index rebuild.
        #   3. per-file containment and content validation, in file order, against
        #      ONE snapshot of the committed tree with the whole bundle applied, so
        #      a document created in this bundle resolves as a supersession target.
        for f in files:
            tp, pi = f["target_path"], f["postimage"]
            # Path scan first (codex round-3 Blocker 2): a credential-shaped
            # filename would land in the commit and be echoed in
            # responses/audit; the rejection must not echo it either.
            path_scan = scan_postimage_for_secrets(postimage=tp)
            if not path_scan.ok:
                assert path_scan.match is not None
                raise _WriteRejected(ProposeResponse(
                    status="rejected_secret_detected",
                    target_path=_REDACTED_PATH,
                    reason=(
                        f"secret pattern '{path_scan.match.pattern_name}' "
                        f"detected in a bundle target_path"
                    ),
                    matching_pattern=path_scan.match.pattern_name,
                ))
            secret_result = scan_postimage_for_secrets(postimage=pi)
            if not secret_result.ok:
                assert secret_result.match is not None
                raise _WriteRejected(ProposeResponse(
                    status="rejected_secret_detected", target_path=tp,
                    reason=(
                        f"secret pattern '{secret_result.match.pattern_name}' "
                        f"detected near line {secret_result.match.line}"
                    ),
                    matching_pattern=secret_result.match.pattern_name,
                ))

        if writing_rule_exempt:
            assert agent_identity == "data-olympus-system", (
                "writing_rule_exempt is for the machine-rendered ledger only")
        else:
            for f in files:
                tp, pi = f["target_path"], f["postimage"]
                full = safe_join_under_root(wt.path, tp)
                if full is None:
                    continue  # containment rejects it below, without echoing text
                rule_warnings = _writing_rule_gate(
                    policy=writing_rules, target_path=tp, full_path=full,
                    postimage=pi)
                if writing_rule_sink is not None:
                    writing_rule_sink.extend(f"{tp}: {w}" for w in rule_warnings)

        from data_olympus.write_gate import CommitSnapshot, _effective_doc_id
        seen_ids: dict[str, str] = {}
        for f in files:
            tp, pi = f["target_path"], f["postimage"]
            try:
                bfm, _ = parse_frontmatter(pi)
            except ValueError:
                bfm = {}
            eid = _effective_doc_id(bfm, tp)
            if eid and eid in seen_ids and seen_ids[eid] != tp:
                raise _WriteRejected(ProposeResponse(
                    status="rejected_invalid_document", target_path=tp,
                    reason=(f"id '{eid}' used by two files in the same bundle: "
                            f"'{seen_ids[eid]}' and '{tp}'")))
            if eid:
                seen_ids[eid] = tp

        snapshot = CommitSnapshot(wt.path)
        transaction = {f["target_path"]: f["postimage"] for f in files}
        for f in files:
            tp, pi = f["target_path"], f["postimage"]
            full = safe_join_under_root(wt.path, tp)
            if full is None:
                raise _WriteRejected(ProposeResponse(
                    status="rejected_symlink_escape", target_path=tp))
            if new_files_only and os.path.lexists(full):
                raise _WriteRejected(ProposeResponse(
                    status="rejected_already_onboarded", target_path=tp,
                    reason="bootstrap creates new files only; the target exists"))
            vr = validate_postimage(
                target_path=tp, postimage=pi, idx=idx, worktree_path=wt.path,
                snapshot=snapshot, transaction=transaction)
            if not vr.ok:
                raise _WriteRejected(ProposeResponse(
                    status="rejected_invalid_document", target_path=tp,
                    reason="; ".join(e["message"] for e in vr.errors)))

        # Write + add every file, then one commit; reset on any failure.
        try:
            for f in files:
                tp, pi = f["target_path"], f["postimage"]
                full = safe_join_under_root(wt.path, tp)
                assert full is not None  # re-checked; validated above
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "w", encoding="utf-8") as out:
                    out.write(pi)
                subprocess.run(["git", "-C", wt.path, "add", tp], check=True)
            subprocess.run(["git", "-C", wt.path, "commit", "-m", msg],
                           check=True)
            sha = subprocess.check_output(
                ["git", "-C", wt.path, "rev-parse", "HEAD"], text=True).strip()
        except Exception:
            with contextlib.suppress(Exception):
                reset_worktree(wt.path)
            raise
        if blobs_out is not None:
            # Per-file blob ids read from the commit itself, for the audit
            # events of callers that record one event per committed file.
            for f in files:
                blobs_out[f["target_path"]] = _committed_blob(
                    wt.path, sha, f["target_path"])
        push_state = _enqueue_after_commit(push_queue, sha, wt.path, push_meta)
        return sha, push_state


def kb_propose_memory_fn(
    *,
    text: str,
    tags: list[str],
    source_session: str,
    agent_identity: str,
    confidence: float,
    confidence_threshold: float,
    worktrees: WorktreeRegistry,
    push_queue: PushQueue,
    pending: PendingQueue,
    rate_limiter: SlidingWindowLimiter,
    blocklist: PathBlocklist,
    remote_addr: str,
    audit_log: AuditLog | None = None,
    proposer_principal: str = "",
    can_auto_commit: bool = True,
    max_text_bytes: int = 0,
    serializer: WriteSerializer | None = None,
    idx: Index | None = None,
    evidence: list[str] | None = None,
    writing_rules: WritingRulesPolicy | None = None,
    capture: object = None,
) -> ProposeResponse:
    """Propose a new memory file under the memory inbox prefix as
    <date>-<slug>-<uniq>.md.

    Structural rule is satisfied by construction; blocklist still applies.
    High confidence -> auto-commit + push enqueue. Low -> pending queue.

    ``can_auto_commit`` is the caller's authorization to skip operator review:
    when False (an authenticated principal lacking the auto_commit capability, or
    an untrusted caller) the proposal is parked as pending regardless of the
    client-asserted confidence. This is the confidence clamp.

    ``evidence`` (issue #109, optional): supporting-context strings validated
    by ``_validate_evidence`` (max 10 items, 500 chars each), rendered into the
    memory's frontmatter (so a credential-shaped item is caught by the SAME
    full-postimage secret scan below -- see ``_render_memory``), and persisted
    (redacted copy) in pending meta / audit events / ``kb_pending``.

    ``capture`` (issue #141, optional): a capture provenance envelope, validated
    by ``capture.validate_capture`` (secret scan first, then shape, then the
    derived hash over ``text``). A rejection costs no rate-limit token. The
    accepted envelope, with the server-computed ``derived_memory_hash``, is
    rendered into the memory's frontmatter, stored in pending meta and carried
    on the committed and pending audit events. It labels the proposal only: it
    never forces pending and never changes ``status: proposed``.
    """
    # Normalize ONLY the None "not supplied" sentinel (codex re-review
    # blocker): `evidence or []` also coerced falsy non-lists ('' / {} /
    # False / 0) from raw REST JSON to [] BEFORE validation, silently
    # accepting them instead of rejecting rejected_invalid_evidence.
    # See the edit path: FIRST statement, before any gate that can emit an
    # audit event, because that emission fails silently on an unencodable
    # identity.
    encoding_error = _reject_unencodable_identity(
        agent_identity=agent_identity, source_session=source_session,
    )
    if encoding_error is not None:
        return ProposeResponse(status="rejected_invalid_encoding", reason=encoding_error)
    if evidence is None:
        evidence = []
    evidence_error = _validate_evidence(evidence)
    capture_check = validate_capture(capture, text=text)
    clean_capture = capture_check.envelope
    today = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d")
    # issue #71: the slug is derived VERBATIM from the caller's free text (no
    # redaction -- `_slugify` only lowercases and normalizes separators), so a
    # credential-shaped substring in ``text`` would otherwise survive intact
    # in the committed filename / the pending entry's target_path / every
    # response and audit event that echoes target_path (all of which are
    # normally safe to log). Scan the raw text FIRST and fall back to a
    # neutral slug when flagged, so no fragment of a real secret ever reaches
    # the filename. ``uniq`` (a session+text hash) still disambiguates same-day
    # flagged proposals; the authoritative scan/reject decision below still
    # runs against the full rendered postimage.
    text_secret_result = scan_postimage_for_secrets(postimage=text)
    slug = _slugify(text) if text_secret_result.ok else "flagged"
    uniq = _memory_uniquifier(source_session, text)
    target_path = f"{_memory_inbox_prefix()}{today}-{slug}-{uniq}.md"
    audit_base: dict[str, Any] = {
        "event_type": "propose_memory",
        "principal": proposer_principal or None,
        "agent_identity": agent_identity,
        "source_session": source_session,
        "target_path": target_path,
        "confidence": confidence,
        "remote_addr": remote_addr,
    }

    # 0. Evidence validation (issue #109): a cheap client-input check, run
    # before any path/blocklist/rate-limit work.
    if evidence_error is not None:
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_invalid_evidence",
                                   "reason": evidence_error})
        return ProposeResponse(status="rejected_invalid_evidence",
                               reason=evidence_error, target_path=target_path)

    # 0b. Capture envelope (issue #141), also before path, blocklist and rate
    # limit. A credential-shaped value is rejected outright rather than
    # redacted: identifiers and hashes have no review value worth parking.
    # Neither rejection carries a submitted value, and neither audit event
    # carries the envelope.
    if capture_check.secret_pattern is not None:
        reason = f"secret pattern '{capture_check.secret_pattern}' detected in capture"
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_secret_detected",
                                   "reason": reason,
                                   "matching_pattern": capture_check.secret_pattern})
        return ProposeResponse(status="rejected_secret_detected", reason=reason,
                               matching_pattern=capture_check.secret_pattern,
                               target_path=target_path)
    if capture_check.reason is not None:
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_invalid_capture",
                                   "reason": capture_check.reason})
        return ProposeResponse(status="rejected_invalid_capture",
                               reason=capture_check.reason, target_path=target_path)

    # 1. Structural rule (cheap).
    if not is_writable_path(target_path):
        reason = path_rejection_reason(target_path)
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_path_not_indexable",
                                   "reason": reason})
        return ProposeResponse(
            status="rejected_path_not_indexable",
            reason=reason,
            target_path=target_path,
        )

    # 2. Policy blocklist.
    target_tier, _ = _classify(target_path)
    audit_base["target_tier"] = target_tier
    if blocklist.blocks(target_path, target_tier):
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_path_blocked",
                                   "reason": "tier_blocked"})
        return ProposeResponse(
            status="rejected_path_blocked",
            reason="tier_blocked",
            target_tier=target_tier,
            target_path=target_path,
        )

    # 3. Rate limit.
    if not rate_limiter.allow(remote_addr=remote_addr, agent_identity=agent_identity):
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_rate_limited"})
        return ProposeResponse(status="rejected_rate_limited")

    # 4. Render the postimage (front matter + body) BEFORE the size cap so the
    # cap counts the FULL committed bytes, not just the body: the frontmatter the
    # server prepends (tags, agent identity, ISO timestamp) is part of what gets
    # written and pushed, and an unbounded tags list would otherwise slip past a
    # body-only check (item 3).
    postimage = _render_memory(
        text=text, tags=tags, agent_identity=agent_identity, evidence=evidence,
        capture=clean_capture,
    )

    # 4b. Payload size cap (reject before any disk side effect).
    if max_text_bytes > 0 and len(postimage.encode("utf-8")) > max_text_bytes:
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_payload_too_large"})
        return ProposeResponse(status="rejected_payload_too_large",
                               target_path=target_path)

    # Governed-lane write protection (issue #112): a memory proposal always
    # targets a brand-new memory-inbox file, never a currently in-force
    # document, so only rule 1 (status clamp) applies (check_governed_target=
    # False). In practice the server-rendered memory always stamps
    # status: proposed (see _render_memory), so this rarely fires for memory
    # today; it is still evaluated here so a future caller-supplied status
    # override cannot bypass the clamp.
    governed_verdict = _governed_lane_check(
        postimage=postimage, target_path=target_path, idx=idx,
        check_governed_target=False, confidence=confidence,
        confidence_threshold=confidence_threshold, can_auto_commit=can_auto_commit,
    )
    demotion_reason = governed_verdict.demotion_reason
    injection_matches = governed_verdict.injection_matches

    if confidence < confidence_threshold or not can_auto_commit or demotion_reason is not None:
        # Scan BEFORE enqueueing (issue #71): a low-confidence proposal is
        # never rejected here (that would defeat the operator-override
        # workflow at resolve time -- see kb_resolve_pending_fn), but a
        # flagged proposal's raw text must not be echoed back in THIS
        # response, only the pattern name. The pending entry itself still
        # carries the full postimage on disk (unavoidable: the operator needs
        # something to review/edit/approve), tagged with
        # ``secret_scan_flagged``/``matching_pattern`` metadata (names only,
        # never the matched value) so `kb pending` surfaces the warning
        # without exposing the secret.
        secret_result = scan_postimage_for_secrets(postimage=postimage)
        flagged_pattern = (
            secret_result.match.pattern_name if secret_result.match is not None else None
        )
        # Pending META must never carry a raw credential value (codex round-3
        # Blocker 1): the postimage field is the single reviewed artifact and
        # unavoidably holds the flagged content, but meta is treated as
        # loggable, so a tag that itself matches a secret pattern is stored
        # redacted (pattern name only).
        safe_tags: list[str] = []
        for t in tags:
            tag_scan = scan_postimage_for_secrets(postimage=str(t))
            if tag_scan.match is not None:
                safe_tags.append(
                    f"[tag redacted: secret pattern "
                    f"'{tag_scan.match.pattern_name}' detected]"
                )
            else:
                safe_tags.append(str(t))
        # Evidence (issue #109): same redaction treatment as tags above, so a
        # secret-shaped evidence item never reaches pending meta / audit / the
        # kb_pending response in the clear.
        safe_evidence = _redact_evidence(evidence)
        # Capture (issue #141): stored only when supplied, so a proposal
        # without one keeps exactly the meta it had before.
        capture_meta: dict[str, Any] = (
            {} if clean_capture is None else {"capture": clean_capture}
        )
        try:
            pid = pending.enqueue(
                proposal_type="memory",
                target_path=target_path,
                postimage=postimage,
                base_commit="HEAD",
                base_blob_sha=None,
                target_file_hash=None,
                meta={
                    **capture_meta,
                    "agent_identity": agent_identity,
                    "source_session": source_session,
                    # The AUTHENTICATED principal that made this proposal
                    # (issue #256). source_session cannot serve as ownership:
                    # the pending listing publishes it to every authenticated
                    # caller, so scoping a content read on it would let any
                    # reader copy the listing and ask for the draft.
                    "proposer_principal": proposer_principal,
                    "confidence": confidence,
                    "tags": safe_tags,
                    "secret_scan_flagged": flagged_pattern is not None,
                    "matching_pattern": flagged_pattern,
                    "evidence": safe_evidence or None,
                    "demotion_reason": demotion_reason,
                    "injection_suspect": bool(injection_matches),
                    "injection_patterns": (
                        governed_verdict.injection_pattern_names() or None
                    ),
                },
            )
        except PathLockBusyError:
            _emit_audit(audit_log, **{**audit_base, "status": "rejected_path_lock_busy"})
            return ProposeResponse(
                status="rejected_path_lock_busy",
                target_path=target_path,
            )
        except PendingQueueFullError:
            _emit_audit(audit_log, **{**audit_base, "status": "rejected_pending_queue_full"})
            return ProposeResponse(
                status="rejected_pending_queue_full",
                target_path=target_path,
            )
        _emit_audit(audit_log, **{**audit_base, "status": "pending_confirmation",
                                   "pending_id": pid, "matching_pattern": flagged_pattern,
                                   "evidence": safe_evidence or None,
                                   "demotion_reason": demotion_reason,
                                   "injection_suspect": bool(injection_matches) or None,
                                   "capture": clean_capture})
        if flagged_pattern is not None:
            return ProposeResponse(
                status="pending_confirmation",
                pending_id=pid,
                matching_pattern=flagged_pattern,
                demotion_reason=demotion_reason,
                operator_prompt=(
                    # target_path is deliberately OMITTED here: for a memory
                    # proposal it is slugified straight from the (possibly
                    # secret-bearing) text, so it can itself embed the leaked
                    # value verbatim; pending_id is enough to look the entry
                    # up via `kb pending`.
                    f"Proposed memory (pending_id={pid}) was FLAGGED by the "
                    f"secret scanner (pattern: {flagged_pattern}). Review it "
                    f"via `kb pending` / `kb resolve {pid} --decision reject`, or "
                    f"`kb resolve {pid} --decision approve --override-secret-scan` "
                    f"only if this is a confirmed false positive."
                ),
            )
        if demotion_reason is not None:
            return ProposeResponse(
                status="pending_confirmation",
                pending_id=pid,
                demotion_reason=demotion_reason,
                operator_prompt=(
                    f"Proposed memory (pending_id={pid}) was DEMOTED to pending "
                    f"review by governed-lane write protection "
                    f"(reason: {demotion_reason}). Agents can propose; only a "
                    f"human can promote this write. Inform the operator that it "
                    f"awaits review -- do not attempt to bypass it. Run "
                    f"`kb pending` to inspect it, then `kb resolve {pid} "
                    f"--decision approve|reject`."
                ),
            )
        return ProposeResponse(
            status="pending_confirmation",
            pending_id=pid,
            proposal_text=text,
            operator_prompt=(
                f"Proposed memory at {target_path}. Accept (y), edit, or reject (n)?"
            ),
        )

    # High confidence: serialized commit + enqueue push (items 1, 4, 8).
    rule_warnings: list[str] = []
    try:
        sha, push_state, _secret_override, blob = _commit_in_worktree(
            worktrees=worktrees, push_queue=push_queue, pending=pending,
            serializer=serializer or _DEFAULT_SERIALIZER, idx=idx,
            source_session=source_session, agent_identity=agent_identity,
            target_path=target_path, postimage=postimage,
            proposal_type="memory", subject=f"propose: {target_path}",
            target_tier=target_tier, confidence=confidence,
            operator_confirmed=False, principal=proposer_principal,
            push_meta={"source_session": source_session,
                       "agent_identity": agent_identity},
            writing_rules=writing_rules, writing_rule_sink=rule_warnings,
        )
    except _WriteRejected as rej:
        resp = rej.response
        _emit_audit(audit_log, **{**audit_base, "status": resp.status,
                                   "reason": resp.reason,
                                   "matching_pattern": resp.matching_pattern,
                                   "writing_rules": _rule_audit(
                                       resp.writing_rule_findings, "rejected")})
        return resp
    except PathLockBusyError:
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_path_lock_busy"})
        return ProposeResponse(status="rejected_path_lock_busy",
                               target_path=target_path)
    _emit_audit(audit_log, **{**audit_base, "status": "committed", "commit_sha": sha,
                               "blob_sha": blob,
                               "evidence": _redact_evidence(evidence) or None,
                               "injection_suspect": bool(injection_matches) or None,
                               "writing_rules": _rule_audit(rule_warnings, "warned"),
                               "capture": clean_capture})
    return ProposeResponse(status="committed", commit_sha=sha, push_state=push_state,
                           writing_rule_findings=rule_warnings or None)


def _render_memory(
    *,
    text: str,
    tags: list[str],
    agent_identity: str,
    evidence: list[str] | None = None,
    capture: Mapping[str, str] | None = None,
) -> str:
    """Render a memory file: YAML frontmatter block + body.

    The frontmatter is built as a dict and serialized with ``yaml.safe_dump``
    (item 3). String-concatenating ``agent_identity`` / ``tags`` into the YAML
    (the previous approach) let a value containing a newline or ``]`` inject
    arbitrary top-level keys: e.g. an ``agent_identity`` of
    ``x\\nid: GDEC-001\\nstatus: accepted`` or a tag of ``a], id: forged`` would
    forge reserved keys (``id`` / ``status`` / ``supersedes``). A forged duplicate
    ``id`` breaks every index rebuild. ``safe_dump`` quotes and escapes any value
    that would otherwise change the document structure, so newline/bracket
    payloads survive only as data inside the intended key.

    ``type: memory`` / ``status: proposed`` (issue #109, memory stamping): every
    server-rendered memory is stamped with the concept schema's real vocabulary
    (SPEC.md 4.2), so the EXISTING status filter (``in_force``), the status
    rerank, and the compact deviating-status emission all apply to it with zero
    new code paths -- an agent-written memory is retrievable but never
    presented as a governing rule (``kb_consult`` hard-filters to in-force)
    until an operator promotes it out of ``proposed`` at review time. Promotion
    itself is out of scope here.

    ``evidence`` (optional, issue #109) is rendered into frontmatter the same
    safe_dump way as ``tags``: a list of caller-supplied supporting strings the
    proposer already validated (see ``_validate_evidence``). Because it lands in
    the SAME postimage this function returns, it passes through the existing
    full-postimage secret scan the propose path already runs -- no separate
    scan is needed here.

    ``generated`` (issue #173, OKF v0.2 provenance) names the fixed
    data-olympus tool actor as the writer, at the same instant as
    ``created_at``. It is NEVER derived from ``agent_identity``: that is client
    input, and a principal named ``human:alice`` must not be recorded as the
    human author of agent-written content. The proposer stays in
    ``created_by``.

    ``capture`` (optional, issue #141) is the validated provenance envelope,
    rendered after ``evidence`` as a nested mapping through the same
    ``safe_dump``, so no value can forge a top-level key such as ``status``.
    Absent, the output is byte-identical to a memory without one.
    """
    import yaml

    from data_olympus.format.provenance import tool_actor

    created_at = datetime.datetime.now(datetime.UTC).isoformat()
    fm: dict[str, Any] = {
        "type": "memory",
        "status": "proposed",
        "created_by": agent_identity,
        "created_at": created_at,
        "generated": {"by": tool_actor(), "at": created_at},
    }
    if tags:
        # Coerce to plain str so a non-str element can't smuggle a YAML tag.
        fm["tags"] = [str(t) for t in tags]
    if evidence:
        fm["evidence"] = [str(e) for e in evidence]
    if capture is not None:
        fm["capture"] = {str(k): str(v) for k, v in capture.items()}
    dumped = yaml.safe_dump(
        fm, sort_keys=False, default_flow_style=False, allow_unicode=True
    )
    return "---\n" + dumped + "---\n\n" + text + "\n"


def kb_propose_edit_fn(
    *,
    target_path: str,
    postimage: str,
    base_commit: str,
    base_blob_sha: str | None,
    target_file_hash: str | None,
    reason: str,
    source_session: str,
    agent_identity: str,
    confidence: float,
    confidence_threshold: float,
    worktrees: WorktreeRegistry,
    push_queue: PushQueue,
    pending: PendingQueue,
    rate_limiter: SlidingWindowLimiter,
    blocklist: PathBlocklist,
    remote_addr: str,
    audit_log: AuditLog | None = None,
    proposer_principal: str = "",
    can_auto_commit: bool = True,
    max_postimage_bytes: int = 0,
    serializer: WriteSerializer | None = None,
    idx: Index | None = None,
    evidence: list[str] | None = None,
    contest: Mapping[str, Any] | None = None,
    writing_rules: WritingRulesPolicy | None = None,
) -> ProposeResponse:
    """Propose an edit to an existing (or new) file under target_path.

    ``can_auto_commit=False`` clamps the proposal to pending regardless of
    confidence (see kb_propose_memory_fn for the rationale).

    ``evidence`` (issue #109, optional): supporting-context strings validated
    by ``_validate_evidence`` (max 10 items, 500 chars each). Unlike
    kb_propose_memory_fn, ``postimage`` here is caller-supplied verbatim (no
    server-rendered template), so evidence is never injected into committed
    content -- it is redacted (same treatment as ``reason``) and persisted only
    in pending meta / audit events / ``kb_pending``.

    ``contest`` (issue #241, optional): contest declaration indicating intent
    to dispute existing indexed knowledge. Validated in two stages: Stage 1
    in-memory validation runs pre-rate-limiter, and Stage 2 index check runs
    post-rate-limiter.
    """
    # FIRST statement of the function body, deliberately. Every other gate
    # below can emit an audit event, and an unencodable identity makes that
    # emission fail silently inside _emit_audit's suppressed block, so any
    # check placed after one of them leaves a rejection path that produces no
    # audit record at all. base_commit is included because write_gate embeds
    # it verbatim in the CAS rejection reason, which is audited.
    encoding_error = _reject_unencodable_identity(
        agent_identity=agent_identity, source_session=source_session,
        target_path=target_path,
    ) or _reject_unencodable_text(
        # Lenient about type on purpose: the base markers have their own
        # validator, which reports a non-string as rejected_invalid_base, and
        # a strict check here would steal that status. Only an unencodable
        # STRING is this function's business, because only that reaches the
        # audit digest (write_gate embeds base_commit verbatim in the CAS
        # rejection reason, which is audited).
        base_commit=base_commit, base_blob_sha=base_blob_sha,
        target_file_hash=target_file_hash,
    )
    if encoding_error is not None:
        return ProposeResponse(status="rejected_invalid_encoding", reason=encoding_error)

    # Normalize ONLY the None sentinel; see the matching comment in
    # kb_propose_memory_fn (codex re-review blocker: falsy non-lists must
    # reject, not silently coerce to []).
    if evidence is None:
        evidence = []
    evidence_error = _validate_evidence(evidence)
    # issue #71 (codex round-3 Blocker 2): scan the caller-supplied path
    # BEFORE anything echoes it. A credential-shaped filename would otherwise
    # surface in this function's responses and audit events, in the commit
    # subject/trailers, and as a committed git path, even with a clean
    # postimage. The rejection deliberately does NOT echo the path.
    path_scan = scan_postimage_for_secrets(postimage=target_path)
    if not path_scan.ok:
        assert path_scan.match is not None
        path_reason = (f"secret pattern '{path_scan.match.pattern_name}' "
                       f"detected in target_path")
        _emit_audit(audit_log, event_type="propose_edit",
                    status="rejected_secret_detected",
                    principal=proposer_principal or None,
                    agent_identity=agent_identity,
                    source_session=source_session,
                    target_path=_REDACTED_PATH, confidence=confidence,
                    remote_addr=remote_addr, reason=path_reason,
                    matching_pattern=path_scan.match.pattern_name)
        return ProposeResponse(
            status="rejected_secret_detected",
            reason=path_reason,
            matching_pattern=path_scan.match.pattern_name,
        )

    # issue #71 (codex round-3 Blocker 1): ``reason`` is persisted into
    # pending meta, push metadata, and audit events, none of which may carry
    # a raw credential value. A flagged reason is REPLACED with a redacted
    # note rather than rejecting the write: reason is advisory metadata, not
    # committed content, so redaction preserves the operation while keeping
    # every downstream surface clean.
    reason_scan = scan_postimage_for_secrets(postimage=reason)
    if not reason_scan.ok:
        assert reason_scan.match is not None
        reason = (f"[reason redacted: secret pattern "
                  f"'{reason_scan.match.pattern_name}' detected]")
    # Same treatment, second hazard: a reason the RESPONSE encoder cannot
    # render. Applied after the secret scan so redaction keeps precedence (a
    # redaction note is always encodable, so this is then a no-op). Without
    # it an unpaired surrogate persists silently here and later fails the
    # whole pending listing for every reader, not just this caller.
    reason = _safe_advisory_text(reason)

    audit_base: dict[str, Any] = {
        "event_type": "propose_edit",
        "principal": proposer_principal or None,
        "agent_identity": agent_identity,
        "source_session": source_session,
        "target_path": target_path,
        "confidence": confidence,
        "reason": reason,
        "remote_addr": remote_addr,
    }

    # 0. Evidence validation (issue #109): a cheap client-input check, run
    # before any path/blocklist/rate-limit work.
    if evidence_error is not None:
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_invalid_evidence",
                                   "reason": evidence_error})
        return ProposeResponse(status="rejected_invalid_evidence",
                               reason=evidence_error, target_path=target_path)

    # Contest stage 1 validation (issue #241): in-memory pre-rate-limiter check
    # enforcing secret check > shape > length/type bounds.
    clean_contest, contest_error = _validate_contest(contest)
    if contest_error is not None:
        _emit_audit(
            audit_log,
            **{
                **audit_base,
                "status": contest_error.status,
                "reason": contest_error.reason,
                "matching_pattern": contest_error.matching_pattern,
            },
        )
        return contest_error

    base_marker_error = _validate_base_markers(
        base_blob_sha, target_file_hash, base_commit=base_commit)
    if base_marker_error is not None:
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_invalid_base",
                                   "reason": base_marker_error})
        return ProposeResponse(status="rejected_invalid_base",
                               reason=base_marker_error, target_path=target_path)

    # Redacted copy for pending meta / audit events (never the raw value if a
    # scan flagged an item -- postimage here is caller-supplied verbatim, so
    # unlike kb_propose_memory_fn there is no template to render evidence into).
    safe_evidence = _redact_evidence(evidence)

    canonical = normalize_target_path(target_path)
    if canonical is None or not is_writable_path(canonical):
        # audit_base["reason"] otherwise carries the caller's edit rationale;
        # for this terminal rejection (nothing is written) it is overwritten
        # with the machine rejection cause instead, since that is what an
        # operator reading the audit log needs to see here.
        rejection_reason = path_rejection_reason(target_path)
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_path_not_indexable",
                                   "reason": rejection_reason})
        return ProposeResponse(status="rejected_path_not_indexable",
                               reason=rejection_reason,
                               target_path=target_path)
    # From here on operate ONLY on the canonical path: classification, blocklist,
    # the pending record, the filesystem join, and ``git add`` must all agree with
    # the value that passed validation (item 4). Using the raw string below would
    # let ``decisions\\x.md`` validate as ``decisions/x.md`` yet write a literal
    # ``decisions\\x.md`` outside every indexed prefix.
    target_path = canonical
    audit_base["target_path"] = target_path
    target_tier, _ = _classify(target_path)
    audit_base["target_tier"] = target_tier
    if blocklist.blocks(target_path, target_tier):
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_path_blocked"})
        return ProposeResponse(status="rejected_path_blocked",
                               reason="tier_blocked",
                               target_tier=target_tier,
                               target_path=target_path)
    if not rate_limiter.allow(remote_addr=remote_addr, agent_identity=agent_identity):
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_rate_limited"})
        return ProposeResponse(status="rejected_rate_limited")

    # Contest stage 2 check (issue #241): post-rate-limiter index check
    # verifying contradicted doc existence and absence of self-contradiction.
    if clean_contest is not None:
        contest_idx_error = _check_contest_index(
            clean_contest["contradicts"], target_path, idx,
        )
        if contest_idx_error is not None:
            _emit_audit(
                audit_log,
                **{
                    **audit_base,
                    "status": contest_idx_error.status,
                    "reason": contest_idx_error.reason,
                },
            )
            return contest_idx_error

    if max_postimage_bytes > 0 and len(postimage.encode("utf-8")) > max_postimage_bytes:
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_payload_too_large"})
        return ProposeResponse(status="rejected_payload_too_large",
                               target_path=target_path)

    # Governed-lane write protection (issue #112): an edit is checked against
    # BOTH rules -- the status clamp (rule 1: the postimage sets/changes
    # status into the in-force class) and the governed-target demotion
    # (rule 2: the target is CURRENTLY in force in the live index, regardless
    # of confidence). See _governed_lane_check for the secret-scan-precedence
    # ordering rule.
    governed_verdict = _governed_lane_check(
        postimage=postimage, target_path=target_path, idx=idx,
        check_governed_target=True, confidence=confidence,
        confidence_threshold=confidence_threshold, can_auto_commit=can_auto_commit,
    )
    demotion_reason = governed_verdict.demotion_reason
    injection_matches = governed_verdict.injection_matches

    def _park(park_demotion_reason: str | None) -> ProposeResponse:
        """Enqueue this proposal as pending (a plain low-confidence park, a
        governed-lane demotion decided at the tool layer, or one raised by
        the in-worktree backstop) and shape the response. Extracted so the
        pre-commit branch and the post-backstop ``_WriteDemoted`` handler
        share one enqueue/audit/response path."""
        # Scan BEFORE enqueueing (issue #71): see the matching comment in
        # kb_propose_memory_fn for the rationale (never reject here -- that
        # would remove the operator-override path at resolve time -- but
        # never echo the raw postimage back in THIS response when flagged).
        secret_result = scan_postimage_for_secrets(postimage=postimage)
        flagged_pattern = (
            secret_result.match.pattern_name if secret_result.match is not None else None
        )
        meta: dict[str, Any] = {
            "agent_identity": agent_identity,
            "source_session": source_session,
            # See the memory path: ownership for the issue #256
            # readback is the AUTHENTICATED principal, never the
            # caller-supplied session the listing publishes.
            "proposer_principal": proposer_principal,
            "confidence": confidence,
            "reason": reason,
            "secret_scan_flagged": flagged_pattern is not None,
            "matching_pattern": flagged_pattern,
            "evidence": safe_evidence or None,
            "demotion_reason": park_demotion_reason,
            "injection_suspect": bool(injection_matches),
            "injection_patterns": (
                governed_verdict.injection_pattern_names() or None
            ),
        }
        if clean_contest is not None:
            meta["intent"] = "contest"
            meta["contradicts"] = list(clean_contest["contradicts"])
            if clean_contest.get("reason") is not None:
                meta["contest_reason"] = clean_contest["reason"]
        try:
            pid = pending.enqueue(
                proposal_type="edit",
                target_path=target_path,
                postimage=postimage,
                base_commit=base_commit,
                base_blob_sha=base_blob_sha,
                target_file_hash=target_file_hash,
                meta=meta,
            )
        except PathLockBusyError:
            _emit_audit(audit_log, **{**audit_base, "status": "rejected_path_lock_busy"})
            return ProposeResponse(status="rejected_path_lock_busy",
                                   target_path=target_path)
        except PendingQueueFullError:
            _emit_audit(audit_log, **{**audit_base, "status": "rejected_pending_queue_full"})
            return ProposeResponse(status="rejected_pending_queue_full",
                                   target_path=target_path)
        _emit_audit(audit_log, **{**audit_base, "status": "pending_confirmation",
                                   "pending_id": pid, "matching_pattern": flagged_pattern,
                                   "evidence": safe_evidence or None,
                                   "demotion_reason": park_demotion_reason,
                                   "injection_suspect": bool(injection_matches) or None})
        if flagged_pattern is not None:
            return ProposeResponse(
                status="pending_confirmation",
                pending_id=pid,
                matching_pattern=flagged_pattern,
                demotion_reason=park_demotion_reason,
                operator_prompt=(
                    f"Proposed edit to {target_path} was FLAGGED by the secret "
                    f"scanner (pattern: {flagged_pattern}). Review it via "
                    f"`kb pending` / `kb resolve {pid} --decision reject`, or "
                    f"`kb resolve {pid} --decision approve --override-secret-scan` "
                    f"only if this is a confirmed false positive."
                ),
            )
        if park_demotion_reason is not None:
            return ProposeResponse(
                status="pending_confirmation",
                pending_id=pid,
                demotion_reason=park_demotion_reason,
                operator_prompt=(
                    f"Proposed edit to {target_path} (pending_id={pid}) was "
                    f"DEMOTED to pending review by governed-lane write "
                    f"protection (reason: {park_demotion_reason}). Agents can "
                    f"propose; only a human can promote this write. Inform the "
                    f"operator that it awaits review -- do not attempt to "
                    f"bypass it. Run `kb pending` to inspect it, then "
                    f"`kb resolve {pid} --decision approve|reject`."
                ),
            )
        return ProposeResponse(
            status="pending_confirmation",
            pending_id=pid,
            proposal_text=postimage,
            operator_prompt=f"Proposed edit to {target_path}. Accept (y), edit, or reject (n)?",
        )

    if (
        confidence < confidence_threshold
        or not can_auto_commit
        or demotion_reason is not None
        or clean_contest is not None
    ):
        return _park(demotion_reason)

    # Serialized commit + CAS + validation + enqueue (items 1, 3, 4, 8).
    # governed_target_check (issue #112, codex round-2 blocker): the
    # in-worktree backstop re-judges the target's in-force state from its
    # CURRENT bytes on the refreshed base, closing the index-lag window the
    # tool-layer check above cannot see. Enabled exactly when protection is
    # on; a _WriteDemoted raised there parks the proposal below.
    rule_warnings: list[str] = []
    try:
        sha, push_state, _secret_override, blob = _commit_in_worktree(
            worktrees=worktrees, push_queue=push_queue, pending=pending,
            serializer=serializer or _DEFAULT_SERIALIZER, idx=idx,
            source_session=source_session, agent_identity=agent_identity,
            target_path=target_path, postimage=postimage,
            proposal_type="edit", subject=f"edit: {target_path}",
            target_tier=target_tier, confidence=confidence,
            operator_confirmed=False, principal=proposer_principal,
            base_commit=base_commit, base_blob_sha=base_blob_sha,
            target_file_hash=target_file_hash,
            push_meta={"source_session": source_session,
                       "agent_identity": agent_identity, "reason": reason},
            governed_target_check=governed_lane_protection_enabled(),
            writing_rules=writing_rules, writing_rule_sink=rule_warnings,
        )
    except _WriteDemoted as dem:
        return _park(dem.demotion_reason)
    except _WriteRejected as rej:
        resp = rej.response
        _emit_audit(audit_log, **{**audit_base, "status": resp.status,
                                   "reason": resp.reason or reason,
                                   "matching_pattern": resp.matching_pattern,
                                   "writing_rules": _rule_audit(
                                       resp.writing_rule_findings, "rejected")})
        return resp
    except PathLockBusyError:
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_path_lock_busy"})
        return ProposeResponse(status="rejected_path_lock_busy",
                               target_path=target_path)
    _emit_audit(audit_log, **{**audit_base, "status": "committed", "commit_sha": sha,
                               "blob_sha": blob,
                               "evidence": safe_evidence or None,
                               "injection_suspect": bool(injection_matches) or None,
                               "writing_rules": _rule_audit(rule_warnings, "warned")})
    return ProposeResponse(status="committed", commit_sha=sha, push_state=push_state,
                           writing_rule_findings=rule_warnings or None)


def kb_resolve_pending_fn(
    *,
    pending_id: str,
    decision: str,
    edited_text: str | None,
    worktrees: WorktreeRegistry,
    push_queue: PushQueue,
    pending: PendingQueue,
    source_session: str,
    agent_identity: str,
    audit_log: AuditLog | None = None,
    max_postimage_bytes: int = 0,
    serializer: WriteSerializer | None = None,
    idx: Index | None = None,
    override_secret_scan: bool = False,
    writing_rules: WritingRulesPolicy | None = None,
    principal: str = "",
) -> ResolvePendingResponse:
    """Resolve a pending proposal. ``override_secret_scan`` (default False) is
    the operator's explicit, conscious override of the issue #71 secret-
    scanning gate: when True and the resolved postimage (the original or, if
    supplied, ``edited_text``) matches a credential pattern, the commit
    proceeds anyway instead of being rejected ``rejected_secret_detected``, and
    the resulting audit event records that the override was used. This
    parameter exists ONLY on the operator resolve path -- neither
    ``kb_propose_memory_fn`` nor ``kb_propose_edit_fn`` accept it, so an agent
    can never self-authorize past a flagged auto-commit."""
    from data_olympus.pending import (
        ClaimFencedError,
        PendingAlreadyResolvedError,
    )

    # Before ANY side effect and before the first audit emission: an
    # unencodable identity suppressed the audit event for a resolve, which is
    # the decision surface that most needs a record of who acted.
    encoding_error = _reject_unencodable_identity(
        agent_identity=agent_identity, source_session=source_session,
        pending_id=pending_id, edited_text=edited_text,
    )
    if encoding_error is not None:
        return ResolvePendingResponse(
            status="rejected_invalid_encoding", reason=encoding_error,
        )

    audit_base: dict[str, Any] = {
        "event_type": "resolve",
        "principal": principal or None,
        "agent_identity": agent_identity,
        "source_session": source_session,
        "pending_id": pending_id,
    }
    if decision == "reject":
        try:
            pending.reject(pending_id)
        except PendingAlreadyResolvedError:
            # Lost the double-resolve race (item 5): another resolver already
            # decided this id. Surface a distinct status so the loser does not
            # report a second decision.
            _emit_audit(audit_log, **{**audit_base, "status": "already_resolved"})
            return ResolvePendingResponse(status="already_resolved")
        _emit_audit(audit_log, **{**audit_base, "status": "rejected"})
        return ResolvePendingResponse(status="rejected")
    if decision not in ("approve", "edit"):
        _emit_audit(audit_log, **{**audit_base, "status": "rejected_bad_decision"})
        return ResolvePendingResponse(status="rejected_bad_decision")

    # Capture provenance (issue #141): ``edited_text`` replaces the whole
    # proposed document, so an operator edit would drop the ``capture:`` label.
    # Re-attach the envelope stored in pending meta, on approve and on edit,
    # BEFORE the size cap and the secret scan below so both judge the bytes
    # that will actually be committed, and before the claim so the claim
    # records the digest of those bytes.
    edited_text = _with_capture_reattached(pending, pending_id, edited_text)

    # ``edited_text`` becomes the committed postimage, bypassing the cap the
    # propose path enforced on the original postimage (item 2). Enforce it here
    # too, with a distinct status so the operator sees WHY the edit was refused.
    # Checked BEFORE the atomic claim so a too-large edit leaves the pending entry
    # in place to be re-edited rather than silently dropped.
    if edited_text is not None and max_postimage_bytes > 0 and (
        len(edited_text.encode("utf-8")) > max_postimage_bytes
    ):
        _emit_audit(audit_log,
                    **{**audit_base, "status": "rejected_edited_text_too_large"})
        return ResolvePendingResponse(status="rejected_edited_text_too_large")

    # Scan the operator's replacement text BEFORE the claim. The commit
    # helper's own scan runs only after the entry is claimed, and a refused
    # write then restores it, so refusing here is what leaves the entry exactly
    # as it was. The claim itself records only a digest of the approved bytes,
    # never the text, so the claim record does not retain an edit either way.
    # The conscious operator override keeps its existing meaning: flagged
    # content may be committed, and is then written to the repository anyway.
    if edited_text is not None and not override_secret_scan:
        edited_scan = scan_postimage_for_secrets(postimage=edited_text)
        if not edited_scan.ok:
            assert edited_scan.match is not None
            reason = (
                f"secret pattern '{edited_scan.match.pattern_name}' "
                f"detected near line {edited_scan.match.line}"
            )
            _emit_audit(audit_log, **{**audit_base,
                                       "status": "rejected_secret_detected",
                                       "reason": reason,
                                       "matching_pattern": edited_scan.match.pattern_name})
            return ResolvePendingResponse(status="rejected_secret_detected", reason=reason)

    # Atomic claim that HOLDS the path lock + the claimed entry through the gates
    # (Codex round-2 Blocker B): a post-claim CAS/validation rejection puts the
    # entry back (restore_resolve) instead of losing the operator's proposal, and
    # no other write can grab the path in the claim->commit window. Exactly one
    # concurrent resolve of this id proceeds (item 5).
    try:
        resolved = pending.claim_for_resolve(pending_id, edited_text=edited_text)
    except PendingAlreadyResolvedError:
        _emit_audit(audit_log, **{**audit_base, "status": "already_resolved"})
        return ResolvePendingResponse(status="already_resolved")

    target_tier, _ = _classify(resolved.target_path)
    # issue #71: the resolved entry's target_path may itself be
    # credential-shaped (a legacy entry predating the propose-time path gate),
    # and audit_base flows into EVERY audit event this function emits,
    # including the rejection the commit helper is about to raise for exactly
    # that path. Redact it here so no audit event ever carries the raw value;
    # the commit helper re-scans the real path for the reject/override
    # decision itself.
    resolved_path_scan = scan_postimage_for_secrets(postimage=resolved.target_path)
    audit_base["target_path"] = (
        resolved.target_path if resolved_path_scan.ok else _REDACTED_PATH
    )
    audit_base["target_tier"] = target_tier
    try:
        audit_base["confidence"] = float(resolved.meta.get("confidence", 0.0))
    except (TypeError, ValueError):
        audit_base["confidence"] = None

    # Serialized commit + CAS (from the pending entry's base markers) + validation
    # + reset-on-late-failure, shared with the auto-commit path (items 1, 3, 4, 8).
    # hold_path_lock=True: the lock is already held from enqueue via the claim, so
    # _commit_in_worktree must not re-acquire it (would deadlock / raise busy).
    recorder = _ClaimRecorder(
        pending=pending, pending_id=pending_id, claim_token=resolved.claim_token,
    )
    rule_warnings: list[str] = []
    try:
        sha, push_state, secret_override, blob = _commit_in_worktree(
            claim_recorder=recorder,
            worktrees=worktrees, push_queue=push_queue, pending=pending,
            serializer=serializer or _DEFAULT_SERIALIZER, idx=idx,
            source_session=resolved.meta.get("source_session", source_session),
            agent_identity=resolved.meta.get("agent_identity", agent_identity),
            target_path=resolved.target_path, postimage=resolved.postimage,
            proposal_type=resolved.proposal_type,
            subject=f"resolve: {resolved.target_path}",
            target_tier=target_tier,
            confidence=float(resolved.meta.get("confidence", 0.0)),
            operator_confirmed=True, principal=principal,
            base_commit=resolved.base_commit,
            base_blob_sha=resolved.base_blob_sha,
            target_file_hash=resolved.target_file_hash,
            push_meta={},
            lock_owner=f"resolve:{pending_id}",
            hold_path_lock=True,
            secret_scan_override=override_secret_scan,
            writing_rules=writing_rules, writing_rule_sink=rule_warnings,
        )
    except _WriteRejected as rej:
        # Gate rejected BEFORE anything was written, so nothing committed. Put
        # the entry back so the operator can re-resolve it (the postimage is not
        # lost). The path lock stays held.
        with contextlib.suppress(ClaimFencedError):
            pending.restore_resolve(pending_id, claim_token=resolved.claim_token)
        resp = rej.response
        _emit_audit(audit_log, **{**audit_base, "status": resp.status,
                                   "reason": resp.reason,
                                   "matching_pattern": resp.matching_pattern,
                                   "writing_rules": _rule_audit(
                                       resp.writing_rule_findings, "rejected")})
        return ResolvePendingResponse(
            status=resp.status, reason=resp.reason,
            writing_rule_findings=resp.writing_rule_findings)
    except _WriteOutcomeUnknown:
        # A commit MAY exist. Do not restore: that would offer an
        # already-applied decision for approval a second time. The claim record
        # carries the unknown outcome and the write context, and the periodic
        # reconciliation searches for the claim-linked commit.
        _emit_audit(audit_log, **{**audit_base,
                                   "status": "outcome_unknown_pending_recovery"})
        raise
    except Exception:
        # The reviewer's named regression: this handler must NOT assume the
        # write failed. It restores ONLY when the write itself recorded a
        # provable non-commit; otherwise the claim is left for reconciliation,
        # which decides on evidence rather than on the shape of an exception.
        if recorder.last_outcome == "failed":
            with contextlib.suppress(Exception):
                pending.restore_resolve(
                    pending_id, claim_token=resolved.claim_token,
                )
        raise
    # Commit succeeded: consume the entry and release the lock. The commit is
    # durable regardless of push_state (which is surfaced truthfully below): even
    # an enqueue_failed_recovery_pending commit exists on the branch and is
    # republished by in-process/startup recovery, so re-resolving would duplicate
    # it -- the entry must be consumed, not restored (Codex round-4).
    if not recorder.finalize_attempted:
        # Normally already done inside the commit's own serializer acquisition,
        # which is what stops a reconciliation consuming the claim in between.
        # This remains for a commit helper that returned without recording.
        # Gated on ATTEMPTED, not on success: a finalize that already failed in
        # there is deliberately left to reconciliation, and retrying it here
        # would turn a successful write into an exception for its caller.
        with contextlib.suppress(Exception):
            pending.finalize_resolve(
                pending_id, resolved.target_path,
                claim_token=resolved.claim_token,
            )
    # secret_override is only non-None when the operator explicitly passed
    # override_secret_scan=True AND the scanner actually flagged something, so
    # the audit trail truthfully distinguishes "override requested but nothing
    # to override" from "a flagged write was consciously approved anyway".
    audit_extra: dict[str, Any] = {}
    if secret_override is not None:
        audit_extra["secret_scan_override"] = True
        audit_extra["matching_pattern"] = secret_override.pattern_name
    if rule_warnings:
        audit_extra["writing_rules"] = _rule_audit(rule_warnings, "warned")
    _emit_audit(audit_log, **{**audit_base, "status": "committed",
                               "commit_sha": sha,
                               "blob_sha": blob,
                               **audit_extra})
    return ResolvePendingResponse(status="committed", commit_sha=sha,
                                  push_state=push_state,
                                  writing_rule_findings=rule_warnings or None)


def _with_capture_reattached(
    pending: PendingQueue, pending_id: str, edited_text: str | None,
) -> str | None:
    """The text to commit on resolve, with the stored capture envelope kept.

    Returns ``edited_text`` unchanged when the entry is not a memory proposal
    carrying a well-formed envelope, or cannot be read here (the claim below
    then reports the entry's real state). On a plain approve, ``None`` is kept
    whenever the stored postimage already carries the envelope, which is the
    normal case, so the reviewed bytes are committed exactly.

    The envelope's ``derived_memory_hash`` is the one computed at propose time
    over the submitted text. It is deliberately not recomputed: when the
    operator edited the body, the mismatch is the record of that edit.
    """
    try:
        entry = pending.get(pending_id)
    except Exception:  # noqa: BLE001 - the claim decides not-found / resolved
        return edited_text
    if not isinstance(entry, Mapping) or entry.get("proposal_type") != "memory":
        return edited_text
    meta = entry.get("meta")
    envelope = project_capture(meta.get("capture")) if isinstance(meta, Mapping) else None
    original = entry.get("postimage")
    if envelope is None or not isinstance(original, str):
        return edited_text
    base = original if edited_text is None else edited_text
    attached = reattach_capture(base, envelope, original=original)
    if edited_text is None and attached == original:
        return None
    return attached


def _capture_or_none(value: object) -> CaptureEnvelope | None:
    """Tolerant model construction for a stored envelope: anything malformed
    reads as absent rather than failing the response it sits in."""
    envelope = project_capture(value)
    if envelope is None:
        return None
    try:
        return CaptureEnvelope(**envelope)
    except Exception:  # noqa: BLE001 - a read projection never raises
        return None


_PENDING_NOTE = (
    "This content is a PENDING proposal. It is not in force, it does not appear "
    "in kb_consult or any in_force retrieval, and it governs nothing until an "
    "operator approves it."
)


def kb_get_pending_fn(
    *,
    pending: PendingQueue,
    pending_id: str,
    principal_name: str,
    can_resolve: bool,
) -> PendingDetailResponse:
    """Read back the postimage of a parked proposal (issue #256).

    Ownership is the AUTHENTICATED PRINCIPAL recorded at propose time:

    - a principal that could RESOLVE the entry may read it, since it can
      already see the content by approving it, so withholding it protects
      nothing;
    - otherwise the caller's principal must be the one that made the proposal.

    ``source_session`` deliberately plays no part. An earlier version scoped on
    it, which was no boundary at all: the pending listing publishes
    ``source_session`` for every entry to any authenticated caller, so a reader
    could list the queue, copy somebody else's id and session, and ask for their
    draft. That was demonstrated in review, not theorised.

    An entry with no recorded proposer predates this field, so its ownership
    cannot be established and it is resolver-only rather than open.

    A postimage the secret scanner flagged is withheld from everyone except a
    resolver. The proposer already held that content, but handing it back turns
    the queue into a place to retrieve a credential from, and the entry's own
    metadata (the pattern name) is returned instead so the caller still learns
    why.
    """
    try:
        entry = pending.get(pending_id)
    except PendingNotFoundError:
        return PendingDetailResponse(
            status="not_found", pending_id=pending_id, note=_PENDING_NOTE,
        )
    # A record whose meta is not a mapping (damaged, or written by something
    # else) reads as carrying no metadata: no recorded proposer, so it is
    # resolver-only, and no capture.
    meta = entry.get("meta")
    if not isinstance(meta, Mapping):
        meta = {}
    owner = meta.get("proposer_principal") or ""
    if not can_resolve and (not owner or owner != principal_name):
        return PendingDetailResponse(
            status="forbidden", pending_id=pending_id,
            note="a parked proposal is readable by the principal that made it, "
                 "or by a principal that could resolve it",
        )
    if not can_resolve and meta.get("secret_scan_flagged"):
        return PendingDetailResponse(
            status="forbidden_secret_flagged", pending_id=pending_id,
            matching_pattern=meta.get("matching_pattern"),
            note="the secret scanner flagged this postimage, so it is readable "
                 "only by a principal that could resolve it",
        )
    # Same read-side guard the listing applies, for the same reason: a record
    # written BEFORE the write-side fix, or by anything else, must not make
    # this route unrenderable. The stored proposal is not modified.
    return PendingDetailResponse(
        status="ok",
        pending_id=pending_id,
        in_force=False,
        note=_PENDING_NOTE,
        target_path=_render_safe(entry.get("target_path")),
        proposal_type=entry.get("proposal_type"),
        postimage=_render_safe(entry.get("postimage")),
        created_at=entry.get("enqueued_at"),
        reason=_render_safe(meta.get("reason")),
        matching_pattern=_render_safe(meta.get("matching_pattern")),
        # issue #141: the capture envelope, already shown by the listing to
        # every authenticated principal, so this adds no exposure. Malformed
        # stored meta reads as None.
        capture=_capture_or_none(meta.get("capture")),
    )


def kb_list_pending_fn(*, pending: PendingQueue) -> PendingListResponse:
    return PendingListResponse(
        pending=[
            PendingEntry(
                pending_id=e["pending_id"],
                state=e.get("state", "pending"),
                proposal_type=e["proposal_type"],
                target_path=e["target_path"],
                confidence=e.get("confidence"),
                agent_identity=e.get("agent_identity"),
                created_at=e["created_at"],
                secret_scan_flagged=e.get("secret_scan_flagged", False),
                matching_pattern=e.get("matching_pattern"),
                # issue #109: provenance kb_pending already persisted but did
                # not surface until now.
                source_session=e.get("source_session"),
                reason=e.get("reason"),
                evidence=e.get("evidence"),
                demotion_reason=e.get("demotion_reason"),
                injection_suspect=e.get("injection_suspect", False),
                injection_patterns=e.get("injection_patterns"),
                intent=e.get("intent"),
                contest=(
                    ContestDetail(**e["contest"])
                    if e.get("contest") is not None
                    else None
                ),
                # issue #141: tolerant, so one malformed record never takes
                # the listing down.
                capture=_capture_or_none(e.get("capture")),
            )
            for e in pending.list()
        ]
    )
