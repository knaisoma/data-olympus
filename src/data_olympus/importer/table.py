"""Extract only top-level symptom tables, using Markdown's own block boundaries."""

from __future__ import annotations

import hashlib
import re
import unicodedata

from markdown_it import MarkdownIt
from markdown_it.rules_block.table import escapedSplit

from .model import DraftDoc, ImportError_, TableReport
from .stamp import build_frontmatter, first_sentence, sanitize_id_prefix, tags_from_text


def _cells(line: str) -> list[str]:
    parts = escapedSplit(line.strip())
    if not parts[0]:
        parts.pop(0)
    if parts and not parts[-1]:
        parts.pop()
    return [cell.strip() for cell in parts]


class TableError(ImportError_):
    def __init__(self, message: str, report: TableReport):
        super().__init__(message)
        self.report = report


def _normalized(cells: list[str] | tuple[str, str]) -> tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", cell.casefold()) for cell in cells)


def table_drafts(
    text: str, *, tier: str, category: str | None, id_prefix: str, headers: list[str] | None,
) -> tuple[list[DraftDoc], TableReport]:
    """Keep row order for the report, but never use it for identity or paths."""
    parser = MarkdownIt("commonmark").enable("table")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    prefix = sanitize_id_prefix(id_prefix)
    report = TableReport([("Symptom", "Solution")])
    active = {_normalized(pair) for pair in report.headers}
    for header in headers or []:
        cells = [cell.strip() for cell in header.split("|")]
        if len(cells) != 2 or not all(cells) or not header.isprintable():
            raise ImportError_("--symptom-table-header requires two non-empty cells (A | B)")
        if _normalized(cells) not in active:
            report.headers.append((cells[0], cells[1]))
            active.add(_normalized(cells))
    seen: dict[str, list[int]] = {}
    anchors: dict[str, str] = {}
    drafts: list[DraftDoc] = []
    for token in parser.parse(text):
        if token.type != "table_open" or token.level or token.map is None:
            continue
        start, end = token.map
        if _normalized(_cells(lines[start])) not in active:
            report.ignored.append(start + 1)
            continue
        report.matched += 1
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
            if anchors.setdefault(key, anchor) != anchor:
                first = seen[anchors[key]][0]
                raise ImportError_(f"generated ID collision at lines {first} and {i + 1}")
            seen.setdefault(anchor, []).append(i + 1)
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
    conflicts = [f"#{name} at lines {', '.join(map(str, rows))}"
                 for name, rows in seen.items() if len(rows) > 1]
    if conflicts:
        raise TableError("duplicate anchors: " + "; ".join(conflicts), report)
    if not drafts:
        raise TableError("no top-level table matched the active headers", report)
    return drafts, report
