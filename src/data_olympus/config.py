"""Configuration loading from environment variables."""
from __future__ import annotations

import logging
import os
import re
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from data_olympus.audit_log import rotated_paths
from data_olympus.consult_scope import ScopeRule, load_policy
from data_olympus.managed_skills import SkillPolicy, load_skill_policy
from data_olympus.tool_discovery import ToolDiscoveryMode, load_tool_discovery_mode

_log = logging.getLogger("data_olympus.config")

# How a path setting got its value, for error messages that tell the operator
# where to look. A path that came from the environment is the operator's to fix;
# a path that came from the default means the setting was never supplied.
PATH_SOURCE_ENV = "environment"
PATH_SOURCE_DEFAULT = "default"


@dataclass(frozen=True, slots=True)
class Config:
    """Immutable runtime configuration."""

    kb_main_path: Path
    kb_index_path: Path
    kb_remote_url: str
    sync_interval_sec: int
    staleness_degraded_sec: int
    confidence_threshold: float
    http_port: int
    worktree_root: str = "/kb-worktrees"
    pending_root: str = "/state/pending"
    push_queue_root: str = "/state/push-queue"
    write_block_tiers: list[str] = field(default_factory=list)
    write_block_paths: list[str] = field(default_factory=list)
    # Writing rules on write-pipeline postimages (issue #283): "enforce",
    # "warn" (report findings, still commit) or "off"; and fnmatch globs of
    # target paths the rules skip, matched like write_block_paths.
    writing_rules_mode: str = "warn"
    writing_rules_exclude_paths: list[str] = field(default_factory=list)
    rate_limit_per_hour: int = 100
    rate_limit_per_ip_per_hour: int = 0
    # Separate ceiling for the high-frequency /api/v1/gate/check route (the
    # enforcement hook's per-tool-action freshness probe). 0 (default) disables
    # throttling for that route: it is a mandatory, once-per-tool-call, read-only
    # probe, so any fixed hourly quota self-DoSes an active multi-agent fleet
    # (behind ingress all clients collapse to one limiter bucket). Reads are
    # already unthrottled; this keeps gate/check consistent with them. Set a
    # positive value only if you want an explicit backstop.
    gate_check_rate_limit_per_hour: int = 0
    max_text_bytes: int = 262144
    max_postimage_bytes: int = 1048576
    max_body_bytes: int = 2097152
    max_bootstrap_files: int = 50
    pending_timeout_sec: int = 86400
    pending_queue_cap: int = 100
    # Age (seconds) after which a crash-orphaned AUTO-COMMIT path lock is reclaimed
    # by pending_gc_loop (KB_AUTO_COMMIT_LOCK_TTL_SEC). An auto-commit critical
    # section is seconds long, so a lock older than this cannot have a live holder;
    # the default of 600s (10 min) is a wide safety margin. Pending-proposal locks
    # are NEVER reclaimed by this TTL (they live until resolve/expiry). Startup
    # reclaims every auto-commit lock unconditionally (a fresh process holds none).
    auto_commit_lock_ttl_sec: int = 600
    # How long a claimed pending entry may sit before the sweep
    # RECONCILES it (issues #253, #254). Age only selects what to
    # look at; the outcome comes from durable evidence.
    pending_claim_ttl_sec: int = 900
    # Operator additions to the governed-action vocabulary (issue #257).
    # These EXTEND the shipped lists in enforce_policy; they never replace
    # them, so enabling one cannot silently drop coverage the product had.
    governed_extra_keywords: tuple[str, ...] = ()
    governed_extra_path_globs: tuple[str, ...] = ()
    governed_extra_command_patterns: tuple[str, ...] = ()
    # Operator-supplied secret-scan regexes (KB_SECRET_SCAN_EXTRA_PATTERNS),
    # validated at load and installed into the scan gate by the server.
    secret_scan_extra_patterns: tuple[str, ...] = ()
    worktree_idle_sec: int = 3600
    git_key_path: str = "/tmp/git-key"
    # Branch of the knowledge-base repository the server fetches, fast-forwards,
    # rebases session worktrees onto, and pushes to (KB_GIT_BRANCH, issue #289).
    # Every git operation against the remote used to name "main" literally, so a
    # repository whose trunk is called anything else could not be served. The
    # default keeps existing deployments byte-identical. Validated at load: an
    # unusable ref name fails startup rather than reaching a git command line.
    kb_git_branch: str = "main"
    audit_log_path: str = "/state/audit/events.log"
    audit_hmac_key: str = ""
    # Size-based audit-log rotation threshold in bytes (KB_AUDIT_MAX_BYTES). 0
    # (default) disables rotation: the log stays a single file (backward
    # compatible). When set, a fresh append rotates the live file once it exceeds
    # this size; the tamper-evident hash chain carries across the boundary.
    audit_max_bytes: int = 0
    auth_token: str = ""
    auth_principals: list[dict[str, Any]] = field(default_factory=list)
    oidc: str = field(default="", repr=False)
    oidc_client_secret: str = field(default="", repr=False)
    # KB_AUTH_REQUIRED: refuse to start unless a usable principal is configured.
    auth_required: bool = False
    consult_ttl_sec: int = 300
    # What a fresh explicit consult clears (KB_GATE_CLEARANCE, issue #296):
    # "intent" clears only the governed actions the consult's intent covers;
    # "pair" restores the earlier rule, any fresh explicit consult for the
    # (session, workspace) pair clears every governed action. Validated at load.
    gate_clearance: str = "intent"
    ledger_path: str = "/state/ledger.json"
    managed_skills: SkillPolicy = ()
    consult_scopes: list[ScopeRule] = field(default_factory=list)
    consult_feedback_path: str = ""
    # Maintenance ledger (issue #113): committed frontmatter-only markdown doc
    # recording corpus-state audit flags (missing `status`, recently-expired /
    # expiring-soon docs per #107 validity data), refreshed on every index
    # build when the computed state changes. The default lives under the
    # generic `tooling/` taxonomy prefix (index._DEFAULT_PATH_RULES maps it to
    # tier "tooling"); a deployment using a custom KB_TAXONOMY_PATH must make
    # sure this path still resolves inside an INDEXED prefix, or the ledger is
    # committed but never searchable/gettable. Not to be confused with
    # ``ledger_path`` above (the unrelated ConsultationLedger JSON state file).
    maintenance_ledger_path: str = "tooling/maintenance-ledger.md"
    # Window sizes (days) for the "recently expired" / "expiring soon" buckets.
    maintenance_recently_expired_days: int = 30
    maintenance_expiring_soon_days: int = 30
    # Review-due verification-age threshold, days (issue #142). None (default,
    # unset env var) disables the derivation entirely: compute_freshness's
    # verification-age check does not run, matching the pre-#142 default
    # exactly, so an existing deployment is unaffected until an operator opts
    # in. When set, a document with no explicit recheck_by is reported
    # "stale" once its last_verified is older than this many days, or has no
    # last_verified at all.
    review_due_after_days: int | None = None
    # Virtual status autofill for legacy (pre-0.4.0) corpora (issue #147 / KNA-69).
    # Default ON. When on, the index build treats a doc missing `status` as
    # `active` IN MEMORY only (the SQLite `docs.status` column and the in-force
    # retrieval view), so a pre-0.4.0 corpus does not silently lose its in-force
    # docs on upgrade. The markdown source file is NEVER touched by the build:
    # Index.build stays a read-only parse. The maintenance ledger still reports
    # the PHYSICAL missing-status gap (so it keeps nagging until the operator runs
    # `data-olympus migrate status --apply`, which is the only lane that writes
    # `status` to disk). Set KB_STATUS_AUTOFILL=off to restore the conservative
    # pre-#147 behavior (a status-less doc is served but never in-force). This
    # intentionally reverses the #114 "never guess status" stance: for the narrow
    # legacy-upgrade case, a seamless default beats conservative flagging.
    status_autofill: bool = True
    # Globs (KB_STATUS_EXEMPT_PATHS, comma-separated) of indexed files that are
    # exempt from the missing-status check, e.g. root files the write gate
    # refuses and files tools read verbatim. Reported as status_exempt.
    status_exempt_paths: list[str] = field(default_factory=list)
    # Where kb_main_path / kb_index_path came from: PATH_SOURCE_ENV when the
    # operator supplied a non-blank value, PATH_SOURCE_DEFAULT when the setting
    # was absent or blank. Used only to make a startup failure name the setting
    # and say whether the operator ever configured it. Defaults to
    # PATH_SOURCE_DEFAULT so a programmatic caller that passes paths directly
    # (build_app in tests) does not have to supply provenance it does not have.
    kb_main_path_source: str = PATH_SOURCE_DEFAULT
    kb_index_path_source: str = PATH_SOURCE_DEFAULT
    # Streamable-http session reaping: terminate transports idle beyond this many
    # seconds to bound _server_instances (see session_metrics). 0 disables the
    # reaper (observability-only). The scan runs every session_reap_interval_sec.
    # An in-flight GET SSE stream is kept non-idle by the activity middleware, so
    # this window only clears sessions whose stream has actually closed (an
    # abandoned handshake); 5 minutes keeps those from piling up.
    session_idle_timeout_sec: int = 300
    session_reap_interval_sec: int = 60
    # How often the activity middleware re-stamps a session while its GET SSE
    # stream is open, so a quiet-but-connected client is never reaped. Clamped
    # below session_idle_timeout_sec at wiring time.
    session_touch_interval_sec: int = 30
    # Optional override for the status-aware reranker's status->weight map
    # (issue #37). None means "use the Index built-in default map". A negative
    # weight boosts an in-force status, a positive one penalizes a retired one.
    status_weights: dict[str, float] | None = None
    read_only: bool = False
    tools: frozenset[str] | None = None
    require_in_force: bool = False
    get_current_only: bool = False
    warning_contradicts: bool = False
    tool_discovery_mode: ToolDiscoveryMode = "search"
    # Corpus co-occurrence query expansion (issue #40). Default ON. The build-time
    # table is bounded by ``cooccurrence_k`` related terms per term above the
    # ``cooccurrence_min_count`` / ``cooccurrence_min_pmi`` thresholds. These are
    # surfaced here for discoverability; the build path in Index.build reads the
    # same env vars directly (mirroring the synonym expander), so the CLI indexer
    # honours them without threading Config through.
    cooccurrence_enabled: bool = True
    cooccurrence_k: int = 5
    cooccurrence_min_count: int = 3
    cooccurrence_min_pmi: float = 0.1
    # Corpus-size floor below which co-occurrence is auto-disabled, and per-doc
    # unique-token cap on O(n^2) pair counting (finding (b), WP2b).
    cooccurrence_min_docs: int = 50
    cooccurrence_max_doc_tokens: int = 400
    # Trigram fuzzy-match fallback (issue #41). Default OFF so existing search
    # behaviour is unchanged. When on, a primary FTS query returning at or below
    # ``trigram_fallback_threshold`` hits is backfilled from the trigram index so
    # a typo or partial identifier still reaches its document; the backfill only
    # ever appends after primary hits (as a RANK_CLASS_BACKFILL class). Surfaced
    # here for discoverability. The trigram table is now created and populated
    # ONLY when the fallback is enabled (KB_TRIGRAM_MODE=on) (finding (c), WP2b),
    # so a default deployment pays no trigram build/size cost; Index.search reads
    # these to gate the query-time fallback.
    trigram_fallback_enabled: bool = False
    trigram_fallback_threshold: int = 3
    # Optional local-embedding hybrid ranking (issue #42). Default OFF so the
    # zero-dependency lexical mode stays the default and no embedding library is
    # imported. When on, docs are embedded at build time (schema v8 doc_vectors)
    # and a hybrid reranker blends normalised bm25 with query-doc cosine.
    # ``embeddings_weight`` in [0, 1] is the cosine fraction of the blend;
    # ``embeddings_model`` names the local ONNX model. Surfaced here for
    # discoverability; the build path reads the same env vars directly (mirroring
    # the trigram/co-occurrence features), so the CLI indexer honours them.
    embeddings_enabled: bool = False
    embeddings_weight: float = 0.35
    embeddings_model: str = "BAAI/bge-small-en-v1.5"
    # Trusted reverse-proxy addresses for X-Forwarded-For handling
    # (KB_TRUSTED_PROXIES, comma-separated). Empty (default) means uvicorn runs
    # with proxy_headers OFF: X-Forwarded-For is ignored and the real remote_addr
    # is the immediate peer, so a client cannot spoof its address to dodge the
    # per-IP rate limiter. Set to the ingress/proxy IP(s) (or ``*`` to trust any
    # peer, ONLY safe when nothing untrusted can reach the port directly) to make
    # the rate limiter see the true client IP behind the proxy. See docs/serving.md.
    trusted_proxies: list[str] = field(default_factory=list)
    # Public hostnames the reverse proxy presents in the Host header
    # (KB_PUBLIC_HOSTNAMES, comma-separated). Mapped to fastmcp's Host-header
    # allowlist when the HTTP app is built (see server.main). Empty (default)
    # leaves fastmcp reading its own FASTMCP_HTTP_ALLOWED_HOSTS env knob, so
    # behaviour is unchanged for existing deployments. This exists so operators
    # configure data-olympus directly (`KB_*`) rather than reaching for the
    # fastmcp dependency's env var. Getting it wrong is the silent-breakage shape
    # that caused the 2026-07-09 kn-dev 421 outage: host-protection on + a public
    # bind + no allowed host -> every proxied request 421s while readiness stays
    # green (direct pod probes pass). See docs/serving.md and server._resolve_allowed_hosts.
    public_hostnames: list[str] = field(default_factory=list)
    # Periodic "a newer version is published" check (issue #146 / KNA-68).
    # ``disable_version_check`` (KB_DISABLE_VERSION_CHECK, default off) makes an
    # air-gapped deployment do ZERO outbound calls: the background task is not
    # spawned at all. When enabled, the task runs once every
    # ``version_check_interval_sec`` (default 24h) on a worker thread and caches
    # the result on ServerState; the /api/v1/health route only READS the cached
    # value, never the network (a blocking urllib lookup on the async request
    # path would freeze the event loop for the timeout and stall readiness).
    disable_version_check: bool = False
    version_check_interval_sec: int = 86400
    # Agora (issue #492): an optional communication hub for people and their
    # agents. Available by default. When disabled, no agora_* tool is registered and
    # nothing is created on the state volume. The default folder sits on the
    # existing state volume, so enabling it never changes a StatefulSet's
    # volumes; a deployment may mount a dedicated volume there instead.
    agora_enabled: bool = True
    agora_project_visibility: str = "restricted"
    agora_state_path: str = ""
    agora_audit_log_path: str = ""
    agora_implicit_caps: bool = True
    agora_local_person: str = "local"
    agora_agent_votes: bool = True
    agora_agent_vote_threshold: float = 0.85
    agora_max_body_bytes: int = 32768
    agora_rate_limit_per_hour: int = 300
    agora_decision_timeout_sec: int = 604800
    agora_session_stale_sec: int = 900
    agora_session_expire_sec: int = 604800
    agora_handover_idle_sec: int = 259200
    agora_claim_approval_sec: int = 86400
    agora_takeover_grace_sec: int = 14400
    agora_stream_max_per_participant: int = 8
    agora_stream_max_total: int = 256
    http_loopback_only: bool = False

    def __post_init__(self) -> None:
        if (self.tools is not None or self.require_in_force or self.get_current_only
                or self.warning_contradicts):
            if not self.read_only:
                raise ValueError("read restrictions require KB_READ_ONLY=true")
            if self.get_current_only and not self.require_in_force:
                raise ValueError("KB_GET_CURRENT_ONLY requires KB_REQUIRE_IN_FORCE=true")
            if self.warning_contradicts and not self.require_in_force:
                raise ValueError("KB_WARNING_CONTRADICTS requires KB_REQUIRE_IN_FORCE=true")
            safe = {"kb_search", "kb_get", "kb_health"}
            helpers = {"tool_search", "call_tool"}
            allowed = safe if self.require_in_force else safe | {
                "kb_outline", "kb_list", "kb_curate", "kb_suggest_skills",
                "kb_onboarding_status", "kb_cleanup_plan",
            }
            if self.tools is not None:
                if not self.tools & allowed or self.tools - allowed - helpers:
                    raise ValueError("KB_TOOLS must name permitted read tools")
                if self.tools & helpers and (not helpers <= self.tools
                                             or self.tool_discovery_mode != "search"):
                    raise ValueError("KB_TOOLS requires both discovery helpers in search mode")
        base = Path(self.ledger_path).parent / "agora"
        if not self.agora_state_path:
            object.__setattr__(self, "agora_state_path", str(base / "agora.db"))
        if not self.agora_audit_log_path:
            object.__setattr__(self, "agora_audit_log_path", str(base / "audit.log"))
        self.validate_storage()

    @property
    def read_catalog(self) -> frozenset[str] | None:
        if self.tools is None and self.require_in_force:
            return frozenset({"kb_search", "kb_get", "kb_health"})
        return self.tools

    def permits_read(self, name: str) -> bool:
        return self.read_catalog is None or name in self.read_catalog

    def validate_storage(self) -> None:
        """Check storage using the current directory and filesystem state."""
        if (self.agora_enabled or self.consult_feedback_path) and not self.read_only:
            try:
                _check_agora_storage(self)
            except (OSError, RuntimeError) as exc:
                raise ValueError("Check KB_AUDIT_LOG_PATH, KB_AGORA_AUDIT_LOG_PATH "
                                 "and KB_AGORA_STATE_PATH for inaccessible or invalid "
                                 f"storage ({type(exc).__name__})") from None


