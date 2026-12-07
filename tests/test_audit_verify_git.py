"""Audit verify against git (issue #516)."""
from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING

from data_olympus.audit_log import AuditLog
from data_olympus.tools_write import _committed_blob, _emit_audit

if TYPE_CHECKING:
    from pathlib import Path


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "kb"
    repo.mkdir()
    _git(repo, "init", "-q")
    return repo


def _commit(repo: Path, path: str, text: str) -> tuple[str, str]:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text, encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", f"write {path}")
    return _git(repo, "rev-parse", "HEAD"), _git(repo, "rev-parse", f"HEAD:{path}")


def test_committed_blob_is_read_from_the_commit(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "a.md", "héllo\n")
    assert _committed_blob(str(repo), sha, "a.md") == blob
    assert _committed_blob(str(repo), sha, "nope.md") is None


def test_committed_event_carries_blob_sha(tmp_path: Path) -> None:
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    blob = "a" * 40
    _emit_audit(log, event_type="propose_memory", status="committed",
                target_path="a.md", commit_sha="abc", blob_sha=blob)
    assert next(log.iter_filtered())["blob_sha"] == blob


def test_emit_failure_is_counted(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    log = AuditLog(log_path=str(blocker / "sub" / "audit.log"))
    _emit_audit(log, event_type="propose_memory", status="committed")
    assert log.append_failures == 1


def _event(log: AuditLog, sha: str, path: str, blob: str | None) -> None:
    ev = {"ts": 1.0, "event_type": "propose_memory", "status": "committed",
          "target_path": path, "commit_sha": sha}
    if blob is not None:
        ev["blob_sha"] = blob
    log.append(ev)


def test_verify_git_clean(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "d/a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _event(log, sha, "d/a.md", blob)
    res = log.verify_against_git(str(repo))
    assert res["ok"] is True
    assert res["checked"] == 1
    assert res["missing_commits"] == [] and res["mismatches"] == []


def test_verify_git_reports_missing_commit_with_event_id(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _event(log, "f" * 40, "a.md", "e" * 40)
    res = log.verify_against_git(str(repo))
    assert res["ok"] is False
    eid = next(log.iter_filtered())["event_id"]
    assert [m["event_id"] for m in res["missing_commits"]] == [eid]
    assert res["mismatches"] == []


def test_verify_git_reports_rewritten_commit(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _event(log, sha, "a.md", blob)
    _git(repo, "commit", "-q", "--amend", "-m", "rewritten")  # same tree, new sha
    _git(repo, "reflog", "expire", "--expire=now", "--all")
    _git(repo, "gc", "-q", "--prune=now")
    res = log.verify_against_git(str(repo))
    assert len(res["missing_commits"]) == 1


def test_verify_git_reports_rewritten_commit_object_still_present(
        tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _event(log, sha, "a.md", blob)
    _git(repo, "commit", "-q", "--amend", "-m", "rewritten")
    _git(repo, "reflog", "expire", "--expire=now", "--all")  # no gc: object stays
    assert _git(repo, "cat-file", "-t", sha) == "commit"
    res = log.verify_against_git(str(repo))
    eid = next(log.iter_filtered())["event_id"]
    assert res["ok"] is False
    assert [m["event_id"] for m in res["missing_commits"]] == [eid]


def test_verify_git_reports_malformed_committed_events(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    base = {"ts": 1.0, "event_type": "propose_memory", "status": "committed"}
    log.append({**base, "target_path": "a.md"})                    # no commit_sha
    log.append({**base, "commit_sha": sha})                        # no target_path
    log.append({**base, "commit_sha": "--bad", "target_path": "a.md"})
    log.append({**base, "commit_sha": sha, "target_path": "a.md",
                "blob_sha": "zz"})
    res = log.verify_against_git(str(repo))
    assert res["ok"] is False
    assert res["checked"] == 4
    assert len(res["malformed"]) == 4
    assert all(m["event_id"] for m in res["malformed"])
    assert blob


def test_verify_git_blob_mismatch_and_untouched_path(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "a.md", "one\n")
    sha2, _ = _commit(repo, "b.md", "two\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _event(log, sha, "a.md", "0" * 40)   # wrong blob
    _event(log, sha2, "a.md", blob)      # commit did not touch a.md
    res = log.verify_against_git(str(repo))
    reasons = sorted(m["reason"] for m in res["mismatches"])
    assert reasons == ["blob_mismatch", "path_not_touched"]
    assert all(m["event_id"] for m in res["mismatches"])


def test_chain_only_verify_unchanged(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _event(log, sha, "a.md", blob)
    assert log.verify() == (True, -1)


def test_verify_git_handles_non_ascii_path_and_nul_path(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "d/é ü.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _event(log, sha, "d/é ü.md", blob)
    _event(log, sha, "a\0b.md", blob)   # must not abort the report
    res = log.verify_against_git(str(repo))
    assert res["checked"] == 2
    assert res["mismatches"] == []
    assert [m["reason"] for m in res["malformed"]] == ["bad_commit_or_path"]


def test_verify_git_git_failure_is_reported_not_raised(
        tmp_path: Path, monkeypatch) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _event(log, sha, "a.md", blob)

    def boom(*_a, **_k):
        raise subprocess.TimeoutExpired("git", 30)
    monkeypatch.setattr("data_olympus.audit_log.subprocess.run", boom)
    res = log.verify_against_git(str(repo))
    assert res["ok"] is False
    assert [m["reason"] for m in res["malformed"]] == ["git_error"]


def test_missing_commit_is_reported_even_with_unusable_path_or_blob(
        tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    base = {"ts": 1.0, "event_type": "propose_memory", "status": "committed",
            "commit_sha": "f" * 40}
    log.append({**base, "target_path": "a\0b.md"})
    log.append({**base, "target_path": "a.md", "blob_sha": "zz"})
    log.append({**base, "target_path": "a.md", "blob_sha": None})
    res = log.verify_against_git(str(repo))
    assert len(res["missing_commits"]) == 3
    assert res["malformed"] == []


def test_status_migrate_events_are_not_git_commits(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    log.append({"ts": 1.0, "event_type": "status_migrate", "status": "committed",
                "target_path": "a.md", "value": "draft"})
    res = log.verify_against_git(str(repo))
    assert res["ok"] is True and res["checked"] == 0


def test_verify_git_is_bounded_and_single_flight(
        tmp_path: Path, monkeypatch) -> None:
    import pytest

    from data_olympus import audit_log as mod
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    for _ in range(5):
        _event(log, sha, "a.md", blob)
    monkeypatch.setattr(mod, "MAX_GIT_CHECKED", 2)
    res = log.verify_against_git(str(repo))
    assert res["checked"] == 2 and res["unchecked"] == 3 and res["ok"] is False
    # Fixed number of git processes however many events: not one set per event.
    calls: list[tuple] = []
    real = subprocess.run

    def spy(*a, **k):
        calls.append(a)
        return real(*a, **k)
    monkeypatch.setattr(mod.subprocess, "run", spy)
    monkeypatch.setattr(mod, "MAX_GIT_CHECKED", 100)
    log.verify_against_git(str(repo))
    assert len(calls) <= 5
    assert log._git_gate.acquire(blocking=False)
    with pytest.raises(mod.VerifyBusyError):
        log.verify_against_git(str(repo))
    log._git_gate.release()


def test_chain_and_git_verify_share_one_log_read(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    sha, blob = _commit(repo, "a.md", "one\n")
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _event(log, sha, "a.md", blob)
    segs = log.snapshot_lines()
    assert log.verify(segs) == (True, -1)
    assert log.verify_against_git(str(repo), segs)["checked"] == 1


def test_append_failure_shows_in_kb_health_and_logs_no_content(
        tmp_path: Path, caplog) -> None:
    from data_olympus.index import Index
    from data_olympus.tools_read import kb_health_fn
    blocker = tmp_path / "file"
    blocker.write_text("x")
    log = AuditLog(log_path=str(blocker / "sub" / "audit.log"))
    secret_path = "projects/x/AKIAABCDEFGHIJKLMNOP.md"
    with caplog.at_level("WARNING"):
        _emit_audit(log, event_type="propose_memory", status="committed",
                    target_path=secret_path, commit_sha="a" * 40)
    assert secret_path not in caplog.text and "AKIA" not in caplog.text
    idx = Index(tmp_path / "i.db")
    idx.build(tmp_path, source_commit="c")
    health = kb_health_fn(idx=idx, last_git_pull_at=1.0, staleness_degraded_sec=600,
                          audit_append_failures=log.append_failures)
    assert health.audit_append_failures == 1


def test_blob_lookup_warning_does_not_log_the_path(
        tmp_path: Path, caplog) -> None:
    repo = _repo(tmp_path)
    sha, _ = _commit(repo, "a.md", "one\n")
    with caplog.at_level("WARNING"):
        assert _committed_blob(str(repo), sha, "AKIAABCDEFGHIJKLMNOP.md") is None
    assert "AKIA" not in caplog.text


def test_audit_query_keeps_blob_sha(tmp_path: Path) -> None:
    from data_olympus.models import AuditEvent
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _emit_audit(log, event_type="propose_memory", status="committed",
                target_path="a.md", commit_sha="a" * 40, blob_sha="b" * 40)
    assert AuditEvent(**next(log.iter_filtered())).blob_sha == "b" * 40
