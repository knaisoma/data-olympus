"""One FastMCP catalog with separate access policies for bundled and KB skills."""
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
from data_olympus.managed_skills import SkillPin, can_read
from data_olympus.principals import CAP_AGORA_READ

if TYPE_CHECKING:
    from data_olympus.agora.bundle import Agora
    from data_olympus.index import Index
    from data_olympus.principals import Principal, PrincipalRegistry

WORKFLOWS = ("agora-coordinate", "agora-decisions", "agora-handover")


class PublishedSkills(SkillCatalogProvider):
    """Resolve permissions and current revisions on every request."""

    def __init__(
        self, registry: PrincipalRegistry, agora: Agora | None, idx: Index,
        pins: tuple[SkillPin, ...],
    ) -> None:
        super().__init__()
        self.agora = agora
        self.registry = registry
        self.idx = idx
        self.pins = pins
        root = files(__package__).joinpath("skills")
        self.bundled = {
            name: Skill.from_files({"SKILL.md": root.joinpath(name, "SKILL.md").read_bytes()})
            for name in WORKFLOWS if agora is not None
        }

    def get_pinned(self, principal: Principal, name: str, sha256: str) -> dict[str, str]:
        if can_read(principal, trusted_mcp()):
            for pin in self.pins:
                if pin.name == name and pin.sha256 == sha256:
                    skill = self.idx.skill_catalog((pin,)).get(pin.path)
                    if skill:
                        return {"status": "available", "content": skill.files["SKILL.md"].decode()}
        return {"status": "unavailable"}

    async def load_skills(self) -> SkillCatalog:
        # Extension and resource requests do not pass through on_call_tool.
        from fastmcp.server.dependencies import get_http_headers

        headers = get_http_headers(include={"authorization"})
        principal = self.registry.resolve(headers.get("authorization"))
        local = trusted_mcp()
        catalog = {}
        if self.pins and can_read(principal, local):
            catalog = await asyncio.to_thread(self.idx.skill_catalog, self.pins)
        if self.agora is None or not principal.has(CAP_AGORA_READ) or (
                not self.registry.auth_configured and not local):
            return catalog
        try:
            actor = participant(self.agora, principal, "")
            if not await asyncio.to_thread(disabled, self.agora, actor):
                catalog.update(self.bundled)
        except Exception:
            logging.getLogger(__name__).warning("Agora skill preferences unavailable")
        return catalog
