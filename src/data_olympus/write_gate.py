"""Write-path integrity gates: serialization lock, CAS enforcement, and the
content-validation gate (0.3.0 epic #72, scope items 1, 3, 4, 8).

These are the checks that make the project's headline write-safety claims true.
They run on the auto-commit path (``tools_write``) AND the operator-resolve path
so both surfaces share one policy.

- ``WriteSerializer``: a process-wide re-entrant lock. Write volume is
  rate-limited, so a single global mutex around the write -> git add -> commit ->
  enqueue critical section is cheap and eliminates the interleave where thread
  A's commit sweeps thread B's staged file. Per-path advisory locks live in the
  pending queue (``PendingQueue.path_lock``) and are shared between this path and
  the pending queue.
- ``check_cas``: enforce a caller-supplied base marker (``base_commit`` /
  ``base_blob_sha`` / ``target_file_hash``) against the CURRENT content of the
  target on the worktree's refreshed base. When no marker is supplied, behavior
  is unchanged.
- ``validate_postimage``: format-level validation of the postimage bytes plus a
  duplicate-id check against the live index, so a malformed / forged document
  never reaches the upstream trunk (a duplicate id makes every subsequent index
  rebuild fail: one bad write -> persistent degraded state).
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from data_olympus.format.frontmatter import parse_frontmatter
from data_olympus.format.validate import RESERVED, TIERS, TYPES, is_inbox_path
from data_olympus.managed_skills import MAX_BYTES, skill_name

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from data_olympus.index import Index

_log = logging.getLogger("data_olympus.write_gate")

# The status vocabulary the write gate enforces. Mirrors validate.STATUSES but
# includes ``approved`` (the real KB uses it for accepted decisions; see
# validate.IN_FORCE_STATUSES) so a legitimate ``approved`` document is not
# rejected as an invalid enum value.
_WRITE_STATUSES = frozenset(
    {"draft", "active", "deprecated", "superseded", "proposed", "accepted",
     "rejected", "approved"}
)


class WriteSerializer:
    """Process-wide re-entrant write lock (scope item 1).

    A single instance is shared by every write path so the write -> git add ->
    commit -> enqueue critical section never interleaves across threads. Re-entrant
    so a future nested acquire (e.g. resolve calling a helper that also locks)
    does not self-deadlock. Held only for the brief duration of a commit; the
    per-path advisory lock (pending queue) provides the finer-grained guarantee
    that a path with a pending proposal cannot be auto-committed concurrently."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

    def __enter__(self) -> WriteSerializer:
        self._lock.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self._lock.release()


@dataclass(frozen=True, slots=True)
class CasResult:
    """Outcome of a compare-and-swap base check."""

    ok: bool
    reason: str = ""


def _blob_sha(content: bytes) -> str:
    """git blob object id of ``content`` (git hashes ``blob <len>\\0<content>``)."""
    header = f"blob {len(content)}\0".encode()
    return hashlib.sha1(header + content).hexdigest()  # noqa: S324 - git uses sha1


def _is_enforceable_base_commit(base_commit: str | None) -> bool:
    """A base_commit is enforceable when it names a SPECIFIC commit the caller
    read the target from. The sentinel ``HEAD`` (and empty/None) means "whatever
    the current base is" and carries no per-file expectation, so it is advisory
    only. A pinned sha / ref is enforceable."""
    if not base_commit:
        return False
    return base_commit.strip().upper() != "HEAD"


def check_cas(
    *,
    worktree_path: str,
    target_path: str,
    base_commit: str | None,
    base_blob_sha: str | None,
    target_file_hash: str | None,
) -> CasResult:
    """Compare the caller's base markers against the CURRENT target content on the
    worktree's refreshed base (scope item 3).

    Semantics:

    - If NO enforceable marker is supplied (``base_commit`` is None/""/``HEAD`` AND
      ``base_blob_sha``/``target_file_hash`` are falsy), CAS is a no-op and returns
      ok: this preserves the pre-0.3.0 behavior for callers that did not opt in.
    - ``base_blob_sha``: the git blob id the caller believed the target held. We
      compute the blob id of the target's current bytes on the worktree and
      require equality. A target that does not yet exist matches only an empty
      base_blob_sha (i.e. the caller must not claim a base for a new file).
    - ``target_file_hash``: a sha256 of the current file bytes (an alternative
      marker some clients send). Same equality rule.
    - ``base_commit`` naming a SPECIFIC commit (not the ``HEAD`` sentinel) is
      ENFORCED: the blob the target had at ``base_commit`` must equal the target's
      current blob on the refreshed base. This closes the bypass where a caller
      supplied only ``base_commit`` (the required field) and CAS silently no-oped
      (Codex Blocker 3). ``HEAD`` remains advisory because it means "the current
      base", which carries no stale-detection expectation.

    A mismatch returns ok=False with a machine-readable ``reason`` so the caller
    rejects ``rejected_stale_base`` rather than committing."""
    has_blob = bool(base_blob_sha)
    has_file_hash = bool(target_file_hash)
    has_commit = _is_enforceable_base_commit(base_commit)
    if not has_blob and not has_file_hash and not has_commit:
        return CasResult(ok=True)

    real = os.path.join(worktree_path, target_path)
    current: bytes | None = None
    if os.path.isfile(real):
        with open(real, "rb") as f:
            current = f.read()
    current_blob = _blob_sha(current) if current is not None else ""

    if has_blob and current_blob != base_blob_sha:
        return CasResult(
            ok=False,
            reason=(
                f"base_blob_sha mismatch: caller={base_blob_sha} "
                f"current={current_blob or '<absent>'}"
            ),
        )
    if has_file_hash:
        actual_h = (
            hashlib.sha256(current).hexdigest() if current is not None else ""
        )
        if actual_h != target_file_hash:
            return CasResult(
                ok=False,
                reason=(
                    f"target_file_hash mismatch: caller={target_file_hash} "
                    f"current={actual_h or '<absent>'}"
                ),
            )
    if has_commit:
        # The blob the caller read at base_commit must still be the current blob.
        # base_commit is None-checked by _is_enforceable_base_commit.
        assert base_commit is not None
        if not _commit_exists(worktree_path, base_commit):
            # An unknown/unreachable pinned commit is not an enforceable base: it
            # cannot vouch for the current content, so reject rather than silently
            # passing (a "" base blob would otherwise match a "" absent-target blob
            # and let a stale write through -- Codex round-2 Concern 1).
            return CasResult(
                ok=False,
                reason=f"base_commit unknown/unreachable: {base_commit}",
            )
        base_blob = _git_blob_at(worktree_path, base_commit, target_path)
        if base_blob != current_blob:
            return CasResult(
                ok=False,
                reason=(
                    f"base_commit mismatch: content at {base_commit} "
                    f"(blob={base_blob or '<absent>'}) differs from current "
                    f"(blob={current_blob or '<absent>'})"
                ),
            )
    return CasResult(ok=True)