def storage_file(file: Path) -> Path:
    """Bind the parent before the first read, keeping the writer's filename."""
    return file.parent.resolve() / file.name


def _check_agora_storage(config: Config) -> None:
    """Reserve each writer's files, including future rotation and SQLite sidecars."""
    # Index.build always replaces a file, even when sqlite3.connect would
    # interpret the destination as a private in-memory database.
    if str(config.kb_index_path) == ":memory:":
        raise ValueError("KB_INDEX_PATH requires a file for atomic rebuilds")
    if str(config.agora_state_path) == ":memory:":
        raise ValueError("KB_AGORA_STATE_PATH requires a file shared by SQLite connections")
    if config.consult_feedback_path == ":memory:":
        raise ValueError("KB_CONSULT_FEEDBACK_PATH requires a private file")
    if config.consult_feedback_path:
        feedback = Path(config.consult_feedback_path).resolve()
        if feedback.is_relative_to(config.kb_main_path.resolve()):
            raise ValueError("KB_CONSULT_FEEDBACK_PATH must be outside the knowledge corpus")
    destinations = {
        "KB_CONSULT_FEEDBACK_PATH": config.consult_feedback_path,
        "KB_AUDIT_LOG_PATH": config.audit_log_path,
        "KB_AGORA_AUDIT_LOG_PATH": config.agora_audit_log_path,
        "KB_AGORA_STATE_PATH": config.agora_state_path,
        "KB_INDEX_PATH": str(config.kb_index_path),
        "KB_LEDGER_PATH": config.ledger_path,
    }
    # A writer can reserve several independent files. Rechecking an alias of
    # the same role is fine, sharing storage between different roles is not.
    # Strings identify the primary file ("") and SQLite suffixes. Paths
    # identify individual members of a rotation or temporary namespace.
    owners: dict[Path | tuple[int, int], tuple[str, str | Path]] = {}
    directories: dict[Path, str] = {}
    rotations: list[tuple[str, Path, str, str]] = []

    def portable_key(path: Path) -> Path:
        # Files and even their parents may not exist yet. Use a conservative
        # comparison on every platform so a backup can move between volumes.
        # Only the comparison key changes. Open/stat use the original paths.
        return Path(unicodedata.normalize("NFD", str(path).casefold()))

    def reserve(name: str, file: Path, role: str | Path = "") -> None:
        def claim(key: Path | tuple[int, int]) -> None:
            previous = owners.setdefault(key, (name, role))
            if previous != (name, role):
                if previous[0] == name:
                    raise ValueError(f"{name} and its auxiliary files must use separate files")
                raise ValueError(f"{name} and {previous[0]} must use separate files")

        for path in (storage_file(file), file.resolve()):
            key = portable_key(path)
            for parent in key.parents:
                directories[parent] = name
            claim(key)
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                raise ValueError(f"{name} or a reserved file is a directory. "
                                 "Check KB_AUDIT_LOG_PATH and KB_AGORA storage paths")
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"{name} and reserved storage must use regular files")
            if not os.access(path, os.R_OK):
                raise ValueError(f"{name} and reserved storage must be readable")
            if (role == "" and name in ("KB_AGORA_STATE_PATH", "KB_AGORA_AUDIT_LOG_PATH")
                    and not os.access(path, os.W_OK)):
                raise ValueError(f"{name} must be writable")
            claim((info.st_dev, info.st_ino))

    for name, value in destinations.items():
        if not value:
            continue
        file = Path(value)
        # makedirs can create a component even when a later ".." removes
        # it from the resolved destination. Reserve those ancestors too.
        for ancestor in file.parents:
            directories[portable_key(ancestor.resolve())] = name
        # Enumerate siblings in the same directory as the reservation.
        # Before makedirs, scanning "missing/.." literally can skip every
        # existing file. Preserve the final component for rotation/rebuild.
        file = storage_file(file)
        reserve(name, file)
        if name in ("KB_AGORA_STATE_PATH", "KB_INDEX_PATH", "KB_CONSULT_FEEDBACK_PATH"):
            for base in (file, file.resolve()):
                for suffix in ("-wal", "-shm", "-journal"):
                    reserve(name, Path(str(base) + suffix), suffix)
            if name == "KB_INDEX_PATH":
                # Index rebuilds unlink and replace <index>.tmp.<pid>.<commit>.db.
                # Reserve that namespace, including SQLite's temporary sidecars.
                prefix = file.name + ".tmp."
                key = portable_key(file.parent / prefix)
                rotations.append((name, key.parent, key.name, ""))
                if file.parent.is_dir():
                    for sibling in file.parent.iterdir():
                        if portable_key(sibling).name.startswith(key.name):
                            reserve(name, sibling, sibling)
        elif name == "KB_LEDGER_PATH":
            # ConsultationLedger uses mkstemp beside the destination.
            directory = portable_key(file.parent)
            rotations.append((name, directory, ".ledger-", ".tmp"))
            if file.parent.is_dir():
                for sibling in file.parent.iterdir():
                    if portable_key(sibling).match(".ledger-*.tmp"):
                        reserve(name, sibling, sibling)
        elif name in ("KB_AUDIT_LOG_PATH", "KB_AGORA_AUDIT_LOG_PATH"):
            for base in (file, file.resolve()):
                rotation = portable_key(base.parent.resolve() / base.name)
                stem, ext = os.path.splitext(rotation.name)
                rotations.append((name, rotation.parent, stem + "-", ext))
            # Existing segments can also be hard links to another destination.
            for segment in rotated_paths(str(file)):
                reserve(name, Path(segment), Path(segment))

    # A parent created at startup can itself occupy a reserved filename
    # or be returned by an audit reader's segment glob on the next restart.
    for path, creator in directories.items():
        if path in owners:
            raise ValueError(f"{creator} needs a directory reserved as a file by {owners[path][0]}")

    for i, (name, directory, prefix, suffix) in enumerate(rotations):
        # Each reader includes <stem>-*<suffix>. Two such patterns can
        # intersect even before either writer has created a segment.
        for other, parent, start, end in rotations[:i]:
            if (other != name and parent == directory
                    and (prefix.startswith(start) or start.startswith(prefix))
                    and (suffix.endswith(end) or end.endswith(suffix))):
                raise ValueError(f"{name} and {other} must use separate rotation paths")
        for path, creator in directories.items():
            if (path.parent == directory and path.name.startswith(prefix)
                    and path.name.endswith(suffix)):
                raise ValueError(f"{creator} directory overlaps rotated segments of {name}")
        for location, (owner, role) in owners.items():
            if ((owner != name or isinstance(role, str)) and isinstance(location, Path)
                    and location.parent == directory
                    and location.name.startswith(prefix) and location.name.endswith(suffix)):
                raise ValueError(f"{owner} overlaps rotated segments of {name}")


