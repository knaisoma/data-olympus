"""Agora settings (issue #492, phase 1 Task 1)."""
from __future__ import annotations

import os

import pytest

from data_olympus.config import load_config


@pytest.fixture(autouse=True)
def _clean_agora_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in [k for k in os.environ if k.startswith("KB_AGORA_")]:
        monkeypatch.delenv(k)
    monkeypatch.delenv("KB_CONFIDENCE_THRESHOLD", raising=False)


def test_agora_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_CONFIDENCE_THRESHOLD", "0.9")
    cfg = load_config()
    assert cfg.agora_enabled is True
    assert cfg.agora_state_path == "/state/agora/agora.db"
    assert cfg.agora_audit_log_path == "/state/agora/audit.log"
    assert cfg.agora_implicit_caps is True and cfg.agora_agent_votes is True
    assert cfg.agora_agent_vote_threshold == 0.9  # follows KB_CONFIDENCE_THRESHOLD
    assert cfg.agora_max_body_bytes == 32768
    assert cfg.agora_rate_limit_per_hour == 300
    assert cfg.agora_decision_timeout_sec == 604800
    assert cfg.agora_session_stale_sec == 900
    assert cfg.agora_session_expire_sec == 604800
    assert cfg.agora_handover_idle_sec == 259200
    assert cfg.agora_claim_approval_sec == 86400
    assert cfg.agora_takeover_grace_sec == 14400
    assert cfg.agora_stream_max_per_participant == 8
    assert cfg.agora_stream_max_total == 256


def test_agora_custom_ledger_location(monkeypatch, tmp_path):
    monkeypatch.setenv("KB_LEDGER_PATH", str(tmp_path / "ledger.json"))
    cfg = load_config()
    assert cfg.agora_state_path == str(tmp_path / "agora/agora.db")
    assert cfg.agora_audit_log_path == str(tmp_path / "agora/audit.log")


def test_agora_threshold_default_without_kb_threshold() -> None:
    assert load_config().agora_agent_vote_threshold == 0.85


def test_agora_explicit_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_AGORA_ENABLED", "on")
    monkeypatch.setenv("KB_AGORA_STATE_PATH", "/data/agora.db")
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", "/data/audit.log")
    monkeypatch.setenv("KB_AGORA_IMPLICIT_CAPS", "off")
    monkeypatch.setenv("KB_AGORA_LOCAL_PERSON", "aj.dev")
    monkeypatch.setenv("KB_AGORA_AGENT_VOTES", "no")
    monkeypatch.setenv("KB_AGORA_AGENT_VOTE_THRESHOLD", "0.5")
    monkeypatch.setenv("KB_AGORA_MAX_BODY_BYTES", "2048")
    monkeypatch.setenv("KB_AGORA_RATE_LIMIT_PER_HOUR", "0")
    monkeypatch.setenv("KB_AGORA_DECISION_TIMEOUT_SEC", "3600")
    cfg = load_config()
    assert cfg.agora_enabled is True
    assert cfg.agora_state_path == "/data/agora.db"
    assert cfg.agora_audit_log_path == "/data/audit.log"
    assert cfg.agora_implicit_caps is False
    assert cfg.agora_local_person == "aj.dev"
    assert cfg.agora_agent_votes is False
    assert cfg.agora_agent_vote_threshold == 0.5
    assert cfg.agora_max_body_bytes == 2048
    assert cfg.agora_rate_limit_per_hour == 0
    assert cfg.agora_decision_timeout_sec == 3600


def test_agora_local_person_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("getpass.getuser", lambda: "bad name!")
    assert load_config().agora_local_person == "local"


def test_agora_local_person_trailing_newline_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("getpass.getuser", lambda: "aj\n")
    assert load_config().agora_local_person == "local"


def test_agora_local_person_falls_back_when_getuser_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom() -> str:
        raise OSError("no user")

    monkeypatch.setattr("getpass.getuser", boom)
    assert load_config().agora_local_person == "local"


def test_agora_local_person_uses_os_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("getpass.getuser", lambda: "alex")
    assert load_config().agora_local_person == "alex"


@pytest.mark.parametrize("var,value", [
    ("KB_AGORA_ENABLED", "maybe"),
    ("KB_AGORA_PROJECT_VISIBILITY", "maybe"),
    ("KB_AGORA_IMPLICIT_CAPS", "sure"),
    ("KB_AGORA_AGENT_VOTES", "2"),
    ("KB_AGORA_AGENT_VOTE_THRESHOLD", "1.5"),
    ("KB_AGORA_AGENT_VOTE_THRESHOLD", "abc"),
    ("KB_AGORA_MAX_BODY_BYTES", "100"),
    ("KB_AGORA_MAX_BODY_BYTES", "lots"),
    ("KB_AGORA_LOCAL_PERSON", "has space"),
    ("KB_AGORA_LOCAL_PERSON", "-dash"),
    ("KB_AGORA_DECISION_TIMEOUT_SEC", "60"),
    ("KB_AGORA_DECISION_TIMEOUT_SEC", "7776001"),
    ("KB_AGORA_RATE_LIMIT_PER_HOUR", "-1"),
    ("KB_AGORA_SESSION_STALE_SECONDS", "59"),
    ("KB_AGORA_SESSION_STALE_SECONDS", "86401"),
    ("KB_AGORA_SESSION_EXPIRE_SECONDS", "3599"),
    ("KB_AGORA_HANDOVER_IDLE_SECONDS", "x"),
    ("KB_AGORA_CLAIM_APPROVAL_SECONDS", "299"),
    ("KB_AGORA_TAKEOVER_GRACE_SECONDS", "2592001"),
    ("KB_AGORA_STREAM_MAX_PER_PARTICIPANT", "0"),
    ("KB_AGORA_STREAM_MAX_TOTAL", "-5"),
])
def test_agora_rejects_bad_values(
    monkeypatch: pytest.MonkeyPatch, var: str, value: str,
) -> None:
    monkeypatch.setenv(var, value)
    with pytest.raises(ValueError, match=var):
        load_config()