def _commit_exists(worktree_path: str, commit: str) -> bool:
    """True if ``commit`` resolves to a commit object in the worktree."""
    result = subprocess.run(
        ["git", "-C", worktree_path, "rev-parse", "--verify", "--quiet",
         f"{commit}^{{commit}}"],
        check=False, capture_output=True, text=True,
    )
    return result.returncode == 0


def _git_blob_at(worktree_path: str, commit: str, target_path: str) -> str:
    """The git blob id of ``target_path`` as of ``commit`` in the worktree, or ""
    if the path did not exist there (or the commit is unknown). Uses
    ``git rev-parse <commit>:<path>`` which prints the blob object id directly."""
    result = subprocess.run(
        ["git", "-C", worktree_path, "rev-parse", f"{commit}:{target_path}"],
        check=False, capture_output=True, text=True,
    )
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


@dataclass(frozen=True, slots=True)
class ValidationResult:
    """Outcome of the content-validation gate."""

    ok: bool
    errors: tuple[dict[str, str], ...] = ()


def _is_reserved(target_path: str) -> bool:
    return PurePosixPath(target_path).name in RESERVED


def _target_path_exists(
    target_path: str, *, idx: Index | None, worktree_path: str | None,
) -> bool:
    """True when ``target_path`` already names a document known to the live
    index or present in the worktree's committed tree -- i.e. this write is an
    EDIT to an existing document rather than the creation of a NEW one.

    Checked against the same two sources the duplicate-id check below already
    consults (index first, then the worktree tree), so a same-session
    new-then-edit sequence is classified correctly even before the index has
    rebuilt. Fails open toward "exists" only in the sense that either source
    finding the path is conclusive; finding it in NEITHER source means the
    write is treated as creating a new document (issue #114)."""
    if idx is not None:
        try:
            index_map = idx.id_to_path_map()
        except Exception:  # noqa: BLE001 - index read must never fail-closed here
            index_map = {}
        if isinstance(index_map, dict) and target_path in index_map.values():
            return True
    if worktree_path is not None:
        real = os.path.join(worktree_path, target_path)
        if os.path.isfile(real):
            return True
    return False


def _effective_doc_id(fm: dict[str, object], target_path: str) -> str:
    """The id the indexer will assign to ``target_path``: the explicit
    frontmatter ``id`` when present and a plain string, else the path-derived id.

    This mirrors ``index.build`` (``doc_id = doc.id or _derive_id_from_path(rel)``)
    and ``markdown_parse.parse_file`` (which drops an id containing ``:``), so the
    duplicate-id gate reasons about the SAME id the rebuild will compute. A
    path-derived id lets the gate catch a NEW file whose derived id collides with
    an existing explicit id (Codex Blocker 1)."""
    from data_olympus.index import _derive_id_from_path

    raw = fm.get("id")
    if isinstance(raw, str) and raw and ":" not in raw:
        return raw
    return _derive_id_from_path(Path(target_path))


_OID_RE = re.compile(rb"[0-9a-f]{40}|[0-9a-f]{64}")


class SnapshotUnavailable(Exception):
    """The committed tree the write lands on could not be read completely."""


