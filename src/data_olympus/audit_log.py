"""Append-only JSONL audit log of all writes, with a tamper-evident hash chain.

Each appended event carries an ``event_id``, the ``prev_hash`` of the previous
chained event, and its own ``hash`` over the canonical event body (which includes
``prev_hash``). Any later edit/deletion/reordering of an event breaks the chain
and is detected by :meth:`verify`. With ``KB_AUDIT_HMAC_KEY`` set the digest is a
keyed HMAC-SHA256, so an attacker who can write the log file still cannot forge a
valid chain without the key. Legacy lines without a ``hash`` are tolerated: the
chain validates the hashed lines in order and ignores unhashed ones, so enabling
the feature on an existing log does not retroactively flag it.

Rotation (WP3a). When the live file grows past ``max_bytes`` a fresh append
rotates it: the live file is renamed to ``<stem>-<UTC-timestamp><suffix>`` and a
new live file is started. The hash chain carries across the boundary because
``_last_hash`` is retained in memory across the rename, so the first event of the
new file links to the last hash of the rotated one. :meth:`verify` replays every
rotated segment in chronological order followed by the live file, so an intact
chain validates across rotations and any break at the boundary is caught. Reads
(:meth:`iter_filtered`) default to the live file only (cheap, matches the pre-
rotation behaviour) but can walk rotated segments newest-first when
``include_rotated=True`` so a ``since``-filtered query still sees history that has
rotated out of the live file.
"""
from __future__ import annotations

import glob
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

_log = logging.getLogger(__name__)
GENESIS = ""
# Most committed events one git verification checks (newest first), so a request
# cannot run unbounded git work over the whole retained history.
MAX_GIT_CHECKED = 5000
_SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
# The placeholder a write path records instead of a credential-shaped path.
_REDACTED_PREFIX = "[target_path redacted"


class VerifyBusyError(RuntimeError):
    """A git verification is already running."""


