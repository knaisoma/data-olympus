"""Process-local Data Olympus browser sessions."""
from __future__ import annotations

import secrets
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.responses import Response

    from data_olympus.principals import Principal

TTL = 8 * 3600


class ChallengeLimit(Exception):
    """Too many pending browser login attempts."""


@dataclass(frozen=True)
class Session:
    principal: Principal | None
    csrf: str
    expires: float
    challenge_peer: str
    display_name: str = ""


class Sessions:
    """Process-local. Anonymous login challenges cannot displace signed-in sessions."""

    def __init__(self, secure: bool, local_path: str):
        self.local_path = local_path
        self.secure = secure
        self.key = "__Host-olympus" if secure else "olympus-local"
        self.active: OrderedDict[str, Session] = OrderedDict()
        self.pending: OrderedDict[str, Session] = OrderedDict()

    def get(self, sid: str) -> Session | None:
        session = self.active.get(sid) or self.pending.get(sid)
        if session and session.expires > monotonic():
            return session
        self.discard(sid)
        return None

    def discard(self, sid: str) -> None:
        self.active.pop(sid, None)
        self.pending.pop(sid, None)

    def issue(self, response: Response, principal: Principal | None, peer: str = "",
              *, lifetime: int = TTL, display_name: str = "") -> Session:
        sid = secrets.token_urlsafe(32)
        ttl = min(lifetime, TTL) if principal else 600
        now = monotonic()
        if principal is None:
            while self.pending and next(iter(self.pending.values())).expires <= now:
                self.pending.popitem(last=False)
            if (len(self.pending) >= 2048
                    or sum(s.challenge_peer == peer for s in self.pending.values()) >= 64):
                raise ChallengeLimit
        session = Session(principal, secrets.token_urlsafe(32), now + ttl,
                          peer if principal is None else "", display_name)
        bucket = self.active if principal else self.pending
        if len(bucket) >= 2048:
            bucket.popitem(last=False)
        bucket[sid] = session
        response.set_cookie(self.key, sid, max_age=ttl, httponly=True, secure=self.secure,
                            samesite="strict", path="/" if self.secure else self.local_path)
        return session
