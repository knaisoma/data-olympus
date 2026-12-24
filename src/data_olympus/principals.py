"""Identity + capability model for write authorization.

A :class:`Principal` is resolved from an ``Authorization: Bearer`` header against
a :class:`PrincipalRegistry` built from ``KB_AUTH_TOKEN`` (back-compat: a single
full-capability principal named ``operator``) plus an optional
``KB_AUTH_PRINCIPALS`` JSON list of per-agent tokens with explicit capabilities.

This unifies three review findings into one mechanism:

- **MCP write-tool auth**: the MCP middleware enforces capabilities for write
  tools exactly as the REST layer does, closing the gap where MCP tools bypassed
  ``KB_AUTH_TOKEN``.
- **Per-agent identity & capability policy**: different tokens map to principals
  with different capability sets.
- **Confidence clamp**: a principal that lacks the ``auto_commit`` capability
  has its proposals parked as *pending* regardless of the client-asserted
  confidence, so a caller cannot self-assert ``confidence: 1.0`` to skip review.

Posture summary:

- **No auth configured at all** (no token, no principals): every caller is the
  fully-trusted ``LOCAL_TRUSTED`` principal. This preserves the pre-auth
  trusted-local behavior and is documented as the trusted-agent assumption.
- **Auth configured**: an unknown/missing token is the read-only ``anonymous``
  principal, denied on every write route. A valid token is its mapped
  principal, with writes gated and possibly confidence-clamped by its capabilities.
"""
from __future__ import annotations

import hmac
import json
from dataclasses import dataclass
from typing import Any, Literal

CAP_READ = "read"
CAP_PROPOSE = "propose"
CAP_AUTO_COMMIT = "auto_commit"
CAP_RESOLVE = "resolve"
CAP_BOOTSTRAP = "bootstrap"
CAP_RECORD_EVENT = "record_event"
# Agora (issue #492). Read and post may be added to the default capabilities
# only (KB_AGORA_IMPLICIT_CAPS). An explicit list is authoritative. Admin, which
# manages membership instance-wide, is only ever granted explicitly.
CAP_AGORA_READ = "agora_read"
CAP_AGORA_POST = "agora_post"
CAP_AGORA_ADMIN = "agora_admin"

ALL_CAPABILITIES: frozenset[str] = frozenset({
    CAP_READ, CAP_PROPOSE, CAP_AUTO_COMMIT,
    CAP_RESOLVE, CAP_BOOTSTRAP, CAP_RECORD_EVENT,
    CAP_AGORA_READ, CAP_AGORA_POST, CAP_AGORA_ADMIN,
})

AGORA_IMPLICIT_CAPABILITIES: frozenset[str] = frozenset({CAP_AGORA_READ, CAP_AGORA_POST})

PrincipalKind = Literal["person", "agent"]
_PRINCIPAL_KINDS: frozenset[str] = frozenset({"person", "agent"})

# Least-privilege default for a KB_AUTH_PRINCIPALS entry that omits an explicit
# ``capabilities`` list (item 5). Previously the default was ALL_CAPABILITIES,
# which handed every per-agent token ``resolve`` and ``auto_commit``: letting an
# agent approve its own proposals (self-approval) and skip operator review. The
# safe default grants only read + propose; an operator who genuinely wants a
# higher-privileged agent must opt in by listing capabilities explicitly.
DEFAULT_PRINCIPAL_CAPABILITIES: frozenset[str] = frozenset({CAP_READ, CAP_PROPOSE})

# Write tools (MCP) / routes (REST) mapped to the capability they require.
WRITE_TOOL_CAPABILITY: dict[str, str] = {
    "kb_propose_memory": CAP_PROPOSE,
    "kb_propose_edit": CAP_PROPOSE,
    "kb_resolve_pending": CAP_RESOLVE,
    "kb_bootstrap_project": CAP_BOOTSTRAP,
    "kb_record_event": CAP_RECORD_EVENT,
    "kb_consult_feedback": CAP_RECORD_EVENT,
    "kb_feedback_summary": CAP_RESOLVE,
}