# Agora participant names (principal names, self-declared agent identities and
# the local person). Shared with data_olympus.agora so the two cannot drift.
# Always used with fullmatch, so a trailing newline never passes as `$` would allow.
AGORA_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")
AGORA_MIN_DECISION_TIMEOUT_SEC = 3600
AGORA_MAX_DECISION_TIMEOUT_SEC = 7776000
AGORA_MIN_BODY_BYTES = 1024


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer; got {raw!r}") from None


def _bounded_int(name: str, default: int, low: int = 1, high: int | None = None) -> int:
    value = _env_int(name, default)
    if value < low or (high is not None and value > high):
        bounds = f"between {low} and {high}" if high is not None else f"at least {low}"
        raise ValueError(f"{name} must be {bounds}")
    return value


def _default_local_person() -> str:
    import getpass

    try:
        name = getpass.getuser()
    except Exception:  # noqa: BLE001 - any failure means "no usable OS user"
        return "local"
    if not isinstance(name, str) or not AGORA_NAME_PATTERN.fullmatch(name):
        return "local"
    return name


def load_agora_settings(confidence_threshold: float) -> dict[str, Any]:
    """Parse the KB_AGORA_* settings. Every error names its setting."""
    enabled = _env_bool_strict("KB_AGORA_ENABLED", default=True)
    visibility = os.getenv("KB_AGORA_PROJECT_VISIBILITY", "restricted").strip()
    if visibility not in ("open", "restricted"):
        raise ValueError("KB_AGORA_PROJECT_VISIBILITY must be open or restricted")
    implicit_caps = _env_bool_strict("KB_AGORA_IMPLICIT_CAPS", default=True)
    agent_votes = _env_bool_strict("KB_AGORA_AGENT_VOTES", default=True)
    state_path = os.getenv("KB_AGORA_STATE_PATH", "").strip()
    audit_path = os.getenv("KB_AGORA_AUDIT_LOG_PATH", "").strip()
    raw_person = os.getenv("KB_AGORA_LOCAL_PERSON", "").strip()
    if raw_person:
        if not AGORA_NAME_PATTERN.fullmatch(raw_person):
            raise ValueError(
                "KB_AGORA_LOCAL_PERSON must match "
                f"{AGORA_NAME_PATTERN.pattern}"
            )
        local_person = raw_person
    else:
        local_person = _default_local_person()
    raw_threshold = os.getenv("KB_AGORA_AGENT_VOTE_THRESHOLD", "").strip()
    if raw_threshold:
        try:
            vote_threshold = float(raw_threshold)
        except ValueError:
            raise ValueError(
                f"KB_AGORA_AGENT_VOTE_THRESHOLD must be a number in [0, 1]; "
                f"got {raw_threshold!r}"
            ) from None
    else:
        vote_threshold = confidence_threshold
    if not 0.0 <= vote_threshold <= 1.0:
        raise ValueError(
            f"KB_AGORA_AGENT_VOTE_THRESHOLD must be in [0, 1]; got {vote_threshold}"
        )
    max_body = _env_int("KB_AGORA_MAX_BODY_BYTES", 32768)
    if max_body < AGORA_MIN_BODY_BYTES:
        raise ValueError(
            f"KB_AGORA_MAX_BODY_BYTES must be at least {AGORA_MIN_BODY_BYTES}; "
            f"got {max_body}"
        )
    rate = _env_int("KB_AGORA_RATE_LIMIT_PER_HOUR", 300)
    if rate < 0:
        raise ValueError(
            f"KB_AGORA_RATE_LIMIT_PER_HOUR must be 0 (off) or positive; got {rate}"
        )
    timeout = _env_int("KB_AGORA_DECISION_TIMEOUT_SEC", 604800)
    if not AGORA_MIN_DECISION_TIMEOUT_SEC <= timeout <= AGORA_MAX_DECISION_TIMEOUT_SEC:
        raise ValueError(
            "KB_AGORA_DECISION_TIMEOUT_SEC must be between "
            f"{AGORA_MIN_DECISION_TIMEOUT_SEC} and {AGORA_MAX_DECISION_TIMEOUT_SEC}; "
            f"got {timeout}"
        )
    return {
        "agora_enabled": enabled,
        "agora_project_visibility": visibility,
        "agora_state_path": state_path,
        "agora_audit_log_path": audit_path,
        "agora_implicit_caps": implicit_caps,
        "agora_local_person": local_person,
        "agora_agent_votes": agent_votes,
        "agora_agent_vote_threshold": vote_threshold,
        "agora_max_body_bytes": max_body,
        "agora_rate_limit_per_hour": rate,
        "agora_decision_timeout_sec": timeout,
        "agora_session_stale_sec": _bounded_int(
            "KB_AGORA_SESSION_STALE_SECONDS", 900, 60, 86400),
        "agora_session_expire_sec": _bounded_int(
            "KB_AGORA_SESSION_EXPIRE_SECONDS", 604800, 3600, 7776000),
        "agora_handover_idle_sec": _bounded_int(
            "KB_AGORA_HANDOVER_IDLE_SECONDS", 259200, 3600, 7776000),
        "agora_claim_approval_sec": _bounded_int(
            "KB_AGORA_CLAIM_APPROVAL_SECONDS", 86400, 300, 2592000),
        "agora_takeover_grace_sec": _bounded_int(
            "KB_AGORA_TAKEOVER_GRACE_SECONDS", 14400, 300, 2592000),
        "agora_stream_max_per_participant": _bounded_int(
            "KB_AGORA_STREAM_MAX_PER_PARTICIPANT", 8),
        "agora_stream_max_total": _bounded_int(
            "KB_AGORA_STREAM_MAX_TOTAL", 256),
    }


