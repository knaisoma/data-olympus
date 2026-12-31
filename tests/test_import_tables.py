"""Symptom tables opt into row-level drafts without activating any content."""

import json
from pathlib import Path

import pytest

from data_olympus.cli.main import main
from data_olympus.format.frontmatter import parse_frontmatter
from data_olympus.importer import ImportError_, run_import

HEADER = "| Symptom | Solution |\n|---|---|\n"
ROW = r"| Blank \| page | [Printer](#help-print) Select the feeder. |"
OTHER = "| Offline | [Network](#help-network) Check the address. |"


def test_table_import(tmp_path, capsys):
    src = tmp_path / "AGENTS.md"
    intro = "# Guide\n\nPrivate notes.\n\n```md\n" + HEADER + ROW + "\n```\n\n"
    outputs = []
    for i, rows in enumerate(([ROW, OTHER], [OTHER, ROW])):
        dest = tmp_path / str(i)
        src.write_text(intro + HEADER + "\n".join(rows) + "\n")
        assert main(["import", str(src), "--kind", "agents-md", "--tier", "T3",
                     "--symptom-table", "--out", str(dest), "--json"]) == 0
        report = json.loads(capsys.readouterr().out)
        assert len(report["created"]) == 2
        files = {f.name: f.read_text() for f in dest.glob("*.md")}
        identities = {}
        for name, row in zip(report["created"], rows, strict=True):
            fm, body = parse_frontmatter(files[name])
            assert fm["status"] == "draft" and fm["tier"] == "T3"
            assert fm["id"].startswith("AGENTS-")
            identities[row] = (name, fm["id"])
            assert body.strip() == row
            assert "Private notes" not in files[name]
        outputs.append(identities)
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize("bad", [
    ROW, ROW.upper(), "| | [Fix](#help) |", "| X | no anchor |",
    "| X | [A](#one) [B](#two) |", "| X | [Go](https://example.org/#go) |",
    "| X | [A](#../outside) |", "| X | [A](#one) | more |",
    "| X | `[A](#code)` |",
])
def test_bad_row_aborts_whole_table(tmp_path, bad):
    src = tmp_path / "AGENTS.md"
    dest = tmp_path / "drafts"
    src.write_text(HEADER + ROW + "\n" + bad + "\n")
    with pytest.raises(ImportError_):
        run_import(source=src, kind="agents-md", tier="3", out=dest, symptom_table=True)
    assert not dest.exists()


def test_table_write_failure_leaves_no_bundle(tmp_path, monkeypatch):
    src = tmp_path / "AGENTS.md"
    dest = tmp_path / "drafts"
    src.write_text(HEADER + ROW + "\n" + OTHER + "\n")
    write = Path.write_text

    def fail_marker(path, *args, **kwargs):
        if path.name == ".data-olympus-import":
            raise OSError("no space")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_marker)
    with pytest.raises(OSError, match="no space"):
        run_import(source=src, kind="agents-md", tier="3", out=dest, symptom_table=True)
    assert not dest.exists()


def test_force_cannot_clear_a_previous_bundle(tmp_path):
    src = tmp_path / "AGENTS.md"
    src.write_text(HEADER + ROW + "\n")
    dest = tmp_path / "drafts"
    dest.mkdir()
    prior = dest / "previous.md"
    prior.write_text("unchanged")
    (dest / ".data-olympus-import").write_text('{"created":["previous.md"]}')
    with pytest.raises(ImportError_):
        run_import(source=src, kind="agents-md", tier="3", out=dest, force=True, symptom_table=True)
    assert prior.read_text() == "unchanged"
