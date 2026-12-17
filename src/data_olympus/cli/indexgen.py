"""Regenerate index.md files for progressive disclosure."""

from __future__ import annotations

from pathlib import Path

from data_olympus.format import Document
from data_olympus.format.validate import (
    IN_FORCE_STATUSES,
    is_expired,
    is_in_force,
    is_inbox_path,
    normalize_validity_date,
    today_iso,
)
from data_olympus.format.validate import (
    RESERVED as _RESERVED,
)

_SKIP = {".git", "__pycache__", ".venv", ".pytest_cache", ".ruff_cache", "node_modules"}

# Virtual status autofill (issue #147 / KNA-69), mirrored from the indexer: a
# legacy concept doc missing `status` is SERVED as `active`, so the index
# listing must treat it as in force too, or a pre-0.4.0 corpus would have every
# legacy doc demoted into the not-in-force section. Same value as
# `data_olympus.index.DEFAULT_AUTOFILL_STATUS` (that module is a heavier import
# than this CLI-path module should carry).
_AUTOFILL_STATUS = "active"


def _dirs_with_markdown(root: Path) -> list[Path]:
    dirs: set[Path] = set()
    for md in root.rglob("*.md"):
        # Match skip-dirs only among components INSIDE the bundle. Matching
        # the absolute path would silently skip the whole bundle whenever an
        # ancestor directory happens to be named like a skip-dir (e.g. a
        # bundle scaffolded under a `.venv/` or `node_modules/` parent),
        # regenerating zero indexes. Same discipline as
        # `discover_bundle_files` in format/lint.py.
        if any(part in _SKIP for part in md.relative_to(root).parts):
            continue
        if md.name in _RESERVED:
            continue
        dirs.add(md.parent)
    return sorted(dirs)


def _entry(doc_path: Path, root: Path, today: str) -> tuple[str, str, str, str | None]:
    """Return (title, relative_url, description, out_of_force_reason).

    `out_of_force_reason` is None when the document is in force under the
    single-sourced predicate (issue #566), else a short human-readable cue
    naming WHY it is not: its status, an expired/upcoming validity window, or
    the memory-inbox floor. The status is casefolded before the predicate check
    (as lint and the search scorer already do) so a legacy `Active` doc is not
    wrongly demoted, and a malformed validity date fails open (treated as
    absent), matching the indexer's and lint's semantics.
    """
    doc = Document.load(doc_path)
    title = doc.frontmatter.get("title") or doc_path.stem
    desc = doc.frontmatter.get("description") or ""

    raw_status = doc.frontmatter.get("status")
    status = str(raw_status).casefold() if raw_status else _AUTOFILL_STATUS
    validity = doc.frontmatter.get("validity")
    valid_from = valid_until = ""
    if isinstance(validity, dict):
        valid_from, _ = normalize_validity_date(validity.get("valid_from"))
        valid_until, _ = normalize_validity_date(validity.get("valid_until"))
    is_inbox = is_inbox_path(str(doc_path.relative_to(root)))

    if is_in_force(status, valid_from or None, valid_until or None, today, is_inbox=is_inbox):
        return str(title), doc_path.name, str(desc), None
    if is_inbox:
        reason = "memory inbox"
    elif status not in IN_FORCE_STATUSES:
        reason = f"status {status}"
    elif is_expired(valid_until, today):
        reason = f"expired (valid_until {valid_until})"
    else:
        reason = f"upcoming (valid_from {valid_from})"
    return str(title), doc_path.name, str(desc), reason


def regenerate_indexes(root: Path, *, today: str | None = None) -> list[Path]:
    """Write an index.md into every directory that holds concept docs.

    Documents that are not in force under the single-sourced `is_in_force`
    predicate (issue #566) are still listed, so the index keeps working as a
    history browser, but under a separate `Not in force` heading after the
    current ones, each annotated with the reason it left force. `today` (ISO
    YYYY-MM-DD) drives the split; like every other wall-clock-relative
    comparison in the package it is an explicit parameter so tests never depend
    on the clock, defaulting to `today_iso()`. Returns the list of index.md
    paths written.
    """
    root = Path(root)
    today = today if today is not None else today_iso()
    written: list[Path] = []
    for d in _dirs_with_markdown(root):
        concepts = sorted(p for p in d.glob("*.md") if p.name not in _RESERVED)
        subdirs = sorted(
            sub
            for sub in d.iterdir()
            if sub.is_dir() and sub.name not in _SKIP and any(sub.rglob("*.md"))
        )
        current: list[str] = []
        retired: list[str] = []
        for c in concepts:
            title, url, desc, reason = _entry(c, root, today)
            suffix = f" - {desc}" if desc else ""
            if reason is None:
                current.append(f"* [{title}]({url}){suffix}")
            else:
                retired.append(f"* [{title}]({url}) (not in force: {reason}){suffix}")
        lines: list[str] = [f"# {d.name or root.name}", ""]
        if current:
            lines.append("# Concepts")
            lines.extend(current)
            lines.append("")
        if retired:
            lines.append("# Not in force")
            lines.extend(retired)
            lines.append("")
        if subdirs:
            lines.append("# Subdirectories")
            for sub in subdirs:
                lines.append(f"* [{sub.name}/]({sub.name}/)")
            lines.append("")
        idx_path = d / "index.md"
        idx_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        written.append(idx_path)
    return written