def _split_csv(raw: str) -> list[str]:
    return [s.strip() for s in raw.split(",") if s.strip()]


# Conservative subset of git's ref-name grammar (issue #289). The value is
# passed to git as an argument and reaches a ref path, so this rejects rather
# than sanitises: a name that would need rewriting is a misconfiguration the
# operator should see at startup, not something to guess at. A LEADING DASH is
# the case that matters most, because git would read it as an option.
#
# The supported subset is deliberately narrower than git's grammar: ASCII
# letters, digits, `.`, `_`, `-` and `/`. A name git would accept but this
# rejects (unicode, `@`) fails loudly at startup with the setting named, which
# is a configuration error the operator can act on; the alternative is
# reimplementing git's full grammar for names almost nobody uses as a trunk.
_BRANCH_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]*$")

# Reserved and namespace-shaped values. `HEAD` is a ref git resolves specially.
# A value starting with a ref namespace is refused rather than qualified
# silently: `refs/tags/release` is a legal BRANCH name, so a naive
# `HEAD:<branch>` push would have created a tag. GitOps now qualifies every ref
# it builds, and this refusal means the operator is told their value is not a
# plain branch name instead of getting `refs/heads/refs/tags/release`.
_BRANCH_RESERVED = frozenset({"HEAD"})
_BRANCH_NAMESPACE_PREFIXES = ("refs/",)


