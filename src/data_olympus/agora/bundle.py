"""Build the Agora services for a running server."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING

from data_olympus.agora.access import Access
from data_olympus.agora.context import AgoraContext, AgoraSettings
from data_olympus.agora.decisions import DecisionService
from data_olympus.agora.errors import AgoraError
from data_olympus.agora.events import EventService
from data_olympus.agora.highlights import HighlightService
from data_olympus.agora.lifecycle import HandoverService
from data_olympus.agora.service import AgoraService
from data_olympus.agora.sessions import SessionService
from data_olympus.agora.sqlite_store import SQLiteAgoraStore
from data_olympus.agora.threads import ThreadService
from data_olympus.audit_log import AuditLog
from data_olympus.config import AGORA_NAME_PATTERN

if TYPE_CHECKING:
    from data_olympus.config import Config
    from data_olympus.index import Index
    from data_olympus.principals import PrincipalRegistry


@dataclass(frozen=True, slots=True)
class Agora:
    ctx: AgoraContext
    access: Access
    core: AgoraService
    threads: ThreadService
    decisions: DecisionService
    highlights: HighlightService
    events: EventService
    sessions: SessionService
    handovers: HandoverService


def build_agora(config: Config, *, idx: Index, registry: PrincipalRegistry) -> Agora:
    """Create the store (its folder and database on first start; nothing else
    on the state volume is touched) and wire every service together."""
    # Every configured principal must be addressable as participant:<name>.
    # Refused before anything is created; do not repeat any configuration values.
    for principal in registry.principals():
        if not AGORA_NAME_PATTERN.fullmatch(principal.name):
            raise ValueError(
                "KB_AGORA_ENABLED: invalid "
                "Agora participant name (letters, digits, '.', '_', '@', '-'; at most "
                "64 characters, starting with a letter or digit). Rename it in "
                "KB_AUTH_PRINCIPALS, or leave Agora off."
            )
    try:
        store = SQLiteAgoraStore(config.agora_state_path)
        audit = AuditLog(log_path=config.agora_audit_log_path,
                         hmac_key=config.audit_hmac_key)
        ctx = AgoraContext(
            store=store, audit=audit,
            settings=AgoraSettings.from_config(config, auth_on=registry.auth_configured),
            kb_categories=lambda: {scope for scope, _ in idx.scope_origins()},
            principal_lookup=registry.get,
            principal_list=registry.principals,
        )
        # Verify private audit history before applying database migrations.
        store.initialize()
        return wire_agora(ctx)
    except (OSError, sqlite3.Error, AgoraError):
        # Permissions and availability can change after the startup checks.
        raise ValueError("Check Agora storage permissions and data integrity") from None


def wire_agora(ctx: AgoraContext) -> Agora:
    """Share one authorization policy and store across both transports."""
    access = Access(ctx)
    access.archive_reassigned()
    highlights = HighlightService(ctx, access)
    core = AgoraService(ctx, access, highlights=highlights)
    events = EventService(ctx, access)
    sessions = SessionService(ctx, access)
    handovers = HandoverService(ctx, access, sessions, highlights)
    sessions.bind(handovers)
    core.bind(handovers)
    highlights.bind(handovers)
    decisions = DecisionService(ctx, access, highlights, handovers=handovers)
    threads = ThreadService(ctx, access, core, decisions=decisions, highlights=highlights,
                            handovers=handovers)
    return Agora(ctx, access, core, threads, decisions, highlights, events, sessions, handovers)
