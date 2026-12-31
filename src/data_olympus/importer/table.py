"""Extract only top-level symptom tables, using Markdown's own block boundaries."""

from __future__ import annotations

import hashlib
import re

from markdown_it import MarkdownIt
from markdown_it.rules_block.table import escapedSplit

from .model import DraftDoc, ImportError_
from .stamp import build_frontmatter, first_sentence, sanitize_id_prefix, tags_from_text


def _cells(line: str) -> list[str]:
    parts = escapedSplit(line.strip())
    if not parts[0]:
        parts.pop(0)
    if parts and not parts[-1]:
        parts.pop()
    return [cell.strip() for cell in parts]


def table_drafts(text: str, *, tier: str, category: str | None, id_prefix: str) -> list[DraftDoc]:
    """Keep row order for the report, but never use it for identity or paths."""
    parser = MarkdownIt("commonmark").enable("table")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    prefix = sanitize_id_prefix(id_prefix)
    seen: dict[str, int] = {}
    drafts: list[DraftDoc] = []
    for token in parser.parse(text):
        if token.type != "table_open" or token.level or token.map is None:
            continue
        start, end = token.map
        if [c.casefold() for c in _cells(lines[start])] != ["symptom", "solution"]:
            continue
        if end <= start + 2:
            raise ImportError_(f"empty symptom table at line {start + 1}")
        for i in range(start + 2, end):
            row = lines[i]
            cells = _cells(row)
            # GFM pads short rows and discards surplus cells. Refuse either.
            if len(cells) != 2 or not all(cells) or not row.isprintable():
                raise ImportError_(f"expected two non-empty printable cells at line {i + 1}")
            symptom, solution = cells
            links = [
                child.attrGet("href")
                for child in (parser.parseInline(solution)[0].children or [])
                if child.type == "link_open"
            ]
            href = links[0] if len(links) == 1 else None
            if (
                not isinstance(href, str)
                or not re.fullmatch(r"#[A-Za-z0-9][A-Za-z0-9_-]{0,127}", href)
                or f"]({href})" not in solution
            ):
                raise ImportError_(f"expected one inline local anchor in solution at line {i + 1}")
            anchor = href[1:].lower()
            key = hashlib.sha256(anchor.encode()).hexdigest()[:20]
            if key in seen:
                raise ImportError_(f"duplicate anchor or id at lines {seen[key]} and {i + 1}")
            seen[key] = i + 1
            doc_id = f"{prefix}-{key.upper()}"
            fm = build_frontmatter(
                doc_id=doc_id,
                doc_type="standard",
                status="draft",
                tier=tier,
                title=symptom,
                description=first_sentence(solution) or symptom,
                category=category,
                tags=tags_from_text(row, fallback="symptom"),
            )
            drafts.append(
                DraftDoc(
                    filename=f"symptom-{key}.md",
                    frontmatter=fm,
                    body=row,
                    inferences=[f"{doc_id}: solution anchor {href} at line {i + 1}"],
                )
            )
    if not drafts:
        raise ImportError_("no top-level Symptom | Solution table found")
    return drafts