class AuditLog:
    def __init__(
        self, *, log_path: str, hmac_key: str = "", max_bytes: int = 0,
    ) -> None:
        self._path = log_path
        self._hmac_key = hmac_key or ""
        # Size-based rotation threshold in bytes. 0 (the default) disables
        # rotation entirely, so an operator who never sets KB_AUDIT_MAX_BYTES keeps
        # the single-file behaviour and existing logs are untouched.
        self._max_bytes = max_bytes if max_bytes and max_bytes > 0 else 0
        # append() is a read-modify-write on _last_hash plus a file write. Once
        # handlers are offloaded to the anyio threadpool, appends can run
        # concurrently; without this lock two threads read the same _last_hash
        # and produce sibling events that break the hash chain. Reads (verify /
        # iter_filtered) take the same lock so they never observe a torn append.
        self._lock = threading.Lock()
        self._last_hash = self._load_last_hash()
        # Appends that failed and were suppressed by the write path (issue #516).
        # Surfaced as ``audit_append_failures`` in kb_health.
        self.append_failures = 0
        self._git_gate = threading.Semaphore(1)

    # --- hashing helpers ---------------------------------------------------
    def _digest(self, payload: str) -> str:
        if self._hmac_key:
            return hmac.new(
                self._hmac_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
            ).hexdigest()
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _canonical(event: dict[str, Any]) -> str:
        """Deterministic serialization of the event body excluding its own hash."""
        body = {k: v for k, v in event.items() if k != "hash"}
        return json.dumps(body, sort_keys=True, ensure_ascii=False)

    def _load_last_hash(self) -> str:
        """The last chained hash across ALL segments (rotated + live).

        Reads rotated segments in chronological order then the live file so a
        process that restarts after a rotation still chains its first append to
        the true tail of the chain rather than to the (now-rotated-out) live
        file's older content.
        """
        last = GENESIS
        for path in [*self._rotated_paths(), self._path]:
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(ev, dict) and ev.get("hash"):
                        last = ev["hash"]
        return last

    # --- rotation helpers --------------------------------------------------
    def _rotated_paths(self) -> list[str]:
        """Rotated segment paths, oldest-first.

        Rotated files are named ``<stem>-<UTC-timestamp><suffix>`` next to the
        live file. Sorting the glob lexically orders them chronologically because
        the timestamp is fixed-width ``YYYYmmddTHHMMSSffffff``. The live file
        itself is excluded (its name has no timestamp segment)."""
        stem, suffix = os.path.splitext(self._path)
        pattern = f"{glob.escape(stem)}-*{suffix}"
        return sorted(p for p in glob.glob(pattern) if p != self._path)

    def _rotated_path_for(self, when: float) -> str:
        stem, suffix = os.path.splitext(self._path)
        ts = time.strftime("%Y%m%dT%H%M%S", time.gmtime(when))
        micros = int((when % 1) * 1_000_000)
        candidate = f"{stem}-{ts}{micros:06d}{suffix}"
        # Extremely unlikely, but never clobber an existing rotated segment.
        n = 1
        while os.path.exists(candidate):
            candidate = f"{stem}-{ts}{micros:06d}-{n}{suffix}"
            n += 1
        return candidate

    def _maybe_rotate_locked(self) -> None:
        """Rotate the live file when it exceeds the size threshold. Caller holds
        the lock. The in-memory ``_last_hash`` is deliberately NOT reset, so the
        first event written to the fresh live file links to the last hash of the
        rotated segment and the chain is continuous across the boundary."""
        if self._max_bytes <= 0 or not os.path.exists(self._path):
            return
        try:
            size = os.path.getsize(self._path)
        except OSError:  # pragma: no cover - defensive
            return
        if size < self._max_bytes:
            return
        os.rename(self._path, self._rotated_path_for(time.time()))

    # --- public API --------------------------------------------------------
    def append(self, event: dict[str, Any]) -> None:
        """Append a single JSON object as one line, chained to the previous event.

        The parent directory is created lazily on first append so that
        constructing an AuditLog with an unwritable default path (e.g. macOS
        tests that never trigger a write) does not crash startup. When rotation
        is enabled and the live file has passed the size threshold, it is rotated
        BEFORE this event is written so the new event starts the fresh segment.
        """
        os.makedirs(os.path.dirname(self._path) or ".", exist_ok=True)
        with self._lock:
            self._maybe_rotate_locked()
            chained = dict(event)
            chained["event_id"] = uuid.uuid4().hex
            chained["prev_hash"] = self._last_hash
            chained["hash"] = self._digest(self._canonical(chained))
            line = json.dumps(chained, ensure_ascii=False)
            with open(self._path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            self._last_hash = chained["hash"]

    def verify(
        self, segments: list[list[str]] | None = None,
    ) -> tuple[bool, int]:
        """Recompute the hash chain over the whole log (all rotated segments +
        the live file, in chronological order).

        Returns ``(True, -1)`` when intact (or empty / all-legacy), else
        ``(False, line_index)`` for the 0-based index of the first offending line
        counted across the concatenation of all segments (rotated oldest-first,
        then live). So a single-file log verifies exactly as before, and a
        rotated log verifies across the boundary: the first event of a new segment
        must carry the last hash of the previous segment as its ``prev_hash``.

        Unhashed legacy lines are tolerated ONLY as a prefix before the first
        hashed event (the pre-chaining migration window). Once the chain has
        started, any unhashed JSON line is treated as tampering and breaks
        verification, so an attacker cannot append a legacy-shaped record to forge
        an event while keeping verify green.
        """
        # Snapshot every segment under the lock (short hold), then verify in
        # memory so a concurrent append cannot make us read a torn final line as
        # tampering. A caller may pass a snapshot it already took.
        if segments is None:
            segments = self.snapshot_lines()
        prev = GENESIS
        seen_hashed = False
        global_index = 0
        for raw_lines in segments:
            for raw in raw_lines:
                i = global_index
                global_index += 1
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    return (False, i)
                if not (isinstance(ev, dict) and ev.get("hash")):
                    if seen_hashed:
                        return (False, i)  # unhashed line after the chain started
                    continue  # legacy prefix, tolerated
                if ev.get("prev_hash") != prev:
                    return (False, i)
                if self._digest(self._canonical(ev)) != ev["hash"]:
                    return (False, i)
                prev = ev["hash"]
                seen_hashed = True
        return (True, -1)

    def snapshot_lines(self) -> list[list[str]]:
        """Every segment's raw lines (rotated oldest-first, then live), read once
        under the lock so chain and git verification can share one read."""
        with self._lock:
            segments: list[list[str]] = []
            for path in [*self._rotated_paths(), self._path]:
                if not os.path.exists(path):
                    continue
                with open(path, encoding="utf-8") as f:
                    segments.append(f.readlines())
        return segments

    def append_best_effort(self, event: dict[str, Any]) -> bool:
        """Append, but never raise: a failure is counted in ``append_failures``
        (shown by kb_health) and logged without the event's content (issue #516).
        Returns True when the event was written."""
        try:
            self.append(event)
        except Exception as exc:  # noqa: BLE001 - audit must not fail the write
            self.append_failures += 1
            _log.warning("audit append failed (event_type=%s, %s)",
                         event.get("event_type"), type(exc).__name__)
            return False
        return True

    def try_acquire_git_gate(self) -> bool:
        """Take the single git-verification slot without waiting. The caller
        must pair a True result with :meth:`release_git_gate`, or pass
        ``gate_held=True`` to :meth:`verify_against_git`, which releases it."""
        return self._git_gate.acquire(blocking=False)

    def release_git_gate(self) -> None:
        self._git_gate.release()

    def verify_against_git(
        self, repo_path: str, segments: list[list[str]] | None = None,
        *, offset: int = 0, gate_held: bool = False,
    ) -> dict[str, Any]:
        """Check every committed write event against the git repository.

        For each git-committed event (``status == "committed"`` with a commit; a
        ``status_migrate`` event is a filesystem edit with no commit and is not
        checked): the commit must exist and be reachable from a ref, it must have
        touched ``target_path``, and the blob at that commit must equal the
        recorded ``blob_sha`` (events written before ``blob_sha`` existed skip the
        blob comparison). A missing commit is reported as missing whatever else is
        wrong with the event. Missing commits, mismatches and malformed events are
        reported separately, each with the ``event_id``. This does not check the
        hash chain; use :meth:`verify` for that.

        Events whose recorded path cannot be compared with a commit's files (a
        redacted placeholder, or a directory from an older bootstrap event) still
        get the commit checks and are counted in ``skipped_path``.

        Work is bounded: at most ``MAX_GIT_CHECKED`` committed events are checked
        per call, newest first after skipping the newest ``offset`` of them (the
        rest are counted in ``unchecked`` and make ``ok`` false; ``next_offset``
        names the next older window, or is null), git runs a fixed handful of batch
        commands plus one per distinct commit, and only one such verification
        runs at a time (:class:`VerifyBusyError` otherwise).
        """
        if not gate_held and not self._git_gate.acquire(blocking=False):
            raise VerifyBusyError("another git verification is running")
        try:
            return self._verify_against_git(
                repo_path, segments if segments is not None
                else self.snapshot_lines(), max(0, offset))
        finally:
            self._git_gate.release()

    def _verify_against_git(
        self, repo_path: str, segments: list[list[str]], offset: int = 0,
    ) -> dict[str, Any]:
        missing: list[dict[str, Any]] = []
        mismatches: list[dict[str, Any]] = []
        malformed: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        n = -1
        for seg in segments:
            for raw in seg:
                n += 1
                if not raw.strip():
                    continue
                try:
                    ev = json.loads(raw)
                except json.JSONDecodeError:
                    malformed.append({"event_id": None, "line": n,
                                      "reason": "unparseable_line"})
                    continue
                if (isinstance(ev, dict) and ev.get("status") == "committed"
                        and ev.get("event_type") != "status_migrate"):
                    events.append(ev)
        total = len(events)
        end = max(0, total - offset)
        start = max(0, end - MAX_GIT_CHECKED)
        events = events[start:end]
        unchecked = total - len(events)
        next_offset = offset + len(events) if start > 0 else None
        skipped_path = 0

        def git(*args: str, stdin: bytes | None = None,
                ) -> subprocess.CompletedProcess[bytes]:
            # Bytes, not text: NUL-delimited paths must not go through newline
            # translation or strict decoding.
            return subprocess.run(
                ["git", "-C", repo_path, *args], input=stdin,
                check=False, capture_output=True, timeout=30,
            )  # stderr is captured and dropped: it can echo a path

        def batch(queries: list[str]) -> list[str]:
            if not queries:
                return []
            out = git("cat-file", "--batch-check",
                      stdin=("\n".join(queries) + "\n").encode(
                          "utf-8", "surrogateescape"))
            if out.returncode:
                raise OSError("git cat-file failed")
            lines = out.stdout.decode("utf-8", "replace").splitlines()
            if len(lines) != len(queries):
                raise OSError("git cat-file output mismatch")
            return lines

        try:
            reachable: set[str] = set()
            if events:
                revs = git("rev-list", "--all")
                if revs.returncode:
                    raise OSError("git rev-list failed")
                reachable = set(revs.stdout.decode("ascii", "replace").split())
            shas = sorted({e["commit_sha"] for e in events
                           if isinstance(e.get("commit_sha"), str)
                           and _SHA_RE.fullmatch(e["commit_sha"])})
            exists = {s: r.split()[1:2] == ["commit"]
                      for s, r in zip(shas, batch([f"{s}^{{commit}}" for s in shas]),
                                      strict=True)}
            touched: dict[str, set[bytes]] = {}
            for s in shas:
                if exists[s] and s in reachable:
                    d = git("diff-tree", "--root", "--no-commit-id", "-r",
                            "--name-only", "-z", s)
                    if d.returncode:
                        raise OSError("git diff-tree failed")
                    touched[s] = set(d.stdout.split(b"\0"))
            blob_queries: list[tuple[dict[str, Any], str, str]] = []
        except (OSError, subprocess.SubprocessError, ValueError):
            return {"ok": False, "checked": 0, "unchecked": total,
                    "next_offset": None, "skipped_path": 0,
                    "missing_commits": [], "mismatches": [],
                    "malformed": [{"event_id": None, "reason": "git_error"}]}

        for ev in events:
            sha, tpath = ev.get("commit_sha"), ev.get("target_path")
            ref = {"event_id": ev.get("event_id"), "commit_sha": sha,
                   "target_path": tpath}
            if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
                malformed.append({**ref, "reason": "bad_commit_or_path"})
                continue
            if not exists[sha] or sha not in reachable:
                # Existence alone does not prove the history still holds it: an
                # amended or rebased-away commit lingers as an unreferenced
                # object until gc.
                missing.append(ref)
                continue
            if isinstance(tpath, str) and (
                    tpath.startswith(_REDACTED_PREFIX)
                    or (tpath.endswith("/") and "blob_sha" not in ev)):
                # Not a file path git can be asked about: the commit checks
                # above stand, the path and blob checks cannot run.
                skipped_path += 1
                continue
            if (not isinstance(tpath, str) or not tpath or "\0" in tpath
                    or "\n" in tpath):
                malformed.append({**ref, "reason": "bad_commit_or_path"})
                continue
            want = ev.get("blob_sha")
            if "blob_sha" in ev and want is None:
                # A new write event always records the blob; an explicit null
                # means the lookup failed at write time. Never treat it as legacy.
                malformed.append({**ref, "reason": "missing_blob_sha"})
                continue
            if want is not None and not (
                    isinstance(want, str) and _SHA_RE.fullmatch(want)):
                malformed.append({**ref, "reason": "bad_blob_sha"})
                continue
            if tpath.encode("utf-8", "surrogateescape") not in touched[sha]:
                mismatches.append({**ref, "reason": "path_not_touched"})
                continue
            if want is not None:
                blob_queries.append((ref, want, f"{sha}:{tpath}"))
        try:
            answers = batch([q for _, _, q in blob_queries])
        except (OSError, subprocess.SubprocessError, ValueError):
            malformed.extend({**r, "reason": "git_error"} for r, _, _ in blob_queries)
            answers = []
            blob_queries = []
        for (ref, want, _q), ans in zip(blob_queries, answers, strict=True):
            parts = ans.split()
            actual = parts[0] if len(parts) == 3 and parts[1] == "blob" else None
            if actual != want:
                mismatches.append({**ref, "reason": "blob_mismatch",
                                   "expected_blob_sha": want,
                                   "actual_blob_sha": actual})
        return {"ok": not (missing or mismatches or malformed or unchecked),
                "checked": len(events), "unchecked": unchecked,
                "next_offset": next_offset, "skipped_path": skipped_path,
                "missing_commits": missing, "mismatches": mismatches,
                "malformed": malformed}

    def iter_filtered(
        self,
        *,
        since: float | None = None,
        agent: str | None = None,
        status: str | None = None,
        include_rotated: bool = False,
        max_scan_events: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield events matching the filters, most-recent first.

        By default only the live file is read (cheap; matches the pre-rotation
        behaviour). When ``include_rotated`` is True the rotated segments are also
        walked, newest-first, AFTER the live file so results stay strictly most-
        recent-first across the rotation boundary. Callers that pass a ``since``
        filter should set ``include_rotated=True`` to see history that has already
        rotated out of the live file.

        ``max_scan_events`` bounds the reverse scan: once that many raw events
        have been examined (across all scanned segments) iteration stops even if
        more match. This caps the memory/time cost of a query against a large
        rotated history; callers that only need "the most recent N" pass their N
        so the scan does not walk the entire archive.
        """
        scanned = 0
        # Live file first (newest events live here), then rotated newest-first.
        paths = [self._path]
        if include_rotated:
            paths.extend(reversed(self._rotated_paths()))
        for path in paths:
            if not os.path.exists(path):
                continue
            # Read under the lock so we never see a torn append, then yield from
            # the in-memory snapshot (holding the lock across yields would block
            # appends for as long as the caller iterates).
            with self._lock, open(path, encoding="utf-8") as f:
                lines = f.readlines()
            for line in reversed(lines):
                if max_scan_events is not None and scanned >= max_scan_events:
                    return
                line = line.strip()
                if not line:
                    continue
                scanned += 1
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    # A hand-edited line that is valid JSON but not an object
                    # cannot be filtered; dropped like an undecodable one.
                    if since is None and agent is None and status is None:
                        yield ev
                    continue
                ts = ev.get("ts", 0)
                if since is not None and (
                    isinstance(ts, bool) or not isinstance(ts, (int, float))
                ):
                    # No real-number ts, so no place in a time window (#310).
                    continue
                if since is not None and ts < since:
                    # Events are appended in time order, so within a segment a
                    # reverse scan that reaches an older-than-``since`` event has
                    # no newer matches left below it; and every rotated segment is
                    # strictly older than the live file we scan first. So the first
                    # sub-floor event ends the whole scan. (A clock that ran
                    # backwards mid-run could in theory hide a straggler; the audit
                    # ts is server wall-clock and this is a best-effort recency
                    # query, so the bound is worth the rare miss.)
                    return
                if agent is not None and ev.get("agent_identity") != agent:
                    continue
                if status is not None and ev.get("status") != status:
                    continue
                yield ev
