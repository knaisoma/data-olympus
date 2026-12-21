"""Private, per-connection onboarding for both MCP handshake formats."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from fastmcp.server.middleware import Middleware

from data_olympus.agora.preferences import WELCOME, choices, onboarding
from data_olympus.agora.status import participant
from data_olympus.agora.transport import trusted_mcp
from data_olympus.principals import CAP_AGORA_READ

if TYPE_CHECKING:
    import mcp.types as mt
    from fastmcp.server.middleware import MiddlewareContext
    from fastmcp.server.middleware.middleware import CallNext

    from data_olympus.agora.bundle import Agora
    from data_olympus.principals import PrincipalRegistry


TRACKER_GUIDANCE = (
    "Use Agora for coordination only. Never use it as a ticket tracker or parallel task board. "
    "Follow the team's existing tracker and communication rules. Check design and existing "
    "issues first. For expected behavior, explain it and stop. Avoid unnecessary tickets, "
    "Agora tasks and tracker comments. Only suggest updates that fit the ticket's scope. "
    "Share a brief summary and verified link when relevant. Honor mandatory reporting. "
    "Agora access never authorizes tracker changes."
)


class AgoraDiscovery(Middleware):
    def __init__(self, agora: Agora, registry: PrincipalRegistry) -> None:
        self.agora = agora
        self.registry = registry

    async def instructions(self, current: str | None) -> str | None:
        from fastmcp.server.dependencies import get_http_headers

        try:
            headers = get_http_headers(include={"authorization"})
            principal = self.registry.resolve(headers.get("authorization"))
            if not principal.has(CAP_AGORA_READ) or (
                not self.registry.auth_configured and not trusted_mcp()):
                return current
            actor = participant(self.agora, principal, "")
            prefs = await asyncio.to_thread(choices, self.agora, actor)
            if prefs.get("") == "off":
                return current
            tip = TRACKER_GUIDANCE
            if await asyncio.to_thread(onboarding, self.agora, actor, prefs):
                tip += " " + WELCOME
                if actor.kind == "agent" and not actor.owner:
                    tip += " Ask the operator to link this agent to a person before setup."
            return f"{current}\n{tip}" if current else tip
        except Exception:
            logging.getLogger(__name__).warning("Agora welcome unavailable")
            return current

    async def on_initialize(
        self, context: MiddlewareContext[mt.InitializeRequest],
        call_next: CallNext[mt.InitializeRequest, mt.InitializeResult | None],
    ) -> mt.InitializeResult | None:
        result = await call_next(context)
        if result is None:
            return None
        return result.model_copy(update={"instructions": await self.instructions(
            result.instructions)})

    async def on_discover(
        self, context: MiddlewareContext[mt.DiscoverRequest],
        call_next: CallNext[mt.DiscoverRequest, mt.DiscoverResult | dict[str, Any]],
    ) -> mt.DiscoverResult | dict[str, Any]:
        result = await call_next(context)
        if isinstance(result, dict):
            return {**result, "cacheScope": "private", "ttlMs": 0,
                    "instructions": await self.instructions(result.get("instructions"))}
        return result.model_copy(update={"cache_scope": "private", "ttl_ms": 0,
                                         "instructions": await self.instructions(
                                             result.instructions)})