# Agora MCP tools mapped to the capability they require. Checked by the MCP
# auth middleware exactly like WRITE_TOOL_CAPABILITY, so an anonymous caller
# (read only) is refused every Agora tool when auth is configured.
_AGORA_READ_TOOLS = (
    "agora_inbox", "agora_thread_get", "agora_threads", "agora_search",
    "agora_profile_get", "agora_directory", "agora_scopes", "agora_catch_up",
    # Invite responses need only read access. Other actions check agora_post inside the tool.
    "agora_membership",
)
_AGORA_POST_TOOLS = (
    "agora_mark_seen", "agora_caught_up", "agora_workspace_ready",
    "agora_post", "agora_reply", "agora_thread_state", "agora_handover_respond",
    "agora_option_add", "agora_recommend", "agora_vote", "agora_vote_review",
    "agora_decide", "agora_withdraw", "agora_profile_set", "agora_scope_create",
    "agora_subscribe", "agora_unsubscribe", "agora_contact",
    "agora_pin", "agora_unpin", "agora_session_start", "agora_session_heartbeat",
    "agora_session_end", "agora_status_request", "agora_takeover",
)
AGORA_TOOL_CAPABILITY: dict[str, str] = {
    **{name: CAP_AGORA_READ for name in _AGORA_READ_TOOLS},
    **{name: CAP_AGORA_POST for name in _AGORA_POST_TOOLS},
}

# Non-write MCP tools that expose pending/audit/enforcement state and so require
# an authenticated principal when auth is configured, mirroring the REST gating of
# /pending, /audit, /audit/verify, /consult, /gate/check, /cleanup-plan, and
# /session-recap. ``kb_cleanup_plan`` is included (item 6) so the MCP enforcement
# plane matches the REST one: with auth configured, anonymous callers cannot
# reach it. ``kb_session_recap`` (issue #112) is audit-derived per-session
# activity metadata, gated the same way as ``kb_audit`` (codex security review
# concern: it previously diverged from the REST /session-recap posture).
AUTH_REQUIRED_TOOLS: frozenset[str] = frozenset({
    # ``kb_get_pending`` (issue #256) returns the proposed CONTENT rather than
    # only its metadata, so it is gated here alongside ``kb_list_pending``; the
    # tool itself then narrows to the proposing session or a resolver.
    "kb_get_pending",
    "kb_list_pending", "kb_audit", "kb_consult", "kb_gate_check", "kb_compliance",
    "kb_cleanup_plan", "kb_session_recap",
})


@dataclass(frozen=True, slots=True)
class Principal:
    name: str
    capabilities: frozenset[str]
    authenticated: bool = True
    # Agora participant kind and, for an agent, the person it acts for. Both
    # are operator configuration on the KB_AUTH_PRINCIPALS entry and are
    # authoritative: a caller cannot change them.
    kind: PrincipalKind = "agent"
    owner: str | None = None

    def has(self, capability: str) -> bool:
        return capability in self.capabilities

    @property
    def can_auto_commit(self) -> bool:
        return CAP_AUTO_COMMIT in self.capabilities


# Used when no auth is configured (trusted-local mode). authenticated=False so
# the "auth configured" branches never treat it as a real bearer principal, but
# it holds every capability so behavior matches the pre-auth product.
LOCAL_TRUSTED = Principal(
    name="local", capabilities=ALL_CAPABILITIES, authenticated=False, kind="person"
)
ANONYMOUS = Principal(
    name="anonymous", capabilities=frozenset({CAP_READ}), authenticated=False
)


def _extract_bearer(auth_header: str | None) -> str | None:
    if not auth_header:
        return None
    prefix = "Bearer "
    if not auth_header.startswith(prefix):
        return None
    return auth_header[len(prefix):]


def parse_principals_env(raw: str) -> list[dict[str, Any]]:
    """Parse a ``KB_AUTH_PRINCIPALS`` JSON value.

    Unset or blank means no per-agent principals. Any other value must be a
    JSON list of objects, each with a non-empty string ``token``; otherwise
    this raises ``ValueError`` naming the setting and, where it applies, the
    1-based entry number. The message never repeats the value, which carries
    tokens. A malformed value fails startup rather than being dropped,
    because dropping it can leave authentication off entirely."""
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError(
            "KB_AUTH_PRINCIPALS is not valid JSON; expected a list of "
            '{"name", "token", "capabilities"} objects'
        ) from None
    if not isinstance(data, list):
        raise ValueError("KB_AUTH_PRINCIPALS must be a JSON list of objects")
    if not data:
        raise ValueError(
            "KB_AUTH_PRINCIPALS is an empty list; unset it, or list at least "
            "one principal"
        )
    for number, entry in enumerate(data, start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"KB_AUTH_PRINCIPALS entry {number} is not an object")
        token = entry.get("token")
        if not isinstance(token, str) or not token.strip():
            raise ValueError(
                f"KB_AUTH_PRINCIPALS entry {number} has no non-empty string "
                "'token'"
            )
    return data


