from pathlib import Path

from data_olympus.cli.indexgen import regenerate_indexes
from data_olympus.cli.main import main


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_index_generates_index_md_from_frontmatter(tmp_path):
    _write(
        tmp_path / "tables/orders.md",
        "---\nid: T1\ntype: standard\nstatus: active\ntier: T1\n"
        "title: Orders\ndescription: One row per order.\n---\nbody\n",
    )
    _write(
        tmp_path / "tables/customers.md",
        "---\nid: T2\ntype: standard\nstatus: active\ntier: T1\n"
        "title: Customers\ndescription: One row per customer.\n---\nbody\n",
    )
    code = main(["index", str(tmp_path)])
    assert code == 0
    idx = (tmp_path / "tables" / "index.md").read_text(encoding="utf-8")
    assert "[Orders](orders.md)" in idx
    assert "One row per order." in idx
    assert "[Customers](customers.md)" in idx


def test_index_lists_subdirectories(tmp_path):
    _write(
        tmp_path / "a.md",
        "---\nid: A\ntype: standard\nstatus: active\ntier: T1\n"
        "title: A\ndescription: doc a.\n---\n",
    )
    _write(
        tmp_path / "sub/b.md",
        "---\nid: B\ntype: standard\nstatus: active\ntier: T1\n"
        "title: B\ndescription: doc b.\n---\n",
    )
    main(["index", str(tmp_path)])
    root_idx = (tmp_path / "index.md").read_text(encoding="utf-8")
    assert "[sub/](sub/)" in root_idx or "(sub/)" in root_idx


def test_index_ignores_directory_with_only_template_md(tmp_path):
    """A directory holding only template.md has no concept docs and must not
    get an index.md written for it (template.md is reserved, like index.md
    and log.md; see format/validate.py RESERVED)."""
    _write(tmp_path / "empty_bundle/template.md", "---\nid: TEMPLATE\n---\nplaceholder\n")
    main(["index", str(tmp_path)])
    assert not (tmp_path / "empty_bundle" / "index.md").exists()


def test_index_excludes_template_md_from_concept_list(tmp_path):
    """template.md living alongside real concept docs must not be listed as
    a concept entry in the generated index.md."""
    _write(
        tmp_path / "tables/orders.md",
        "---\nid: T1\ntype: standard\nstatus: active\ntier: T1\n"
        "title: Orders\ndescription: One row per order.\n---\nbody\n",
    )
    _write(tmp_path / "tables/template.md", "---\nid: TEMPLATE\n---\nplaceholder\n")
    main(["index", str(tmp_path)])
    idx = (tmp_path / "tables" / "index.md").read_text(encoding="utf-8")
    assert "[Orders](orders.md)" in idx
    assert "template.md" not in idx


# --- issue #566: the generated index marks documents no longer in force ------

_TODAY = "2026-12-08"


def _concept(status_line: str, *, ident: str, title: str, validity: str = "") -> str:
    return (
        f"---\nid: {ident}\ntype: standard\n{status_line}tier: T1\n"
        f"title: {title}\ndescription: {title} desc.\n{validity}---\nbody\n"
    )


def test_index_splits_superseded_doc_into_not_in_force_section(tmp_path):
    """Acceptance 1: one accepted and one superseded doc in a directory
    produce an index where the superseded entry is told apart from the
    accepted one without opening either file, and stays listed."""
    _write(
        tmp_path / "rules/govern.md",
        _concept("status: accepted\n", ident="R1", title="Govern"),
    )
    _write(
        tmp_path / "rules/old.md",
        _concept("status: superseded\n", ident="R2", title="Old"),
    )
    written = regenerate_indexes(tmp_path, today=_TODAY)
    assert tmp_path / "rules" / "index.md" in written
    idx = (tmp_path / "rules" / "index.md").read_text(encoding="utf-8")
    concepts, _, rest = idx.partition("# Not in force")
    assert "[Govern](govern.md)" in concepts
    assert "Old" not in concepts
    assert rest, "superseded doc vanished from the index"
    assert "[Old](old.md)" in rest
    assert "superseded" in rest


