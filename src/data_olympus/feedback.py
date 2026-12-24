"""Private, review-only ratings. Search and enforcement never read the vote table."""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import threading
from collections import OrderedDict
from contextlib import closing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from data_olympus.principals import CAP_RECORD_EVENT, CAP_RESOLVE, Principal

if TYPE_CHECKING:
    from pathlib import Path


class Vote(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    receipt: str = Field(min_length=1, max_length=128)
    document: str = Field(min_length=1, max_length=512)
    rating: Literal["helpful", "unhelpful"]
    reason: Literal["wrong_scope", "outdated", "unclear", "useful_example", "other"] = "other"


@dataclass(frozen=True)
class _Receipt:
    actor: str
    step: str
    revisions: dict[str, str]
    expires: float


def _actor(principal: Principal) -> str:
    return hashlib.sha256(f"{principal.kind}:{principal.name}".encode()).hexdigest()


class FeedbackStore:
    """Bounded, process-local receipts and durable latest votes in a private file."""

    def __init__(self, path: Path) -> None:
        self._receipts: OrderedDict[str, _Receipt] = OrderedDict()
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if os.fstat(fd).st_mode & 0o077:
                raise ValueError("Consult feedback requires a private file")
        finally:
            os.close(fd)
        self._path = path
        with closing(sqlite3.connect(path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS votes (
                    actor TEXT NOT NULL, kind TEXT NOT NULL, step TEXT NOT NULL,
                    document TEXT NOT NULL, content_sha256 TEXT NOT NULL,
                    rating TEXT NOT NULL, reason TEXT NOT NULL,
                    PRIMARY KEY(actor, step, document, content_sha256)
                ) WITHOUT ROWID
            """)

    def issue(
        self, principal: Principal, step: str, revisions: list[dict[str, str]], now: float,
    ) -> str | None:
        if not principal.authenticated or not principal.has(CAP_RECORD_EVENT) or not revisions:
            return None
        token = secrets.token_urlsafe(32)
        receipt = _Receipt(_actor(principal), step,
                           {r["id"]: r["content_sha256"] for r in revisions}, now + 3600)
        with self._lock:
            self._receipts[token] = receipt
            while len(self._receipts) > 1024:
                self._receipts.popitem(last=False)
        return token

    def submit(self, principal: Principal, vote: Vote, now: float) -> bool:
        if not principal.authenticated or not principal.has(CAP_RECORD_EVENT):
            return False
        with self._lock:
            receipt = self._receipts.get(vote.receipt)
        if (receipt is None or now >= receipt.expires or receipt.actor != _actor(principal)
                or vote.document not in receipt.revisions):
            return False
        with closing(sqlite3.connect(self._path)) as db, db:
            db.execute("""
                INSERT INTO votes VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(actor, step, document, content_sha256)
                DO UPDATE SET rating=excluded.rating, reason=excluded.reason
            """, (receipt.actor, principal.kind, receipt.step, vote.document,
                  receipt.revisions[vote.document], vote.rating, vote.reason))
        return True

    def summary(self, principal: Principal) -> dict[str, Any]:
        if not principal.authenticated or not principal.has(CAP_RESOLVE):
            raise PermissionError("Consult feedback review requires resolve")
        with closing(sqlite3.connect(self._path)) as db:
            db.row_factory = sqlite3.Row
            groups = db.execute("""
                SELECT document, content_sha256, step, kind, rating, reason, COUNT(*) AS count
                FROM votes GROUP BY document, content_sha256, step, kind, rating, reason
                ORDER BY count DESC, document, content_sha256, step, kind, rating, reason
                LIMIT 101
            """).fetchall()
        return {"groups": [dict(row) for row in groups[:100]], "truncated": len(groups) > 100}