def _git_branch_problem(branch: str) -> str | None:
    """Why ``branch`` is unusable as a trunk name, or None when it is fine."""
    if not _BRANCH_NAME.match(branch):
        return (
            "it may contain only ASCII letters, digits, '.', '_', '-' and "
            "'/', and may not start with '-', '.' or '/'"
        )
    if branch in _BRANCH_RESERVED:
        return "it is a reserved git ref name"
    if branch.startswith(_BRANCH_NAMESPACE_PREFIXES):
        return "it must be a plain branch name, not a fully qualified ref"
    if ".." in branch:
        return "it may not contain '..'"
    if "//" in branch:
        return "it may not contain an empty path component ('//')"
    if branch.endswith("/"):
        return "it may not end with '/'"
    if branch.endswith("."):
        return "it may not end with '.'"
    for part in branch.split("/"):
        # git rejects a path component that begins with '.' or ends '.lock',
        # at every level, not only the first. `release/.hidden` is invalid.
        if part.startswith("."):
            return "no '/'-separated component may begin with '.'"
        if part.endswith(".lock"):
            return "no '/'-separated component may end with '.lock'"
    return None


def _load_git_branch(raw: str) -> str:
    """Validate KB_GIT_BRANCH, returning the branch the server syncs.

    Blank (unset, empty, or whitespace-only) yields the default ``main``, the
    same "a blank value is unset" rule the path settings document: an
    unsubstituted compose or Helm variable must not become an empty ref name.
    Anything non-blank that is not a usable branch name raises ValueError so
    startup fails with the setting named and the reason stated.
    """
    branch = raw.strip()
    if not branch:
        return "main"
    problem = _git_branch_problem(branch)
    if problem is not None:
        raise ValueError(
            f"KB_GIT_BRANCH must be a usable git branch name; got {raw!r}: "
            f"{problem}. Use for example 'master' or 'release/2026-10'."
        )
    return branch


def _load_gate_clearance(raw: str) -> str:
    """Validate KB_GATE_CLEARANCE. Blank means unset and gets ``intent``; the
    value is case-insensitive; anything other than ``intent`` or ``pair`` raises
    ValueError so startup fails naming the setting, rather than an enforcement
    setting silently doing something other than what the operator wrote."""
    from data_olympus.enforce_policy import GATE_CLEARANCE_INTENT, GATE_CLEARANCE_MODES

    value = raw.strip().lower()
    if not value:
        return GATE_CLEARANCE_INTENT
    if value not in GATE_CLEARANCE_MODES:
        raise ValueError(
            f"KB_GATE_CLEARANCE must be one of {', '.join(GATE_CLEARANCE_MODES)}; "
            f"got {raw!r}"
        )
    return value


def _load_status_weights(raw: str) -> dict[str, float] | None:
    """Parse KB_STATUS_WEIGHTS: a JSON object of ``{status: weight}``.

    Empty/unset returns None (the Index applies its built-in default map). A
    malformed value raises ValueError rather than silently falling back, so a
    misconfigured deployment fails loudly instead of shipping default ranking.
    """
    raw = raw.strip()
    if not raw:
        return None
    import json
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"KB_STATUS_WEIGHTS must be a JSON object; {e}") from e
    if not isinstance(data, dict):
        raise ValueError(
            "KB_STATUS_WEIGHTS must be a JSON object of {status: weight}; "
            f"got {type(data).__name__}"
        )
    return {str(k): float(v) for k, v in data.items()}