@pytest.mark.parametrize("enabled", ["on", "off"])
def test_participant_diagnostic(monkeypatch, tmp_kb, enabled):
    import subprocess
    import sys

    name = "private-participant-identifier"
    setting = "KB_AGORA_LOCAL_PERSON"
    monkeypatch.setenv("KB_MAIN_PATH", str(tmp_kb))
    monkeypatch.setenv("KB_AGORA_ENABLED", enabled)
    monkeypatch.setenv(setting, name + " invalid")
    with pytest.raises(ValueError, match=setting + " must match") as error:
        load_config()
    assert name not in str(error.value)
    result = subprocess.run([sys.executable, "-m", "data_olympus.server"],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0 and setting in result.stderr
    assert name not in result.stderr + result.stdout


@pytest.mark.parametrize("other", ["KB_AUDIT_LOG_PATH", "KB_AGORA_STATE_PATH"])
@pytest.mark.parametrize("alias", ["relative", "symlink", "hardlink"])
def test_distinct_audit_paths(tmp_path, monkeypatch, alias, other):
    monkeypatch.chdir(tmp_path)
    log = tmp_path / "private-path"
    alternate = tmp_path / "alias"
    if alias == "relative":
        alternate = log.relative_to(tmp_path)
    elif alias == "symlink":
        alternate.symlink_to(log)
    else:
        log.touch()
        alternate.hardlink_to(log)
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(log))
    monkeypatch.setenv(other, str(alternate))
    with pytest.raises(ValueError, match=other) as exc:
        load_config()
    assert "private-path" not in str(exc.value)
    monkeypatch.setenv("KB_AGORA_ENABLED", "off")
    assert not load_config().agora_enabled


@pytest.mark.parametrize("audit", [
    "audit-agora.log", "audit", "agora.db-wal", "agora.db-shm", "agora.db-journal",
    "alias", "linked", "state-link-wal",
])
def test_reserved_storage(tmp_path, monkeypatch, audit):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KB_AGORA_STATE_PATH", "agora.db")
    monkeypatch.setenv("KB_AUDIT_LOG_PATH", "audit.log" if audit != "audit" else "audit-kb")
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", audit)
    if audit == "alias":
        (tmp_path / audit).symlink_to(tmp_path / "agora.db-wal")
    if audit == "linked":
        segment = tmp_path / "audit-20261217T121212000000.log"
        segment.touch()
        (tmp_path / audit).hardlink_to(segment)
    if audit == "state-link-wal":
        (tmp_path / "state-link").symlink_to(tmp_path / "agora.db")
        monkeypatch.setenv("KB_AGORA_STATE_PATH", "state-link")
    with pytest.raises(ValueError, match="KB_AGORA"):
        load_config()


def test_disabled_build_ignores_unused_storage(tmp_path, monkeypatch):
    from data_olympus.server import build_app_from_config

    monkeypatch.setenv("KB_MAIN_PATH", str(tmp_path))
    monkeypatch.setenv("KB_INDEX_PATH", str(tmp_path / "index.db"))
    monkeypatch.setenv("KB_AGORA_ENABLED", "off")
    monkeypatch.setenv("KB_AUDIT_LOG_PATH", "/state/agora/audit.log")
    cfg = load_config()
    assert build_app_from_config(cfg, bootstrap_now=False)._dolympus_state.config is cfg


def test_signed_rotation_preserves_separate_chains(tmp_path, monkeypatch):
    from data_olympus.audit_log import AuditLog

    monkeypatch.setenv("KB_AUDIT_LOG_PATH", str(tmp_path / "audit.log"))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / "agora.log"))
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(tmp_path / "agora.db"))
    cfg = load_config()
    key = "test-audit"
    logs = [AuditLog(log_path=p, hmac_key=key, max_bytes=1)
            for p in (cfg.audit_log_path, cfg.agora_audit_log_path)]
    for i in range(3):
        for log in logs:
            log.append({"action": f"test-{i}"})
    load_config()
    assert all(log.verify()[0] for log in logs)
    segment = next(tmp_path.glob("audit-*.log"))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(segment))
    with pytest.raises(ValueError, match="KB_AGORA_AUDIT_LOG_PATH"):
        load_config()
    assert all(log.verify()[0] for log in logs)


def test_read_only_replica_ignores_unused_storage(tmp_path, monkeypatch):
    from data_olympus.server import build_app_from_config

    monkeypatch.setenv("KB_MAIN_PATH", str(tmp_path))
    monkeypatch.setenv("KB_INDEX_PATH", str(tmp_path / "index.db"))
    monkeypatch.setenv("KB_READ_ONLY", "on")
    for setting in ("KB_AGORA_STATE_PATH", "KB_AGORA_AUDIT_LOG_PATH", "KB_AUDIT_LOG_PATH"):
        monkeypatch.setenv(setting, str(tmp_path / "unused"))
    cfg = load_config()
    assert cfg.read_only
    assert build_app_from_config(cfg, bootstrap_now=False)._dolympus_state.agora is None
    assert not (tmp_path / "unused").exists()


def test_conflicting_loaded_log_override(tmp_path, monkeypatch):
    from data_olympus.server import build_app

    monkeypatch.setenv("KB_MAIN_PATH", str(tmp_path))
    monkeypatch.setenv("KB_INDEX_PATH", str(tmp_path / "index.db"))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / "private"))
    cfg = load_config()
    with pytest.raises(ValueError, match="KB_AUDIT_LOG_PATH") as exc:
        build_app(kb_main_path=tmp_path, kb_index_path=tmp_path / "index.db",
                  sync_interval_sec=60, staleness_degraded_sec=600,
                  audit_log_path=cfg.agora_audit_log_path, loaded_config=cfg)
    assert "private" not in str(exc.value)
    assert not (tmp_path / "private").exists()


@pytest.mark.parametrize("kb,agora", [
    ("audit.log", "audit"), ("audit", "audit.log"), ("audit.log", "audit-new"),
    ("audit-new", "audit.log"), ("audit-one.log", "audit-one"),
])
def test_future_rotation_overlap_before_files_exist(tmp_path, monkeypatch, kb, agora):
    folder = tmp_path / "logs"
    folder.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(folder, target_is_directory=True)
    monkeypatch.setenv("KB_AUDIT_LOG_PATH", str(folder / kb))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(alias / agora))
    with pytest.raises(ValueError, match="KB_AGORA_AUDIT_LOG_PATH"):
        load_config()
    assert not list(folder.iterdir())


def test_independent_rotation_namespaces(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_AUDIT_LOG_PATH", str(tmp_path / "audit.log"))
    for name in ("audit.txt", "audit2", "other/audit", "other/audit.log"):
        monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / name))
        assert load_config().agora_enabled


@pytest.mark.parametrize("kb,agora", [
    ("audit.log", "AUDIT.LOG"), ("a.log", "AGORA.DB-WAL"),
    ("AGORA.DB-SHM", "other.log"), ("a.log", "AGORA.DB-JOURNAL"),
    ("agora.DB", "other.log"), ("Logs/audit.log", "logs/AUDIT.LOG"),
    ("AUDIT.LOG", "audit"), ("audit.log", "AUDIT-New.LOG"),
    ("caf\u00e9.log", "CAFE\u0301.LOG"),
])
def test_portable_storage_identity_before_creation(tmp_path, monkeypatch, kb, agora):
    monkeypatch.setenv("KB_REMOTE_URL", "https://example.org/kb.git")
    monkeypatch.setenv("KB_AUDIT_HMAC_KEY", "synthetic-signing-key")
    monkeypatch.setenv("KB_AUDIT_LOG_PATH", str(tmp_path / kb))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / agora))
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(tmp_path / "agora.db"))
    with pytest.raises(ValueError, match="KB_AGORA"):
        load_config()
    assert not list(tmp_path.iterdir())


