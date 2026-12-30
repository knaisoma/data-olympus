"""Opt-in source rights checks for offline draft imports."""

import hashlib
import json
import socket
from pathlib import Path

import pytest

from data_olympus.cli.main import main
from data_olympus.importer import ImportError_, run_import

FIX = Path(__file__).parent / "importer-fixtures"


def entry(path, root=None, decision="allow"):
    return {
        "path": path.name if root is None else path.relative_to(root).as_posix(),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "evidence_id": "ref-" + path.stem,
        "declared_source": "private-origin",
        "declared_owner": "private-owner",
        "decision": decision,
    }


def policy(tmp_path, entries, kind="claude-md"):
    p = tmp_path / "policy.json"
    p.write_text(json.dumps(dict(version=1, purpose="import", kind=kind, entries=entries)))
    return p


def invoke(src, p, dest, kind="claude-md", *extra):
    return main(
        [
            "import",
            str(src),
            "--kind",
            kind,
            "--tier",
            "T3",
            "--json",
            "--out",
            str(dest),
            "--source-policy",
            str(p),
            *extra,
        ]
    )


@pytest.mark.parametrize(
    "kind", ["claude-md", "agents-md", "gemini-md", "cursorrules", "adr", "okf"]
)
def test_offline_import_receipt(tmp_path, kind, monkeypatch, capsys):
    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: pytest.fail("network"))
    folder = tmp_path / "input"
    folder.mkdir()
    src = folder / ("0001-local.md" if kind == "adr" else "guide.md")
    if kind == "adr":
        src.write_text("# Local choice\n\n## Status\nProposed\n\n## Decision\nKeep it local.\n")
    elif kind == "okf":
        src.write_text("---\nid: LOCAL-001\ntitle: Guide\n---\n\nUse a local file.\n")
    else:
        src.write_bytes((FIX / "CLAUDE.md").read_bytes())
    p = policy(tmp_path, [entry(src)], kind)
    dest = tmp_path / "out"
    result = invoke(folder if kind in {"adr", "okf"} else src, p, dest, kind)
    assert result == 0
    data = json.loads(capsys.readouterr().out)
    receipt = data["source_rights"]
    assert receipt["policy_sha256"] == hashlib.sha256(p.read_bytes()).hexdigest()
    assert receipt["purpose"] == "import"
    assert receipt["files"] == [
        {k: v for k, v in entry(src).items() if not k.startswith("declared_")}
    ]
    assert data["created"]
    marker = json.loads((dest / ".data-olympus-import").read_text())
    assert marker["source_rights"] == receipt
    assert "private-" not in json.dumps(data) + json.dumps(marker)
    assert all("private-" not in f.read_text() for f in dest.glob("*.md"))


@pytest.mark.parametrize("decision", ["review", "deny", "unknown"])
@pytest.mark.parametrize("kind", ["adr", "okf"])
def test_one_blocked_file_holds_entire_import(tmp_path, decision, kind, capsys):
    src = tmp_path / "in"
    src.mkdir()
    a, b = src / "0001-a.md", src / "0002-b.md"
    a.write_text("# First")
    b.write_text("# Second")
    entries = [entry(a)] + ([] if decision == "unknown" else [entry(b, decision=decision)])
    p = policy(tmp_path, entries, kind)
    out = tmp_path / "bundle"
    assert invoke(src, p, out, kind) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["source_rights"]["files"][1]["decision"] == decision
    assert not out.exists()
    out.mkdir()
    (out / "old.md").write_text("keep")
    (out / ".data-olympus-import").write_text('{"created":["old.md"]}')
    before = {f.name: f.read_bytes() for f in out.iterdir()}
    assert invoke(src, p, out, kind, "--force") != 0
    assert before == {f.name: f.read_bytes() for f in out.iterdir()}


@pytest.mark.parametrize(
    "bad",
    [
        "missing",
        "empty",
        "junk",
        "duplicate_key",
        "duplicate_id",
        "duplicate_hash",
        "duplicate_path",
        "bad_hash",
        "wrong_kind",
        "purpose",
        "version",
        "bool",
        "typo",
        "owner",
        "decision",
        "large",
        "symlink",
    ],
)
def test_bad_policy_is_never_an_opt_out(tmp_path, bad, capsys):
    src = FIX / "CLAUDE.md"
    row = entry(src)
    p = policy(tmp_path, [row])
    data = json.loads(p.read_text())
    if bad == "duplicate_id":
        data["entries"].append(dict(row, path="a", sha256="a" * 64))
    elif bad == "duplicate_hash":
        data["entries"].append(dict(row, path="a", evidence_id="other", decision="deny"))
    elif bad == "duplicate_path":
        data["entries"].append(dict(row, sha256="a" * 64, evidence_id="other"))
    elif bad == "bad_hash":
        data["entries"][0]["sha256"] = "z" * 64
    elif bad == "owner":
        data["entries"][0]["declared_owner"] = " "
    elif bad == "decision":
        data["entries"][0]["decision"] = "yes"
    elif bad in {"version", "bool", "purpose", "wrong_kind", "typo"}:
        data.update(
            {
                "version": {"version": 2},
                "bool": {"version": True},
                "purpose": {"purpose": "training"},
                "wrong_kind": {"kind": "okf"},
                "typo": {"typo": 1},
            }[bad]
        )
    raw = json.dumps(data)
    if bad == "missing":
        p = tmp_path / "missing"
    elif bad == "symlink":
        (tmp_path / "link").symlink_to(p)
        p = tmp_path / "link"
    else:
        p.write_text(
            {
                "empty": "",
                "junk": "{",
                "duplicate_key": '{"version":1,' + raw[1:],
                "large": raw + " " * 1048576,
            }.get(bad, raw)
        )
    assert invoke(src, p, tmp_path / "out") == 2
    assert not (tmp_path / "out").exists()
    assert "private-" not in capsys.readouterr().err


