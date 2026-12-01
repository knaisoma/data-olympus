"""Audit verify against git (issue #516)."""
from __future__ import annotations

import hashlib
import subprocess
from typing import TYPE_CHECKING

from data_olympus.audit_log import AuditLog
from data_olympus.tools_write import _blob_sha, _emit_audit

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


def test_blob_sha_matches_git(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _, blob = _commit(repo, "a.md", "héllo\n")
    assert _blob_sha("héllo\n") == blob


def test_committed_event_carries_blob_sha(tmp_path: Path) -> None:
    log = AuditLog(log_path=str(tmp_path / "audit.log"))
    _emit_audit(log, event_type="propose_memory", status="committed",
                target_path="a.md", commit_sha="abc", blob_sha=_blob_sha("x\n"))
    ev = next(log.iter_filtered())
    assert ev["blob_sha"] == hashlib.sha1(b"blob 2\0x\n").hexdigest()  # noqa: S324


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
