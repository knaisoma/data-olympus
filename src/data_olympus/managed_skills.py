"""Reviewed Markdown skills. Only the operator can approve a name and revision."""
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from data_olympus.format.frontmatter import parse_frontmatter
from data_olympus.format.validate import VALIDITY_DATE_FIELDS, normalize_validity_date
from data_olympus.principals import CAP_READ, LOCAL_TRUSTED, Principal

if TYPE_CHECKING:
    from fastmcp.skills import Skill

MAX_BYTES = 32768


class SkillPin(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    name: str = Field(pattern=r"^kb-[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def path(self) -> str:
        return f"kb/{self.sha256}/{self.name}"


class SkillReference(SkillPin):
    rule_id: str
    status: Literal["available", "unavailable"]
    uri: str | None = None


_PINS = TypeAdapter(list[SkillPin])


def load_pins(raw: str) -> tuple[SkillPin, ...]:
    try:
        pins = _PINS.validate_json(raw.strip() or "[]")
        if len(pins) <= 32 and len({p.name for p in pins}) == len(pins):
            return tuple(pins)
    except ValidationError:
        pass
    raise ValueError("KB_MANAGED_SKILLS requires up to 32 unique kb- names with SHA-256 pins")


def can_read(principal: Principal, local: bool) -> bool:
    return principal.has(CAP_READ) and (
        principal.authenticated or (principal is LOCAL_TRUSTED and local)
    )


def reviewed_skill(pin: SkillPin, text: str) -> Skill | None:
    """Validate the exact indexed bytes used to construct the resource."""
    from fastmcp.skills import Skill

    data = text.encode()
    if len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != pin.sha256:
        return None
    try:
        fm, body = parse_frontmatter(text)
        validity = fm.get("validity", {})
        if (fm.get("id") != pin.name or fm.get("name") != pin.name
                or fm.get("status") != "active" or fm.get("type") != "skill"
                or fm.get("superseded_by") or not body.strip()
                or not isinstance(validity, dict)
                or any(normalize_validity_date(validity.get(k))[1] for k in VALIDITY_DATE_FIELDS)):
            return None
        skill = Skill.from_files({"SKILL.md": data})
        return skill if skill.name == pin.name else None
    except (ValueError, TypeError, RecursionError):
        return None


def references(rule_id: str, text: str, catalog: dict[str, Skill]) -> list[SkillReference]:
    """Only resolve literal pins from frontmatter. Never follow links recursively."""
    if "skill_refs" not in text:
        return []
    try:
        fm, _ = parse_frontmatter(text)
        raw = fm.get("skill_refs")
        if not isinstance(raw, list) or len(raw) > 8:
            return []
        pins = _PINS.validate_python(raw, strict=True)
    except (ValueError, RecursionError):
        return []
    return [
        SkillReference(
            rule_id=rule_id, name=p.name, sha256=p.sha256,
            status="available" if p.path in catalog else "unavailable",
            uri=f"skill://{p.path}/SKILL.md" if p.path in catalog else None,
        )
        for p in dict.fromkeys(pins)
    ]