def test_signed_restart_rejects_case_alias_without_touching_logs(tmp_path, monkeypatch):
    from data_olympus.audit_log import AuditLog

    paths = (tmp_path / "audit.log", tmp_path / "agora.log")
    monkeypatch.setenv("KB_AUDIT_HMAC_KEY", "synthetic-signing-key")
    monkeypatch.setenv("KB_AUDIT_LOG_PATH", str(paths[0]))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(paths[1]))
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(tmp_path / "agora.db"))
    for _ in range(2):
        cfg = load_config()
        for path in paths:
            log = AuditLog(log_path=str(path), hmac_key=cfg.audit_hmac_key, max_bytes=1)
            log.append({"action": path.stem})
            assert log.verify()[0]
        before = {p: p.read_bytes() for p in tmp_path.iterdir()}
        for name in ("AUDIT.LOG", "AGORA.DB-WAL", "AUDIT", "AUDIT-extra.LOG"):
            monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / name))
            with pytest.raises(ValueError, match="KB_AGORA"):
                load_config()
        assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before
        monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(paths[1]))
        assert all(AuditLog(log_path=str(p), hmac_key=cfg.audit_hmac_key).verify()[0]
                   for p in paths)


@pytest.mark.parametrize("kb,agora,state", [
    ("audit", "audit-agora/audit.log", "audit-agora/agora.db"),
    ("audit", "other.log", "AUDIT-state/data/nested/agora.db"),
    ("audit", "other.log", "audit-temp/../safe/agora.db"),
    ("audit.log", "audit-data.log/nested/activity", "db"),
    ("activity-logs/kb", "activity", "db"),
    ("audit", "audit/kb.log", "db"),
    ("audit", "activity", "activity/data/db"),
    ("audit", "data.db-wal/activity", "data.db"),
])
def test_future_directory_collision_before_start(tmp_path, monkeypatch, kb, agora, state):
    monkeypatch.setenv("KB_AUDIT_LOG_PATH", str(tmp_path / kb))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / agora))
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(tmp_path / state))
    with pytest.raises(ValueError, match="KB_AGORA") as exc:
        load_config()
    assert str(tmp_path) not in str(exc.value)
    assert not list(tmp_path.iterdir())


def test_signed_restart_directory_collision(tmp_path, monkeypatch):
    from data_olympus.audit_log import AuditLog

    log = tmp_path / "audit"
    args = dict(log_path=str(log), hmac_key="test-key", max_bytes=1)
    writer = AuditLog(**args)
    writer.append({"action": "first"})
    writer.append({"action": "second"})
    before = log.read_bytes()
    monkeypatch.setenv("KB_AUDIT_LOG_PATH", str(log))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / "audit-agora/audit.log"))
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(tmp_path / "audit-agora/agora.db"))
    with pytest.raises(ValueError, match="KB_AGORA"):
        load_config()
    assert not (tmp_path / "audit-agora").exists()
    assert log.read_bytes() == before and writer.verify()[0]
    assert AuditLog(**args).verify()[0]
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / "agora/audit.log"))
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(tmp_path / "agora/agora.db"))
    assert load_config().agora_enabled
    (tmp_path / "audit-unrelated").mkdir()
    with pytest.raises(ValueError, match="KB_AUDIT_LOG_PATH"):
        load_config()
    assert log.read_bytes() == before


@pytest.mark.parametrize("destination", ["KB_AGORA_STATE_PATH", "KB_AGORA_AUDIT_LOG_PATH"])
@pytest.mark.parametrize("setting,suffix", [
    ("KB_LEDGER_PATH", ""), ("KB_INDEX_PATH", ""), ("KB_INDEX_PATH", "-wal"),
    ("KB_INDEX_PATH", "-shm"), ("KB_INDEX_PATH", "-journal"),
    ("KB_INDEX_PATH", ".tmp.123.abc.db"),
])
@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_kb_state_collision(tmp_path, monkeypatch, destination, setting, suffix, alias):
    target = tmp_path / ("protected" + suffix)
    target.write_bytes(b"existing state")
    link = tmp_path / "linked"
    if alias == "symlink":
        link.symlink_to(target)
    elif alias == "hardlink":
        link.hardlink_to(target)
    else:
        link = target
    monkeypatch.setenv(setting, str(tmp_path / "protected"))
    monkeypatch.setenv(destination, str(link))
    with pytest.raises(ValueError, match="KB_AGORA"):
        load_config()
    assert target.read_bytes() == b"existing state"


@pytest.mark.parametrize("override", ["index", "ledger"])
def test_loaded_config_protects_actual_storage(tmp_path, monkeypatch, override):
    from data_olympus.server import build_app

    monkeypatch.setenv("KB_LEDGER_PATH", str(tmp_path / "ledger"))
    monkeypatch.setenv("KB_INDEX_PATH", str(tmp_path / "index"))
    cfg = load_config()
    with pytest.raises(ValueError, match="KB_INDEX_PATH|KB_LEDGER_PATH"):
        build_app(kb_main_path=tmp_path,
                  kb_index_path=tmp_path / "agora/agora.db" if override == "index"
                  else cfg.kb_index_path,
                  ledger_path=cfg.agora_audit_log_path if override == "ledger" else None,
                  sync_interval_sec=60, staleness_degraded_sec=600, loaded_config=cfg)
    assert not list(tmp_path.iterdir())


def test_supplied_ledger_used_when_override_omitted(tmp_path, monkeypatch):
    from data_olympus.server import build_app

    ledger = tmp_path / "ledger.json"
    monkeypatch.setenv("KB_LEDGER_PATH", str(ledger))
    monkeypatch.setenv("KB_MAIN_PATH", str(tmp_path))
    monkeypatch.setenv("KB_INDEX_PATH", str(tmp_path / "index.db"))
    cfg = load_config()
    app = build_app(kb_main_path=tmp_path, kb_index_path=cfg.kb_index_path,
                    sync_interval_sec=60, staleness_degraded_sec=600, loaded_config=cfg)
    app._dolympus_state.ledger.record(session_id="test", workspace="test", rule_ids=[], now=1)
    assert ledger.is_file()


