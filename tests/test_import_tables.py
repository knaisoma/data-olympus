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


GERMAN = "Was fällt auf? | Was hat geholfen oder ist zuerst zu prüfen?"


def _args(src, dest):
    return ["import", str(src), "--kind", "agents-md", "--tier", "T3",
            "--symptom-table", "--out", str(dest)]


def test_localized_report_and_identity(tmp_path, capsys):
    src = tmp_path / "AGENTS.md"
    lines = []
    for line, count in [(25, 6), (36, 10), (51, 13)]:
        lines.extend([""] * (line - len(lines) - 1))
        lines.extend(["| " + ("Symptom | Solution" if line == 25 else GERMAN) + " |", "|---|---|"])
        lines.extend(f"| Gerät {line}-{i} | [Hilfe](#a{line}-{i}) |" for i in range(count))
    raw = "\n".join(lines)
    src.write_text(raw)
    assert main(_args(src, tmp_path / "first") + ["--json"]) == 0
    partial = json.loads(capsys.readouterr().out)
    assert len(partial["created"]) == 6
    report = partial["tables"]
    assert report["matched"] == 1 and report["unmatched"] == 2
    assert [x["line"] for x in report["ignored"]] == [36, 51]
    assert all(x["reason"] == "header_mismatch" for x in report["ignored"])
    assert GERMAN not in str(partial)
    outputs = []
    for i, text in enumerate([raw, raw.replace(GERMAN, "Symptom | Solution")]):
        src.write_text(text)
        dest = tmp_path / str(i)
        assert main(_args(src, dest) + ["--json", "--symptom-table-header", GERMAN]) == 0
        data = json.loads(capsys.readouterr().out)
        assert len(data["created"]) == 29 and data["tables"]["matched"] == 3
        assert data["tables"]["unmatched"] == 0
        result = {}
        for file in dest.glob("*.md"):
            fm, body = parse_frontmatter(file.read_text())
            result[file.name] = (fm["id"], body)
        outputs.append(result)
    assert outputs[0] == outputs[1]


def test_nfc_pairs_and_unrelated_table(tmp_path, capsys):
    src = tmp_path / "AGENTS.md"
    src.write_text(HEADER.replace("Solution", "Lo\u0308sung") + ROW +
                   "\n\n| Private | Secret |\n|---|---|\n" + OTHER +
                   "\n\n~~~\n" + HEADER + ROW + "\n~~~\n\n> a|b\n> ---|---\n> c|d\n")
    assert main(_args(src, tmp_path / "dest") + ["--symptom-table-header", "x | y",
                "--symptom-table-header", "SYMPTOM | Lösung"]) == 0
    out = capsys.readouterr().out
    assert "1 matched" in out and "1 unmatched" in out and "line 5" in out
    assert "Lösung" in out and "Private" not in out and "Secret" not in out


@pytest.mark.parametrize("value", ["", "a", "| b", "a | ", "a|b|c", "a|b\x1b"])
def test_invalid_pair_no_output(tmp_path, value):
    src = tmp_path / "AGENTS.md"
    src.write_text(HEADER + ROW)
    dest = tmp_path / "out"
    assert main(_args(src, dest) + ["--symptom-table-header", value]) == 2
    assert not dest.exists()


@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_all_duplicate_groups_and_no_match(tmp_path, capsys, flags):
    src = tmp_path / "AGENTS.md"
    dest = tmp_path / "out"
    src.write_text(HEADER + ROW + "\n" + OTHER + "\n" + ROW.upper() +
                   "\n\n" + HEADER + OTHER + "\n" + ROW)
    assert main(_args(src, dest) + flags) == 2
    result = capsys.readouterr()
    msg = json.loads(result.out)["error"] if flags else result.err
    assert "#help-print" in msg and "3, 5, 10" in msg and "4, 9" in msg
    assert msg.index("#help-print") < msg.index("#help-network") and "Printer" not in msg
    assert not dest.exists()
    src.write_text(HEADER.replace("Solution", "Private") + ROW)
    assert main(_args(src, dest) + flags) == 2
    result = capsys.readouterr()
    if flags:
        data = json.loads(result.out)
        assert data["tables"]["unmatched"] == 1 and not data["created"]
    else:
        assert "1 unmatched" in result.err and "line 1" in result.err
    assert not dest.exists()


def test_option_requires_table_mode(tmp_path):
    src = tmp_path / "AGENTS.md"
    src.write_text(HEADER + ROW)
    dest = tmp_path / "dest"
    args = _args(src, dest)
    args.remove("--symptom-table")
    assert main(args + ["--symptom-table-header", GERMAN]) == 2
    assert not dest.exists()


def test_generated_collision_is_distinct(tmp_path, monkeypatch):
    from data_olympus.importer import table
    src = tmp_path / "AGENTS.md"
    src.write_text(HEADER + ROW + "\n" + OTHER)
    dest = tmp_path / "out"
    real = table.hashlib.sha256
    monkeypatch.setattr(table.hashlib, "sha256", lambda _: real(b"fixed"))
    with pytest.raises(ImportError_, match="generated ID collision"):
        run_import(source=src, kind="agents-md", tier="3", out=dest, symptom_table=True)
    assert not dest.exists()
