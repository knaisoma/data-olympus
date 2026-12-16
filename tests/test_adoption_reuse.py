"""The adoption record route reused after a release, across every engine caller.

After 0.11.1 was promoted, main carried more commits (#358 to #365; the
fixture models the first four release tooling repairs), so
the next cycle could not be cut at a stable tag. STD-U-821 amendment 1.5
(company-knowledge #236, ratified 2026-10-10) reuses the amendment 1.3 record
route for that case: the record names the highest stable tag as its base, and
the engine requires both ratifications. The fixture runs the first
adoption cycle to its squash S tagged v0.11.1, advances main past S, records
the second cut with base 0.11.1 and drives stage one, stage two and the
promotion proof, including its recheck once the new stable tag exists.
"""
from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING

import pytest

from scripts import adoption_ratification as ratification
from scripts import rc_decide
from scripts import release_record as release
from scripts.sdlc_version import VersionError, compute_version
from tests.test_adoption_cut import ROOT, Cut, promote, stage_two
from tests.test_promotion_resume_after_tag import BOT, BOT_EMAIL, BOT_NAME

if TYPE_CHECKING:
    from pathlib import Path

POST_RELEASE = (
    "fix(release): verify published stable files without their attestations (#358)",
    "fix(release): continue a promotion after the stable tag exists (#359)",
    "docs(release): record that the pypi environments have no reviewers (#360)",
    "docs(release): the pypi environment admits only main (#361)",
)


def released(path: Path, *, base: str = "0.11.1") -> Cut:
    """First cycle promoted and tagged v0.11.1, main advanced, second cut recorded."""
    cut = Cut(path)
    cut.placeholder()
    cut.retire()
    first = promote(cut, cut.engine(cut.preflight()))
    assert first["tag"] == "v0.11.1"
    squash = cut.git("rev-parse", "refs/heads/main")
    cut.git("tag", "-a", "v0.11.1", "-m", "Release 0.11.1", squash)
    cut.git("checkout", "-q", "-B", "main", squash)
    cut.git("branch", "-q", "-D", "release/new")
    for index, message in enumerate(POST_RELEASE):
        cut.write(f"docs/post-release-{index}.md", f"{message}\n")
        anchor = cut.commit(message)
    cut.anchor = anchor
    cut.write("release/ADOPTION.json",
              json.dumps({"anchor": anchor, "base": base}, indent=2) + "\n")
    cut.c = cut.commit("chore(release): record adoption cut")
    cut.git("checkout", "-q", "-b", "release/new")
    return cut


@pytest.fixture
def second(tmp_path):
    return released(tmp_path / "repo")


def test_second_cut_shape(second):
    assert second.git("describe", "--tags", "--abbrev=0", second.c) == "v0.11.1"
    assert second.git("rev-list", "--count", f"v0.11.1..{second.anchor}") == "4"
    assert second.git("diff", "--name-status", second.anchor, second.c) == (
        "A\trelease/ADOPTION.json")
    assert second.git("tag", "--points-at", second.c) == ""


def test_stage_one_and_two_agree_through_the_second_cycle(second, tmp_path):
    admission = second.preflight()
    assert (admission.adoption, admission.engine_branch) == ("ratified", "release/new")
    at_cut = second.engine(admission)
    assert at_cut == second.trusted()
    assert (at_cut["base"], at_cut["B"], at_cut["candidate"], at_cut["promotable"]) == (
        "v0.11.1", second.c, "0.11.2-rc.0", False)
    second.retire()
    second.write("src/next.py", "NEXT = True\n")
    second.commit("feat(search): next cycle feature")
    version = second.engine(second.preflight())
    assert (version["candidate"], version["pypi_version"], version["N"]) == (
        "0.11.2-rc.2", "0.11.2rc2", 2)
    assert (version["promotable"], version["adoption_retired"]) == (True, True)
    assert rc_decide.decide(version, dry_run=False)["promotable"] is True
    verified = stage_two(second, tmp_path)
    assert (verified.version, verified.base, verified.main) == ("0.11.2-rc.2", second.c,
                                                                second.c)


