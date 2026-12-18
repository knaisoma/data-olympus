"""Tests for the secret-scanning gate on the write path (issue #71).

Covers:
  - the low-level scanner (``write_gate.scan_postimage_for_secrets``): one
    built-in pattern class per test, redaction, custom extra patterns, invalid
    extra-pattern tolerance, and clean-content regression;
  - the auto-commit path (``kb_propose_memory_fn`` / ``kb_propose_edit_fn``):
    a flagged postimage is rejected ``rejected_secret_detected`` and nothing is
    committed or queued as pending;
  - the pending resolve-approve path (``kb_resolve_pending_fn``): a flagged
    ``edited_text`` is rejected and the entry stays pending; an explicit
    operator override commits it anyway and the audit event records the
    override;
  - the onboarding bootstrap path (``kb_bootstrap_project_fn``): a flagged
    bootstrap file postimage is rejected before any commit;
  - that no rejection response, pending-queue entry, or audit event ever
    contains the literal secret value.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from unittest.mock import MagicMock

import pytest

from data_olympus import pending as pending_module
from data_olympus.audit_log import AuditLog
from data_olympus.auth import PathBlocklist
from data_olympus.git_ops import GitOps
from data_olympus.pending import PendingQueue
from data_olympus.push_queue import PushQueue
from data_olympus.rate_limit import SlidingWindowLimiter
from data_olympus.tools_onboarding import kb_bootstrap_project_fn
from data_olympus.tools_write import (
    kb_list_pending_fn,
    kb_propose_edit_fn,
    kb_propose_memory_fn,
    kb_resolve_pending_fn,
)
from data_olympus.worktrees import WorktreeRegistry
from data_olympus.write_gate import (
    load_extra_secret_patterns,
    scan_postimage_for_secrets,
)

# ---- sample secrets, one per built-in pattern class ------------------------
#
# Every fixture below is built by concatenating string fragments rather than
# one contiguous literal. The VALUES are still synthetic, never-real
# credentials -- but a contiguous literal in this exact shape is enough for
# GitHub's own push-protection secret scanner to flag the commit (it happened
# during development of this very test file). Splitting the literal keeps the
# fragments out of a single scannable token in the tracked source while the
# runtime-concatenated string is still exactly what scan_postimage_for_secrets
# needs to see to exercise each pattern.

PRIVATE_KEY = (
    "-----BEGIN " + "RSA PRIVATE KEY" + "-----\n"
    "MIIEpAIBAAKCAQEA" + "1234567890abcdef" + "\n"
    "-----END " + "RSA PRIVATE KEY" + "-----"
)
GITHUB_TOKEN = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz"
GITHUB_PAT = "github_pat_" + "11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz01234567890"
GITHUB_USER_TO_SERVER = "ghu_" + "1234567890abcdefghijklmnopqrstuvwxyz"
AWS_ACCESS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
AWS_SESSION_KEY = "ASIA" + "ABCDEFGHIJKLMNOP"
SLACK_TOKEN = "xoxb-" + "1234567890-abcdefghijklmnopqrst"
ANTHROPIC_KEY = "sk-ant-" + "api03-" + "abcdefghij0123456789ABCDEFGHIJ" + "-AAAAAA"
# A prefixed key with no run of 32 alphanumerics anywhere in it, so the bare
# ``sk-`` alternative provably cannot be what matches it. See
# test_prefixed_key_is_detected_without_help_from_the_bare_sk_alternative.
ANTHROPIC_KEY_NO_ALNUM_RUN = "sk-ant-" + "api03-" + "abc_def-ghi_jkl-mno_pqr-stu"
# Exactly 35 characters after the AIza prefix: a Google API key is 39 total.
GOOGLE_API_KEY = "AIza" + "SyABCDEFGHIJ0123456789abcdefghij012"
# Same length, last character a hyphen. The key alphabet includes it, and a
# fixed-length body followed by \b would refuse to match this one at all.
GOOGLE_API_KEY_TRAILING_HYPHEN = "AIza" + "SyABCDEFGHIJ0123456789abcdefghij01-"
GENERIC_CRED = "password" + "=" + "Sup3rSecretValue!"
CONN_STRING = "postgres://dbuser:" + "Sup3rSecretValue!" + "@db.example.com:5432/kb"

# Every LLM provider form the llm_provider_api_key class covers. Same fragment
# convention as above: never a contiguous literal in tracked source.
LLM_PROVIDER_KEYS = {
    "anthropic": ANTHROPIC_KEY,
    "openai_project": "sk-proj-" + "abcdefghij0123456789ABCDEFGHIJKLMN",
    "openai_service_account": "sk-svcacct-" + "abcdefghij0123456789ABCDEFGHIJ",
    "openai_legacy": "sk-" + "abcdefghij0123456789ABCDEFGHIJKLMN",
    "openrouter": "sk-or-v1-" + "abcdefghij0123456789abcdefghij0123456789",
    "huggingface": "hf_" + "abcdefghij0123456789ABCDEFGHIJKLMN",
    "groq": "gsk_" + "abcdefghij0123456789ABCDEF",
    "xai": "xai-" + "abcdefghij0123456789ABCDEFGHIJKLMN",
}

ALL_BUILTIN_SECRETS = {
    "private_key_block": PRIVATE_KEY,
    "github_token": GITHUB_TOKEN,
    "aws_access_key_id": AWS_ACCESS_KEY,
    "slack_token": SLACK_TOKEN,
    "llm_provider_api_key": ANTHROPIC_KEY,
    "google_api_key": GOOGLE_API_KEY,
    "generic_credential_assignment": GENERIC_CRED,
    "connection_string_password": CONN_STRING,
}


def _env() -> dict[str, str]:
    return {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e.com"}


def _set_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@e.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@e.com")


def _state(tmp_path):
    repo = tmp_path / "main"
    repo.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repo, check=True, env=_env())
    (repo / "seed.md").write_text("seed")
    subprocess.run(["git", "add", "seed.md"], cwd=repo, check=True, env=_env())
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, env=_env())
    git = GitOps(repo)
    reg = WorktreeRegistry(git=git, worktree_root=str(tmp_path / "wts"))
    pq = PushQueue(queue_root=str(tmp_path / "push-q"))
    pen = PendingQueue(pending_root=str(tmp_path / "pending"))
    rl = SlidingWindowLimiter(max_per_hour=1000)
    bl = PathBlocklist(tier_blocks=[], path_blocks=[])
    return git, reg, pq, pen, rl, bl


# ============================================================================
# Unit tests: scan_postimage_for_secrets
# ============================================================================


@pytest.mark.parametrize("pattern_name,secret", sorted(ALL_BUILTIN_SECRETS.items()))
def test_scan_detects_each_builtin_pattern_class(pattern_name, secret) -> None:
    content = f"# doc\n\nsome text\n{secret}\nmore text\n"
    result = scan_postimage_for_secrets(postimage=content)
    assert not result.ok
    assert result.match is not None
    assert result.match.pattern_name == pattern_name


def test_scan_clean_content_passes() -> None:
    content = "---\ncreated_by: claude\n---\n\nThis is a perfectly normal memory.\n"
    result = scan_postimage_for_secrets(postimage=content)
    assert result.ok
    assert result.match is None


def test_scan_detects_github_fine_grained_pat() -> None:
    """The longer-lived github_pat_ token format is grouped under the same
    'github_token' pattern name as ghp_/gho_/ghs_/ghr_."""
    result = scan_postimage_for_secrets(postimage=f"token: {GITHUB_PAT}\n")
    assert not result.ok
    assert result.match.pattern_name == "github_token"


@pytest.mark.parametrize("provider,secret", sorted(LLM_PROVIDER_KEYS.items()))
def test_scan_detects_every_llm_provider_key_form(provider, secret) -> None:
    """Anthropic, OpenAI (project / service-account / legacy), OpenRouter,
    Hugging Face, Groq and xAI all share the llm_provider_api_key class: they
    leak identically and a caller only needs to know that an LLM provider key
    is present."""
    result = scan_postimage_for_secrets(postimage=f"the key is {secret}\n")
    assert not result.ok, f"{provider} key was not detected"
    assert result.match is not None
    assert result.match.pattern_name == "llm_provider_api_key"


def test_prefixed_key_is_detected_without_help_from_the_bare_sk_alternative() -> None:
    """The prefixed alternatives must do their own work.

    A SecretMatch carries only a pattern name and a line number, by design, so
    no assertion can observe which alternative of the class fired. This uses a
    fixture the bare ``sk-`` alternative cannot possibly match instead: that
    alternative is ``[A-Za-z0-9]{32,255}``, which excludes both ``-`` and ``_``,
    and ANTHROPIC_KEY_NO_ALNUM_RUN contains no run of 32 alphanumerics anywhere.
    A detection therefore proves ``sk-ant-`` matched it.
    """
    assert not re.search(r"[A-Za-z0-9]{32}", ANTHROPIC_KEY_NO_ALNUM_RUN), (
        "fixture must not contain a 32-character alphanumeric run, or the bare "
        "sk- alternative could match it and this test proves nothing"
    )
    result = scan_postimage_for_secrets(postimage=f"the key is {ANTHROPIC_KEY_NO_ALNUM_RUN}\n")
    assert not result.ok
    assert result.match.pattern_name == "llm_provider_api_key"


def test_scan_detects_google_api_key_ending_in_a_hyphen() -> None:
    """A Google key's alphabet includes ``-``, so roughly one key in 64 ends
    with one. The pattern body is a fixed ``{35}`` with nothing to backtrack
    into, so closing it with ``\\b`` would demand a word character in the final
    position and silently refuse to match those keys."""
    result = scan_postimage_for_secrets(
        postimage=f"key: {GOOGLE_API_KEY_TRAILING_HYPHEN}\n"
    )
    assert not result.ok
    assert result.match.pattern_name == "google_api_key"


def test_scan_detects_github_user_to_server_token() -> None:
    """ghu_ is the user-to-server token form; it belongs to the same class as
    the other gh*_ prefixes."""
    result = scan_postimage_for_secrets(postimage=f"token: {GITHUB_USER_TO_SERVER}\n")
    assert not result.ok
    assert result.match.pattern_name == "github_token"


def test_scan_detects_aws_session_access_key() -> None:
    """ASIA is the temporary access key id issued by STS. It is still an access
    key id and leaks the same way as AKIA."""
    result = scan_postimage_for_secrets(postimage=f"aws key {AWS_SESSION_KEY}\n")
    assert not result.ok
    assert result.match.pattern_name == "aws_access_key_id"


def test_scan_llm_key_patterns_do_not_flag_ordinary_prose() -> None:
    """False-positive guard for the new classes. A knowledge base holds commit
    SHAs, digests, ids and model names; none of them may be refused as a
    secret, because the write is rejected and the caller has no way to tell the
    rejection was wrong."""
    for content in (
        "Fixed in commit 2145d6251d30054e65cc5ea95b4913a3ab62edf8 on main.",
        "sha256:ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a",
        "The model is claude-opus-5 and the local one is granite4.1:8b.",
        "Document id 370a4766-588f-4ec5-97de-ce05905f5a67 was superseded.",
        "Ask the sk- prefixed provider for a new key.",
        "The task list is in the ADR; see ADR-002 for the serving model.",
    ):
        result = scan_postimage_for_secrets(postimage=content)
        assert result.ok, f"{content!r} should not be flagged"


def test_scan_asia_prefix_does_not_flag_ordinary_capitalised_prose() -> None:
    """False-positive guard for widening the AWS class to ASIA. A knowledge
    base writes about regions, and the word starts the same way as a session
    key id."""
    for content in (
        "Rollout order is ASIA, then EMEA, then AMER.",
        "The ASIAPACIFIC bucket is replicated nightly.",
        "Tagged ASIA-PACIFIC-SOUTHEAST for the regional index.",
        "ASIA and the other three regions share one control plane.",
    ):
        result = scan_postimage_for_secrets(postimage=content)
        assert result.ok, f"{content!r} should not be flagged"


def test_scan_asia_prefix_cannot_separate_a_long_all_caps_word_from_a_key_id() -> None:
    """The known limit of the shape above, asserted rather than left implicit.

    An access key id is a prefix plus 16 characters of uppercase letters and
    digits, so a 20-character all-caps word starting with ASIA is the same
    string as far as any regex is concerned. Requiring a digit would resolve it
    and would also miss the real ids that contain none, which is the worse
    failure for a gate whose job is to refuse credentials.
    """
    result = scan_postimage_for_secrets(postimage="region ASIAPACIFICREGIONXYZ note")
    assert not result.ok
    assert result.match.pattern_name == "aws_access_key_id"


def test_scan_generic_credential_placeholder_is_not_flagged() -> None:
    """False-positive handling: an obvious placeholder value must not trip the
    generic credential-assignment pattern."""
    for placeholder in ("password=changeme", "password=<your password>",
                        "password=", 'password=""', "secret=REDACTED"):
        result = scan_postimage_for_secrets(postimage=placeholder)
        assert result.ok, f"{placeholder!r} should not be flagged"


def test_scan_generic_credential_catches_prefixed_env_style_keys() -> None:
    """Real leaks are far more often an env-style prefixed key
    (``DB_PASSWORD=``, ``API_SECRET=``) than a bare ``password=``; a plain
    ``\\bpassword`` regex would miss these since ``_`` is a word character with
    no boundary before ``PASSWORD`` in ``DB_PASSWORD``."""
    for content in ("DB_PASSWORD=Sup3rSecretValue!", "API_SECRET: Sup3rSecretValue!",
                    "MYSQL_ROOT_PASSWORD=Sup3rSecretValue!"):
        result = scan_postimage_for_secrets(postimage=content)
        assert not result.ok, f"{content!r} should be flagged"
        assert result.match.pattern_name == "generic_credential_assignment"


def test_scan_reports_approximate_line_number() -> None:
    content = "line1\nline2\nline3\n" + GITHUB_TOKEN + "\nline5\n"
    result = scan_postimage_for_secrets(postimage=content)
    assert not result.ok
    assert result.match.line == 4


def test_scan_result_never_contains_the_secret_value() -> None:
    content = f"body\n{AWS_ACCESS_KEY}\nmore\n"
    result = scan_postimage_for_secrets(postimage=content)
    assert not result.ok
    # The dataclass has exactly pattern_name + line; the raw secret string must
    # not appear anywhere in its repr.
    assert AWS_ACCESS_KEY not in repr(result)
    assert AWS_ACCESS_KEY not in repr(result.match)


def test_scan_extra_pattern_from_env_rejects() -> None:
    extra = load_extra_secret_patterns("INTERNAL-[0-9]{6}")
    assert len(extra) == 1
    result = scan_postimage_for_secrets(
        postimage="ticket ref INTERNAL-482910 in the body", extra_patterns=extra,
    )
    assert not result.ok
    assert result.match.pattern_name == "custom_1"


def test_scan_invalid_extra_pattern_is_skipped_not_raised() -> None:
    """An invalid regex in KB_SECRET_SCAN_EXTRA_PATTERNS must be logged and
    skipped, never crash the scanner."""
    extra = load_extra_secret_patterns("[unterminated(,INTERNAL-[0-9]{6}")
    # Only the valid entry survives.
    assert len(extra) == 1
    result = scan_postimage_for_secrets(
        postimage="INTERNAL-482910", extra_patterns=extra,
    )
    assert not result.ok


def test_scan_reads_extra_patterns_from_environment(monkeypatch) -> None:
    monkeypatch.setenv("KB_SECRET_SCAN_EXTRA_PATTERNS", "MYCO-SECRET-[A-Z0-9]{8}")
    result = scan_postimage_for_secrets(postimage="key is MYCO-SECRET-ABCD1234 here")
    assert not result.ok
    assert result.match.pattern_name == "custom_1"


def test_scan_no_extra_patterns_env_defaults_clean() -> None:
    result = scan_postimage_for_secrets(postimage="nothing interesting here")
    assert result.ok


# ============================================================================
# Scenario 1 + 2: auto-commit paths (propose_memory, propose_edit, bootstrap)
# ============================================================================


@pytest.mark.parametrize("pattern_name,secret", sorted(ALL_BUILTIN_SECRETS.items()))
def test_propose_memory_rejects_each_secret_pattern(
    tmp_path, monkeypatch, pattern_name, secret,
) -> None:
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_memory_fn(
        text=f"note containing {secret}", tags=[], source_session="s",
        agent_identity="claude", confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "rejected_secret_detected"
    assert resp.matching_pattern == pattern_name
    assert secret not in (resp.reason or "")
    assert pq.size() == 0
    assert pen.size() == 0
    wt = reg.get_or_create(source_session="s", agent_identity="claude")
    status = subprocess.check_output(
        ["git", "-C", wt.path, "status", "--porcelain"], text=True)
    assert status.strip() == ""


def test_propose_edit_rejects_secret_in_postimage(tmp_path, monkeypatch) -> None:
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_edit_fn(
        target_path="decisions/DEC-leak.md",
        postimage=f"---\nid: DEC-leak\ntype: decision\nstatus: accepted\n"
                  f"tier: meta\n---\ncreds: {AWS_ACCESS_KEY}\n",
        base_commit="HEAD", base_blob_sha=None, target_file_hash=None,
        reason="oops", source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "rejected_secret_detected"
    assert resp.matching_pattern == "aws_access_key_id"
    assert AWS_ACCESS_KEY not in (resp.reason or "")
    assert pq.size() == 0
    assert pen.size() == 0


def _bootstrap_pieces(tmp_path, monkeypatch):
    _set_git_env(monkeypatch)
    repo = tmp_path / "main"
    repo.mkdir()
    subprocess.run(["git", "init", "--initial-branch=main"], cwd=repo, check=True)
    (repo / "seed.md").write_text("seed\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True)
    git = GitOps(repo)
    reg = WorktreeRegistry(git=git, worktree_root=str(tmp_path / "wts"))
    pq = PushQueue(queue_root=str(tmp_path / "push-q"))
    pen = PendingQueue(pending_root=str(tmp_path / "pending"))
    rl = SlidingWindowLimiter(max_per_hour=1000)
    bl = PathBlocklist(tier_blocks=[], path_blocks=[])
    return reg, pq, pen, rl, bl


def test_bootstrap_rejects_file_with_secret(tmp_path, monkeypatch) -> None:
    reg, pq, pen, rl, bl = _bootstrap_pieces(tmp_path, monkeypatch)
    idx = MagicMock()
    idx.list_by_prefix.return_value = []
    idx.list_with_remote_url.return_value = []
    idx.id_to_path_map.return_value = {}
    files = [
        {"target_path": "projects/p/README.md",
         "postimage": "---\nid: projects-p-README\ntype: project\nstatus: active\n"
                      "tier: T3\n---\n# P\n"},
        {"target_path": "projects/p/AGENTS.md",
         "postimage": f"---\nid: projects-p-AGENTS\ntype: project\nstatus: active\n"
                      f"tier: T3\n---\nkey: {GITHUB_TOKEN}\n"},
    ]
    resp = kb_bootstrap_project_fn(
        idx=idx, workspace="p", component=None,
        workspace_remote_url=None, component_remote_url=None,
        files=files, source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
    )
    assert resp.status == "rejected_secret_detected"
    assert pq.size() == 0
    assert GITHUB_TOKEN not in " ".join(resp.rejected_paths)
    # Nothing staged in the worktree.
    wt = reg.get_or_create(source_session="s", agent_identity="claude")
    status = subprocess.check_output(
        ["git", "-C", wt.path, "status", "--porcelain"], text=True)
    assert status.strip() == ""


# ============================================================================
# Scenario 3 + 7: resolve-approve path (edited_text + operator override)
# ============================================================================


def test_resolve_approve_rejects_edited_text_with_secret(tmp_path, monkeypatch) -> None:
    """A clean pending memory whose edited_text (operator edit) INTRODUCES a
    secret is rejected at resolve time; the entry stays pending, not
    consumed."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    m = kb_propose_memory_fn(
        text="clean body", tags=[], source_session="s", agent_identity="claude",
        confidence=0.3, confidence_threshold=0.85, worktrees=reg, push_queue=pq,
        pending=pen, rate_limiter=rl, blocklist=bl, remote_addr="1.2.3.4",
    )
    assert m.status == "pending_confirmation"
    resp = kb_resolve_pending_fn(
        pending_id=m.pending_id, decision="approve",
        edited_text=f"edited body with {SLACK_TOKEN}\n",
        worktrees=reg, push_queue=pq, pending=pen,
        source_session="s", agent_identity="operator",
    )
    assert resp.status == "rejected_secret_detected"
    assert SLACK_TOKEN not in (resp.reason or "")
    assert pen.size() == 1, "the pending entry must remain (not consumed)"
    assert pq.size() == 0


