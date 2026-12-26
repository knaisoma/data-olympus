"""Evaluate the same due changes on a sweep and on reads."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from data_olympus.agora.bundle import Agora

logger = logging.getLogger(__name__)


def run_timers(agora: Agora) -> None:
    agora.handovers.run_timers()
    agora.decisions.expire_due()


async def agora_timer_loop(agora: Agora, *, interval_sec: float = 60.0) -> None:
    while True:
        try:
            await asyncio.to_thread(run_timers, agora)
        except Exception as exc:
            # Exception messages and tracebacks can contain private Agora data.
            kind = type(exc).__name__
            if isinstance(exc, sqlite3.Error) and hasattr(exc, "sqlite_errorname"):
                kind = f"{kind} ({exc.sqlite_errorname})"
            logger.error("Agora timer sweep failed: %s", kind)
        await asyncio.sleep(interval_sec)