def test_promotion_proves_and_rechecks_after_its_own_tag(second, tmp_path):
    second.retire()
    second.write("src/next.py", "NEXT = True\n")
    second.commit("fix(server): next cycle fix")
    version = second.engine(second.preflight())
    record = promote(second, version)
    assert (record["tag"], record["target"], record["B"]) == ("v0.11.2", "0.11.2", second.c)
    assert record["candidate_tag"] == "0.11.2-rc.2"
    notes = record["notes"]
    # Notes run over v0.11.1..H: the post-release main commits are present, the
    # first cycle's commits and the 0.11.1 squash are not.
    for message in POST_RELEASE:
        assert f"- {message}" in notes
    assert "sanitize deny reasons" not in notes
    assert "release: 0.11.1" not in notes
    squash = second.git("rev-parse", "refs/heads/main")
    notes_file = tmp_path / "notes.md"
    notes_file.write_text(notes)
    second.git("-c", f"user.name={BOT_NAME}", "-c", f"user.email={BOT_EMAIL}", "tag", "-a",
               "--cleanup=verbatim", "v0.11.2", squash, "-F", str(notes_file))
    provenance = {
        "source_sha": version["H"], "H": version["H"], "B": version["B"], "M": version["M"],
        "N": version["N"], "candidate_tag": version["candidate"],
        "python_version": version["pypi_version"], "image_digest": "sha256:" + "a" * 64,
        "oci_archive_sha256": "b" * 64, "promotable": True, "dry_run": False,
        "candidate": {
            "version": version["pypi_version"], "source_sha": version["H"],
            "source_tree_sha256": "c" * 64, "lock_sha256": "d" * 64,
            "wheel_sha256": "e" * 64, "sdist_sha256": "f" * 64,
            "wheel": f"data_olympus-{version['pypi_version']}-py3-none-any.whl",
            "sdist": f"data_olympus-{version['pypi_version']}.tar.gz",
        },
    }
    rechecked = release.prove_release(
        cwd=second.path, squash=squash, head=version["H"], main="refs/heads/main",
        candidate_tag=version["candidate"], provenance=provenance, phase="resume", tagger=BOT)
    assert (rechecked["tag"], rechecked["notes"]) == ("v0.11.2", notes)
    # The engine alone, without the verified tag ignored, refuses: single use.
    # Promotion recomputes against the RC's recorded M, which is B.
    def recompute(**kwargs):
        return compute_version(cwd=second.path, head=version["H"], main=version["M"],
                               branch="release/new", **ratification.engine_kwargs(ROOT),
                               **kwargs)

    assert recompute(ignore_tags=frozenset({"v0.11.2"})) == version
    with pytest.raises(VersionError, match="bad_adoption"):
        recompute()


@pytest.mark.parametrize("base", ["0.11.0", "0.11.2", "v0.11.1", "0.11"])
def test_stage_one_refuses_a_second_cut_without_the_highest_base(tmp_path, base):
    cut = released(tmp_path / "repo", base=base)
    with pytest.raises(VersionError, match="bad_adoption"):
        cut.preflight()


def retire_with_a_fix(cut: Cut) -> str:
    """The single commit on release/new: a fix that also retires the record."""
    cut.git("rm", "-q", "release/ADOPTION.json")
    cut.write("src/next.py", "FIXED = True\n")
    return cut.commit("fix(server): next cycle fix")


def test_next_cycle_is_promotable_only_with_both_ratifications(second, tmp_path):
    """Base 0.11.1, anchor four commits past the tag, record, one fix: 0.11.2-rc.1."""
    head = retire_with_a_fix(second)
    admission = second.preflight()
    version = second.engine(admission)
    assert version == second.trusted()
    assert {key: version[key] for key in ("base", "B", "M", "H", "N", "candidate",
                                          "pypi_version", "promotable", "adoption")} == {
        "base": "v0.11.1", "B": second.c, "M": second.c, "H": head, "N": 1,
        "candidate": "0.11.2-rc.1", "pypi_version": "0.11.2rc1", "promotable": True,
        "adoption": "ratified",
    }
    assert rc_decide.decide(version, dry_run=False)["promotable"] is True
    kwargs = ratification.engine_kwargs(ROOT)

    def compute(**changes):
        return compute_version(cwd=second.path, head="HEAD", main="refs/heads/main",
                               branch="release/new", **(kwargs | changes))

    for missing in ({"extension_ratified": None}, {"adoption_ratified": None},
                    {"extension_ratified": None, "adoption_ratified": None}):
        with pytest.raises(VersionError, match="adoption_unratified"):
            compute(**missing)
        dry = compute(adoption_dry_run=True, **missing)
        assert (dry["candidate"], dry["adoption"], dry["promotable"]) == (
            "0.11.2-rc.1", "unratified", False)
    for forged in ({"extension_ratified": "PENDING-RATIFICATION"},
                   {"extension_ratified": "2026-10-09:knaisoma/company-knowledge@2441459"},
                   {"extension_standard_file": ROOT / ratification.STANDARD_FILE}):
        with pytest.raises(VersionError, match="amendment 1.5"):
            compute(**forged)
    verified = stage_two(second, tmp_path)
    assert (verified.version, verified.base) == ("0.11.2-rc.1", second.c)
    assert promote(second, version)["tag"] == "v0.11.2"