class CommitSnapshot:
    """Read-only view of one commit's concept files (issue #259).

    Pinned to the worktree HEAD commit resolved on first use. Every read comes
    from that commit (never the filesystem, the index or a pending entry), with
    at most three git subprocesses for the whole transaction: ``rev-parse``,
    ``ls-tree -r -z`` and one ``cat-file --batch`` fed object ids. Object ids,
    not paths, cross the batch boundary, so any committed filename is safe. Any
    failure raises :class:`SnapshotUnavailable` and is cached, so a transaction
    sees one consistent answer without retrying git."""

    def __init__(self, worktree_path: str) -> None:
        self._worktree_path = worktree_path
        self._sha: str | None = None
        self._frontmatter: dict[str, dict[str, object]] | None = None
        self._failure: SnapshotUnavailable | None = None

    def _git(self, *args: str, input_bytes: bytes | None = None) -> bytes:
        try:
            result = subprocess.run(
                ["git", "-C", self._worktree_path, *args],
                input=input_bytes, capture_output=True, check=False,
            )
        except Exception as exc:  # noqa: BLE001 - any spawn failure is unavailability
            raise SnapshotUnavailable(f"git {args[0]} could not run: {exc}") from exc
        if result.returncode != 0:
            raise SnapshotUnavailable(f"git {args[0]} exited {result.returncode}")
        return bytes(result.stdout)

    def _ensure(self) -> None:
        if self._failure is not None:
            raise self._failure
        if self._frontmatter is not None:
            return
        try:
            self._load()
        except SnapshotUnavailable as exc:
            self._failure = exc
            raise
        except Exception as exc:  # noqa: BLE001 - any parsing surprise is unavailability
            self._failure = SnapshotUnavailable(f"committed tree unreadable: {exc}")
            raise self._failure from exc

    def _load(self) -> None:
        from data_olympus.index import _is_excluded

        sha = self._git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        listing = self._git("ls-tree", "-r", "-z", sha)
        oids: list[tuple[str, str]] = []
        for record in listing.split(b"\0"):
            if not record:
                continue
            meta, _sep, raw_path = record.partition(b"\t")
            parts = meta.split(b" ")
            if len(parts) != 3 or not raw_path:
                raise SnapshotUnavailable("unexpected ls-tree record")
            _mode, obj_type, raw_oid = parts
            if not _OID_RE.fullmatch(raw_oid):
                raise SnapshotUnavailable("unexpected ls-tree object id")
            path = raw_path.decode("utf-8", errors="surrogateescape")
            if obj_type != b"blob" or not path.endswith(".md"):
                continue
            if _is_excluded(Path(path)):
                continue
            oids.append((path, raw_oid.decode()))
        frontmatter: dict[str, dict[str, object]] = {}
        if oids:
            request = "".join(f"{oid_hex}\n" for _path, oid_hex in oids).encode()
            out = self._git("cat-file", "--batch", input_bytes=request)
            pos = 0
            for path, oid_hex in oids:
                header_end = out.find(b"\n", pos)
                if header_end < 0:
                    raise SnapshotUnavailable("short cat-file output")
                header = out[pos:header_end].split(b" ")
                if (len(header) != 3 or header[0].decode() != oid_hex
                        or header[1] != b"blob" or not header[2].isdigit()):
                    raise SnapshotUnavailable("a committed concept file could not be read")
                start = header_end + 1
                end = start + int(header[2])
                if end + 1 > len(out) or out[end:end + 1] != b"\n":
                    raise SnapshotUnavailable("malformed cat-file output")
                try:
                    fm, _body = parse_frontmatter(out[start:end].decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    fm = {}
                frontmatter[path] = fm if isinstance(fm, dict) else {}
                pos = end + 1
            if pos != len(out):
                raise SnapshotUnavailable("unexpected trailing cat-file output")
        self._sha = sha
        self._frontmatter = frontmatter

    @property
    def sha(self) -> str:
        self._ensure()
        assert self._sha is not None
        return self._sha

    def paths(self) -> frozenset[str]:
        self._ensure()
        assert self._frontmatter is not None
        return frozenset(self._frontmatter)

    def frontmatter(self, path: str) -> dict[str, object] | None:
        """Parsed frontmatter at ``path``: None when the path is not a concept
        file in the commit, ``{}`` when present but unparseable."""
        self._ensure()
        assert self._frontmatter is not None
        return self._frontmatter.get(path)

    def path_to_effective_id(self) -> dict[str, str]:
        self._ensure()
        assert self._frontmatter is not None
        return {p: _effective_doc_id(fm, p) for p, fm in self._frontmatter.items()}


SNAPSHOT_DEPENDENT_CODES: frozenset[str] = frozenset({
    "missing_status",
    "unresolved_supersedes_target",
    "unresolved_superseded_by_target",
    "malformed_supersedes",
    "malformed_superseded_by",
    "unresolved_derived_from_target",
    "malformed_derived_from",
    "unresolved_target_unverifiable",
})
"""Validation codes whose answer depends on the committed tree, so an
index-only prediction must not treat them as a certain rejection."""

_RELATIONSHIP_FIELDS: tuple[tuple[str, str, str], ...] = (
    ("supersedes", "unresolved_supersedes_target", "malformed_supersedes"),
    ("superseded_by", "unresolved_superseded_by_target", "malformed_superseded_by"),
    # Issue #300: a new `derived_from` edge must resolve like a supersession
    # target. Retirement of a source never rejects a write; it is surfaced by
    # kb_get and kb lint only.
    ("derived_from", "unresolved_derived_from_target", "malformed_derived_from"),
)

# Relationship fields authored as a scalar id or a list of ids. Every other
# relationship field in _RELATIONSHIP_FIELDS (`superseded_by`) is scalar only.
_LIST_OR_SCALAR_FIELDS: frozenset[str] = frozenset({"supersedes", "derived_from"})


def _strict_equal(
    left: object, right: object, _seen: set[tuple[int, int]] | None = None,
) -> bool:
    """Type-exact recursive equality for the unchanged-malformed exemption.

    ``1`` differs from ``True`` and ``1.0`` at every depth, including mapping
    keys and set members. Lists and tuples (``!!pairs`` / ``!!omap`` load as
    lists of tuples) compare in order; mappings and sets compare regardless of
    order. ``NaN`` equals ``NaN`` so an unchanged legacy value keeps passing.
    Self-referencing YAML (aliases) is safe: a container pair already under
    comparison is treated as equal."""
    if type(left) is not type(right):
        return False
    if isinstance(left, float) and isinstance(right, float):
        return left == right or (math.isnan(left) and math.isnan(right))
    if not isinstance(left, (list, tuple, dict, set, frozenset)):
        return left == right
    seen = _seen if _seen is not None else set()
    pair = (id(left), id(right))
    if pair in seen:
        return True
    seen.add(pair)
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _strict_equal(a, b, seen) for a, b in zip(left, right, strict=True))
    if isinstance(left, dict) and isinstance(right, dict):
        return _match_unordered(
            list(left.items()), list(right.items()), seen)
    if isinstance(left, (set, frozenset)) and isinstance(right, (set, frozenset)):
        return _match_unordered(
            [(v, None) for v in left], [(v, None) for v in right], seen)
    return False


def _match_unordered(
    left: list[tuple[object, object]],
    right: list[tuple[object, object]],
    seen: set[tuple[int, int]],
) -> bool:
    """Pair every (key, value) on the left with a distinct type-exact equal pair
    on the right."""
    if len(left) != len(right):
        return False
    unmatched = list(right)
    for lkey, lvalue in left:
        for i, (rkey, rvalue) in enumerate(unmatched):
            if _strict_equal(lkey, rkey, seen) and _strict_equal(lvalue, rvalue, seen):
                del unmatched[i]
                break
        else:
            return False
    return not unmatched


def _relationship_targets(field: str, value: object) -> tuple[list[str], bool]:
    """Targets of a present, non-null relationship field exactly as authored,
    and whether the shape is malformed. A blank or whitespace-only string is not
    a concept id and makes the value malformed in either shape."""
    if field in _LIST_OR_SCALAR_FIELDS:
        items = [value] if isinstance(value, str) else value
        if not isinstance(items, list) or not all(isinstance(v, str) for v in items):
            return [], True
    else:
        if not isinstance(value, str):
            return [], True
        items = [value]
    if any(not v.strip() for v in items):
        return [], True
    return list(items), False


