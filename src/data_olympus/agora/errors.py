"""The one error type Agora services raise; tools turn it into an envelope."""
from __future__ import annotations

from math import ceil

ERROR_CODES: frozenset[str] = frozenset({
    "invalid",
    "unavailable",
    "not_found",
    "forbidden",
    "conflict",
    "too_large",
    "secret_detected",
    "rate_limited",
    "contact_required",
})


class AgoraError(Exception):
    """A refused Agora operation. ``code`` is one of :data:`ERROR_CODES`.

    ``message`` is safe to return to the caller: it never repeats a body, a
    token or a detected secret.
    """

    def __init__(self, code: str, message: str = "", *, retry_after: int | None = None) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"unknown Agora error code {code!r}")
        super().__init__(code, message)
        self.retry_after = retry_after
        self.code = code
        self.message = message or code

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def check_interval(last: float | None, now: float, interval: int, operation: str) -> None:
    """Compare persisted event times and bound the hint even after a clock rollback."""
    if last is not None and now - last < interval:
        remaining = max(1, ceil(interval - max(0.0, now - last)))
        raise AgoraError("rate_limited", f"Wait before another {operation} request.",
                         retry_after=remaining)