@pytest.mark.parametrize("audit", [".ledger.tmp", ".LEDGER.tmp", ".ledger-123.tmp",
                                   ".ledger-abc.tmp/sub/log"])
def test_ledger_temp_namespace_conflict(tmp_path, monkeypatch, audit):
    monkeypatch.setenv("KB_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / audit))
    with pytest.raises(ValueError, match="KB_LEDGER_PATH"):
        load_config()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("setting", ["KB_INDEX_PATH", "KB_AGORA_STATE_PATH"])
@pytest.mark.parametrize("first,second", [
    ("", "-wal"), ("", "-shm"), ("", "-journal"),
    ("-wal", "-shm"), ("-wal", "-journal"), ("-shm", "-journal"),
])
@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_sqlite_file_alias_rejected_before_open(
    tmp_path, monkeypatch, setting, first, second, link,
):
    primary = tmp_path / "store.db"
    target = tmp_path / ("store.db" + first)
    alias = tmp_path / ("store.db" + second)
    target.write_bytes(b"existing state")
    if link == "symlink":
        alias.symlink_to(target)
    else:
        alias.hardlink_to(target)
    monkeypatch.setenv(setting, str(primary))
    with pytest.raises(ValueError, match=setting) as exc:
        load_config()
    assert str(tmp_path) not in str(exc.value)
    assert set(tmp_path.iterdir()) == {target, alias}
    assert alias.samefile(target) and target.read_bytes() == b"existing state"


@pytest.mark.parametrize("setting", ["KB_INDEX_PATH", "KB_AGORA_STATE_PATH"])
def test_sqlite_alias_checks_resolved_sidecars(tmp_path, monkeypatch, setting):
    database = tmp_path / "store.db"
    database.write_bytes(b"database")
    link = tmp_path / "alias.db"
    link.symlink_to(database)
    monkeypatch.setenv(setting, str(link))
    wal = tmp_path / "store.db-wal"
    wal.write_bytes(b"log")
    assert load_config().agora_enabled
    (tmp_path / "store.db-shm").hardlink_to(wal)
    with pytest.raises(ValueError, match=setting):
        load_config()
    assert database.read_bytes() == b"database" and wal.read_bytes() == b"log"


@pytest.mark.parametrize("setting,primary,other", [
    ("KB_INDEX_PATH", "index.db", "index.db.tmp.123.abc.db"),
    ("KB_LEDGER_PATH", "ledger.json", ".ledger-123.tmp"),
    ("KB_AUDIT_LOG_PATH", "audit.log", "audit-123.log"),
    ("KB_AGORA_AUDIT_LOG_PATH", "agora.log", "agora-123.log"),
])
def test_same_writer_cannot_alias_its_auxiliary_files(
    tmp_path, monkeypatch, setting, primary, other,
):
    target = tmp_path / primary
    target.write_bytes(b"existing state")
    (tmp_path / other).hardlink_to(target)
    monkeypatch.setenv(setting, str(target))
    with pytest.raises(ValueError, match=setting):
        load_config()
    assert target.read_bytes() == b"existing state"


def test_dangling_sidecar_cannot_target_future_index_rebuild(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_INDEX_PATH", str(tmp_path / "index.db"))
    future = tmp_path / "index.db.tmp.123.abc.db"
    (tmp_path / "index.db-wal").symlink_to(future)
    with pytest.raises(ValueError, match="KB_INDEX_PATH"):
        load_config()
    assert not future.exists()


@pytest.mark.parametrize("setting", [
    "KB_INDEX_PATH", "KB_LEDGER_PATH", "KB_AUDIT_LOG_PATH", "KB_AGORA_AUDIT_LOG_PATH",
])
@pytest.mark.parametrize("change", ["cwd", "hardlink"])
def test_loaded_config_rechecks_effective_paths_before_open(tmp_path, monkeypatch, setting, change):
    from data_olympus import server

    start = tmp_path / "start"
    start.mkdir()
    monkeypatch.chdir(start)
    state = tmp_path / "reserved.db"
    state.write_bytes(b"existing state")
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(state))
    monkeypatch.setenv(setting, state.name)
    cfg = load_config()
    if change == "cwd":
        monkeypatch.chdir(tmp_path)
    else:
        (start / state.name).hardlink_to(state)

    def opened(*_args, **_kwargs):
        pytest.fail("storage opened before checking effective destinations")

    monkeypatch.setattr(server, "Index", opened)
    with pytest.raises(ValueError, match=setting) as exc:
        server.build_app(kb_main_path=start, kb_index_path=cfg.kb_index_path,
                         sync_interval_sec=60, staleness_degraded_sec=600, loaded_config=cfg)
    assert str(tmp_path) not in str(exc.value) and state.name not in str(exc.value)
    assert state.read_bytes() == b"existing state"
    assert set(tmp_path.iterdir()) == {start, state}


def test_storage_remains_bound_after_app_changes_directory(tmp_path, monkeypatch):
    from data_olympus.server import build_app_from_config

    original = tmp_path / "original"
    original.mkdir()
    monkeypatch.chdir(original)
    monkeypatch.setenv("KB_MAIN_PATH", str(original))
    monkeypatch.setenv("KB_REMOTE_URL", str(original / "remote.git"))
    monkeypatch.setenv("KB_WORKTREE_ROOT", str(original / "worktrees"))
    monkeypatch.setenv("KB_PENDING_ROOT", str(original / "pending"))
    monkeypatch.setenv("KB_PUSH_QUEUE_ROOT", str(original / "queue"))
    monkeypatch.setenv("KB_INDEX_PATH", "index.db")
    monkeypatch.setenv("KB_LEDGER_PATH", "ledger.json")
    monkeypatch.setenv("KB_AUDIT_LOG_PATH", "kb/audit.log")
    monkeypatch.setenv("KB_AGORA_STATE_PATH", "agora/store.db")
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", "agora/audit.log")
    state = build_app_from_config(load_config(), bootstrap_now=False)._dolympus_state
    monkeypatch.chdir(tmp_path)
    state.ledger.record(session_id="test", workspace="test", rule_ids=[], now=1)
    assert (original / "ledger.json").is_file() and not (tmp_path / "ledger.json").exists()
    state.idx.build(original, source_commit="test")
    assert (original / "index.db").is_file() and not (tmp_path / "index.db").exists()
    state.audit_log.append({"action": "kb"})
    state.agora.ctx.audit.append({"action": "agora"})
    assert state.agora.ctx.store.list_participants() == []
    for folder in ("kb", "agora"):
        assert (original / folder / "audit.log").is_file()
        assert not (tmp_path / folder).exists()
    assert state.idx._db_path == original / "index.db"
    assert state.config.audit_log_path == str(original / "kb/audit.log")
    assert state.config.agora_state_path == str(original / "agora/store.db")
    assert state.config.agora_audit_log_path == str(original / "agora/audit.log")


def test_file_backed_index_refuses_memory_sentinel_before_open(tmp_path, monkeypatch):
    from data_olympus import server

    later = tmp_path / "later"
    later.mkdir()
    database = later / ":memory:"
    database.write_bytes(b"existing state")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KB_INDEX_PATH", ":memory:")
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(database))

    def opened(*_args, **_kwargs):
        pytest.fail("index must not open for an unsupported destination")

    monkeypatch.setattr(server, "Index", opened)
    with pytest.raises(ValueError, match="KB_INDEX_PATH") as exc:
        server.build_app_from_config(load_config(), bootstrap_now=False)
    assert str(tmp_path) not in str(exc.value)
    monkeypatch.chdir(later)
    assert database.read_bytes() == b"existing state" and list(later.iterdir()) == [database]