def test_reject_in_tree_policy_symlinks_and_bad_encoding(tmp_path):
    folder = tmp_path / "in"
    folder.mkdir()
    src = folder / "0001-a.md"
    src.write_text("# ADR")
    p = policy(folder, [entry(src)], "adr")
    out = tmp_path / "out"
    with pytest.raises(ImportError_):
        run_import(source=folder, tier="T1", kind="adr", out=out, source_policy=p)
    p = policy(tmp_path, [entry(src)], "adr")
    (folder / "0002-external.md").symlink_to(src)
    with pytest.raises(ImportError_):
        run_import(source=folder, tier="T1", kind="adr", out=out, source_policy=p)
    src.write_bytes(b"\xff")
    p = policy(tmp_path, [entry(src)])
    with pytest.raises(ImportError_):
        run_import(source=src, tier="T1", kind="claude-md", out=out, source_policy=p)
    assert not out.exists()


def test_exact_bytes_and_name(tmp_path, capsys):
    src = tmp_path / "input.md"
    src.write_bytes(b"hello\n")
    p = policy(tmp_path, [entry(src)])
    src.write_bytes(b"hello\r\n")
    assert invoke(src, p, tmp_path / "out") == 3
    assert json.loads(capsys.readouterr().out)["source_rights"]["files"][0]["decision"] == "unknown"
    other = tmp_path / "other.md"
    other.write_bytes(b"hello\n")
    assert invoke(other, p, tmp_path / "out") == 3
    assert not (tmp_path / "out").exists()


def test_checked_bytes_are_parsed(tmp_path, monkeypatch):
    from data_olympus.importer import run

    src = tmp_path / "input.md"
    src.write_bytes((FIX / "CLAUDE.md").read_bytes())
    p = policy(tmp_path, [entry(src)])
    original = run._flat_drafts

    def swap(*args, **kwargs):
        src.write_text("# Changed after check\n\n" + "injected " * 40)
        return original(*args, **kwargs)

    monkeypatch.setattr(run, "_flat_drafts", swap)
    dest = tmp_path / "out"
    report = run_import(source=src, tier="T3", kind="claude-md", out=dest, source_policy=p)
    assert report.created
    assert all("injected" not in f.read_text() for f in dest.glob("*.md"))


def test_allowed_input_cannot_replace_an_existing_bundle(tmp_path, capsys):
    src = FIX / "CLAUDE.md"
    p = policy(tmp_path, [entry(src)])
    dest = tmp_path / "out"
    assert invoke(src, p, dest) == 0
    before = {f.name: f.read_bytes() for f in dest.iterdir()}
    assert invoke(src, p, dest) == 2
    assert invoke(src, p, dest, "claude-md", "--force") == 2
    assert before == {f.name: f.read_bytes() for f in dest.iterdir()}
    assert "private-" not in capsys.readouterr().err


def test_human_output_explains_hold(tmp_path, capsys):
    src = FIX / "CLAUDE.md"
    p = policy(tmp_path, [entry(src, decision="review")])
    args = [
        "import",
        str(src),
        "--kind",
        "claude-md",
        "--tier",
        "T3",
        "--out",
        str(tmp_path / "out"),
        "--source-policy",
        str(p),
    ]
    assert main(args) == 3
    assert "review: 'CLAUDE.md'" in capsys.readouterr().err
    policy(tmp_path, [entry(src)])
    assert main(args) == 0
    assert "ref-CLAUDE" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["adr", "okf"])
def test_directory_parsers_consume_only_the_checked_set(tmp_path, monkeypatch, kind):
    from data_olympus.importer import run

    root = tmp_path / "in"
    root.mkdir()
    src = root / "0001-review.md"
    src.write_text(
        "# Accepted\n\nOriginal choice.\n"
        if kind == "adr"
        else "---\nid: ORIGINAL\n---\n\nOriginal choice.\n"
    )
    p = policy(tmp_path, [entry(src)], kind)
    original = run.check_sources

    def swap(*args, **kwargs):
        result = original(*args, **kwargs)
        src.write_text("changed after review")
        (root / "0002-extra.md").write_text("extra file")
        return result

    monkeypatch.setattr(run, "check_sources", swap)
    dest = tmp_path / "out"
    report = run_import(source=root, tier="T3", kind=kind, out=dest, source_policy=p)
    assert len(report.created) == 1
    assert "Original choice." in (dest / report.created[0]).read_text()


def test_table_reads_only_the_checked_snapshot(tmp_path, monkeypatch):
    from data_olympus.importer import run

    src = tmp_path / "AGENTS.md"
    src.write_text("Symptom | Solution\n---|---\nOffline | [Fix](#help) Retry.\n")
    evidence = policy(tmp_path, [entry(src)], "agents-md")
    original = run.check_sources

    def swap(*args, **kwargs):
        checked = original(*args, **kwargs)
        src.write_text(src.read_text().replace("Retry", "Injected"))
        return checked

    monkeypatch.setattr(run, "check_sources", swap)
    dest = tmp_path / "bundle"
    report = run_import(source=src, kind="agents-md", tier="3", out=dest,
                        symptom_table=True, source_policy=evidence)
    assert report.source_rights
    assert "Retry" in (dest / report.created[0]).read_text()
    assert json.loads((dest / ".data-olympus-import").read_text())["source_rights"] == (
        report.source_rights
    )