def test_next_cycle_without_main_ahead_of_the_tag_is_refused(tmp_path):
    """A record whose anchor is the tagged squash itself (main not ahead) is refused."""
    cut = Cut(tmp_path / "repo")
    cut.placeholder()
    cut.retire()
    promote(cut, cut.engine(cut.preflight()))
    squash = cut.git("rev-parse", "refs/heads/main")
    cut.git("tag", "-a", "v0.11.1", "-m", "Release 0.11.1", squash)
    cut.git("checkout", "-q", "-B", "main", squash)
    cut.git("branch", "-q", "-D", "release/new")
    cut.write("release/ADOPTION.json",
              json.dumps({"anchor": squash, "base": "0.11.1"}, indent=2) + "\n")
    cut.c = cut.commit("chore(release): record adoption cut")
    cut.git("checkout", "-q", "-b", "release/new")
    with pytest.raises(VersionError, match="strict ancestor of the anchor"):
        cut.preflight()


def recovery_cut(tmp_path, monkeypatch):
    """The failed candidate and the untagged squash have identical trees."""
    from scripts import sdlc_version as engine

    cut = Cut(tmp_path / "recovery")
    cut.retire()
    cut.git("commit", "--amend", "-q", "-m", "release: 0.12.2")
    base = cut.git("rev-parse", "HEAD")
    cut.git("tag", "-a", "v0.12.2", "-m", "stable", base)
    for n in range(1, 11):
        cut.write("file", str(n))
        previous = cut.commit(f"fix: change {n}")
    cut.git("tag", "-a", "0.12.3-rc.10", "-m", "reviewed", previous)
    squash = cut.git("commit-tree", f"{previous}^{{tree}}", "-p", base, "-m", "release: 0.12.3")
    cut.git("checkout", "-q", "-B", "main", squash)
    cut.write("repair", "recovery")
    cut.anchor = cut.commit("fix(release): preserve the previous candidate numbers")
    cut.write("release/ADOPTION.json", json.dumps({"anchor": cut.anchor, "base": "0.12.2"}))
    cut.c = cut.commit("chore(release): record adoption cut")
    cut.git("checkout", "-q", "-B", "release/new")
    monkeypatch.setattr(engine, "_RECOVERY_TAG_OBJECT", cut.git("rev-parse", "0.12.3-rc.10"))
    tag = cut.git("rev-parse", "v0.12.2")
    monkeypatch.setattr(engine, "_RECOVERY_BASE_TAG", tag)
    monkeypatch.setattr(engine, "_RECOVERY_BASE", base)
    monkeypatch.setattr(engine, "_RECOVERY_HEAD", previous)
    monkeypatch.setattr(engine, "_RECOVERY_SQUASH", squash)
    return cut


def test_recovery_keeps_zero_then_resumes_after_ten(tmp_path, monkeypatch):
    cut = recovery_cut(tmp_path, monkeypatch)
    zero = cut.trusted()
    assert zero["N"] == 0 and not zero["promotable"]
    cut.write("image", "fixed")
    cut.retire()
    first = cut.trusted()
    assert first["candidate"] == "0.12.3-rc.11"
    assert first["pypi_version"] == "0.12.3rc11"
    assert first["promotable"] and first["N"] == 11
    cut.write("image", "next")
    cut.commit("fix: another correction")
    assert cut.trusted()["N"] == 12
    record = promote(cut, cut.trusted())
    assert record["candidate_tag"] == "0.12.3-rc.12"
    assert "release: 0.12.3" in record["notes"]


def test_recovery_rejects_replaced_candidate_tag(tmp_path, monkeypatch):
    cut = recovery_cut(tmp_path, monkeypatch)
    cut.retire()
    cut.git("tag", "-f", "0.12.3-rc.10", cut.c)
    with pytest.raises(VersionError, match="recovery"):
        cut.trusted()