def _state_files(root: str) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for name in os.listdir(root):
        path = os.path.join(root, name)
        if os.path.isfile(path):
            with open(path, "rb") as f:
                out[name] = f.read()
    return out


def test_rejected_edited_text_secret_is_never_persisted_to_state(
    tmp_path, monkeypatch,
) -> None:
    """An operator edit that the scanner rejects must never become durable
    state. The claim used to persist ``edited_text`` as the effective postimage
    before the commit helper scanned it, and the restore that followed a
    rejection kept those bytes in the live entry. The edit is now scanned
    before the claim, so a rejected edit never claims the entry and never
    reaches a file."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    m = kb_propose_memory_fn(
        text="clean body", tags=[], source_session="s", agent_identity="claude",
        confidence=0.3, confidence_threshold=0.85, worktrees=reg, push_queue=pq,
        pending=pen, rate_limiter=rl, blocklist=bl, remote_addr="1.2.3.4",
    )
    assert m.status == "pending_confirmation"
    before = _state_files(pen.root)
    claims = []
    real_claim = pen.claim_for_resolve

    def recording_claim(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        claims.append(args)
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(pen, "claim_for_resolve", recording_claim)

    resp = kb_resolve_pending_fn(
        pending_id=m.pending_id, decision="approve",
        edited_text=f"edited body with {SLACK_TOKEN}\n",
        worktrees=reg, push_queue=pq, pending=pen,
        source_session="s", agent_identity="operator",
    )

    assert resp.status == "rejected_secret_detected"
    assert claims == [], "a rejected edit must not claim the entry"
    for dirpath, _dirs, files in os.walk(pen.root):
        for name in files:
            with open(os.path.join(dirpath, name), "rb") as f:
                assert SLACK_TOKEN.encode() not in f.read(), name
    after = _state_files(pen.root)
    assert after == before, "the pending entry must be left exactly as it was"


def test_resolve_approve_operator_override_commits_flagged_content(
    tmp_path, monkeypatch,
) -> None:
    """An explicit operator override on resolve commits content the scanner
    flagged, and the audit event records that the override was used."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    audit = AuditLog(log_path=str(tmp_path / "audit.log"), hmac_key="")
    m = kb_propose_memory_fn(
        text="clean body", tags=[], source_session="s", agent_identity="claude",
        confidence=0.3, confidence_threshold=0.85, worktrees=reg, push_queue=pq,
        pending=pen, rate_limiter=rl, blocklist=bl, remote_addr="1.2.3.4",
        audit_log=audit,
    )
    resp = kb_resolve_pending_fn(
        pending_id=m.pending_id, decision="approve",
        edited_text=f"edited body with {GENERIC_CRED}\n",
        worktrees=reg, push_queue=pq, pending=pen,
        source_session="s", agent_identity="operator",
        audit_log=audit,
        override_secret_scan=True,
    )
    assert resp.status == "committed"
    assert resp.commit_sha
    assert pen.size() == 0

    events = list(audit.iter_filtered())
    committed = [e for e in events if e.get("status") == "committed"
                 and e.get("event_type") == "resolve"]
    assert len(committed) == 1
    assert committed[0].get("secret_scan_override") is True
    # The audit event must never carry the raw secret value.
    assert GENERIC_CRED.split("=")[1] not in str(committed[0])