def test_index_marks_expired_validity_window_the_same_way(tmp_path):
    """Acceptance 2: a doc whose validity window has closed is marked like a
    retired status: it sits in the Not in force section with the reason."""
    _write(
        tmp_path / "d/expired.md",
        _concept(
            "status: active\n",
            ident="E1",
            title="Expired",
            validity="validity:\n  valid_until: 2026-12-01\n",
        ),
    )
    _write(
        tmp_path / "d/current.md",
        _concept("status: active\n", ident="E2", title="Current"),
    )
    regenerate_indexes(tmp_path, today=_TODAY)
    idx = (tmp_path / "d" / "index.md").read_text(encoding="utf-8")
    concepts, _, rest = idx.partition("# Not in force")
    assert "[Current](current.md)" in concepts
    assert "[Expired](expired.md)" in rest
    assert "2026-12-01" in rest


def test_index_all_in_force_directory_unchanged(tmp_path):
    """Acceptance 3: a directory whose docs are all in force produces the
    same index as before the change: one Concepts section, no Not-in-force
    heading at all."""
    _write(tmp_path / "a/one.md", _concept("status: active\n", ident="A1", title="One"))
    _write(tmp_path / "a/two.md", _concept("status: accepted\n", ident="A2", title="Two"))
    regenerate_indexes(tmp_path, today=_TODAY)
    idx = (tmp_path / "a" / "index.md").read_text(encoding="utf-8")
    assert "# Concepts" in idx
    assert "Not in force" not in idx
    assert "[One](one.md) - One desc." in idx
    assert "[Two](two.md) - Two desc." in idx


def test_index_upcoming_valid_from_is_not_in_force(tmp_path):
    """A doc whose window has not opened yet (valid_from in the future) is
    out of force under the single-sourced predicate, same treatment."""
    _write(
        tmp_path / "u/future.md",
        _concept(
            "status: active\n",
            ident="U1",
            title="Future",
            validity="validity:\n  valid_from: 2027-01-01\n",
        ),
    )
    regenerate_indexes(tmp_path, today=_TODAY)
    idx = (tmp_path / "u" / "index.md").read_text(encoding="utf-8")
    assert "# Concepts" not in idx
    assert "# Not in force" in idx
    assert "upcoming" in idx


def test_index_legacy_doc_without_status_stays_in_concepts(tmp_path):
    """The virtual status autofill (issue #147) serves a legacy doc missing
    `status` as active; the index must agree and NOT demote every legacy doc
    into the Not in force section."""
    _write(
        tmp_path / "l/legacy.md",
        "---\nid: L1\ntype: standard\ntier: T1\ntitle: Legacy\n---\nbody\n",
    )
    regenerate_indexes(tmp_path, today=_TODAY)
    idx = (tmp_path / "l" / "index.md").read_text(encoding="utf-8")
    assert "# Concepts" in idx
    assert "[Legacy](legacy.md)" in idx.split("# Not in force")[0]


def test_index_memory_inbox_docs_flagged_not_in_force(tmp_path):
    """The memory-inbox in-force floor (issue #109) holds in the index too:
    a doc under the inbox prefix is never listed as current."""
    _write(
        tmp_path / "memory/inbox/note.md",
        _concept("status: active\n", ident="M1", title="Note"),
    )
    regenerate_indexes(tmp_path, today=_TODAY)
    idx = (tmp_path / "memory" / "inbox" / "index.md").read_text(encoding="utf-8")
    assert "# Concepts" not in idx
    assert "memory inbox" in idx


def test_index_cli_path_splits_by_wall_clock_today(tmp_path):
    """The `data-olympus index` CLI path (no explicit today) gets the same
    split using the real clock: a valid_until of 1999 is expired whenever
    the test runs."""
    _write(
        tmp_path / "r/stale.md",
        _concept(
            "status: active\n",
            ident="S1",
            title="Stale",
            validity="validity:\n  valid_until: 1999-01-01\n",
        ),
    )
    assert main(["index", str(tmp_path)]) == 0
    idx = (tmp_path / "r" / "index.md").read_text(encoding="utf-8")
    assert "# Not in force" in idx
    assert "[Stale](stale.md)" in idx