def test_recovery_cannot_carry_to_a_different_target(tmp_path, monkeypatch):
    cut = recovery_cut(tmp_path, monkeypatch)
    cut.retire()
    cut.write("major", "new interface")
    cut.commit("feat!: different release")
    assert cut.trusted()["candidate"] == "0.13.0-rc.2"


def test_recovery_rejects_an_unrelated_squash(tmp_path, monkeypatch):
    from scripts import sdlc_version as engine

    cut = recovery_cut(tmp_path, monkeypatch)
    cut.retire()
    monkeypatch.setattr(engine, "_RECOVERY_SQUASH", cut.anchor)
    with pytest.raises(VersionError, match="recovery"):
        cut.trusted()


@pytest.mark.parametrize("kind", ["lightweight", "annotated", "squash", "overlap"])
def test_recovery_rejects_changed_history(tmp_path, monkeypatch, kind):
    cut = recovery_cut(tmp_path, monkeypatch)
    cut.retire()
    tag = "0.12.3-rc.10"
    previous = cut.git("rev-parse", f"{tag}^{{commit}}")
    if kind == "squash":
        cut.git("tag", "unexpected", f"{cut.c}~2")
    elif kind == "overlap":
        cut.git("merge", "--no-ff", "-m", "merge: restore old tip", previous)
    else:
        flags = ("-a", "-m", "replacement") if kind == "annotated" else ()
        cut.git("tag", "-f", *flags, tag, previous)
    with pytest.raises(VersionError, match="recovery"):
        cut.trusted()


@pytest.mark.parametrize("move", [None, "squash", "ancestor", "annotation", "squash_and_rc"])
def test_recovery_recut_validates_history_and_restarts_at_zero(tmp_path, monkeypatch, move):
    from scripts import sdlc_recut as recut

    cut = recovery_cut(tmp_path, monkeypatch)
    cut.retire()
    version = cut.trusted()
    if move:
        base = cut.git("rev-parse", "v0.12.2^{commit}")
        where = {"ancestor": f"{base}^", "annotation": base}.get(move, f"{cut.c}~2")
        cut.git("tag", "-f", "-a", "v0.12.2", "-m", "substituted stable tag", where)
        if move == "squash_and_rc":
            old = cut.git("rev-parse", "0.12.3-rc.10^{commit}")
            cut.git("tag", "-f", "-a", "0.12.3-rc.10", "-m", "also replaced", old)
        with pytest.raises(VersionError, match="recovery"):
            cut.trusted()
        # Model the same substitution after publication, independently of the
        # first refusal. Recut must reject it in its historical tag view too.
        squash = cut.git("commit-tree", "HEAD^{tree}", "-p", cut.c, "-m", "release: 0.12.3")
        cut.git("update-ref", "refs/heads/main", squash)
        record = {"S": squash, "image_digest": "sha256:" + "a" * 64}
    else:
        record = promote(cut, version)
    squash = record["S"]
    cut.git("tag", "-a", "v0.12.3", "-m", "release: 0.12.3", squash)
    evidence = {
        "tag": "v0.12.3", "squash": squash, "H": version["H"], "B": cut.c, "M": cut.c,
        "branch": "release/new", "digest": record["image_digest"],
        "publication": {"pypi": True, "ghcr": True, "github": True, "mcp": True},
        "delivery_verified": True, "unpromoted_heads": [],
    }
    def plan_recut():
        return recut.prepare_plan(
            cwd=cut.path, remote=str(cut.path), mode="recut",
            expected_main=squash, expected_head=version["H"],
            expected_base=cut.c, tag="v0.12.3", evidence=evidence,
        )

    if move:
        with pytest.raises(recut.RecutError, match="recovery"):
            plan_recut()
        return
    plan = plan_recut()
    assert plan["ready"] and plan["new_base"] == squash
    assert plan["candidate"]["candidate"] == "0.12.4-rc.0"
    assert not plan["candidate"]["promotable"]
    old = cut.git("rev-parse", "0.12.3-rc.10^{commit}")
    cut.git("tag", "-f", "-a", "0.12.3-rc.10", "-m", "changed metadata", old)
    with pytest.raises(recut.RecutError, match="recovery"):
        plan_recut()