def test_ledger_temp_uses_validated_parent_after_symlink_traversal(tmp_path, monkeypatch):
    import tempfile
    from pathlib import Path

    from data_olympus.audit_log import rotated_paths
    from data_olympus.server import build_app_from_config

    actual = tmp_path / "actual"
    (actual / "nested").mkdir(parents=True)
    (tmp_path / "link").symlink_to(actual / "nested", target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KB_MAIN_PATH", str(tmp_path))
    monkeypatch.setenv("KB_LEDGER_PATH", "link/../ledger.json")
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(actual / "db"))
    audit = tmp_path / ".ledger.tmp"
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(audit))
    state = build_app_from_config(load_config(), bootstrap_now=False)._dolympus_state
    mkstemp = tempfile.mkstemp
    opened = []

    def observe(*args, **kwargs):
        fd, path = mkstemp(*args, **kwargs)
        opened.append((Path(path).parent, rotated_paths(str(audit))))
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", observe)
    state.ledger.record(session_id="test", workspace="test", rule_ids=[], now=1)
    assert opened == [(actual.resolve(), [])]
    assert (actual / "ledger.json").is_file() and not (tmp_path / "ledger.json").exists()
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(actual / ".ledger.tmp"))
    with pytest.raises(ValueError, match="KB_LEDGER_PATH"):
        load_config()


def test_reverse_relative_agora_path_is_checked_at_startup(tmp_path, monkeypatch):
    from data_olympus.server import build_app_from_config

    dest = tmp_path / "existing"
    dest.mkdir()
    target = dest / "index.db"
    target.write_bytes(b"existing state")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KB_INDEX_PATH", str(target))
    monkeypatch.setenv("KB_AGORA_STATE_PATH", "index.db")
    cfg = load_config()
    monkeypatch.chdir(dest)
    with pytest.raises(ValueError, match="KB_AGORA_STATE_PATH"):
        build_app_from_config(cfg, bootstrap_now=False)
    assert target.read_bytes() == b"existing state" and list(dest.iterdir()) == [target]


def test_dangling_sidecar_alias_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_INDEX_PATH", str(tmp_path / "index.db"))
    (tmp_path / "index.db-wal").symlink_to(tmp_path / "index.db-shm")
    with pytest.raises(ValueError, match="KB_INDEX_PATH"):
        load_config()
    assert not (tmp_path / "index.db-shm").exists()


def test_ledger_reserves_its_own_temporary_names(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_LEDGER_PATH", str(tmp_path / ".ledger-target.tmp"))
    with pytest.raises(ValueError, match="KB_LEDGER_PATH"):
        load_config()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("setting,primary,auxiliary", [
    ("KB_INDEX_PATH", "index.db", "index.db.tmp.123.abc.db"),
    ("KB_LEDGER_PATH", "ledger.json", ".ledger-123.tmp"),
    ("KB_AUDIT_LOG_PATH", "audit.log", "audit-123.log"),
    ("KB_AGORA_AUDIT_LOG_PATH", "private.log", "private-123.log"),
])
@pytest.mark.parametrize("alias", ["symlink", "hardlink"])
def test_auxiliary_files_in_effective_directory(
    tmp_path, monkeypatch, setting, primary, auxiliary, alias,
):
    from data_olympus import server

    directory = tmp_path / "actual"
    (directory / "nested").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(directory / "nested", target_is_directory=True)
    missing = directory / "missing"
    target = tmp_path / "private.db"
    target.write_bytes(b"existing state")
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(target))
    path = tmp_path / "alias" / ".." / "missing" / ".." / primary
    monkeypatch.setenv(setting, str(path))
    cfg = load_config()
    assert not missing.exists()
    link = directory / auxiliary
    if alias == "symlink":
        link.symlink_to(target)
    else:
        link.hardlink_to(target)

    def opened(*_args, **_kwargs):
        pytest.fail("storage opened before checking existing auxiliary files")

    monkeypatch.setattr(server, "Index", opened)
    for check in (load_config, lambda: server.build_app_from_config(cfg, bootstrap_now=False)):
        with pytest.raises(ValueError, match=setting) as exc:
            check()
        assert str(tmp_path) not in str(exc.value) and target.name not in str(exc.value)
        assert not missing.exists() and not (directory / primary).exists()
        assert link.samefile(target) and target.read_bytes() == b"existing state"


@pytest.fixture
def traversal(tmp_path, monkeypatch):
    actual = tmp_path / "actual"
    (actual / "nested").mkdir(parents=True)
    (tmp_path / "link").symlink_to(actual / "nested", target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    for name in ("main_path", "worktree_root", "pending_root", "push_queue_root", "remote_url"):
        monkeypatch.setenv("KB_" + name.upper(), str(tmp_path / name))
    monkeypatch.setenv("KB_INDEX_PATH", str(tmp_path / "index.db"))
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(tmp_path / "agora/agora.db"))
    monkeypatch.setenv("KB_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("KB_AUDIT_HMAC_KEY", "synthetic")
    return actual, tmp_path / "link" / ".." / "missing" / ".."


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("rotated", [False, True])
def test_existing_history_survives_startup(traversal, tmp_path, monkeypatch, private, rotated):
    import json

    from data_olympus.audit_log import AuditLog
    from data_olympus.server import build_app_from_config
    from tests.agora_world import PRINCIPALS, World

    actual, via = traversal
    log = actual / "history.log"
    audit = AuditLog(log_path=str(log), hmac_key="synthetic")
    audit.append({"event": "prior"})
    if rotated:
        log.rename(actual / "history-20261201.log")
    if private:
        thread = World(tmp_path).handover("ben-claude")
        principals = [dict(p, owner="carol") if p["name"] == "ben-claude" else p
                      for p in PRINCIPALS]
        monkeypatch.setenv("KB_AUTH_PRINCIPALS", json.dumps(principals))
        monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(via / log.name))
    else:
        monkeypatch.setenv("KB_AUDIT_LOG_PATH", str(via / log.name))

    if rotated:
        cfg = load_config()
        database = tmp_path / "agora/agora.db"
        segment = actual / "history-20261201.log"
        before = segment.read_bytes()
        original = database.read_bytes() if private else None
        with monkeypatch.context() as patch:
            _refuse_listing(patch, actual)
            _assert_unopened(patch, cfg, actual)
            for read in (audit.verify, lambda: AuditLog(log_path=str(log), hmac_key="synthetic")):
                with pytest.raises(OSError) as exc:
                    read()
                assert str(actual) not in str(exc.value)
            assert segment.read_bytes() == before and not log.exists()
            if private:
                assert database.read_bytes() == original
            else:
                assert not database.exists()
        assert audit.verify() == (True, -1)

    for restart in range(2):
        state = build_app_from_config(load_config(), bootstrap_now=False)._dolympus_state
        if private:
            ctx = state.agora.ctx
            assert ctx.store.get_thread(thread.id).state == "archived"
            events = list(ctx.audit.iter_filtered(include_rotated=True))
            assert sum(e["event"] == "agora.thread.archive" and e["thread"] == thread.id
                       for e in events) == 1
        elif not restart:
            state.audit_log.append({"event": "second"})
        assert audit.verify() == (True, -1)
        assert len(list(audit.iter_filtered(include_rotated=True))) == 2