def _safe_target(target: str) -> str:
    scan = scan_postimage_for_secrets(postimage=target)
    if scan.ok:
        return f"'{target}'"
    assert scan.match is not None
    return f"[redacted: secret pattern '{scan.match.pattern_name}']"


def _result_membership(
    snapshot: CommitSnapshot,
    target_path: str,
    postimage_fm: dict[str, object],
    transaction: Mapping[str, str] | None,
) -> set[str]:
    """Effective ids present in the commit being made: the parent's per-path
    ids with every written path replaced by its postimage's id. Derived by path,
    so an id another untouched path still carries stays present."""
    from data_olympus.index import _is_excluded

    owners = dict(snapshot.path_to_effective_id())
    writes: dict[str, dict[str, object]] = {}
    for path, text in (transaction or {}).items():
        try:
            fm, _body = parse_frontmatter(text)
        except ValueError:
            fm = {}
        writes[path] = fm if isinstance(fm, dict) else {}
    writes[target_path] = postimage_fm
    for path, fm in writes.items():
        if not path.endswith(".md") or _is_excluded(Path(path)):
            owners.pop(path, None)
            continue
        owners[path] = _effective_doc_id(fm, path)
    return set(owners.values())


def _supersession_errors(
    fm: dict[str, object],
    target_path: str,
    snapshot: CommitSnapshot,
    transaction: Mapping[str, str] | None,
) -> list[dict[str, str]]:
    """Issue #259: a write may not newly introduce a ``supersedes`` or
    ``superseded_by`` target (or, issue #300, a ``derived_from`` target) that
    is absent from the commit being made, nor a newly malformed value. Targets
    and malformed values carried over unchanged from the committed version of
    the same path keep passing."""
    present = [field for field, _unresolved, _malformed in _RELATIONSHIP_FIELDS
               if fm.get(field) is not None]
    if not present:
        return []
    unverifiable = {
        "field": present[0], "code": "unresolved_target_unverifiable",
        "message": ("unresolved_target_unverifiable: the committed tree could not "
                    "be read, so relationship targets cannot be verified; retry"),
    }
    try:
        preimage = snapshot.frontmatter(target_path) or {}
    except SnapshotUnavailable:
        return [unverifiable]
    errors: list[dict[str, str]] = []
    added: list[tuple[str, str, str]] = []
    for field, unresolved_code, malformed_code in _RELATIONSHIP_FIELDS:
        post = fm.get(field)
        if post is None:
            continue
        pre = preimage.get(field)
        post_targets, post_malformed = _relationship_targets(field, post)
        if post_malformed:
            if pre is None or not _strict_equal(post, pre):
                expected = ("a concept id string or a list of concept id strings"
                            if field in _LIST_OR_SCALAR_FIELDS
                            else "a single concept id string")
                errors.append({
                    "field": field, "code": malformed_code,
                    "message": f"{malformed_code}: '{field}' must be {expected}",
                })
            continue
        pre_targets: list[str] = []
        if pre is not None:
            candidate, pre_malformed = _relationship_targets(field, pre)
            pre_targets = [] if pre_malformed else candidate
        known = set(pre_targets)
        added.extend((field, unresolved_code, t) for t in post_targets if t not in known)
    if not added:
        return errors
    try:
        membership = _result_membership(snapshot, target_path, fm, transaction)
    except SnapshotUnavailable:
        return [*errors, unverifiable]
    for field, code, target in added:
        if target not in membership:
            errors.append({
                "field": field, "code": code,
                "message": (f"{code}: '{field}' references {_safe_target(target)}, which "
                            "is not a committed document; approve or create it first"),
            })
    return errors


def _worktree_id_map(worktree_path: str) -> dict[str, str]:
    """``{doc_id: path}`` for every non-excluded ``.md`` file COMMITTED in the
    worktree's current HEAD tree (Codex Blocker 1, concurrent case).

    The live index rebuilds only on the git_pull_loop, so two auto-commits that
    introduce the same NEW id in quick succession both pass an ``idx``-only check
    (neither is indexed yet) and then break the next rebuild. Scanning the
    worktree tree (which already contains the first commit by the time the second
    validates, because the write lock serializes them) closes that window. Returns
    {} on any git error (fail open on the tree scan; the idx check still applies)."""
    try:
        mapping = CommitSnapshot(worktree_path).path_to_effective_id()
    except SnapshotUnavailable:
        return {}
    return {doc_id: path for path, doc_id in mapping.items()}