def test_resolve_without_override_still_enforced_on_flagged_original(
    tmp_path, monkeypatch,
) -> None:
    """A pending entry whose ORIGINAL (unedited) postimage carries a secret is
    also rejected on a plain approve (no edited_text, no override)."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    m = kb_propose_memory_fn(
        text=f"body with {PRIVATE_KEY}", tags=[], source_session="s",
        agent_identity="claude", confidence=0.3, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert m.status == "pending_confirmation"
    resp = kb_resolve_pending_fn(
        pending_id=m.pending_id, decision="approve", edited_text=None,
        worktrees=reg, push_queue=pq, pending=pen,
        source_session="s", agent_identity="operator",
    )
    assert resp.status == "rejected_secret_detected"
    assert pen.size() == 1


@pytest.mark.parametrize("flag_path", [True, False], ids=["path", "postimage"])
@pytest.mark.parametrize("flag", [True, False, 1, "false", MagicMock(spec=bool)],
                         ids=["approved", "denied", "number", "string", "proxy"])
def test_writer_requires_literal_override(tmp_path, monkeypatch, flag_path, flag) -> None:
    from data_olympus.tools_write import _commit_in_worktree, _render_memory, _WriteRejected
    from data_olympus.write_gate import WriteSerializer, configure_extra_secret_patterns

    _set_git_env(monkeypatch)
    _, reg, queue, pending, _, _ = _state(tmp_path)
    configure_extra_secret_patterns(["TEST-MARKER"])
    args = dict(
        worktrees=reg, push_queue=queue, pending=pending, serializer=WriteSerializer(),
        idx=None, source_session="test", agent_identity="operator",
        target_path="inbox/TEST-MARKER.md" if flag_path else "inbox/example.md",
        postimage=_render_memory(text="example" if flag_path else "TEST-MARKER",
                                 tags=[], agent_identity="operator"),
        proposal_type="memory", subject="test memory", target_tier="project",
        confidence=0.9, operator_confirmed=True, secret_scan_override=flag,
    )
    if flag is True:
        _, state, match = _commit_in_worktree(**args)
        assert state == "queued" and queue.size() == 1
        assert match is not None and match.pattern_name == "custom_1"
    else:
        with pytest.raises(_WriteRejected) as exc:
            _commit_in_worktree(**args)
        assert exc.value.response.status == "rejected_secret_detected"
        assert queue.size() == 0


@pytest.mark.parametrize("value", [
    "false", "true", 1, 0, None, [], {}, pytest.param(MagicMock(spec=bool), id="proxy"),
])
def test_resolve_requires_boolean_override_before_claim(value) -> None:
    pending = MagicMock()
    with pytest.raises(ValueError, match="override_secret_scan must be a boolean"):
        kb_resolve_pending_fn(
            pending_id="example", decision="approve", edited_text=None,
            worktrees=MagicMock(), push_queue=MagicMock(), pending=pending,
            source_session="s", agent_identity="operator", override_secret_scan=value,
        )
    assert not pending.mock_calls


def test_propose_memory_has_no_override_parameter() -> None:
    """Scenario 7's API-shape guarantee: the auto-commit path has no override
    knob at all, so an agent cannot self-authorize past the gate."""
    import inspect
    sig = inspect.signature(kb_propose_memory_fn)
    assert "override_secret_scan" not in sig.parameters
    sig2 = inspect.signature(kb_propose_edit_fn)
    assert "override_secret_scan" not in sig2.parameters


# ============================================================================
# Scenario 4: clean content regression, every path
# ============================================================================


def test_clean_propose_memory_commits_unchanged(tmp_path, monkeypatch) -> None:
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_memory_fn(
        text="a perfectly ordinary memory", tags=["x"], source_session="s",
        agent_identity="claude", confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "committed"


def test_clean_propose_edit_commits_unchanged(tmp_path, monkeypatch) -> None:
    _set_git_env(monkeypatch)
    # This test is about secret-scan behavior, not governance; the postimage's
    # status: accepted would otherwise trip the issue #112 governed-lane
    # status clamp and demote instead of commit.
    monkeypatch.setenv("KB_GOVERNED_LANE_PROTECTION", "off")
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_edit_fn(
        target_path="decisions/DEC-clean.md",
        postimage="---\nid: DEC-clean\ntype: decision\nstatus: accepted\n"
                  "tier: meta\n---\nnothing sensitive here\n",
        base_commit="HEAD", base_blob_sha=None, target_file_hash=None,
        reason="clean", source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "committed"


def test_clean_resolve_approve_commits_unchanged(tmp_path, monkeypatch) -> None:
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    m = kb_propose_memory_fn(
        text="clean", tags=[], source_session="s", agent_identity="claude",
        confidence=0.3, confidence_threshold=0.85, worktrees=reg, push_queue=pq,
        pending=pen, rate_limiter=rl, blocklist=bl, remote_addr="1.2.3.4",
    )
    resp = kb_resolve_pending_fn(
        pending_id=m.pending_id, decision="approve", edited_text="edited clean\n",
        worktrees=reg, push_queue=pq, pending=pen,
        source_session="s", agent_identity="operator",
    )
    assert resp.status == "committed"


def test_clean_bootstrap_commits_unchanged(tmp_path, monkeypatch) -> None:
    # This test is about secret-scan behavior, not governance; the bootstrap
    # files' status: active would otherwise trip the issue #112 governed-lane
    # status clamp and demote instead of commit.
    monkeypatch.setenv("KB_GOVERNED_LANE_PROTECTION", "off")
    reg, pq, pen, rl, bl = _bootstrap_pieces(tmp_path, monkeypatch)
    idx = MagicMock()
    idx.list_by_prefix.return_value = []
    idx.list_with_remote_url.return_value = []
    idx.id_to_path_map.return_value = {}
    files = [
        {"target_path": "projects/p/README.md",
         "postimage": "---\nid: projects-p-README\ntype: project\nstatus: active\n"
                      "tier: T3\n---\n# P\n"},
        {"target_path": "projects/p/AGENTS.md",
         "postimage": "---\nid: projects-p-AGENTS\ntype: project\nstatus: active\n"
                      "tier: T3\n---\n# rules\n"},
    ]
    resp = kb_bootstrap_project_fn(
        idx=idx, workspace="p", component=None,
        workspace_remote_url=None, component_remote_url=None,
        files=files, source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
    )
    assert resp.status == "committed"


# ============================================================================
# Scenario 6: redaction completeness on the rejection response + audit event
# ============================================================================


def test_rejection_audit_event_carries_pattern_and_line_not_value(
    tmp_path, monkeypatch,
) -> None:
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    audit = AuditLog(log_path=str(tmp_path / "audit.log"), hmac_key="")
    resp = kb_propose_memory_fn(
        text=f"line1\nline2\n{AWS_ACCESS_KEY}\n", tags=[], source_session="s",
        agent_identity="claude", confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4", audit_log=audit,
    )
    assert resp.status == "rejected_secret_detected"
    assert AWS_ACCESS_KEY not in (resp.reason or "")
    assert AWS_ACCESS_KEY not in (resp.matching_pattern or "")

    events = list(audit.iter_filtered())
    rejected = [e for e in events if e.get("status") == "rejected_secret_detected"]
    assert len(rejected) == 1
    ev = rejected[0]
    assert ev.get("matching_pattern") == "aws_access_key_id"
    assert AWS_ACCESS_KEY not in str(ev)
    # Some approximate line locator is present in the reason text.
    assert ev.get("reason")
    assert "line" in ev["reason"].lower()


def test_pending_meta_never_contains_secret_value(tmp_path, monkeypatch) -> None:
    """A HIGH-confidence proposal containing a secret is rejected outright: no
    pending entry (and thus no pending meta) is ever created carrying it."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_memory_fn(
        text=f"body {GITHUB_TOKEN}", tags=[], source_session="s",
        agent_identity="claude", confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "rejected_secret_detected"
    assert pen.list() == []


