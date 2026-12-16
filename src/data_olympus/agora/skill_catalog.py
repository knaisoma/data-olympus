"""Publish only the reviewed Agora workflows bundled in this distribution."""
from __future__ import annotations

import asyncio
import logging
from importlib.resources import files
from typing import TYPE_CHECKING

from fastmcp.skills import Skill
from fastmcp.skills.provider import SkillCatalog, SkillCatalogProvider

from data_olympus.agora.preferences import disabled
from data_olympus.agora.status import participant
from data_olympus.agora.transport import trusted_mcp
from data_olympus.principals import CAP_AGORA_READ

if TYPE_CHECKING:
    from data_olympus.agora.bundle import Agora
    from data_olympus.principals import PrincipalRegistry

WORKFLOWS = ("agora-coordinate", "agora-decisions", "agora-handover")


class AgoraSkills(SkillCatalogProvider):
    """Apply the inbox read policy to discovery and to direct resource reads."""

    def __init__(self, registry: PrincipalRegistry, agora: Agora) -> None:
        self.agora = agora
        self.registry = registry
        root = files(__package__).joinpath("skills")
        # No directory scanning. Never expose KB content, user skills or adjacent files.
        super().__init__({
            name: Skill.from_files({"SKILL.md": root.joinpath(name, "SKILL.md").read_bytes()})
            for name in WORKFLOWS
        })

    async def load_skills(self) -> SkillCatalog:
        # Extension and resource requests do not pass through on_call_tool.
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers(include={"authorization"})
        principal = self.registry.resolve(headers.get("authorization"))
        if not principal.has(CAP_AGORA_READ) or (
                not self.registry.auth_configured and not trusted_mcp()):
            return {}
        try:
            actor = participant(self.agora, principal, "")
            if await asyncio.to_thread(disabled, self.agora, actor):
                return {}
        except Exception:
            logging.getLogger(__name__).warning("Agora skill preferences unavailable")
            return {}
        return await super().load_skills()