def validate_postimage(
    *,
    target_path: str,
    postimage: str,
    idx: Index | None,
    worktree_path: str | None = None,
    snapshot: CommitSnapshot | None = None,
    transaction: Mapping[str, str] | None = None,
) -> ValidationResult:
    """Format-level validation of ``postimage`` before it is committed (item 4).

    Rejects, with machine-readable errors, the failure classes that either break
    parsing or corrupt the index on the next rebuild:

    - **Malformed YAML frontmatter.** A block opened but never closed, or one that
      does not parse to a mapping, currently commits and then breaks the index
      build. Rejected as ``invalid_frontmatter``.
    - **Invalid enum value.** ``type`` / ``status`` / ``tier`` present but outside
      the controlled vocabulary. Rejected as ``invalid_enum``. (Other missing
      required fields are NOT rejected here: memory-inbox documents legitimately
      carry no ``id``/``type``/``tier`` and derive their id from the path. The
      gate blocks documents that are actively malformed, not merely sparse.)
    - **Missing status on a NEW document (issue #114).** ``status`` has always
      been a required field (SPEC.md section 4.2) and a ``kb lint`` error, but
      the write path historically let a brand-new status-less document through
      (the enum check above only fires when ``status`` is PRESENT and invalid).
      A NEW, non-reserved, non-memory-inbox document (one that does not already
      exist per :func:`_target_path_exists`) missing ``status`` is rejected as
      ``missing_status``. Editing an EXISTING status-less document (one that
      predates this check) remains allowed with no ``status`` required, so an
      operator can migrate a legacy corpus incrementally -- see the maintenance
      ledger (issue #113) for the migration vehicle that tracks the backlog.
      Reserved filenames stay fully schema-exempt (as above); memory-inbox
      documents are exempt here too, since every server-rendered memory already
      stamps ``status: proposed`` (issue #109) -- this exemption preserves that
      behavior rather than changing it.
    - **Duplicate / forged id.** The EFFECTIVE id the rebuild will assign (explicit
      frontmatter ``id`` or the path-derived id) already belongs to a DIFFERENT
      path, in the live index OR in the worktree's committed tree. A duplicate id
      makes every subsequent index rebuild raise ``DuplicateIdError``: one bad
      write puts the server in a persistent degraded state. Rejected as
      ``duplicate_id``. An id that resolves to the SAME path (a legitimate
      edit-in-place) is allowed. This applies to reserved files too, since the
      indexer still assigns them an id.

    The concept-schema exemption for reserved filenames (``index.md`` / ``log.md``
    / ``template.md``, SPEC section 4.2) suppresses only the enum checks, NOT the
    duplicate-id check.
    """
    errors: list[dict[str, str]] = []
    if snapshot is None and worktree_path is not None:
        snapshot = CommitSnapshot(worktree_path)

    # 1. Frontmatter must parse. parse_frontmatter raises ValueError on an
    # unterminated block or a non-mapping block; either is a hard reject.
    try:
        fm, body = parse_frontmatter(postimage)
    except ValueError as exc:
        return ValidationResult(
            ok=False,
            errors=({"field": "frontmatter", "code": "invalid_frontmatter",
                     "message": str(exc)},),
        )

    if target_path.startswith("skills/") or fm.get("type") == "skill":
        name = skill_name(target_path)
        description = fm.get("description")
        if (not name or fm.get("name") != name or fm.get("id") != name
                or fm.get("type") != "skill" or not isinstance(description, str)
                or not description.strip() or not body.strip()
                or len(postimage.encode()) > MAX_BYTES):
            errors.append({
                "field": "skill", "code": "invalid_skill",
                "message": "use skills/kb-<name>/SKILL.md with matching id and name, "
                           "type skill, description and body (32 KiB maximum)",
            })

    # 2. Enum values, when present, must be in vocabulary. Reserved files are
    # schema-exempt from this check (but NOT from the duplicate-id check below).
    if not _is_reserved(target_path):
        for field, allowed in (("type", TYPES), ("status", _WRITE_STATUSES),
                               ("tier", TIERS)):
            value = fm.get(field)
            if value is not None and value not in allowed:
                errors.append({
                    "field": field, "code": "invalid_enum",
                    "message": f"invalid {field} '{value}' "
                               f"(allowed: {sorted(allowed)})",
                })

    # 2b. Missing status on a NEW document (issue #114). See the docstring
    # above for the reserved / memory-inbox exemptions and the migration
    # rationale. Only fires when the document does NOT already exist (an edit
    # to a legacy status-less doc is unaffected).
    if (
        not _is_reserved(target_path)
        and not is_inbox_path(target_path)
        and fm.get("status") is None
        and not _target_path_exists(target_path, idx=idx, worktree_path=worktree_path)
    ):
        errors.append({
            "field": "status", "code": "missing_status",
            "message": (
                f"new document '{target_path}' is missing required field "
                f"'status' (SPEC.md section 4.2); editing an existing "
                f"status-less document is still allowed during migration"
            ),
        })

    # 3. Duplicate / forged id against BOTH the live index and the worktree tree,
    # using the EFFECTIVE id (explicit or path-derived) so a new file whose derived
    # id collides with an existing explicit id is caught, and so a same-new-id race
    # between two serialized commits is caught (the first is already committed in
    # the tree when the second validates).
    effective_id = _effective_doc_id(fm, target_path)
    collision_path: str | None = None
    if effective_id:
        if idx is not None:
            try:
                index_map = idx.id_to_path_map()
            except Exception:  # noqa: BLE001 - index read must never fail-closed here
                index_map = {}
            if isinstance(index_map, dict):
                other = index_map.get(effective_id)
                if other is not None and other != target_path:
                    collision_path = other
        if collision_path is None and snapshot is not None:
            try:
                tree_owners = snapshot.path_to_effective_id()
            except SnapshotUnavailable:
                tree_owners = {}  # duplicate detection stays fail-open
            for other_path, other_id in tree_owners.items():
                if other_id == effective_id and other_path != target_path:
                    collision_path = other_path
                    break
    if collision_path is not None:
        errors.append({
            "field": "id", "code": "duplicate_id",
            "message": f"id '{effective_id}' already used by '{collision_path}'",
        })

    # 4. Supersession targets (issue #259): only where the committed tree is known.
    if snapshot is not None and not _is_reserved(target_path):
        errors.extend(_supersession_errors(fm, target_path, snapshot, transaction))

    if errors:
        return ValidationResult(ok=False, errors=tuple(errors))
    return ValidationResult(ok=True)


def reset_worktree(worktree_path: str) -> None:
    """Discard any staged/working changes in the worktree (scope item 8).

    Ordering-of-side-effects fix: if a write fails a late gate (CAS, validation,
    or trailer/message validation) AFTER the postimage was written and
    ``git add``-ed, the staged file would otherwise be swept into the session's
    NEXT commit. A hard reset to HEAD leaves no staged leftovers so a rejected
    write is a true no-op. Best-effort: a reset failure is logged by the caller,
    not raised, because the primary rejection is what must surface."""
    subprocess.run(
        ["git", "-C", worktree_path, "reset", "--hard", "HEAD"],
        check=True, capture_output=True,
    )


# --- secret-scanning gate (issue #71) --------------------------------------
#
# Scans a postimage for credential-shaped content BEFORE it is committed, so a
# leaked credential in an agent-captured memory/edit/bootstrap file never
# becomes a permanent git object on the hosted remote. Every regex below is a
# bounded, non-backtracking character-class match (no nested quantifiers over
# overlapping alternatives), so a large postimage cannot trigger catastrophic
# backtracking (ReDoS).
#
# REDACTION IS THE POINT of this module: callers must only ever surface
# ``SecretMatch.pattern_name`` and ``SecretMatch.line`` (an approximate,
# 1-indexed line number) to a tool response, pending meta, audit event, or log
# line. The matched substring itself never leaves ``scan_postimage_for_secrets``.


