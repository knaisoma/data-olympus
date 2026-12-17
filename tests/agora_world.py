"""Shared fixtures for the Agora service tests (issue #492).

The world: a temporary SQLite store and audit log, KB categories
``project:alpha`` and ``stack:python``, and a registry with ana and ben
(persons), ana-claude (an agent owned by ana), ben-claude (owned by ben), rogue
(an autonomous agent), admin (a person with agora_admin) and carol (a person).
Auth is on unless a test builds the no-auth world.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from data_olympus.agora.access import Access
from data_olympus.agora.context import AgoraContext, AgoraSettings
from data_olympus.agora.identity import resolve_participant
from data_olympus.agora.service import AgoraService
from data_olympus.agora.sqlite_store import SQLiteAgoraStore
from data_olympus.audit_log import AuditLog
from data_olympus.principals import LOCAL_TRUSTED, PrincipalRegistry

if TYPE_CHECKING:
    from pathlib import Path

    from data_olympus.agora.models import Participant

PRINCIPALS: list[dict[str, Any]] = [
    {"name": "ana", "token": "t-ana", "kind": "person"},
    {"name": "ben", "token": "t-ben", "kind": "person"},
    {"name": "carol", "token": "t-carol", "kind": "person"},
    {"name": "ana-claude", "token": "t-ac", "owner": "ana"},
    {"name": "ben-claude", "token": "t-bc", "owner": "ben"},
    {"name": "rogue", "token": "t-rogue"},
    {"name": "admin", "token": "t-admin", "kind": "person",
     "capabilities": ["read", "agora_read", "agora_post", "agora_admin"]},
]


class Clock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def __call__(self) -> float:
        self.now += 0.001
        return self.now


def make_ctx(tmp_path: Path, *, auth_on: bool = True,
             categories: set[str] | None = None) -> AgoraContext:
    registry = PrincipalRegistry(principals=PRINCIPALS, agora_implicit_caps=True)
    store = SQLiteAgoraStore(str(tmp_path / "agora" / "agora.db"))
    store.initialize()
    audit = AuditLog(log_path=str(tmp_path / "agora" / "audit.log"))
    settings = AgoraSettings(
        auth_on=auth_on, local_person="aj", agent_votes=True,
        agent_vote_threshold=0.85, max_body_bytes=32768,
        decision_timeout_sec=604800,
    )
    cats = categories if categories is not None else {"project:alpha", "stack:python"}
    return AgoraContext(
        store=store, audit=audit, settings=settings,
        kb_categories=lambda: set(cats),
        principal_lookup=registry.get if auth_on else (lambda _n: None),
        principal_list=registry.principals if auth_on else None,
        clock=Clock(),
    )


def participant(name: str) -> Participant:
    registry = PrincipalRegistry(principals=PRINCIPALS, agora_implicit_caps=True)
    principal = registry.get(name)
    assert principal is not None
    return resolve_participant(principal, agent_identity="", auth_on=True,
                               local_person="aj")


def local(identity: str = "") -> Participant:
    return resolve_participant(LOCAL_TRUSTED, agent_identity=identity, auth_on=False,
                               local_person="aj")


@pytest.fixture
def ctx(tmp_path: Path) -> AgoraContext:
    return make_ctx(tmp_path)


@pytest.fixture
def access(ctx: AgoraContext) -> Access:
    return Access(ctx)


@pytest.fixture
def hs(ctx: AgoraContext, access: Access) -> Any:
    from data_olympus.agora.highlights import HighlightService

    return HighlightService(ctx, access)


@pytest.fixture
def svc(ctx: AgoraContext, access: Access, hs: Any) -> AgoraService:
    return AgoraService(ctx, access, highlights=hs)


@pytest.fixture
def core(svc: AgoraService) -> AgoraService:
    return svc


@pytest.fixture
def svc_no_auth(tmp_path: Path) -> AgoraService:
    from data_olympus.agora.highlights import HighlightService

    c = make_ctx(tmp_path / "noauth", auth_on=False)
    a = Access(c)
    return AgoraService(c, a, highlights=HighlightService(c, a))


@pytest.fixture
def ana() -> Participant:
    return participant("ana")


@pytest.fixture
def ben() -> Participant:
    return participant("ben")


@pytest.fixture
def carol() -> Participant:
    return participant("carol")


@pytest.fixture
def ana_claude() -> Participant:
    return participant("ana-claude")


@pytest.fixture
def ben_claude() -> Participant:
    return participant("ben-claude")


@pytest.fixture
def rogue() -> Participant:
    return participant("rogue")


@pytest.fixture
def admin() -> Participant:
    return participant("admin")


@pytest.fixture
def local_agent() -> Participant:
    return local("claude")


@pytest.fixture
def ds(ctx: AgoraContext, access: Access, hs: Any) -> Any:
    from data_olympus.agora.decisions import DecisionService
    from data_olympus.agora.lifecycle import HandoverService
    from data_olympus.agora.sessions import SessionService

    sessions = SessionService(ctx, access)
    handovers = HandoverService(ctx, access, sessions, hs)
    sessions.bind(handovers)
    hs.bind(handovers)
    return DecisionService(ctx, access, highlights=hs, handovers=handovers)


@pytest.fixture
def ts(ctx: AgoraContext, access: Access, core: AgoraService, ds: Any, hs: Any) -> Any:
    from data_olympus.agora.threads import ThreadService

    core.bind(ds.handovers)
    return ThreadService(ctx, access, core, decisions=ds, highlights=hs,
                         handovers=ds.handovers)


class World:
    def __init__(self, tmp_path: Path):
        from data_olympus.agora.bundle import wire_agora

        self.ctx = make_ctx(tmp_path)
        self.store = self.ctx.store
        self.clock = self.ctx.clock
        self.agora = wire_agora(self.ctx)
        self.core = self.agora.core
        self.access = self.agora.access
        self.threads = self.agora.threads
        self.highlights = self.agora.highlights
        self.decisions = self.agora.decisions
        self.sessions = self.agora.sessions
        self.events = self.agora.events
        self.lifecycle = self.agora.handovers
        for record in PRINCIPALS:
            name = record["name"]
            setattr(self, name.replace("-", "_"), participant(name))
        self.access.resolve_scope(self.ana, "project:alpha", claim=True)
        for member in (self.ben, self.carol, self.rogue):
            self.core.membership(self.ana, action="invite", project="project:alpha",
                                 participant=member.name)
            self.core.membership(member, action="accept", project="project:alpha",
                                 participant=member.name)

    def reassign_owner(self, agent, new_owner):
        registry = PrincipalRegistry(principals=[
            {**p, "owner": new_owner} if p["name"] == agent else p for p in PRINCIPALS
        ], agora_implicit_caps=True)
        self.ctx.principal_lookup = registry.get
        self.ctx.principal_list = registry.principals

    def remove_member(self, scope, name):
        rec = self.ctx.known(name)
        self.core.membership(self.ana, action="remove", project=scope,
                             participant=rec.owner or name)

    def handover(self, to, by=None):
        actor = by or self.ana
        if not self.core.contact_ok(actor, to):
            self.core.contact(actor, action="request", other=to)
            self.core.contact(participant(to), action="accept", other=actor.name)
        return self.post_handover(actor, audience=f"participant:{to}")

    def post_direct(self, actor, to):
        return self.handover(to, by=actor)

    def post_handover(self, actor, scope="project:alpha", audience="everyone"):
        from data_olympus.agora.threads import HandoverInput

        return self.threads.post(actor, scope=scope, audience=audience, kind="handover",
                                 title="Test", handover=HandoverInput(summary="Run tests"))

    def pool_handover(self, by=None):
        return self.post_handover(by or self.ana)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def start(world, actor, scope="project:alpha", **kwargs):
    return world.sessions.start(actor, scope=scope, tool="codex", host="laptop",
                                **kwargs).session


def started(world, holder, with_session=False):
    thread = world.handover(holder.name)
    session = start(world, holder).id if with_session else None
    return world.lifecycle.respond(holder, thread.id, "accept", session=session)


def stalled_item(world, holder, originator=None, with_session=True):
    thread = world.pool_handover(by=originator)
    session = start(world, holder).id if with_session else None
    item = world.lifecycle.respond(holder, thread.id, "claim", session=session)
    if item.state == "claim_pending":
        world.lifecycle.respond(participant(holder.owner), thread.id, "approve_claim")
    world.clock.advance(901 if with_session else 259201)
    world.lifecycle.run_timers()
    return world.store.get_thread(thread.id)


def last_event(world, thread_id):
    return world.store.list_events(after_seq=0, limit=1, scopes={"project:alpha"},
                                   direct_for=None, thread_id=thread_id, newest_first=True)[0]


def headline_actions(world, thread_id):
    return [h.action for h in world.store.list_highlights(
        after_seq=0, upto_seq=world.store.max_seq(), scopes={"project:alpha"})
        if h.thread_id == thread_id]


def notices_for(world, session_id):
    return world.sessions.notices(session_id)


def race(first, second):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from data_olympus.agora.errors import AgoraError

    barrier = Barrier(2)

    def run(call):
        barrier.wait(timeout=5)
        try:
            return call()
        except AgoraError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(run, [first, second]))