# ============================================================================
# Codex round-1 blockers: gate ordering + low-confidence redaction + ReDoS
# ============================================================================


def test_secret_in_invalid_enum_value_is_redacted_not_leaked(tmp_path, monkeypatch) -> None:
    """A postimage that is BOTH malformed (invalid enum value) AND carries a
    credential-shaped value in that same field must be rejected as the
    redacted ``rejected_secret_detected``, never as ``rejected_invalid_document``
    (which echoes the offending value verbatim and would leak it)."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_edit_fn(
        target_path="decisions/DEC-leak2.md",
        postimage=f"---\nid: DEC-leak2\ntype: decision\nstatus: {AWS_ACCESS_KEY}\n"
                  f"tier: meta\n---\nbody\n",
        base_commit="HEAD", base_blob_sha=None, target_file_hash=None,
        reason="oops", source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "rejected_secret_detected"
    assert resp.matching_pattern == "aws_access_key_id"
    assert AWS_ACCESS_KEY not in (resp.reason or "")


def test_low_confidence_memory_with_secret_redacts_response_and_flags_pending(
    tmp_path, monkeypatch,
) -> None:
    """A low-confidence memory proposal containing a secret still enters
    pending (so the operator retains the override workflow at resolve time),
    but the propose RESPONSE must never echo the raw text, only the pattern
    name; `kb pending` must surface the warning."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_memory_fn(
        text=f"note with {SLACK_TOKEN}", tags=[], source_session="s",
        agent_identity="claude", confidence=0.3, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "pending_confirmation"
    assert resp.proposal_text is None, "flagged text must not be echoed back"
    assert resp.matching_pattern == "slack_token"
    assert SLACK_TOKEN not in str(resp)
    listing = kb_list_pending_fn(pending=pen)
    assert len(listing.pending) == 1
    entry = listing.pending[0]
    assert entry.secret_scan_flagged is True
    assert entry.matching_pattern == "slack_token"
    assert SLACK_TOKEN not in str(listing)