@dataclass(frozen=True, slots=True)
class SecretMatch:
    """One detected secret occurrence. Carries ONLY the pattern name and an
    approximate line number, never the matched text."""

    pattern_name: str
    line: int


@dataclass(frozen=True, slots=True)
class SecretScanResult:
    """Outcome of scanning a postimage for credential-shaped content."""

    ok: bool
    match: SecretMatch | None = None


_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:(?:RSA|EC|OPENSSH|DSA|PGP) )?PRIVATE KEY-----"
)
# gh[oprsu]_ covers ghp_/gho_/ghs_/ghr_/ghu_ in one alternation; github_pat_ is
# a distinct, longer-lived token format introduced later. Both are grouped under
# one pattern name since the issue treats them as a single "GitHub tokens"
# class.
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:gh[oprsu]_[A-Za-z0-9]{20,255}|github_pat_[A-Za-z0-9_]{20,255})\b"
)
# AKIA is a long-lived access key id; ASIA is the temporary/session form issued
# by STS. Both are access key ids and leak the same way, so they share a class.
#
# Known limit, inherited from the key shape rather than introduced here: a
# 20-character all-caps word beginning with one of the prefixes is
# indistinguishable from a key id (``ASIAPACIFICREGIONXYZ`` matches). Requiring
# a digit among the 16 would exclude it, but a key id is drawn from uppercase
# letters and digits, and a digit-free one is on the order of a percent of all
# ids -- far too common to reject. Missing a real credential is the worse
# failure, so the shape stays as AWS documents it.
_AWS_ACCESS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
# LLM provider API keys. Users of this project hold these by definition -- an
# agent-facing knowledge base is configured with at least one of them -- so they
# are the credential class most likely to end up pasted into a memory. Grouped
# into one class because they leak identically and a caller only needs to know
# "an LLM provider key is in this postimage".
#
# The bare ``sk-`` alternative last also covers OpenAI-compatible gateways that
# mint keys in the same shape (LiteLLM, vLLM, LocalAI). It cannot swallow the
# prefixed forms above it: ``[A-Za-z0-9]`` excludes the hyphen, so ``sk-ant-``
# stops after three characters, far short of the 32 required.
#
# The boundaries exclude only ALPHANUMERICS, rather than using ``\b``. ``_`` is a
# word character, so ``\b`` cannot fire between ``_`` and the first letter of a
# prefix: an otherwise detectable key wrapped in Markdown emphasis (``_KEY_``)
# was invisible to this pattern, for every alternative. The same shape occurs in
# YAML flow keys, dunder names, and any prose that underscores a value. Excluding
# alphanumerics rejects an immediately preceding ASCII letter or digit
# (``xsk-ant-...`` does not match) while letting a delimiter sit against the key.
# That is narrower than refusing every longer token: ``prefix-`` or ``prefix_``
# joined to a key still matches. It is deliberately permissive on
# the left: ``prefix-AIza...`` matches, because for a credential scanner a
# needless flag is recoverable and a missed key is not.
_LLM_PROVIDER_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"sk-ant-[A-Za-z0-9_-]{24,255}"        # Anthropic
    r"|sk-proj-[A-Za-z0-9_-]{24,255}"      # OpenAI, project-scoped
    r"|sk-svcacct-[A-Za-z0-9_-]{24,255}"   # OpenAI, service account
    r"|sk-or-v1-[A-Za-z0-9]{32,255}"       # OpenRouter
    r"|hf_[A-Za-z0-9]{32,255}"             # Hugging Face
    r"|gsk_[A-Za-z0-9]{20,255}"            # Groq
    r"|xai-[A-Za-z0-9_]{32,255}"           # xAI (alphabet includes "_")
    r"|sk-[A-Za-z0-9]{32,255}"             # OpenAI legacy / compatible gateways
    r")(?![A-Za-z0-9])"
)
# Google API key. Not LLM-specific -- the same shape authenticates Gemini, Maps
# and the other Google APIs that accept an API key -- so it gets its own class
# rather than being folded into the one above. It is not every Google API:
# many require OAuth or a service account and reject an API key outright, so
# this class says the credential is Google-shaped, not that it opens any given
# Google service.
#
# The tail is a negative lookahead rather than ``\b``. The body is a fixed
# ``{35}`` with nothing to backtrack into, so a trailing ``\b`` would demand a
# word character in the 35th position: a key whose last character is ``-``
# (roughly one in 64, since the alphabet includes it) would fail to match at
# all. The lookahead refuses a continuation in ``[A-Za-z0-9-]`` without
# constraining the key's own final character. It is deliberately weaker than
# "not a prefix of a longer token": ``_`` is in the key alphabet and is NOT
# excluded, for the reason the next paragraph gives. Tightening the lookahead
# to cover ``_`` would satisfy the stronger reading and destroy that detection.
# The trailing exclusion omits ``_`` deliberately. A key is exactly 39
# characters, so a following ``_`` is either a delimiter or proof the token was
# never a key; treating it as a delimiter costs a possible needless flag and
# buys detection of ``_KEY_``, which the fixed-length body cannot recover from
# by backtracking.
_GOOGLE_API_KEY_RE = re.compile(r"(?<![A-Za-z0-9])AIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9-])")
_SLACK_TOKEN_RE = re.compile(r"\bxox[bpars]-[A-Za-z0-9-]{10,200}\b")
# Generic key=value / key: value credential assignment. Matches both a bare
# key (``password=``) and a prefixed key (``DB_PASSWORD=``, ``API_SECRET:``) --
# real leaks are far more often an env-style prefixed key than a bare word, so
# requiring a leading word boundary on ``password``/``secret`` itself (which
# ``\b`` would, since ``_`` is a word character with no boundary before
# ``PASSWORD`` in ``DB_PASSWORD``) would miss the common case. The value is
# captured so obvious placeholders (``password=changeme``,
# ``password=<your password>``) can be excluded below rather than flagged as a
# real leak.
_GENERIC_CRED_RE = re.compile(
    r"""(?:^|[^A-Za-z0-9_])[A-Za-z0-9_]{0,40}(?:password|passwd|secret)"""
    r"""\s*[:=]\s*(['"]?)(?P<value>[^\s'"]{1,200})\1""",
    re.IGNORECASE,
)
# scheme://user:password@host -- a connection string carrying an inline
# password. Every segment is a bounded negated-character-class match.
_CONN_STRING_RE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9+.-]{1,20}://"
    r"[^\s:/@'\"]{1,200}:[^\s@/'\"]{1,200}@[^\s/'\"]{1,200}"
)

_BUILTIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", _PRIVATE_KEY_RE),
    ("github_token", _GITHUB_TOKEN_RE),
    ("aws_access_key_id", _AWS_ACCESS_KEY_RE),
    ("slack_token", _SLACK_TOKEN_RE),
    ("llm_provider_api_key", _LLM_PROVIDER_KEY_RE),
    ("google_api_key", _GOOGLE_API_KEY_RE),
    ("generic_credential_assignment", _GENERIC_CRED_RE),
    ("connection_string_password", _CONN_STRING_RE),
)

_PLACEHOLDER_VALUES = frozenset({
    "", "changeme", "change_me", "change-me", "placeholder", "example",
    "redacted", "xxx", "xxxx", "todo", "fixme", "password", "secret",
    "test", "null", "none", "n/a", "your_password", "yourpassword",
})


def _is_placeholder_value(value: str) -> bool:
    """True when a matched credential VALUE is an obvious non-secret
    placeholder (docs/templates commonly write ``password=changeme`` or
    ``password=<your password>``). Reduces false positives on the generic
    key=value pattern without weakening detection of a real-looking value."""
    v = value.strip().strip("'\"")
    if not v:
        return True
    if v.lower() in _PLACEHOLDER_VALUES:
        return True
    return v[0] in "<{$" or set(v.lower()) <= {"x"} or set(v) <= {"*"}


def _line_of(content: str, index: int) -> int:
    """1-indexed line number of ``index`` within ``content``."""
    return content.count("\n", 0, index) + 1


# Heuristic ReDoS pre-filter for operator-supplied extra patterns. Matches a
# parenthesized group that itself contains a `+`/`*` quantifier, immediately
# followed by another `+`/`*` quantifying the whole group -- the classic
# catastrophic-backtracking shape (``(a+)+``, ``(\d*)*``, ``([a-z]+)*``, ...).
# This is deliberately only a CHEAP FIRST LINE: it cannot recognize every
# catastrophic form (overlapping alternation like ``(a|aa)+``, braced nesting,
# shapes spread across nested groups). The AUTHORITATIVE defense is that every
# custom pattern is executed through the third-party ``regex`` engine with a
# hard match timeout (see ``scan_postimage_for_secrets``), so even a
# pathological pattern the pre-filter misses cannot hang the single-writer
# write path.
_REDOS_NESTED_QUANTIFIER_RE = re.compile(r"\([^()]*[+*][^()]*\)[+*]")

# Hard per-pattern, per-postimage match budget for OPERATOR-SUPPLIED custom
# patterns (built-ins are hand-audited linear-time and use stdlib `re`).
# Generous for any legitimate token pattern over a <=1 MiB postimage; a
# pattern that exceeds it is logged and skipped for that scan.
_CUSTOM_PATTERN_TIMEOUT_SEC = 1.0


def _looks_redos_prone(pattern_src: str) -> bool:
    """True when ``pattern_src`` contains the classic nested-quantifier shape
    that causes catastrophic backtracking in a backtracking regex engine."""
    return bool(_REDOS_NESTED_QUANTIFIER_RE.search(pattern_src))


_EXTRA_PATTERNS_ENV = "KB_SECRET_SCAN_EXTRA_PATTERNS"


def _split_comma_form(raw: str) -> list[str]:
    """Split the comma form of ``KB_SECRET_SCAN_EXTRA_PATTERNS``.

    A comma separates patterns only outside ``{...}`` and ``[...]``, so a
    bounded quantifier (``{20,40}``) or a comma in a character class stays in
    its pattern. A backslash-escaped character never splits or changes depth.
    A ``]`` directly after ``[`` or ``[^`` is a literal, as in the regex
    syntax. Surrounding whitespace is stripped and empty pieces are dropped."""
    pieces: list[str] = []
    buf: list[str] = []
    brace_depth = 0
    in_class = False
    class_body_start = 0
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            buf.append(raw[i:i + 2])
            i += 2
            continue
        if in_class:
            if ch == "]" and i > class_body_start:
                in_class = False
        elif ch == "[":
            in_class = True
            class_body_start = i + 1
            if raw[i + 1:i + 2] == "^":
                class_body_start += 1
        elif ch == "{":
            brace_depth += 1
        elif ch == "}" and brace_depth > 0:
            brace_depth -= 1
        elif ch == "," and brace_depth == 0:
            pieces.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    pieces.append("".join(buf))
    return [p.strip() for p in pieces if p.strip()]


def split_extra_secret_patterns(raw: str) -> list[object]:
    """Return the pattern entries of a ``KB_SECRET_SCAN_EXTRA_PATTERNS`` value.

    Two forms are accepted. A value that parses as a JSON array is read as
    that array, one pattern per element, so any regex can be written without
    escaping commas. Any other value is the comma form (see
    :func:`_split_comma_form`). JSON entries are returned as parsed, so a
    non-string entry is reported by the caller rather than coerced here."""
    import json

    stripped = (raw or "").strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, list):
            return list(data)
    return list(_split_comma_form(stripped))


