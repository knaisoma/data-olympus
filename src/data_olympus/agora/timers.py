"""Evaluate the same due changes on a sweep and on reads."""
from __future__ import annotations

import asyncio
import logging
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
        except Exception:
            logger.exception("Agora timer sweep failed")
        await asyncio.sleep(interval_sec)