def test_existing_consultations_survive_startup(traversal, monkeypatch):
    import time

    from data_olympus.server import build_app

    actual, via = traversal
    now = time.time()

    def start(parent):
        monkeypatch.setenv("KB_LEDGER_PATH", str(parent / "ledger.json"))
        cfg = load_config()
        return build_app(kb_main_path=cfg.kb_main_path, kb_index_path=cfg.kb_index_path,
                         sync_interval_sec=60, staleness_degraded_sec=600,
                         loaded_config=cfg)._dolympus_state.ledger

    start(actual).record(session_id="prior", workspace="test", rule_ids=[], now=now)
    ledger = start(via)
    fresh = ledger.is_fresh(session_id="prior", workspace="test", now=now, ttl_sec=300)
    ledger.record(session_id="second", workspace="test", rule_ids=[], now=now)
    restored = start(actual)
    assert [restored.is_fresh(session_id=sid, workspace="test", now=now, ttl_sec=300)
            for sid in ("prior", "second")] == [True, True]
    assert fresh


@pytest.mark.parametrize("filename", ["link/ledger.json", "absent/../link/ledger.json", "link"])
def test_startup_refuses_dangling_storage_links(tmp_path, monkeypatch, filename):
    from data_olympus.server import build_app_from_config

    link = tmp_path / "link"
    target = tmp_path / "unmounted"
    monkeypatch.setenv("KB_MAIN_PATH", str(tmp_path))
    monkeypatch.setenv("KB_INDEX_PATH", str(tmp_path / "index.db"))
    monkeypatch.setenv("KB_LEDGER_PATH", str(tmp_path / filename))
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(tmp_path / "store.db"))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(tmp_path / "audit.log"))
    cfg = load_config()
    link.symlink_to(target, target_is_directory=filename != "link")
    with pytest.raises(ValueError, match="storage") as exc:
        build_app_from_config(cfg, bootstrap_now=False)
    assert str(tmp_path) not in str(exc.value) and target.name not in str(exc.value)
    assert list(tmp_path.iterdir()) == [link]


def test_storage_cannot_traverse_a_regular_file(traversal, monkeypatch):
    from data_olympus.server import build_app_from_config

    actual, via = traversal
    (actual / "missing").write_bytes(b"file")
    monkeypatch.setenv("KB_LEDGER_PATH", str(via / "ledger.json"))
    with pytest.raises(ValueError, match="storage"):
        build_app_from_config(load_config(), bootstrap_now=False)
    assert (actual / "missing").read_bytes() == b"file"
    assert not (actual / "ledger.json").exists()


def _refuse_listing(patch, directory):
    from pathlib import Path

    scan = os.scandir

    def denied(path="."):
        if not isinstance(path, int) and Path(path).resolve() == directory.resolve():
            raise PermissionError(f"cannot list {directory}")
        return scan(path)

    patch.setattr(os, "scandir", denied)


def _assert_unopened(patch, cfg, directory, *, at_load=True):
    from data_olympus import server

    def opened(*_args, **_kwargs):
        pytest.fail("storage opened before checking existing files")

    patch.setattr(server, "Index", opened)
    checks = [lambda: server.build_app_from_config(cfg, bootstrap_now=False)]
    if at_load:
        checks.append(load_config)
    for check in checks:
        with pytest.raises(ValueError) as exc:
            check()
        assert str(directory) not in str(exc.value) and directory.name not in str(exc.value)


@pytest.mark.parametrize("setting", ["KB_AUDIT_LOG_PATH", "KB_AGORA_AUDIT_LOG_PATH"])
def test_hidden_segment_collision_stops_startup(tmp_path, monkeypatch, setting):
    directory = tmp_path / "private-history"
    directory.mkdir()
    state = tmp_path / "store.db"
    state.write_bytes(b"existing state")
    segment = directory / "history-1.log"
    monkeypatch.setenv("KB_AGORA_STATE_PATH", str(state))
    monkeypatch.setenv(setting, str(directory / "history.log"))
    cfg = load_config()
    segment.hardlink_to(state)
    with monkeypatch.context() as patch:
        _refuse_listing(patch, directory)
        assert segment.read_bytes() == b"existing state"
        _assert_unopened(patch, cfg, directory)
    assert segment.samefile(state) and state.read_bytes() == b"existing state"
    assert list(directory.iterdir()) == [segment]
    with pytest.raises(ValueError, match=setting):
        load_config()


@pytest.mark.parametrize("setting", ["KB_AGORA_STATE_PATH", "KB_AGORA_AUDIT_LOG_PATH"])
def test_private_final_link_stops_startup(tmp_path, monkeypatch, setting):
    target = tmp_path / "sensitive"
    target.write_bytes(b"existing data")
    link = tmp_path / "private-link"
    monkeypatch.setenv(setting, str(link))
    cfg = load_config()
    link.symlink_to(target)
    _assert_unopened(monkeypatch, cfg, link, at_load=False)
    assert link.is_symlink() and link.read_bytes() == b"existing data"
    assert set(tmp_path.iterdir()) == {target, link}


