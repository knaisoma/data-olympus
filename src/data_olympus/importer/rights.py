"""Offline, operator-declared evidence for one local import, before draft creation."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from data_olympus import __version__

from .model import ImportError_

if TYPE_CHECKING:
    from pathlib import Path

_POLICY_LIMIT = 1024 * 1024
_INPUT_LIMIT = 64 * 1024 * 1024


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    evidence_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
    declared_source: str = Field(pattern=r"\S")
    declared_owner: str = Field(pattern=r"\S")
    decision: Literal["allow", "review", "deny"]


class _Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1, le=1)
    purpose: Literal["import"]
    kind: str
    entries: list[_Entry]


class SourceHold(ImportError_):
    """The policy parsed, but one or more files lack an explicit allow."""

    def __init__(self, receipt: dict[str, Any]) -> None:
        super().__init__("source policy held this import. No drafts written.")
        self.receipt = receipt


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _snapshot(path: Path, limit: int) -> bytes:
    """Open each component without following links. Never wait for a FIFO writer."""
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise ImportError_("protected import requires no-follow directory handles")
    absolute = path.absolute()
    if ".." in absolute.parts:
        raise ImportError_("use a source and policy path without parent traversal")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(absolute.anchor, flags | os.O_DIRECTORY)
    try:
        for component in absolute.parts[1:-1]:
            child = os.open(component, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(absolute.name, flags | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ImportError_("source policy and selected inputs must be regular files")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ImportError_("protected import exceeds the policy or input size limit")
    return data


def _load_policy(path: Path, kind: str) -> tuple[dict[str, _Entry], str]:
    try:
        raw = _snapshot(path, _POLICY_LIMIT)
        policy = _Policy.model_validate(
            json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
        )
    except (OSError, ValueError, RecursionError):
        # Validation errors include raw input, which can contain private declarations.
        raise ImportError_("cannot read a valid version 1 source policy") from None
    if policy.kind != kind:
        raise ImportError_("source policy does not cover this import kind")
    entries = policy.entries
    if any(
        len({getattr(e, key) for e in entries}) != len(entries)
        for key in ("path", "sha256", "evidence_id")
    ):
        raise ImportError_("duplicate path, digest or evidence id in source policy")
    return {e.path: e for e in entries}, hashlib.sha256(raw).hexdigest()


def check_sources(
    policy: Path, source: Path, files: list[Path], kind: str
) -> tuple[dict[Path, str], dict[str, Any]]:
    """Bind the parser inputs to the exact bytes covered by the returned receipt."""
    if policy.resolve().is_relative_to(source.resolve()):
        raise ImportError_("keep the trusted policy outside the source")
    entries, policy_hash = _load_policy(policy, kind)
    decisions: list[dict[str, str | None]] = []
    receipt = {
        "basis": "operator_declared",
        "policy_sha256": policy_hash,
        "purpose": "import",
        "kind": kind,
        "checked_at": datetime.now(UTC).isoformat(),
        "tool_version": __version__,
        "files": decisions,
    }
    texts: dict[Path, str] = {}
    remaining = _INPUT_LIMIT
    for path in files:
        name = path.name if path == source else path.relative_to(source).as_posix()
        try:
            raw = _snapshot(path, remaining)
            remaining -= len(raw)
            digest = hashlib.sha256(raw).hexdigest()
            entry = entries.get(name)
            if entry is not None and entry.sha256 != digest:
                entry = None
            decision = entry.decision if entry else "unknown"
            decisions.append(
                {
                    "path": name,
                    "sha256": digest,
                    "evidence_id": entry.evidence_id if entry else None,
                    "decision": decision,
                }
            )
            if decision == "allow":
                # Preserve the importer's universal-newline semantics after hashing.
                texts[path] = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, ValueError):
            raise ImportError_("cannot read regular UTF-8 input without symlinks") from None
    if any(item["decision"] != "allow" for item in decisions):
        raise SourceHold(receipt)
    return texts, receipt
