"""KB_STATUS_EXEMPT_PATHS: declared exemption from the missing-status check (issue #523)."""
from __future__ import annotations

from typing import TYPE_CHECKING

from data_olympus.index import Index
from data_olympus.maintenance import (
    DocAuditRow,
    compute_maintenance_state,
    parse_ledger_state,
    render_ledger_markdown,
)
from data_olympus.tools_read import kb_health_fn, shape_response

if TYPE_CHECKING:
    from pathlib import Path

LEDGER = "tooling/maintenance-ledger.md"


def _row(path: str, status: str = "") -> DocAuditRow:
    return DocAuditRow(path=path, id=path, status=status, valid_until="", is_reserved=False)


def _state(rows: list[DocAuditRow], exempt: tuple[str, ...] = ()):
    return compute_maintenance_state(
        rows, today="2026-12-01", ledger_path=LEDGER, status_exempt_paths=exempt,
    )


def test_exempt_root_file_is_not_missing() -> None:
    s = _state([_row("CLAUDE.md"), _row("a.md", "active")], ("CLAUDE.md",))
    assert s.missing_status_count == 0
    assert s.status_present_in_all_kb_entries is True
    assert s.status_exempt_paths == ("CLAUDE.md",)


def test_exempt_non_root_file_by_glob() -> None:
    s = _state([_row("prompts/review/a.md"), _row("prompts/b.md")], ("prompts/*",))
    assert s.missing_status_count == 0
    assert s.status_exempt_paths == ("prompts/b.md", "prompts/review/a.md")


def test_non_exempt_status_less_file_still_missing() -> None:
    s = _state([_row("CLAUDE.md"), _row("docs/x.md")], ("CLAUDE.md",))
    assert s.missing_status_paths == ("docs/x.md",)
    assert s.missing_status_count == 1
    assert s.status_exempt_paths == ("CLAUDE.md",)


def test_exempt_file_with_status_is_not_listed() -> None:
    s = _state([_row("CLAUDE.md", "active")], ("CLAUDE.md",))
    assert s.status_exempt_paths == ()


def test_no_config_output_unchanged() -> None:
    s = _state([_row("CLAUDE.md"), _row("a.md", "active")])
    assert s.missing_status_paths == ("CLAUDE.md",)
    assert s.status_exempt_paths == ()
    assert "status_exempt" not in s.to_dict()


def test_exempt_state_round_trips_through_ledger() -> None:
    s = _state([_row("CLAUDE.md")], ("CLAUDE.md",))
    parsed = parse_ledger_state(render_ledger_markdown(s, computed_at_iso="2026-12-01T00:00:00Z"))
    assert parsed == s


def _kb(tmp_path: Path) -> Path:
    kb = tmp_path / "kb"
    (kb / "docs").mkdir(parents=True)
    (kb / "CLAUDE.md").write_text("# Rules\n\nroot file\n", encoding="utf-8")
    (kb / "docs" / "ok.md").write_text(
        "---\nid: ok\nstatus: active\ntype: reference\ntier: meta\n---\n\n# Ok\n",
        encoding="utf-8",
    )
    return kb


def test_kb_health_reports_exempt_and_verbose_lists_files(tmp_path: Path) -> None:
    kb = _kb(tmp_path)
    original = (kb / "CLAUDE.md").read_bytes()
    idx = Index(tmp_path / "i.db", status_exempt_paths=["CLAUDE.md"])
    idx.build(kb, source_commit="x", today="2026-12-01")

    resp = kb_health_fn(idx=idx, last_git_pull_at=1000.0, staleness_degraded_sec=600)
    assert resp.pending_actions is None
    compact = shape_response(resp, verbose=False)
    assert compact["status_exempt"] == 1
    assert "status_exempt_paths" not in compact
    verbose = shape_response(resp, verbose=True)
    assert verbose["status_exempt"] == 1
    assert verbose["status_exempt_paths"] == ["CLAUDE.md"]

    # Still indexed and searchable, and the file is untouched.
    assert idx.search("root file")
    assert (kb / "CLAUDE.md").read_bytes() == original


def test_kb_health_without_config_has_no_exempt_fields(tmp_path: Path) -> None:
    kb = _kb(tmp_path)
    idx = Index(tmp_path / "i.db")
    idx.build(kb, source_commit="x", today="2026-12-01")
    resp = kb_health_fn(idx=idx, last_git_pull_at=1000.0, staleness_degraded_sec=600)
    assert idx.maintenance_state.missing_status_paths == ("CLAUDE.md",)
    assert resp.pending_actions is not None
    assert "status_exempt" not in shape_response(resp, verbose=False)