def test_audit_history_uses_literal_names_and_requires_live_metadata(tmp_path, monkeypatch):
    from data_olympus.audit_log import AuditLog, rotated_paths

    directory = tmp_path / "logs[?]"
    directory.mkdir()
    log = directory / "audit[*].l?g"
    writer = AuditLog(log_path=str(log), hmac_key="test-key")
    writer.append({"event": "old"})
    segment = directory / "audit[*]-01.l?g"
    log.rename(segment)
    writer.append({"event": "new"})
    (directory / "auditx-01.log").write_text("unrelated")
    assert rotated_paths(str(log)) == [str(segment)]
    assert writer.verify() == (True, -1)

    original = os.stat

    def denied(path, *args, **kwargs):
        if path == str(log):
            raise PermissionError(f"cannot inspect {path}")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", denied)
    for check in (writer.verify, lambda: AuditLog(log_path=str(log), hmac_key="test-key")):
        with pytest.raises(OSError) as exc:
            check()
        assert str(log) not in str(exc.value)


@pytest.mark.parametrize("role", ["private", "kb", "segment", "database", "ledger", "index"])
def test_unreadable_existing_storage_fails_before_initialization(tmp_path, monkeypatch, role):
    from pathlib import Path

    folder = tmp_path / "restricted"
    folder.mkdir()
    files = {"private": "KB_AGORA_AUDIT_LOG_PATH", "kb": "KB_AUDIT_LOG_PATH",
             "database": "KB_AGORA_STATE_PATH", "ledger": "KB_LEDGER_PATH",
             "index": "KB_INDEX_PATH"}
    for key, setting in files.items():
        monkeypatch.setenv(setting, str(folder / key))
    target = folder / ("private-20261219" if role == "segment" else role)
    target.write_bytes(b"existing history")
    cfg = load_config()
    access = os.access

    def denied(path, mode, **kwargs):
        return Path(path) != target and access(path, mode, **kwargs)

    monkeypatch.setattr(os, "access", denied)
    _assert_unopened(monkeypatch, cfg, folder)
    assert list(folder.iterdir()) == [target] and target.read_bytes() == b"existing history"


@pytest.mark.parametrize("name", ["Audit-20261219.log", "audit-20261219.LOG"])
def test_ambiguous_rotated_spelling_requires_operator(tmp_path, monkeypatch, name):
    from data_olympus.audit_log import AuditLog

    log = tmp_path / "audit.log"
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(log))
    cfg = load_config()
    writer = AuditLog(log_path=str(log), hmac_key="synthetic")
    writer.append({"event": "prior"})
    segment = tmp_path / name
    log.rename(segment)
    before = segment.read_bytes()
    _assert_unopened(monkeypatch, cfg, tmp_path)
    assert segment.read_bytes() == before and list(tmp_path.iterdir()) == [segment]


def test_nonregular_files_cannot_become_storage(tmp_path, monkeypatch):
    if not hasattr(os, "mkfifo"):
        pytest.skip("requires a FIFO")
    log = tmp_path / "private.log"
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(log))
    cfg = load_config()
    for path in (log, tmp_path / "private-01.log"):
        os.mkfifo(path)
        _assert_unopened(monkeypatch, cfg, tmp_path)
        assert path.is_fifo() and list(tmp_path.iterdir()) == [path]
        path.unlink()


@pytest.mark.parametrize("setting", ["KB_AGORA_STATE_PATH", "KB_AGORA_AUDIT_LOG_PATH"])
def test_unwritable_private_file_refused_early(tmp_path, monkeypatch, setting):
    from pathlib import Path

    target = tmp_path / "confidential"
    target.write_bytes(b"existing history")
    monkeypatch.setenv(setting, str(target))
    cfg = load_config()
    access = os.access

    def read_only(path, mode, **kwargs):
        if Path(path) == target and mode & os.W_OK:
            return False
        return access(path, mode, **kwargs)

    monkeypatch.setattr(os, "access", read_only)
    _assert_unopened(monkeypatch, cfg, target)
    assert list(tmp_path.iterdir()) == [target] and target.read_bytes() == b"existing history"


def test_failed_segment_open_is_private(tmp_path):
    from unittest.mock import patch

    from data_olympus.audit_log import AuditLog

    log = tmp_path / "private.log"
    writer = AuditLog(log_path=str(log))
    writer.append({"event": "prior"})
    segment = tmp_path / "private-01.log"
    log.rename(segment)
    before = segment.read_bytes()
    with patch("builtins.open", side_effect=PermissionError(str(segment))):
        for read in (writer.verify, lambda: AuditLog(log_path=str(log)),
                     lambda: list(writer.iter_filtered(include_rotated=True))):
            with pytest.raises(OSError) as exc:
                read()
            assert str(segment) not in str(exc.value)
    assert segment.read_bytes() == before and not log.exists()


@pytest.mark.parametrize("failure", [PermissionError, OSError, FileNotFoundError])
@pytest.mark.parametrize("during", ["open", "read"])
def test_writable_agora_requires_actual_ledger_read(
    traversal, monkeypatch, failure, during, caplog,
):
    import builtins
    import time
    from pathlib import Path
    from unittest.mock import MagicMock

    from data_olympus import server
    from data_olympus.enforce_policy import ConsultationLedger

    actual, _ = traversal
    target = actual / "confidential-ledger"
    monkeypatch.setenv("KB_LEDGER_PATH", str(target))
    now = time.time()
    seed = ConsultationLedger(path=str(target))
    seed.record(session_id="prior", workspace="test", rule_ids=[], now=now)
    before = target.read_bytes()
    cfg = load_config()

    def start():
        return server.build_app(kb_main_path=cfg.kb_main_path, kb_index_path=cfg.kb_index_path,
                                sync_interval_sec=60, staleness_degraded_sec=600,
                                loaded_config=cfg)._dolympus_state.ledger

    original = builtins.open

    def inaccessible(path, *args, **kwargs):
        if path != str(target) and path != target:
            return original(path, *args, **kwargs)
        error = failure(f"read failed for {target}")
        if during == "open":
            raise error
        handle = MagicMock()
        handle.__enter__.return_value.read.side_effect = error
        return handle

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", inaccessible)
        patch.setattr(server, "Index", lambda *_a, **_kw: pytest.fail("index opened"))
        with pytest.raises(ValueError, match="KB_LEDGER_PATH") as exc:
            start()
        assert target.name not in str(exc.value) + caplog.text
        assert target.read_bytes() == before and not Path(cfg.agora_state_path).exists()
    assert start().is_fresh(session_id="prior", workspace="test", now=now, ttl_sec=300)
    assert target.read_bytes() == before


