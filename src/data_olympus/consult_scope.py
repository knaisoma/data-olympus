"""Reviewed requirements and optional retrieval filters for explicit scopes."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

Slug = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,99}$")]
Step = Literal["general", "plan", "design", "implement", "test", "review", "release", "operate"]


class ConsultScope(BaseModel):
    """Expand by repeating the scope with a larger limit and the previous kb_commit."""

    model_config = ConfigDict(extra="forbid", strict=True)
    component: Slug | None = None
    step: Step = "general"
    tier: Literal["T1", "T2", "T3", "T4"] | None = None
    doc_type: Slug | None = None
    feedback: bool = False
    limit: int = Field(default=5, ge=1, le=100)
    expected_commit: str | None = Field(default=None, min_length=1, max_length=256)


class ScopeRule(BaseModel):
    """Operator configuration only. Omitted selectors apply across that dimension."""

    model_config = ConfigDict(extra="forbid", strict=True)
    workspace: Slug | None = None
    component: Slug | None = None
    step: Step | None = None
    stacks: list[Slug] = Field(default_factory=list, max_length=16)
    required: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=100,
    )


def load_policy(raw: str) -> list[ScopeRule]:
    if not raw.strip():
        return []
    try:
        return TypeAdapter(list[ScopeRule]).validate_json(raw)
    except ValidationError:
        raise ValueError("Invalid KB_CONSULT_SCOPES, expected a JSON list of scope rules") from None


@dataclass
class Selection:
    scope: ConsultScope
    required: list[str]
    prefixes: list[str]
    unresolved: str | None = None
    required_ids: list[str] | None = None
    truncated: bool = False

    def optional(self, where: list[str], params: list[object]) -> None:
        self.restrict(where, params)
        if self.required:
            marks = ",".join("?" for _ in self.required)
            where.append(f"docs.id NOT IN ({marks})")
            params.extend(self.required)

    def restrict(self, where: list[str], params: list[object]) -> None:
        # Project-level rules exclude all component subtrees by default.
        project, *others = self.prefixes
        clauses = ["(docs.path GLOB ? AND docs.path NOT GLOB ?)"]
        params.extend([project + "*", project + "components/*"])
        for prefix in others:
            clauses.append("docs.path GLOB ?")
            params.append(prefix + "*")
        where.append("(" + " OR ".join(clauses) + ")")


def select_scope(workspace: str, scope: ConsultScope, policy: list[ScopeRule]) -> Selection:
    try:
        TypeAdapter(Slug).validate_python(workspace)
    except ValidationError:
        return Selection(scope, [], [], "unknown_scope")
    matches = [
        rule for rule in policy
        if rule.workspace in (None, workspace) and rule.component in (None, scope.component)
        and rule.step in (None, scope.step)
    ]
    if policy and not any(r.workspace == workspace and r.component == scope.component
                          for r in matches):
        return Selection(scope, [], [], "unknown_scope")
    required = list(dict.fromkeys(doc for rule in matches for doc in rule.required))
    stacks = sorted({stack for rule in matches for stack in rule.stacks})
    if len(required) > 100 or len(stacks) > 16:
        return Selection(scope, [], [], "policy_limit")
    project = f"projects/{workspace}/"
    prefixes = [project, "universal/", "decisions/", "workflows/"]
    if scope.component:
        prefixes.append(project + "components/" + scope.component + "/")
    prefixes.extend(f"tech-stacks/{stack}/" for stack in stacks)
    return Selection(scope, required, prefixes)
