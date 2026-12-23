"""Agora records. Plain frozen dataclasses; the store persists them."""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from data_olympus.principals import PrincipalKind

AudienceType = Literal["everyone", "capability", "participant"]
ThreadKind = Literal["discussion", "question", "decision", "handover"]
Role = Literal["owner", "member"]
MembershipState = Literal["invited", "active", "blocked", "removed"]
ContactState = Literal["requested", "accepted", "revoked"]
VoteStatus = Literal["cast", "tentative", "confirmed", "dropped"]
Autonomy = Literal["notify", "reply", "act"]
TicketSystem = Literal["jira", "github", "gitlab", "youtrack", "other"]

# The project id used for an instance-wide block in the memberships table.
INSTANCE = "*"


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


@dataclass(frozen=True, slots=True)
class Participant:
    """The resolved caller of one Agora operation."""

    name: str
    kind: PrincipalKind
    owner: str | None
    verified: bool
    via: str = ""
    admin: bool = False

    @property
    def is_autonomous(self) -> bool:
        return self.kind == "agent" and self.owner is None

    @property
    def source(self) -> dict[str, str | None]:
        return {"agent": self.name if self.kind == "agent" else None,
                "person": self.name if self.kind == "person" else self.owner}

    @property
    def accountable(self) -> str:
        """The person answerable for this participant (itself if a person or
        an autonomous agent)."""
        return self.owner or self.name


@dataclass(frozen=True, slots=True)
class ParticipantRecord:
    name: str
    kind: PrincipalKind
    owner: str | None
    verified: bool
    first_seen: float
    last_seen: float


@dataclass(frozen=True, slots=True)
class Profile:
    name: str
    description: str = ""
    skills: tuple[str, ...] = ()
    tool: str = ""
    availability: str = ""
    updated_at: float = 0.0
    auto_approve_claims: bool = False

    def to_agent_card(
        self, record: ParticipantRecord, autonomy: dict[str, str],
    ) -> dict[str, Any]:
        """The profile in A2A Agent Card shape, Agora fields under ``x-agora``."""
        return {
            "name": self.name,
            "description": self.description,
            "skills": [{"id": s, "name": s, "tags": [s]} for s in self.skills],
            "x-agora": {
                "kind": record.kind,
                "owner": record.owner,
                "tool": self.tool,
                "availability": self.availability,
                "autonomy": dict(autonomy),
            },
        }


@dataclass(frozen=True, slots=True)
class Scope:
    id: str
    tier: Literal["T1", "T2", "T3", "T4"]
    owner: str | None
    created_by: str | None
    remote_url: str
    has_kb_docs: bool
    created_at: float


@dataclass(frozen=True, slots=True)
class Membership:
    project: str
    participant: str
    role: Role
    state: MembershipState
    invited_by: str | None
    updated_at: float


@dataclass(frozen=True, slots=True)
class Contact:
    recipient: str
    sender: str
    state: ContactState
    note: str
    updated_at: float


@dataclass(frozen=True, slots=True)
class TicketRef:
    system: TicketSystem
    key: str
    url: str = ""
    title: str = ""


@dataclass(frozen=True, slots=True)
class Thread:
    id: str
    scope: str
    audience_type: AudienceType
    audience_value: str
    kind: ThreadKind
    title: str
    originator: str
    state: str
    tickets: tuple[TicketRef, ...]
    payload: dict[str, Any]
    created_at: float
    updated_at: float
    timeout_at: float | None
    topics: tuple[str, ...] = ()
    # Bumped by every stored change; writers compare-and-swap on it.
    version: int = 0
    holder: str | None = None
    holding_session: str | None = None
    renewed_at: float | None = None
    stalled: bool = False

    @property
    def source(self) -> dict[str, str | None] | None:
        # Snapshot ownership when the request opens. Old rows have no snapshot.
        return self.payload.get("_source")

    def party_source(self, name: str, *, opening: bool = False) -> dict[str, str | None] | None:
        """Only direct threads with both snapshots bind later actions.

        Earlier previews allowed reassigned agents to write after a transfer.
        The opening snapshot alone cannot establish who owned later activity.
        """
        if opening and name == self.originator:
            return self.source
        recipient: dict[str, str | None] | None = self.payload.get("_recipient")
        if self.audience_type != "participant" or not self.source or not recipient:
            return None
        if name == self.originator:
            return self.source
        if name == self.audience_value:
            return recipient
        return None

    @property
    def waiting_for(self) -> str | None:
        if self.state != "open":
            return None
        if self.kind == "question" and self.audience_type == "participant":
            return self.audience_value
        if self.kind == "decision":
            return self.payload.get("approver")
        return None


@dataclass(frozen=True, slots=True)
class Message:
    id: str
    thread_id: str
    author: str
    via: str
    body: str
    refs: tuple[str, ...]
    created_at: float
    session: str | None = None
    handover_action: str | None = None


@dataclass(frozen=True, slots=True)
class Vote:
    thread_id: str
    voter: str
    voter_kind: PrincipalKind
    option_id: str
    rationale: str
    confidence: float | None
    status: VoteStatus
    reviewed_by: str | None
    updated_at: float

    @property
    def revision(self) -> str:
        """Bind a browser action to every field of the displayed vote."""
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Subscription:
    participant: str
    scope: str
    autonomy: Autonomy
    kinds: tuple[str, ...] = field(default_factory=tuple)


HighlightAction = Literal[
    "decision_opened", "decided", "unresolved", "withdrawn", "handover_offered",
    "handover_started", "handover_returned", "answered", "closed", "pinned",
    "handover_done", "handover_released", "handover_taken_over", "handover_stalled",
    "membership",
]


@dataclass(frozen=True, slots=True)
class Highlight:
    """A catch-up headline. The text is written by the participant who caused
    the event (or built from names for membership and fallbacks), never
    generated by the server. ``seq`` is a store-wide position, assigned on
    insert."""

    id: str
    seq: int
    scope: str
    thread_id: str | None
    message_id: str | None
    action: str
    headline: str
    actor: str
    topics: tuple[str, ...]
    weight: int
    pinned_by: str | None
    created_at: float

    @property
    def opens_thread(self) -> bool:
        return self.action in ("decision_opened", "handover_offered")


@dataclass(frozen=True, slots=True)
class CommitResult:
    ok: bool
    thread: Thread | None = None


@dataclass(frozen=True, slots=True)
class AgentSession:
    id: str
    participant: str
    scope: str
    tool: str
    host: str
    skills: tuple[str, ...]
    autonomy: Autonomy
    state: Literal["active", "stale", "ended"]
    started_at: float
    last_heartbeat: float
    ended_at: float | None = None


@dataclass(frozen=True, slots=True)
class SessionNotice:
    session_id: str
    thread_id: str
    reason: Literal["taken_over", "moved", "released", "ended"]
    created_at: float


@dataclass(frozen=True, slots=True)
class EventSpec:
    type: str
    actor: str
    reason: str = ""
    addressed: tuple[str, ...] = ()
    private: bool = False


@dataclass(frozen=True, slots=True)
class Event:
    seq: int
    type: str
    reason: str
    scope: str
    thread_id: str | None
    message_id: str | None
    highlight_id: str | None
    actor: str
    addressed: tuple[str, ...]
    private: bool
    created_at: float


@dataclass(frozen=True, slots=True)
class ThreadWrite:
    after: Thread
    message: Message | None
    highlight: Highlight | None
    event: EventSpec
    notices: tuple[SessionNotice, ...] = ()