def test_writable_agora_preserves_malformed_ledger_fallback(traversal, monkeypatch, caplog):
    from data_olympus.server import build_app_from_config

    actual, _ = traversal
    ledger = actual / "private-ledger"
    ledger.write_text("malformed-private-content")
    monkeypatch.setenv("KB_LEDGER_PATH", str(ledger))
    state = build_app_from_config(load_config(), bootstrap_now=False)._dolympus_state
    assert not state.ledger.is_fresh(session_id="prior", workspace="test", now=1, ttl_sec=300)
    assert "starting empty" in caplog.text and ledger.name not in caplog.text
    assert "malformed-private-content" not in caplog.text


@pytest.mark.parametrize("setting", ["KB_AGORA_STATE_PATH", "KB_AGORA_AUDIT_LOG_PATH"])
@pytest.mark.parametrize("nested", [False, True])
def test_private_storage_requires_creation_access(traversal, monkeypatch, setting, nested):
    from pathlib import Path

    actual, _ = traversal
    target = (actual / "nested" / "new" if nested else actual / "nested") / "private"
    monkeypatch.setenv(setting, str(target))
    cfg = load_config()
    access = os.access

    def denied(path, mode, **kwargs):
        if Path(path) == actual / "nested" and mode & os.W_OK:
            return False
        return access(path, mode, **kwargs)

    monkeypatch.setattr(os, "access", denied)
    _assert_unopened(monkeypatch, cfg, target, at_load=False)
    assert not list((actual / "nested").iterdir())


@pytest.mark.parametrize("setting", ["KB_AGORA_STATE_PATH", "KB_AGORA_AUDIT_LOG_PATH"])
@pytest.mark.parametrize("operation", ["open", "mkdir"])
def test_private_io_failures_hide_paths(traversal, monkeypatch, setting, operation):
    from pathlib import Path

    from data_olympus.server import build_app_from_config

    actual, _ = traversal
    target = actual / "private-directory" / "private-file"
    monkeypatch.setenv(setting, str(target))
    cfg = load_config()
    original = getattr(os, operation)

    def denied(path, *args, **kwargs):
        if Path(path) == (target if operation == "open" else target.parent):
            raise PermissionError(f"denied {target}")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, operation, denied)
        with pytest.raises(ValueError, match="Agora storage") as exc:
            build_app_from_config(cfg, bootstrap_now=False)
        assert target.name not in str(exc.value) and str(actual) not in str(exc.value)
        assert not target.exists()
    assert build_app_from_config(cfg, bootstrap_now=False)._dolympus_state.agora


def test_existing_private_log_does_not_require_parent_writes(traversal, monkeypatch):
    from pathlib import Path

    from data_olympus.server import build_app_from_config

    actual, _ = traversal
    folder = actual / "nested"
    log = folder / "existing.log"
    log.touch(mode=0o600)
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(log))
    access = os.access

    def denied(path, mode, **kwargs):
        if Path(path) == folder and mode & os.W_OK:
            return False
        return access(path, mode, **kwargs)

    monkeypatch.setattr(os, "access", denied)
    state = build_app_from_config(load_config(), bootstrap_now=False)._dolympus_state
    state.agora.ctx.audit.append({"event": "test"})
    assert state.agora.ctx.audit.verify() == (True, -1)
    assert log.stat().st_size > 0


def test_invalid_private_history_stops_before_database_creation(traversal, monkeypatch):
    from pathlib import Path

    from data_olympus.server import build_app_from_config

    actual, _ = traversal
    log = actual / "confidential.log"
    log.write_bytes(b'{"hash":"invalid"}\n')
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(log))
    cfg = load_config()
    with pytest.raises(ValueError, match="integrity") as exc:
        build_app_from_config(cfg, bootstrap_now=False)
    assert str(actual) not in str(exc.value) and log.name not in str(exc.value)
    assert not Path(cfg.agora_state_path).exists()
    assert log.read_bytes() == b'{"hash":"invalid"}\n'


@pytest.mark.parametrize("fail_at", [1, 2])
def test_archive_retry(traversal, tmp_path, monkeypatch, caplog, fail_at):
    import json
    import traceback

    from data_olympus.audit_log import AuditLog
    from data_olympus.server import build_app_from_config
    from tests.agora_world import PRINCIPALS, World, start

    world = World(tmp_path)
    agent = world.ben_claude
    sid = start(world, agent).id
    ids = {world.handover(agent.name).id for _ in range(2)}
    for tid in ids:
        world.lifecycle.respond(agent, tid, "accept", session=sid)
    cursor = world.store.max_event_seq()
    log = traversal[0] / "confidential-history.log"
    audit = AuditLog(log_path=str(log), hmac_key="synthetic")
    audit.append({"event": "prior"})
    principals = [dict(p, owner="carol") if p["name"] == agent.name else p
                  for p in PRINCIPALS]
    monkeypatch.setenv("KB_AUTH_PRINCIPALS", json.dumps(principals))
    monkeypatch.setenv("KB_AGORA_AUDIT_LOG_PATH", str(log))
    cfg = load_config()
    real_open = os.open
    attempts = 0

    def refuse(path, flags, *args, **kwargs):
        nonlocal attempts
        if flags & os.O_WRONLY and os.fspath(path) == str(log):
            attempts += 1
            if attempts == fail_at:
                raise PermissionError(13, "denied", path)
        return real_open(path, flags, *args, **kwargs)

    def verify(count):
        assert audit.verify() == (True, -1)
        *records, prior = audit.iter_filtered(include_rotated=True)
        assert prior["event"] == "prior"
        assert len(records) == count
        assert all(r["event"] == "agora.thread.archive" for r in records)
        archived = {r["thread"] for r in records}
        assert len(archived) == count and archived <= ids
        assert world.store.max_event_seq() == cursor + count
        notices = world.store.notice_batch(sid)[0]
        assert len(notices) == count
        assert {(n.thread_id, n.reason) for n in notices} == {(i, "ended") for i in archived}
        for tid in ids:
            thread = world.store.get_thread(tid)
            if tid in archived:
                assert thread.state == "archived" and thread.holding_session is None
                assert thread.payload["_prior_state"] == "in_progress"
            else:
                assert thread.state == "in_progress" and thread.holding_session == sid

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", refuse)
        with pytest.raises(ValueError, match="Agora storage") as exc:
            build_app_from_config(cfg, bootstrap_now=False)
    assert attempts == fail_at
    output = "".join(traceback.format_exception(exc.value)) + caplog.text
    assert log.name not in output and str(log.parent) not in output
    verify(fail_at - 1)
    for _ in range(2):
        build_app_from_config(cfg, bootstrap_now=False)
        verify(2)


def test_agora_database_requires_persistent_storage(monkeypatch):
    monkeypatch.setenv("KB_AGORA_STATE_PATH", ":memory:")
    with pytest.raises(ValueError, match="KB_AGORA_STATE_PATH"):
        load_config()
