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

import hashlib
import hmac
import json
import os
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterator

GENESIS = ""


def rotated_paths(log_path: str) -> list[str]:
    """List the literal rotation namespace. Only an absent directory is empty."""
    directory, name = os.path.split(log_path)
    stem, suffix = os.path.splitext(name)
    prefix = stem + "-"
    def portable(value: str) -> str:
        return unicodedata.normalize("NFD", value.casefold())

    # Reject ambiguous segment names rather than omitting history when
    # a log is moved between volumes with different filename semantics.
    start, end = portable(prefix), portable(suffix)
    # glob suppresses listing errors. Missing even one segment can reset
    # the chain at startup or conceal an alias during storage validation.
    try:
        try:
            entries = os.scandir(directory or ".")
        except FileNotFoundError:
            return []
        paths = []
        with entries:
            for entry in entries:
                if (entry.name.startswith(prefix) and entry.name.endswith(suffix)
                        and len(entry.name) >= len(prefix) + len(suffix)):
                    if not entry.is_file():
                        raise OSError
                    paths.append(os.path.join(directory, entry.name))
                else:
                    key = portable(entry.name)
                    if key.startswith(start) and key.endswith(end):
                        raise OSError
        return sorted(paths)
    except OSError:
        raise OSError("Cannot inspect the audit log directory") from None



@contextmanager
def _private_read_errors() -> Iterator[None]:
    """A file can become inaccessible between validation and a later read."""
    try:
        yield
    except OSError:
        raise OSError("Cannot read audit history") from None


def _live_exists(path: str) -> bool:
    # exists() also returns False for permission errors. Only a missing
    # live file can legitimately be skipped when replaying the chain.
    try:
        os.stat(path)
    except FileNotFoundError:
        if os.path.islink(path):
            raise OSError("Cannot inspect the live audit file") from None
        return False
    except OSError:
        raise OSError("Cannot inspect the live audit file") from None
    return True


class AuditLog:
    def __init__(
        self, *, log_path: str, hmac_key: str = "", max_bytes: int = 0,
    ) -> None:
        self._path = log_path
        self._durable = False
        self._suspended = False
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
        self._lock = threading.RLock()
        self._last_hash = self._load_last_hash()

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
            if path == self._path and not _live_exists(path):
                continue
            with _private_read_errors(), open(path, encoding="utf-8") as f:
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
        live file. Sorting the filenames lexically orders them chronologically because
        the timestamp is fixed-width ``YYYYmmddTHHMMSSffffff``. The live file
        itself is excluded (its name has no timestamp segment)."""
        return rotated_paths(self._path)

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
    def require_private_writes(self) -> None:
        """Check the Agora destination at startup, before accepting writes."""
        os.makedirs(os.path.dirname(self._path) or ".", mode=0o700, exist_ok=True)
        with self._lock:
            fd = self._private_open(self._path, os.O_RDWR | os.O_CREAT | os.O_APPEND)
            try:
                if os.fstat(fd).st_size:
                    os.lseek(fd, -1, os.SEEK_END)
                    if os.read(fd, 1) != b"\n":
                        raise OSError("incomplete Agora audit record")
                if not self.verify()[0]:
                    raise OSError("invalid Agora audit chain")
            finally:
                os.close(fd)
            self._durable = True

    @staticmethod
    def _private_open(path: str, flags: int) -> int:
        fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _append_durable(self, record: bytes) -> None:
        """Restore the verified prefix after a short write or failed sync.

        A failed rollback or close leaves durability uncertain. Refuse further
        writes until an operator checks the log and restarts the single writer.
        """
        fd = self._private_open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        try:
            offset = os.fstat(fd).st_size
            try:
                if os.write(fd, record) != len(record):
                    raise OSError("short Agora audit write")
                os.fsync(fd)
            except BaseException:
                self._suspended = True
                os.ftruncate(fd, offset)
                os.fsync(fd)
                self._suspended = False
                raise
        finally:
            try:
                os.close(fd)
            except OSError:
                self._suspended = True
                raise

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
            if self._suspended:
                raise OSError("Agora audit writes suspended pending recovery")
            self._maybe_rotate_locked()
            chained = dict(event)
            chained["event_id"] = uuid.uuid4().hex
            chained["prev_hash"] = self._last_hash
            chained["hash"] = self._digest(self._canonical(chained))
            line = json.dumps(chained, ensure_ascii=False)
            if self._durable:
                self._append_durable((line + "\n").encode("utf-8"))
            else:
                with open(self._path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            self._last_hash = chained["hash"]

    def verify(self) -> tuple[bool, int]:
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
        # tampering.
        with self._lock:
            segments: list[list[str]] = []
            for path in [*self._rotated_paths(), self._path]:
                if path == self._path and not _live_exists(path):
                    continue
                with _private_read_errors(), open(path, encoding="utf-8") as f:
                    segments.append(f.readlines())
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

    @staticmethod
    def _recent_lines(path: str, limit: int) -> list[str]:
        """Snapshot at most limit nonblank records, newest first.

        Split on newline bytes before decoding so multibyte text can straddle
        a block boundary. A long record may span several blocks.
        """
        lines: list[str] = []
        fragments: list[bytes] = []
        with _private_read_errors(), open(path, "rb") as stream:
            position = stream.seek(0, os.SEEK_END)
            while position > 0 and len(lines) < limit:
                size = min(position, 65536)
                position -= size
                stream.seek(position)
                parts = stream.read(size).split(b"\n")
                if len(parts) == 1 and position:
                    fragments.append(parts[0])
                    continue
                if fragments:
                    parts[-1] += b"".join(reversed(fragments))
                    fragments.clear()
                if position:
                    fragments.append(parts.pop(0))
                for raw in reversed(parts):
                    if raw.strip():
                        lines.append(raw.decode("utf-8"))
                        if len(lines) == limit:
                            break
        return lines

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
            if path == self._path and not _live_exists(path):
                continue
            # Read under the lock so we never see a torn append, then yield from
            # the in-memory snapshot (holding the lock across yields would block
            # appends for as long as the caller iterates).
            if max_scan_events is not None:
                if scanned >= max_scan_events:
                    return
                with self._lock:
                    lines = self._recent_lines(path, max_scan_events - scanned)
            else:
                with self._lock, _private_read_errors(), open(path, encoding="utf-8") as f:
                    lines = f.readlines()
                lines.reverse()
            for line in lines:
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