def test_recovery_refuses_stable_tag_moved_to_the_record_itself(tmp_path, monkeypatch):
    cut = recovery_cut(tmp_path, monkeypatch)
    cut.retire()
    cut.git("tag", "-f", "-a", "v0.12.2", "-m", "wrong cut", cut.c)
    with pytest.raises(VersionError, match="recovery"):
        cut.trusted()


def switch_fixture(tmp_path, monkeypatch):
    from scripts import sdlc_recut as recut

    cut = recovery_cut(tmp_path, monkeypatch)
    old = cut.git("rev-parse", "0.12.3-rc.10^{commit}")
    base = cut.git("rev-parse", "v0.12.2^{commit}")
    for n in range(1, 10):
        cut.git("tag", "-a", f"0.12.3-rc.{n}", "-m", "candidate", f"{old}~{10-n}")
    snapshot = [[i, old] for i in range(1, 24)]
    raw = json.dumps(snapshot, separators=(",", ":")) + "\n"
    monkeypatch.setattr(recut, "_PRESERVED_PRS", hashlib.sha256(raw.encode()).hexdigest())
    cut.git("checkout", "-q", "--detach", cut.c)
    cut.git("branch", "-f", "release/new", old)
    backup = f"{recut.PRESERVE}release-new/{old}"
    cut.git("update-ref", backup, old)
    # Include legitimate prior release history in the frozen inventory.
    cut.git("tag", "0.12.2-rc.3", base)
    history = cut.git("for-each-ref", "--format=%(objectname)%09%(refname)",
                      "refs/tags", recut.PRESERVE)
    frozen = hashlib.sha256((history + "\n").encode()).hexdigest()
    monkeypatch.setattr(recut, "_FROZEN_REFS", frozen)
    return cut, backup, dict(
        cwd=cut.path, remote=str(cut.path), mode="adopt-584", expected_main=cut.c,
        expected_head=old, expected_base=base, tag="v0.12.2",
        evidence={"issue": 584, "anchor": cut.anchor}, pull_requests=[], preserved=snapshot,
    )


def test_switch_preserves_rc10_and_only_creates_the_unpublishable_cut(tmp_path, monkeypatch):
    from scripts import sdlc_recut as recut

    cut, backup, args = switch_fixture(tmp_path, monkeypatch)
    plan = recut.prepare_plan(**args)
    assert plan["mode"] == "adopt-584"
    assert plan["candidate"]["N"] == 0 and not plan["candidate"]["promotable"]
    assert plan["updates"] == {recut.RELEASE: cut.c}
    old = args["expected_head"]
    recut.apply_plan(cut.path, str(cut.path), plan)
    assert cut.git("rev-parse", backup) == old
    assert cut.git("rev-parse", recut.RELEASE) == cut.c
    args["expected_head"] = cut.c
    with pytest.raises(recut.RecutError):
        recut.prepare_plan(**args)


@pytest.mark.parametrize("change", [
    "ordinary", "prs", "missing_snapshot", "backup", "anchor", "hotfix", "pending",
    "base", "tag", "published", "extra", "rc_annotation", "next_rc", "acknowledgement",
    "rc9", "hotfix_rc", "missing_backup_pr", "moved_pr", "replaced_pr", "missing_inventory",
])
def test_switch_fails_closed(tmp_path, monkeypatch, change):
    from scripts import sdlc_recut as recut

    cut, backup, args = switch_fixture(tmp_path, monkeypatch)
    if change == "ordinary":
        args["mode"] = "recut"
    elif change == "prs":
        args["pull_requests"] = [{"number": 577}]
    elif change == "missing_snapshot":
        del args["pull_requests"]
    elif change == "backup":
        cut.git("update-ref", "-d", backup)
    elif change == "anchor":
        args["evidence"]["anchor"] = cut.c
    elif change == "hotfix":
        cut.git("branch", "hotfix/new", cut.c)
        args["expected_hotfix"] = cut.c
    elif change == "pending":
        cut.git("update-ref", recut.RELEASE, cut.anchor)
        args["expected_head"] = cut.anchor
    elif change == "base":
        args["expected_base"] = cut.c
    elif change == "tag":
        args["tag"] = "v0.12.3"
    elif change == "published":
        cut.git("tag", "-a", "v0.12.3", "-m", "stable", f"{cut.c}~2")
    elif change == "extra":
        cut.write("extra", "another change")
        cut.git("add", "extra")
        cut.git("commit", "-q", "--amend", "--no-edit")
        cut.c = cut.git("rev-parse", "HEAD")
        cut.git("update-ref", recut.MAIN, cut.c)
        args["expected_main"] = cut.c
    elif change == "rc_annotation":
        cut.git("tag", "-f", "-a", "0.12.3-rc.10", "-m", "new", args["expected_head"])
    elif change == "rc9":
        cut.git("update-ref", "refs/tags/0.12.3-rc.9", "refs/tags/0.12.3-rc.8")
    elif change == "hotfix_rc":
        cut.git("tag", "0.12.3-hotfix.rc.1", cut.c)
    elif change == "missing_backup_pr":
        args["preserved"].pop()
    elif change == "moved_pr":
        args["preserved"][0][1] = cut.c
    elif change == "replaced_pr":
        args["preserved"][0][0] = 100
    elif change == "missing_inventory":
        del args["preserved"]
    elif change == "next_rc":
        cut.git("tag", "0.12.3-rc.11", cut.c)
    elif change == "acknowledgement":
        args["acknowledge"] = [cut.c]
    with pytest.raises(recut.RecutError):
        recut.prepare_plan(**args)