class PrincipalRegistry:
    """Maps bearer tokens to principals; resolves an Authorization header."""

    def __init__(
        self, *, auth_token: str = "", principals: list[dict[str, Any]] | None = None,
        agora_implicit_caps: bool = False,
    ) -> None:
        self._by_token: list[tuple[str, Principal]] = []
        self._by_name: dict[str, Principal] = {}
        if auth_token:
            operator = Principal("operator", ALL_CAPABILITIES, authenticated=True,
                                 kind="person")
            self._by_token.append((auth_token, operator))
            self._by_name[operator.name] = operator
        # Ownership of a parked proposal is the principal NAME (issue #256), so
        # two credentials sharing a name share ownership. Two unnamed
        # principals both defaulting to "agent" was enough for a read-only
        # credential to read a proposer's draft. A collision is refused at
        # construction rather than resolved silently: an operator who meant two
        # identities must say so, and one who meant an alias can say that too.
        seen_names = {"operator"} if auth_token else set()
        # (entry number, owner) checked once every entry is parsed, so an
        # owner may appear later in the list than its agent.
        owned: list[tuple[int, str]] = []
        for number, spec in enumerate(principals or [], start=1):
            token = str(spec.get("token", "")).strip()
            if not token:
                continue
            name = str(spec.get("name", "")).strip() or "agent"
            # The authenticated name must fit one KB-Principal Git trailer.
            # Reject it at startup before a write can fail without an audit event.
            # JSON escapes can decode to lone surrogates that the UTF-8 audit
            # log and Git cannot store. Never include a configured value here.
            try:
                name.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("principal name must be valid UTF-8") from None
            if name.splitlines() != [name] or "\x00" in name:
                raise ValueError("principal name must be a single line without NUL")
            if name in seen_names:
                raise ValueError(
                    f"KB_AUTH_PRINCIPALS entry {number}: duplicate principal name. "
                    "Principal names are "
                    "ownership identities and must be unique. Give each "
                    "credential its own 'name'."
                )
            seen_names.add(name)
            caps = spec.get("capabilities")
            if caps is None:
                # Least-privilege default (item 5): read + propose only. An entry
                # that needs resolve/auto_commit/bootstrap must list them.
                capset = DEFAULT_PRINCIPAL_CAPABILITIES
            else:
                capset = frozenset(str(c).strip() for c in caps if str(c).strip())
            if agora_implicit_caps and "capabilities" not in spec:
                capset = capset | AGORA_IMPLICIT_CAPABILITIES
            kind_raw = spec.get("kind", "agent")
            if not isinstance(kind_raw, str) or kind_raw not in _PRINCIPAL_KINDS:
                raise ValueError(
                    f"KB_AUTH_PRINCIPALS entry {number} has an invalid "
                    "'kind'; expected 'person' or 'agent'"
                )
            kind: PrincipalKind = "person" if kind_raw == "person" else "agent"
            owner_raw = spec.get("owner")
            owner: str | None = None
            if owner_raw is not None:
                if not isinstance(owner_raw, str) or not owner_raw.strip():
                    raise ValueError(
                        f"KB_AUTH_PRINCIPALS entry {number} has an "
                        "invalid 'owner'; expected a principal name"
                    )
                owner = owner_raw.strip()
                if kind == "person":
                    raise ValueError(
                        f"KB_AUTH_PRINCIPALS entry {number} is a person "
                        "with an owner; only agents have owners"
                    )
                if owner == name:
                    raise ValueError(
                        f"KB_AUTH_PRINCIPALS entry {number} names itself "
                        "as its own owner"
                    )
                owned.append((number, owner))
            principal = Principal(name, capset, authenticated=True, kind=kind,
                                  owner=owner)
            self._by_token.append((token, principal))
            self._by_name[name] = principal
        for number, owner in owned:
            target = self._by_name.get(owner)
            if target is None:
                raise ValueError(
                    f"KB_AUTH_PRINCIPALS entry {number} has an owner that is not "
                    "a configured principal"
                )
            if target.kind != "person":
                raise ValueError(
                    f"KB_AUTH_PRINCIPALS entry {number} has an owner that is not a person"
                )

    @property
    def auth_configured(self) -> bool:
        return bool(self._by_token)

    def get(self, name: str) -> Principal | None:
        """The configured principal with this name, or None."""
        return self._by_name.get(name)

    def principals(self) -> list[Principal]:
        """Every configured principal, in configuration order."""
        return list(self._by_name.values())

    def resolve(self, auth_header: str | None) -> Principal:
        if not self.auth_configured:
            return LOCAL_TRUSTED
        token = _extract_bearer(auth_header)
        if token is not None:
            for known, principal in self._by_token:
                if hmac.compare_digest(token.encode(), known.encode()):
                    return principal
        return ANONYMOUS
