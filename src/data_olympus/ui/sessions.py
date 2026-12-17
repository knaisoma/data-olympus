"""Process-local Data Olympus browser sessions."""
from __future__ import annotations

import hmac
import secrets
from collections import OrderedDict
from dataclasses import dataclass, replace
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.responses import Response

    from data_olympus.principals import Principal

TTL = 8 * 3600


@dataclass(frozen=True)
class Session:
    principal: Principal | None
    csrf: str
    expires: float
    display_name: str = ""
    activity_id: str = ""


class Sessions:
    """Store authenticated sessions only. Sign-in pages need no server-side slot."""

    def __init__(self, secure: bool, local_path: str):
        self.local_path = local_path
        self.secure = secure
        self.key = "__Host-olympus" if secure else "olympus-local"
        self.active: OrderedDict[str, Session] = OrderedDict()
        self._key = secrets.token_bytes(32)
        # Invalidate outstanding sign-in flows after a successful sign-in.
        self._used: OrderedDict[str, None] = OrderedDict()

    def _sign(self, purpose: str, payload: str) -> str:
        return hmac.digest(self._key, f"{purpose}:{payload}".encode(), "sha256").hex()

    def get(self, sid: str) -> Session | None:
        if sid.startswith("login."):
            if len(sid) > 160 or not sid.isascii() or sid in self._used:
                return None
            payload, _, signature = sid.rpartition(".")
            if not hmac.compare_digest(self._sign("cookie", payload), signature):
                return None
            expires = int(payload.split(".")[1])
            if expires <= monotonic():
                return None
            return Session(None, self._sign("csrf", sid), expires)
        session = self.active.get(sid)
        if session and session.expires > monotonic():
            return session
        self.active.pop(sid, None)
        return None

    def reset_activity(self, principal: Principal) -> None:
        """Invalidate old alert consent across tabs without changing login or expiry."""
        for sid, session in self.active.items():
            if session.principal and session.principal.name == principal.name:
                self.active[sid] = replace(session, activity_id=secrets.token_hex(32))

    def discard(self, sid: str) -> None:
        self.active.pop(sid, None)
        if sid.startswith("login."):
            self._used[sid] = None
            if len(self._used) > 2048:
                self._used.popitem(last=False)

    def issue(self, response: Response, principal: Principal | None,
              *, lifetime: int = TTL, display_name: str = "") -> Session:
        sid = secrets.token_urlsafe(32)
        if principal is None:
            ttl = 600
            expires = int(monotonic()) + ttl
            payload = f"login.{expires}.{sid}"
            sid = payload + "." + self._sign("cookie", payload)
            session = Session(None, self._sign("csrf", sid), expires)
        else:
            ttl = min(lifetime, TTL)
            session = Session(principal, secrets.token_urlsafe(32), monotonic() + ttl,
                              display_name, secrets.token_hex(32))
            if len(self.active) >= 2048:
                self.active.popitem(last=False)
            self.active[sid] = session
        response.set_cookie(self.key, sid, max_age=ttl, httponly=True, secure=self.secure,
                            samesite="strict", path="/" if self.secure else self.local_path)
        return session