def _env_path(name: str, default: str) -> tuple[Path, str]:
    """Resolve a filesystem path setting, treating blank as unset.

    ``os.environ.get(name, default)`` only falls back when the variable is
    ABSENT. A variable that is set but empty -- which is exactly what an
    unsubstituted compose/Helm/CI variable produces -- returns ``""``, and
    ``Path("")`` is ``Path(".")``. So a blank ``KB_MAIN_PATH`` used to make the
    server silently index its own working directory instead of the corpus, with
    no error and no log line naming the setting.

    A whitespace-only value is the same mistake with a space in it, so it is
    treated as unset too. A value that is NOT blank is used verbatim: a path may
    legitimately carry leading or trailing whitespace, and silently rewriting an
    operator's path is a different bug from the one being fixed. A padded path
    that does not exist now fails through :func:`corpus_path_problem`, which
    names the setting and the exact resolved value.

    Returns the resolved path and which of :data:`PATH_SOURCE_ENV` /
    :data:`PATH_SOURCE_DEFAULT` it came from.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return Path(default), PATH_SOURCE_DEFAULT
    return Path(raw), PATH_SOURCE_ENV


def corpus_path_problem(config: Config) -> str | None:
    """Return an actionable message when the configured corpus is unusable.

    ``None`` when ``kb_main_path`` is a directory. The message names the
    setting, the path it resolved to, and whether that path came from the
    environment or the built-in default -- the three things the previous
    ``NotADirectoryError: KB root not a directory: /kb-main`` left the operator
    to guess, since it printed a path they had never configured and no setting
    name to search for.
    """
    path = config.kb_main_path
    if path.is_dir():
        return None
    if config.kb_main_path_source == PATH_SOURCE_ENV:
        origin = "That path came from the KB_MAIN_PATH environment variable."
        fix = "Point KB_MAIN_PATH at the knowledge-base checkout."
    else:
        origin = (
            "KB_MAIN_PATH is unset or blank, so that path is the built-in "
            "default."
        )
        fix = (
            f"Set KB_MAIN_PATH to the knowledge-base checkout, or mount the "
            f"corpus at {path}."
        )
    what = "does not exist" if not path.exists() else "is not a directory"
    return (
        f"KB_MAIN_PATH resolves to {path}, which {what}. {origin} {fix}"
    )


_STRICT_BOOL_TRUE = ("1", "true", "yes", "on")
_STRICT_BOOL_FALSE = ("0", "false", "no", "off")


def _env_bool_strict(
    name: str, default: bool = False, *, show_value: bool = True
) -> bool:
    """Parse a boolean setting that must not misread a typo (issues #314, #315).

    True for 1/true/yes/on, False for 0/false/no/off, case-insensitive with
    surrounding whitespace ignored. Unset or blank means ``default``.
    Anything else raises ValueError so startup fails naming the setting,
    rather than a mistyped value silently reading as false."""
    raw = os.getenv(name, "")
    value = raw.strip().lower()
    if not value:
        return default
    if value in _STRICT_BOOL_FALSE:
        return False
    if value in _STRICT_BOOL_TRUE:
        return True
    shown = f"; got {raw!r}" if show_value else ""
    raise ValueError(
        f"{name} must be one of {', '.join(_STRICT_BOOL_TRUE + _STRICT_BOOL_FALSE)} "
        f"(case-insensitive), or unset{shown}"
    )


# Bounds on the operator-supplied governed vocabulary (issue #257). The
# classifier runs on EVERY classified action and compiles a regex per keyword,
# so an unbounded list is operator-induced latency: a 10,000-keyword
# configuration took one classification of 4,000 characters from roughly 0.44 ms
# to 219 ms in review. These are generous next to any real vocabulary and exist
# to stop a runaway, not to ration.
MAX_GOVERNED_ENTRIES = 500
MAX_GOVERNED_ENTRY_LEN = 200


def _csv_tuple(name: str) -> tuple[str, ...]:
    """A comma-separated env list: trimmed, de-duplicated and bounded.

    Empty or unset yields the empty tuple, which every consumer treats as "add
    nothing", so an unset knob is exactly the shipped behaviour.

    Over-long entries are DROPPED and an over-long list is truncated, both with
    a warning naming the variable. Silently accepting either would let an
    operator believe coverage is in force when it is not, which is the failure
    mode worth avoiding here; silence is the one thing an enforcement setting
    must not do.
    """
    raw = os.getenv(name, "")
    seen: dict[str, None] = {}
    dropped = 0
    for part in raw.split(","):
        entry = part.strip()
        if not entry:
            continue
        if len(entry) > MAX_GOVERNED_ENTRY_LEN:
            dropped += 1
            continue
        seen.setdefault(entry, None)
    if dropped:
        _log.warning(
            "%s: dropped %d entr%s longer than %d characters",
            name, dropped, "y" if dropped == 1 else "ies", MAX_GOVERNED_ENTRY_LEN,
        )
    entries = tuple(seen)
    if len(entries) > MAX_GOVERNED_ENTRIES:
        _log.warning(
            "%s: %d entries exceeds the %d-entry limit; keeping the first %d. "
            "The rest are NOT in force.",
            name, len(entries), MAX_GOVERNED_ENTRIES, MAX_GOVERNED_ENTRIES,
        )
        entries = entries[:MAX_GOVERNED_ENTRIES]
    return entries


def _load_secret_scan_extra_patterns(raw: str) -> tuple[str, ...]:
    """Parse and validate ``KB_SECRET_SCAN_EXTRA_PATTERNS`` (a JSON array of
    strings, or the comma form). An unusable entry raises ``ValueError``
    naming the setting and the entry number."""
    from data_olympus.write_gate import (
        compile_extra_secret_patterns,
        split_extra_secret_patterns,
    )

    entries = split_extra_secret_patterns(raw)
    compile_extra_secret_patterns(entries, strict=True)
    return tuple(str(e) for e in entries)


def _is_sendable_token(token: str) -> bool:
    """True if every character is printable ASCII and not a space, so a client
    can send the token exactly in an Authorization header."""
    return all("!" <= ch <= "~" for ch in token)


def check_auth_required(auth_token: str, auth_principals: list[dict[str, Any]]) -> None:
    """Raise ValueError unless a usable principal is configured (KB_AUTH_REQUIRED).

    A usable principal is a non-blank string token or a principal entry with a
    non-blank string token made only of printable ASCII characters without
    spaces (anything else cannot be sent in a header and is refused). A blank token alongside a
    usable principal is allowed (build_app then drops it). A token that is not a string is
    refused, never coerced. Names the settings only; never prints a value.
    """
    if not isinstance(auth_token, str):
        raise ValueError("KB_AUTH_REQUIRED is set but KB_AUTH_TOKEN is not a string")
    usable = False
    if auth_token.strip():
        if not _is_sendable_token(auth_token):
            raise ValueError(
                "KB_AUTH_REQUIRED is set but KB_AUTH_TOKEN contains whitespace "
                "or characters that cannot be sent in an Authorization header"
            )
        usable = True
    for number, spec in enumerate(auth_principals, start=1):
        token = spec.get("token") if isinstance(spec, dict) else None
        if not isinstance(token, str):
            raise ValueError(
                "KB_AUTH_REQUIRED is set but KB_AUTH_PRINCIPALS entry "
                f"{number} has no string 'token'"
            )
        if token.strip():
            # The registry strips principal tokens before comparing them.
            if not _is_sendable_token(token.strip()):
                raise ValueError(
                    "KB_AUTH_REQUIRED is set but KB_AUTH_PRINCIPALS entry "
                    f"{number} has a token with whitespace or characters that "
                    "cannot be sent in an Authorization header"
                )
            usable = True
    if usable:
        return
    raise ValueError(
        "KB_AUTH_REQUIRED is set but no usable principal is configured; "
        "set a non-empty KB_AUTH_TOKEN or a KB_AUTH_PRINCIPALS entry with a token"
    )


def load_config() -> Config:
    """Load configuration from environment, applying defaults."""
    threshold = float(os.environ.get("KB_CONFIDENCE_THRESHOLD", "0.85"))
    if not 0.0 <= threshold <= 1.0:
        raise ValueError(
            f"KB_CONFIDENCE_THRESHOLD must be in [0, 1]; got {threshold}"
        )
    worktree_root = os.getenv("KB_WORKTREE_ROOT", "/kb-worktrees")
    pending_root = os.getenv("KB_PENDING_ROOT", "/state/pending")
    push_queue_root = os.getenv("KB_PUSH_QUEUE_ROOT", "/state/push-queue")
    write_block_tiers = _split_csv(os.getenv("KB_WRITE_BLOCK_TIERS", ""))
    write_block_paths = _split_csv(os.getenv("KB_WRITE_BLOCK_PATHS", ""))
    from data_olympus.writing_rules import parse_mode
    # A typo is refused here with the accepted values named, never defaulted,
    # so it cannot silently become the permissive mode.
    writing_rules_mode = parse_mode(os.getenv("KB_WRITING_RULES_MODE", "warn"))
    writing_rules_exclude_paths = _split_csv(
        os.getenv("KB_WRITING_RULES_EXCLUDE_PATHS", ""))
    rate_limit_per_hour = int(os.getenv("KB_RATE_LIMIT_PER_HOUR", "100"))
    rate_limit_per_ip_per_hour = int(os.getenv("KB_RATE_LIMIT_PER_IP_PER_HOUR", "0"))
    gate_check_rate_limit_per_hour = int(os.getenv("KB_GATE_CHECK_RATE_LIMIT_PER_HOUR", "0"))
    max_text_bytes = int(os.getenv("KB_MAX_TEXT_BYTES", "262144"))
    max_postimage_bytes = int(os.getenv("KB_MAX_POSTIMAGE_BYTES", "1048576"))
    max_body_bytes = int(os.getenv("KB_MAX_BODY_BYTES", "2097152"))
    max_bootstrap_files = int(os.getenv("KB_MAX_BOOTSTRAP_FILES", "50"))
    pending_timeout_sec = int(os.getenv("KB_PENDING_TIMEOUT_SEC", "86400"))
    pending_queue_cap = int(os.getenv("KB_PENDING_QUEUE_CAP", "100"))
    auto_commit_lock_ttl_sec = int(os.getenv("KB_AUTO_COMMIT_LOCK_TTL_SEC", "600"))
    if auto_commit_lock_ttl_sec <= 0:
        # A non-positive periodic TTL is unsafe: reclaim treats max_age_sec=0 as the
        # unconditional (startup) sweep sentinel, so the running loop would reclaim
        # FRESH auto-commit locks and could free a live one. Clamp to the default.
        _log.warning(
            "KB_AUTO_COMMIT_LOCK_TTL_SEC=%s is non-positive; clamping to 600s "
            "(a non-positive periodic TTL would reclaim live auto-commit locks)",
            auto_commit_lock_ttl_sec,
        )
        auto_commit_lock_ttl_sec = 600
    pending_claim_ttl_sec = int(os.getenv("KB_PENDING_CLAIM_TTL_SEC", "900"))
    if pending_claim_ttl_sec <= 0:
        # A non-positive TTL would select EVERY claim on every pass, including
        # one a live resolver is still holding while it waits on the write
        # serializer. Reconciliation is fenced and never restores without
        # evidence, so this cannot corrupt state, but it would churn and would
        # report a live resolve as uncertain. Clamp to the default.
        _log.warning(
            "KB_PENDING_CLAIM_TTL_SEC=%s is non-positive; clamping to 900s "
            "(it would reconcile claims a live resolver still holds)",
            pending_claim_ttl_sec,
        )
        pending_claim_ttl_sec = 900
    governed_extra_keywords = _csv_tuple("KB_GOVERNED_EXTRA_KEYWORDS")
    governed_extra_path_globs = _csv_tuple("KB_GOVERNED_EXTRA_PATH_GLOBS")
    governed_extra_command_patterns = _csv_tuple("KB_GOVERNED_EXTRA_COMMAND_PATTERNS")
    secret_scan_extra_patterns = _load_secret_scan_extra_patterns(
        os.getenv("KB_SECRET_SCAN_EXTRA_PATTERNS", "")
    )
    worktree_idle_sec = int(os.getenv("KB_WORKTREE_IDLE_SEC", "3600"))
    git_key_path = os.getenv("KB_GIT_KEY_PATH", "/tmp/git-key")
    kb_git_branch = _load_git_branch(os.getenv("KB_GIT_BRANCH", ""))
    audit_log_path = os.getenv("KB_AUDIT_LOG_PATH", "/state/audit/events.log")
    audit_hmac_key = os.getenv("KB_AUDIT_HMAC_KEY", "")
    audit_max_bytes = int(os.getenv("KB_AUDIT_MAX_BYTES", "0"))
    auth_token = os.getenv("KB_AUTH_TOKEN", "")
    from data_olympus.principals import parse_principals_env
    auth_required = _env_bool_strict("KB_AUTH_REQUIRED", show_value=False)
    # Raises when set but malformed: dropping it could leave auth off. In
    # required mode the error also names KB_AUTH_REQUIRED (the messages carry
    # no values).
    try:
        auth_principals = parse_principals_env(os.getenv("KB_AUTH_PRINCIPALS", ""))
    except ValueError as exc:
        if not auth_required:
            raise
        raise ValueError(f"KB_AUTH_REQUIRED is set but {exc}") from None
    if auth_required:
        check_auth_required(auth_token, auth_principals)
    consult_ttl_sec = int(os.getenv("KB_CONSULT_TTL_SEC", "300"))
    gate_clearance = _load_gate_clearance(os.getenv("KB_GATE_CLEARANCE", ""))
    ledger_path = os.getenv("KB_LEDGER_PATH", "/state/ledger.json")
    maintenance_ledger_path = os.getenv(
        "KB_MAINTENANCE_LEDGER_PATH", "tooling/maintenance-ledger.md"
    )
    maintenance_recently_expired_days = int(
        os.getenv("KB_MAINTENANCE_RECENTLY_EXPIRED_DAYS", "30")
    )
    maintenance_expiring_soon_days = int(
        os.getenv("KB_MAINTENANCE_EXPIRING_SOON_DAYS", "30")
    )
    _review_due_raw = os.getenv("KB_REVIEW_DUE_AFTER_DAYS", "").strip()
    review_due_after_days = int(_review_due_raw) if _review_due_raw else None
    # KB_STATUS_AUTOFILL defaults to on (issue #147 / KNA-69): a legacy corpus
    # missing `status` keeps its in-force docs after upgrade. An explicit
    # off/0/false/no restores the conservative behavior; any other value fails
    # startup rather than silently turning autofill off (#315).
    status_autofill = _env_bool_strict("KB_STATUS_AUTOFILL", default=True)
    status_exempt_paths = _split_csv(os.getenv("KB_STATUS_EXEMPT_PATHS", ""))
    session_idle_timeout_sec = int(os.getenv("KB_SESSION_IDLE_TIMEOUT_SEC", "300"))
    session_reap_interval_sec = int(os.getenv("KB_SESSION_REAP_INTERVAL_SEC", "60"))
    session_touch_interval_sec = int(os.getenv("KB_SESSION_TOUCH_INTERVAL_SEC", "30"))
    status_weights = _load_status_weights(os.getenv("KB_STATUS_WEIGHTS", ""))
    read_only = _env_bool_strict("KB_READ_ONLY")
    tool_discovery_mode = load_tool_discovery_mode(
        os.getenv("KB_TOOL_DISCOVERY_MODE", "search")
    )
    from data_olympus.cooccurrence import (
        cooccurrence_build_params,
    )
    from data_olympus.cooccurrence import (
        cooccurrence_enabled as _cooc_enabled,
    )
    cooc_enabled = _cooc_enabled()
    cooc_params = cooccurrence_build_params()
    from data_olympus.trigram import (
        trigram_fallback_enabled as _trigram_enabled,
    )
    from data_olympus.trigram import (
        trigram_fallback_threshold as _trigram_threshold,
    )
    trigram_enabled = _trigram_enabled()
    trigram_threshold = _trigram_threshold()
    from data_olympus.embeddings import (
        embeddings_config as _embeddings_config,
    )
    from data_olympus.embeddings import (
        embeddings_enabled as _embeddings_enabled,
    )
    emb_enabled = _embeddings_enabled()
    emb_cfg = _embeddings_config()
    trusted_proxies = _split_csv(os.getenv("KB_TRUSTED_PROXIES", ""))
    public_hostnames = _split_csv(os.getenv("KB_PUBLIC_HOSTNAMES", ""))
    disable_version_check = _env_bool_strict("KB_DISABLE_VERSION_CHECK")
    version_check_interval_sec = int(
        os.getenv("KB_VERSION_CHECK_INTERVAL_SEC", "86400")
    )
    agora = load_agora_settings(threshold)
    kb_main_path, kb_main_path_source = _env_path("KB_MAIN_PATH", "/kb-main")
    kb_index_path, kb_index_path_source = _env_path(
        "KB_INDEX_PATH", "/index/kb.db"
    )
    return Config(
        kb_main_path=kb_main_path,
        kb_index_path=kb_index_path,
        kb_main_path_source=kb_main_path_source,
        kb_index_path_source=kb_index_path_source,
        kb_remote_url=os.environ.get("KB_REMOTE_URL", ""),
        sync_interval_sec=int(os.environ.get("KB_SYNC_INTERVAL_SEC", "60")),
        staleness_degraded_sec=int(os.environ.get("KB_STALENESS_DEGRADED_SEC", "600")),
        confidence_threshold=threshold,
        http_port=int(os.environ.get("KB_HTTP_PORT", "8080")),
        http_loopback_only=_env_bool_strict("KB_HTTP_LOOPBACK_ONLY"),
        worktree_root=worktree_root,
        pending_root=pending_root,
        push_queue_root=push_queue_root,
        write_block_tiers=write_block_tiers,
        write_block_paths=write_block_paths,
        writing_rules_mode=writing_rules_mode,
        writing_rules_exclude_paths=writing_rules_exclude_paths,
        rate_limit_per_hour=rate_limit_per_hour,
        rate_limit_per_ip_per_hour=rate_limit_per_ip_per_hour,
        gate_check_rate_limit_per_hour=gate_check_rate_limit_per_hour,
        max_text_bytes=max_text_bytes,
        max_postimage_bytes=max_postimage_bytes,
        max_body_bytes=max_body_bytes,
        max_bootstrap_files=max_bootstrap_files,
        pending_timeout_sec=pending_timeout_sec,
        pending_queue_cap=pending_queue_cap,
        auto_commit_lock_ttl_sec=auto_commit_lock_ttl_sec,
        pending_claim_ttl_sec=pending_claim_ttl_sec,
        governed_extra_keywords=governed_extra_keywords,
        governed_extra_path_globs=governed_extra_path_globs,
        governed_extra_command_patterns=governed_extra_command_patterns,
        secret_scan_extra_patterns=secret_scan_extra_patterns,
        worktree_idle_sec=worktree_idle_sec,
        git_key_path=git_key_path,
        kb_git_branch=kb_git_branch,
        audit_log_path=audit_log_path,
        audit_hmac_key=audit_hmac_key,
        audit_max_bytes=audit_max_bytes,
        auth_token=auth_token,
        auth_principals=auth_principals,
        oidc=os.getenv("KB_OIDC", ""),
        oidc_client_secret=os.getenv("OIDC_CLIENT_SECRET", "") if os.getenv("KB_OIDC") else "",
        auth_required=auth_required,
        consult_ttl_sec=consult_ttl_sec,
        gate_clearance=gate_clearance,
        ledger_path=ledger_path,
        consult_feedback_path=os.getenv("KB_CONSULT_FEEDBACK_PATH", "").strip(),
        managed_skills=load_skill_policy(os.getenv("KB_MANAGED_SKILLS", "")),
        consult_scopes=load_policy(os.getenv("KB_CONSULT_SCOPES", "")),
        maintenance_ledger_path=maintenance_ledger_path,
        maintenance_recently_expired_days=maintenance_recently_expired_days,
        maintenance_expiring_soon_days=maintenance_expiring_soon_days,
        review_due_after_days=review_due_after_days,
        status_autofill=status_autofill,
        status_exempt_paths=status_exempt_paths,
        session_idle_timeout_sec=session_idle_timeout_sec,
        session_reap_interval_sec=session_reap_interval_sec,
        session_touch_interval_sec=session_touch_interval_sec,
        status_weights=status_weights,
        read_only=read_only,
        tools=(frozenset(x.strip() for x in os.environ["KB_TOOLS"].split(","))
               if "KB_TOOLS" in os.environ else None),
        require_in_force=_env_bool_strict("KB_REQUIRE_IN_FORCE"),
        get_current_only=_env_bool_strict("KB_GET_CURRENT_ONLY"),
        warning_contradicts=_env_bool_strict("KB_WARNING_CONTRADICTS"),
        tool_discovery_mode=tool_discovery_mode,
        cooccurrence_enabled=cooc_enabled,
        cooccurrence_k=int(cooc_params["k"]),
        cooccurrence_min_count=int(cooc_params["min_count"]),
        cooccurrence_min_pmi=float(cooc_params["min_pmi"]),
        cooccurrence_min_docs=int(cooc_params["min_docs"]),
        cooccurrence_max_doc_tokens=int(cooc_params["max_doc_tokens"]),
        trigram_fallback_enabled=trigram_enabled,
        trigram_fallback_threshold=trigram_threshold,
        embeddings_enabled=emb_enabled,
        embeddings_weight=emb_cfg.weight,
        embeddings_model=emb_cfg.model_name,
        trusted_proxies=trusted_proxies,
        public_hostnames=public_hostnames,
        disable_version_check=disable_version_check,
        version_check_interval_sec=version_check_interval_sec,
        **agora,
    )