def test_low_confidence_edit_with_secret_redacts_response_and_flags_pending(
    tmp_path, monkeypatch,
) -> None:
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_edit_fn(
        target_path="decisions/DEC-lowconf.md",
        postimage=f"---\nid: DEC-lowconf\ntype: decision\nstatus: accepted\n"
                  f"tier: meta\n---\ncreds: {AWS_ACCESS_KEY}\n",
        base_commit="HEAD", base_blob_sha=None, target_file_hash=None,
        reason="low-conf", source_session="s", agent_identity="claude",
        confidence=0.3, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "pending_confirmation"
    assert resp.proposal_text is None
    assert resp.matching_pattern == "aws_access_key_id"
    assert AWS_ACCESS_KEY not in str(resp)
    listing = kb_list_pending_fn(pending=pen)
    assert listing.pending[0].secret_scan_flagged is True
    assert AWS_ACCESS_KEY not in str(listing)


def test_low_confidence_clean_memory_still_echoes_proposal_text(
    tmp_path, monkeypatch,
) -> None:
    """Regression: unflagged low-confidence proposals keep the existing
    behavior (raw proposal_text returned for operator review/edit)."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_memory_fn(
        text="perfectly ordinary note", tags=[], source_session="s",
        agent_identity="claude", confidence=0.3, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "pending_confirmation"
    assert resp.proposal_text == "perfectly ordinary note"
    assert resp.matching_pattern is None
    listing = kb_list_pending_fn(pending=pen)
    assert listing.pending[0].secret_scan_flagged is False


def test_low_confidence_bootstrap_with_secret_flags_pending_entries(
    tmp_path, monkeypatch,
) -> None:
    """A low-confidence bootstrap bundle with a flagged file still enqueues
    (all-or-nothing, per the existing bundle contract), tags the flagged
    entry, and mentions the flag in operator_prompt without leaking the value."""
    reg, pq, pen, rl, bl = _bootstrap_pieces(tmp_path, monkeypatch)
    idx = MagicMock()
    idx.list_by_prefix.return_value = []
    idx.list_with_remote_url.return_value = []
    idx.id_to_path_map.return_value = {}
    files = [
        {"target_path": "projects/p/README.md",
         "postimage": "---\nid: projects-p-README\ntype: project\nstatus: active\n"
                      "tier: T3\n---\n# P\n"},
        {"target_path": "projects/p/AGENTS.md",
         "postimage": f"---\nid: projects-p-AGENTS\ntype: project\nstatus: active\n"
                      f"tier: T3\n---\nkey: {GITHUB_TOKEN}\n"},
    ]
    resp = kb_bootstrap_project_fn(
        idx=idx, workspace="p", component=None,
        workspace_remote_url=None, component_remote_url=None,
        files=files, source_session="s", agent_identity="claude",
        confidence=0.3, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
    )
    assert resp.status == "pending_confirmation"
    assert GITHUB_TOKEN not in str(resp)
    assert "FLAGGED" in (resp.operator_prompt or "")
    listing = kb_list_pending_fn(pending=pen)
    assert len(listing.pending) == 2
    flagged = [e for e in listing.pending if e.secret_scan_flagged]
    assert len(flagged) == 1
    assert flagged[0].matching_pattern == "github_token"
    assert GITHUB_TOKEN not in str(listing)


def test_extra_pattern_redos_shape_is_skipped() -> None:
    """A nested-quantifier ReDoS shape (the classic catastrophic-backtracking
    pattern) is logged and skipped, same as an invalid regex, since it runs
    against every postimage on the single-writer critical path."""
    extra = load_extra_secret_patterns("(a+)+,INTERNAL-[0-9]{6}")
    # Only the safe entry survives; the ReDoS-shaped one is dropped.
    assert len(extra) == 1
    result = scan_postimage_for_secrets(
        postimage="ref INTERNAL-482910 here", extra_patterns=extra,
    )
    assert not result.ok
    assert result.match.pattern_name == "custom_1"


def test_extra_pattern_redos_variants_all_skipped() -> None:
    for bad in ("(a+)+", "(a*)*", "([a-z]+)*", "(\\d*)+"):
        extra = load_extra_secret_patterns(bad)
        assert extra == [], f"{bad!r} should have been skipped as ReDoS-prone"


# ============================================================================
# Codex round-3 blockers: metadata redaction, target_path bypass, regex timeout
# ============================================================================


def test_extra_pattern_timeout_bounds_catastrophic_backtracking() -> None:
    """A catastrophic pattern the load-time heuristic cannot recognize
    (overlapping alternation: ``(a|aa)+x``) must not hang the scan: it is
    executed through the ``regex`` engine with a hard timeout and skipped."""
    import time
    extra = load_extra_secret_patterns("(a|aa)+x")
    assert len(extra) == 1, "overlapping alternation passes the load heuristic"
    adversarial = "a" * 64 + "b"  # exponential blowup in a backtracking engine
    t0 = time.monotonic()
    result = scan_postimage_for_secrets(postimage=adversarial, extra_patterns=extra)
    elapsed = time.monotonic() - t0
    assert result.ok, "timed-out pattern is skipped, not treated as a match"
    assert elapsed < 5.0, f"scan must be bounded by the timeout, took {elapsed:.1f}s"


def test_edit_secret_shaped_target_path_is_rejected_and_redacted(
    tmp_path, monkeypatch,
) -> None:
    """A credential-shaped FILENAME on propose_edit is rejected even with a
    clean postimage, and the path itself is never echoed in the response or
    the audit event (it would otherwise land in responses, commit subjects,
    and the git tree)."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    audit = AuditLog(log_path=str(tmp_path / "audit.log"), hmac_key="")
    evil_path = f"decisions/{AWS_ACCESS_KEY}.md"
    resp = kb_propose_edit_fn(
        target_path=evil_path,
        postimage="---\nid: DEC-x\ntype: decision\nstatus: accepted\n"
                  "tier: meta\n---\nperfectly clean body\n",
        base_commit="HEAD", base_blob_sha=None, target_file_hash=None,
        reason="clean reason", source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4", audit_log=audit,
    )
    assert resp.status == "rejected_secret_detected"
    assert resp.matching_pattern == "aws_access_key_id"
    assert AWS_ACCESS_KEY not in str(resp)
    assert pq.size() == 0
    assert pen.size() == 0
    events = list(audit.iter_filtered())
    assert len(events) == 1
    assert AWS_ACCESS_KEY not in str(events[0])
    assert events[0].get("matching_pattern") == "aws_access_key_id"


def test_bootstrap_secret_shaped_target_path_is_rejected_and_redacted(
    tmp_path, monkeypatch,
) -> None:
    reg, pq, pen, rl, bl = _bootstrap_pieces(tmp_path, monkeypatch)
    idx = MagicMock()
    idx.list_by_prefix.return_value = []
    idx.list_with_remote_url.return_value = []
    idx.id_to_path_map.return_value = {}
    files = [
        {"target_path": f"projects/p/{GITHUB_TOKEN}.md",
         "postimage": "---\nid: projects-p-x\ntype: project\nstatus: active\n"
                      "tier: T3\n---\nclean\n"},
    ]
    resp = kb_bootstrap_project_fn(
        idx=idx, workspace="p", component=None,
        workspace_remote_url=None, component_remote_url=None,
        files=files, source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
    )
    assert resp.status == "rejected_secret_detected"
    assert GITHUB_TOKEN not in str(resp)
    assert pq.size() == 0
    assert pen.size() == 0


def test_edit_reason_with_secret_is_redacted_everywhere(tmp_path, monkeypatch) -> None:
    """A secret in the advisory ``reason`` field must never reach the audit
    log or push metadata; the write itself proceeds (reason is metadata, not
    committed content) with the reason replaced by a redacted note."""
    _set_git_env(monkeypatch)
    # This test is about reason redaction, not governance; the postimage's
    # status: accepted would otherwise trip the issue #112 governed-lane
    # status clamp and demote instead of commit.
    monkeypatch.setenv("KB_GOVERNED_LANE_PROTECTION", "off")
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    audit = AuditLog(log_path=str(tmp_path / "audit.log"), hmac_key="")
    resp = kb_propose_edit_fn(
        target_path="decisions/DEC-reason.md",
        postimage="---\nid: DEC-reason\ntype: decision\nstatus: accepted\n"
                  "tier: meta\n---\nclean body\n",
        base_commit="HEAD", base_blob_sha=None, target_file_hash=None,
        reason=f"rotating creds, old one was {SLACK_TOKEN}",
        source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4", audit_log=audit,
    )
    assert resp.status == "committed"
    for ev in audit.iter_filtered():
        assert SLACK_TOKEN not in str(ev)
    # The push-queue entry's meta must not carry the raw reason either.
    import pathlib
    for p in pathlib.Path(str(tmp_path / "push-q")).rglob("*"):
        if p.is_file():
            assert SLACK_TOKEN not in p.read_text(errors="ignore")


def test_edit_reason_with_secret_low_conf_pending_meta_redacted(
    tmp_path, monkeypatch,
) -> None:
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_edit_fn(
        target_path="decisions/DEC-reason2.md",
        postimage="---\nid: DEC-reason2\ntype: decision\nstatus: accepted\n"
                  "tier: meta\n---\nclean body\n",
        base_commit="HEAD", base_blob_sha=None, target_file_hash=None,
        reason=f"context: {GENERIC_CRED}",
        source_session="s", agent_identity="claude",
        confidence=0.3, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "pending_confirmation"
    entry = pen.get(resp.pending_id)
    assert GENERIC_CRED.split("=", 1)[1] not in str(entry["meta"])


def test_memory_tag_with_secret_is_redacted_in_pending_meta(
    tmp_path, monkeypatch,
) -> None:
    """A tag that itself matches a secret pattern is stored redacted in the
    pending entry's meta (the postimage is the single reviewed artifact and
    unavoidably carries the flagged content; meta is treated as loggable)."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    resp = kb_propose_memory_fn(
        text="clean body", tags=[f"token-{GITHUB_TOKEN}", "normal-tag"],
        source_session="s", agent_identity="claude",
        confidence=0.3, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
        remote_addr="1.2.3.4",
    )
    assert resp.status == "pending_confirmation"
    entry = pen.get(resp.pending_id)
    assert GITHUB_TOKEN not in str(entry["meta"])
    assert "normal-tag" in entry["meta"]["tags"]


def test_resolve_of_legacy_pending_entry_with_secret_path_rejected(
    tmp_path, monkeypatch,
) -> None:
    """Defense in depth: a pending entry whose target_path carries a
    credential-shaped value (e.g. created before this gate existed) is
    rejected at resolve-commit time, without echoing the path in the response
    OR in the emitted audit event (audit_base is populated with the resolved
    path before the commit helper rejects, so it must be redacted there)."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    audit = AuditLog(log_path=str(tmp_path / "audit.log"), hmac_key="")
    # Enqueue a poisoned entry directly (bypassing the propose gate, as a
    # legacy entry would have).
    pid = pen.enqueue(
        proposal_type="edit",
        target_path=f"decisions/{AWS_ACCESS_KEY}.md",
        postimage="---\nid: legacy\ntype: decision\nstatus: accepted\n"
                  "tier: meta\n---\nclean\n",
        base_commit="HEAD", base_blob_sha=None, target_file_hash=None,
        meta={"agent_identity": "claude", "source_session": "s",
              "confidence": 0.3},
    )
    resp = kb_resolve_pending_fn(
        pending_id=pid, decision="approve", edited_text=None,
        worktrees=reg, push_queue=pq, pending=pen,
        source_session="s", agent_identity="operator",
        audit_log=audit,
    )
    assert resp.status == "rejected_secret_detected"
    assert AWS_ACCESS_KEY not in str(resp)
    assert pen.size() == 1  # entry restored, not consumed
    events = list(audit.iter_filtered())
    assert len(events) >= 1
    for ev in events:
        assert AWS_ACCESS_KEY not in str(ev), "audit event must not carry the raw path"


# --- Delimiters that are word characters --------------------------------------
# A leading \b cannot fire between "_" and a letter, because both are word
# characters. Markdown emphasis around a key therefore hid it from the scanner
# entirely. The same shape appears in YAML flow keys, __dunder__ names, and any
# prose that underscores a value for emphasis.


def _scan(text: str):
    from data_olympus.write_gate import scan_postimage_for_secrets

    return scan_postimage_for_secrets(postimage=text).match is not None


def test_llm_key_is_detected_inside_markdown_emphasis() -> None:
    key = "sk-ant-api03-" + "A" * 40
    assert _scan(f"_{key}_"), "underscore-delimited key must not hide from the scanner"


def test_google_key_is_detected_inside_markdown_emphasis() -> None:
    key = "AIza" + "B" * 35
    assert _scan(f"_{key}_")


def test_underscore_delimited_key_is_found_for_every_llm_provider() -> None:
    """Every alternative, not just the one that happened to be tested."""
    keys = [
        "sk-ant-api03-" + "A" * 40,
        "sk-proj-" + "A" * 40,
        "sk-svcacct-" + "A" * 40,
        "sk-or-v1-" + "a1" * 32,
        "hf_" + "a1" * 17,
        "gsk_" + "a1" * 26,
        "xai-" + "a1" * 40,
        "sk-" + "a1" * 24,
    ]
    missed = [k for k in keys if not _scan(f"_{k}_")]
    assert missed == [], f"hidden by underscore delimiters: {missed}"


def test_llm_key_is_not_matched_mid_token() -> None:
    """Excluding only alphanumerics on the left must still refuse a longer token."""
    key = "sk-ant-api03-" + "A" * 40
    assert not _scan(f"x{key}")


def test_xai_key_body_may_contain_underscores() -> None:
    """xAI keys draw from an alphabet that includes "_".

    Excluding it missed such a key completely: the trailing boundary cannot fire
    before "_", so even a long alphanumeric run ahead of it did not match.
    """
    assert _scan("xai-" + "a" * 20 + "_" + "b" * 20)


def test_overridden_edit_is_committed_but_never_kept_in_a_claim(tmp_path, monkeypatch) -> None:
    """Under the explicit override the flagged edit is committed, as before. No
    claim write carries it at any point."""
    _set_git_env(monkeypatch)
    git, reg, pq, pen, rl, bl = _state(tmp_path)
    m = kb_propose_memory_fn(
        text="clean body", tags=[], source_session="s", agent_identity="claude",
        confidence=0.3, confidence_threshold=0.85, worktrees=reg, push_queue=pq,
        pending=pen, rate_limiter=rl, blocklist=bl, remote_addr="1.2.3.4",
    )
    edited = f"edited body with {GENERIC_CRED}\n"
    seen_claims: list[bytes] = []
    real_write = pending_module.atomic_write_json

    def recording_write(path, payload):  # noqa: ANN001, ANN202
        if str(path).endswith(".claimed"):
            seen_claims.append(json.dumps(payload).encode("utf-8"))
        return real_write(path, payload)

    monkeypatch.setattr(pending_module, "atomic_write_json", recording_write)

    resp = kb_resolve_pending_fn(
        pending_id=m.pending_id, decision="approve", edited_text=edited,
        worktrees=reg, push_queue=pq, pending=pen,
        source_session="s", agent_identity="operator", override_secret_scan=True,
    )

    assert resp.status == "committed"
    assert seen_claims, "the claim must have been written at least once"
    secret = GENERIC_CRED.split("=")[1].encode("utf-8")
    assert all(secret not in raw for raw in seen_claims)


def _bootstrap_idx() -> MagicMock:
    idx = MagicMock()
    idx.list_by_prefix.return_value = []
    idx.list_with_remote_url.return_value = []
    idx.id_to_path_map.return_value = {}
    return idx


def test_bootstrap_missing_supersession_target_returns_a_reason(tmp_path, monkeypatch) -> None:
    """#259: a bundle whose file supersedes a missing id is refused, and the
    response now says why instead of only naming the path. Draft documents
    keep governed-lane demotion out of the way so the atomic commit path runs."""
    reg, pq, pen, rl, bl = _bootstrap_pieces(tmp_path, monkeypatch)
    files = [
        {"target_path": "projects/p/README.md",
         "postimage": "---\nid: projects-p-README\ntype: project\nstatus: draft\n"
                      "tier: T3\n---\n# P\n"},
        {"target_path": "projects/p/AGENTS.md",
         "postimage": "---\nid: projects-p-AGENTS\ntype: project\nstatus: draft\n"
                      "tier: T3\nsupersedes: projects-p-GHOST\n---\n# A\n"},
    ]
    resp = kb_bootstrap_project_fn(
        idx=_bootstrap_idx(), workspace="p", component=None,
        workspace_remote_url=None, component_remote_url=None,
        files=files, source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
    )
    assert resp.status == "rejected_invalid_document"
    assert resp.rejected_paths == ["projects/p/AGENTS.md"]
    assert "unresolved_supersedes_target" in (resp.reason or "")
    assert pq.size() == 0


def test_bootstrap_duplicate_credential_shaped_ids_never_leak(tmp_path, monkeypatch) -> None:
    """Two bundle files sharing a credential-shaped id: the whole-bundle secret
    scan refuses the bundle before the duplicate-id diagnostic can echo it."""
    reg, pq, pen, rl, bl = _bootstrap_pieces(tmp_path, monkeypatch)
    files = [
        {"target_path": "projects/p/README.md",
         "postimage": f"---\nid: {GITHUB_TOKEN}\ntype: project\nstatus: active\n"
                      "tier: T3\n---\n# P\n"},
        {"target_path": "projects/p/AGENTS.md",
         "postimage": f"---\nid: {GITHUB_TOKEN}\ntype: project\nstatus: active\n"
                      "tier: T3\n---\n# A\n"},
    ]
    resp = kb_bootstrap_project_fn(
        idx=_bootstrap_idx(), workspace="p", component=None,
        workspace_remote_url=None, component_remote_url=None,
        files=files, source_session="s", agent_identity="claude",
        confidence=0.95, confidence_threshold=0.85,
        worktrees=reg, push_queue=pq, pending=pen, rate_limiter=rl, blocklist=bl,
    )
    assert resp.status == "rejected_secret_detected"
    assert GITHUB_TOKEN not in (resp.reason or "")
    assert GITHUB_TOKEN not in " ".join(resp.rejected_paths)
    assert resp.model_dump_json().find(GITHUB_TOKEN) == -1