def compile_extra_secret_patterns(
    entries: Sequence[object], *, strict: bool,
) -> list[tuple[str, Any]]:
    """Compile pattern entries into named ``(custom_N, pattern)`` pairs.

    ``strict`` (startup): an entry that is not a non-empty string, has the
    nested-quantifier ReDoS shape (see :func:`_looks_redos_prone`), or is not
    a valid regex raises ``ValueError`` naming the setting and the 1-based
    entry number, never the pattern text. Not strict (the environment
    fallback): such an entry is logged by number and skipped, so the write
    path never crashes on it.

    Custom patterns are compiled with the third-party ``regex`` engine, NOT
    stdlib ``re``, because ``regex`` supports a hard per-call match timeout:
    a catastrophic pattern the load-time heuristic misses (overlapping
    alternation, braced nesting, ...) is then bounded at SCAN time by
    ``_CUSTOM_PATTERN_TIMEOUT_SEC`` instead of hanging the single-writer
    write path (stdlib ``re`` cannot be interrupted once matching)."""
    import regex as regex_mod

    out: list[tuple[str, Any]] = []
    for number, entry in enumerate(entries, start=1):
        problem: str | None = None
        compiled: Any = None
        if not isinstance(entry, str) or not entry.strip():
            problem = "is not a non-empty string"
        elif _looks_redos_prone(entry):
            problem = ("has a nested-quantifier shape that risks catastrophic "
                       "backtracking; rewrite it without a quantifier nested "
                       "inside a quantified group")
        else:
            try:
                compiled = regex_mod.compile(entry)
            except regex_mod.error:
                problem = "is not a valid regular expression"
        if problem is not None:
            message = f"{_EXTRA_PATTERNS_ENV} entry {number} {problem}"
            if strict:
                raise ValueError(message)
            _log.warning("%s; it is skipped", message)
            continue
        out.append((f"custom_{len(out) + 1}", compiled))
    return out


# The operator's extra patterns as loaded at startup (Config ->
# ``configure_extra_secret_patterns``). None means "not configured" (library
# use, tests): the scan then parses the environment on each call instead.
_configured_extra_patterns: list[tuple[str, Any]] | None = None


def configure_extra_secret_patterns(entries: Sequence[str] | None) -> None:
    """Install the startup-parsed extra patterns for every later scan.

    Called by the server with ``Config.secret_scan_extra_patterns``, which
    ``load_config`` already validated. ``None`` restores the environment
    fallback."""
    global _configured_extra_patterns
    _configured_extra_patterns = (
        None if entries is None
        else compile_extra_secret_patterns(list(entries), strict=True)
    )


def load_extra_secret_patterns(
    env_value: str | None = None,
) -> list[tuple[str, Any]]:
    """Parse ``KB_SECRET_SCAN_EXTRA_PATTERNS`` leniently: the fallback used
    when no configuration was loaded. Same forms as the startup parser (a
    JSON array, or comma-separated with commas inside ``{...}``/``[...]``
    kept), but an unusable entry is logged and SKIPPED, never raised, so one
    operator typo cannot crash the write path. The server validates the
    setting strictly at startup instead (``config.load_config``)."""
    raw = (
        env_value if env_value is not None
        else os.environ.get(_EXTRA_PATTERNS_ENV, "")
    )
    return compile_extra_secret_patterns(split_extra_secret_patterns(raw), strict=False)


def audit_pattern_name(label: str | None) -> str | None:
    """Return only a scanner-owned identifier, never the supplied text."""
    if not isinstance(label, str):
        return None
    for name, _ in _BUILTIN_PATTERNS:
        if label == name:
            return name
    if label.startswith("custom_"):
        patterns = _configured_extra_patterns
        if patterns is None:
            patterns = load_extra_secret_patterns()
        # The compiler numbers accepted patterns consecutively, starting at 1.
        # Audit only that ordinal, never text from either input.
        for index in range(len(patterns)):
            rule_id = f"custom_{index + 1}"
            if label == rule_id and patterns[index][0] == rule_id:
                return rule_id
    return None


def _first_custom_match_start(pattern: Any, postimage: str) -> int | None:
    """Start index of ``pattern``'s first match in ``postimage``, or None.

    ``pattern`` is a compiled ``regex``-module pattern; the search runs with a
    hard ``_CUSTOM_PATTERN_TIMEOUT_SEC`` budget. On timeout the pattern is
    logged (name only, never the scanned content) and treated as non-matching
    for this scan, so one pathological operator pattern degrades to a skipped
    check instead of hanging every write."""
    try:
        m = pattern.search(postimage, timeout=_CUSTOM_PATTERN_TIMEOUT_SEC)
    except TimeoutError:
        _log.warning(
            "custom secret-scan pattern %r exceeded its %.1fs match budget and "
            "was skipped for this scan; rewrite it to avoid catastrophic "
            "backtracking", pattern.pattern, _CUSTOM_PATTERN_TIMEOUT_SEC,
        )
        return None
    return m.start() if m is not None else None


def scan_postimage_for_secrets(
    *,
    postimage: str,
    extra_patterns: Sequence[tuple[str, Any]] | None = None,
) -> SecretScanResult:
    """Scan ``postimage`` for credential-shaped content (issue #71).

    Checks the built-in pattern set plus ``extra_patterns`` (default: the
    patterns the server loaded at startup via
    :func:`configure_extra_secret_patterns`, or, when none were configured,
    ``KB_SECRET_SCAN_EXTRA_PATTERNS`` parsed fresh on every call). Returns
    the EARLIEST match across all patterns. Only the pattern NAME and an
    approximate 1-indexed line number are returned in the result -- never the
    matched substring -- so a caller can safely put it in a tool response,
    audit event, or log line without leaking the secret value itself.

    Built-in patterns are stdlib ``re`` (hand-audited linear-time). Custom
    patterns are ``regex``-module patterns executed with a hard match timeout
    via :func:`_first_custom_match_start`."""
    best: tuple[int, str] | None = None  # (start_index, pattern_name)

    for name, pattern in _BUILTIN_PATTERNS:
        match_start: int | None = None
        for m in pattern.finditer(postimage):
            if name == "generic_credential_assignment" and _is_placeholder_value(
                m.group("value")
            ):
                continue
            match_start = m.start()
            break
        if match_start is None:
            continue
        if best is None or match_start < best[0]:
            best = (match_start, name)

    if extra_patterns is not None:
        custom: Sequence[tuple[str, Any]] = extra_patterns
    elif _configured_extra_patterns is not None:
        custom = _configured_extra_patterns
    else:
        custom = load_extra_secret_patterns()
    for name, pattern in custom:
        match_start = _first_custom_match_start(pattern, postimage)
        if match_start is None:
            continue
        if best is None or match_start < best[0]:
            best = (match_start, name)

    if best is None:
        return SecretScanResult(ok=True)
    start, name = best
    return SecretScanResult(
        ok=False, match=SecretMatch(pattern_name=name, line=_line_of(postimage, start))
    )
