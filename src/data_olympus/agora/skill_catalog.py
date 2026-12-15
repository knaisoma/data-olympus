"""Publish only the reviewed Agora workflows bundled in this distribution."""
from __future__ import annotations

from importlib.resources import files
from typing import TYPE_CHECKING

from fastmcp.skills import Skill
from fastmcp.skills.provider import SkillCatalog, SkillCatalogProvider

from data_olympus.principals import CAP_AGORA_READ

if TYPE_CHECKING:
    from data_olympus.principals import PrincipalRegistry

WORKFLOWS = ("agora-coordinate", "agora-decisions", "agora-handover")


class AgoraSkills(SkillCatalogProvider):
    """Apply the inbox read policy to discovery and to direct resource reads."""

    def __init__(self, registry: PrincipalRegistry) -> None:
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
        if not principal.has(CAP_AGORA_READ):
            return {}
        return await super().load_skills()