def test_switch_cli_requires_explicit_empty_source_snapshot(tmp_path, monkeypatch):
    from scripts import sdlc_recut as recut

    cut, _, args = switch_fixture(tmp_path, monkeypatch)
    command = [
        "adopt-584", "--repo", str(cut.path), "--remote", args["remote"],
        "--expected-main", cut.c, "--expected-base", args["expected_base"],
        "--expected-head", args["expected_head"], "--tag", args["tag"],
        "--evidence-json", json.dumps(args["evidence"]),
        "--preserved-json", json.dumps(args["preserved"]),
    ]
    assert recut.main([*command, "--pull-requests-json", "[]"]) == 0
    assert recut.main([*command, "--apply"]) == 1
    assert cut.git("rev-parse", recut.RELEASE) == args["expected_head"]


@pytest.mark.parametrize("ref", [
    "refs/tags/0.13.0-rc.11", "refs/tags/0.12.4-hotfix.rc.1", "refs/tags/0.12.2-rc.3",
    "refs/heads/sdlc-preserve/another",
])
def test_switch_rechecks_frozen_refs_between_jobs(tmp_path, monkeypatch, ref):
    from scripts import sdlc_recut as recut

    cut, _, args = switch_fixture(tmp_path, monkeypatch)
    first = recut.prepare_plan(**args)
    assert first["ready"]
    cut.git("update-ref", ref, args["expected_head"])
    # Both re-planning from scratch in the apply job and reuse of the
    # original plan must fail before deletion, even for an unrelated target.
    with pytest.raises(recut.RecutError):
        recut.prepare_plan(**args)
    with pytest.raises(recut.RecutError):
        recut.apply_plan(cut.path, str(cut.path), first)
    assert cut.git("rev-parse", recut.RELEASE) == args["expected_head"]


@pytest.mark.parametrize("change", ["extra_field", "duplicate_base", "duplicate_anchor",
                                    "same_duplicate", "executable", "symlink"])
def test_switch_requires_exact_recovery_record(tmp_path, monkeypatch, change):
    from scripts import sdlc_recut as recut

    cut, _, args = switch_fixture(tmp_path, monkeypatch)
    path = "release/ADOPTION.json"
    original = cut.git("show", f"HEAD:{path}")
    if change == "executable":
        cut.git("update-index", "--chmod=+x", path)
    elif change == "symlink":
        blob = cut.git("rev-parse", f"HEAD:{path}")
        cut.git("update-index", "--cacheinfo", "120000", blob, path)
    else:
        prefix = {"extra_field": '"issue":584', "duplicate_base": '"base":"0.12.1"',
                  "duplicate_anchor": '"anchor":"' + "9" * 40 + '"',
                  "same_duplicate": '"base":"0.12.2"'}[change]
        cut.write(path, "{" + prefix + "," + original[1:])
        cut.git("add", path)
    cut.git("commit", "-q", "--amend", "--no-edit")
    args["expected_main"] = cut.git("rev-parse", "HEAD")
    cut.git("update-ref", recut.MAIN, args["expected_main"])
    with pytest.raises(recut.RecutError, match="unsafe adoption switch"):
        recut.prepare_plan(**args)
