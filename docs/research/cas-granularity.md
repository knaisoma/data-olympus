# Research: should the write-path CAS check compare less than a whole file? (#305)

Status: recommendation. No behaviour change is made by this note.

## Recommendation

Keep the whole-file, byte-exact compare-and-swap check as it is. Do not add a
finer unit (a frontmatter field, a named section, or normalised content) now.

Reasons, in order of weight:

1. There is no evidence yet of the cost the change would remove. The issue
   shows the pattern in other tools (openai/codex#40575, deftai/directive#3637)
   but nothing in this repository counts how often `rejected_stale_base` is
   returned for a benign change (whitespace, or an edit in another section).
   The issue's own constraint says that evidence must come first.
2. Every finer unit weakens the guarantee clients rely on today: a write lands
   only on bytes its author read. A section or field unit needs a stable
   identifier that survives edits (a heading can be renamed, a field can move),
   and an author who read one section may not have read a sibling that now
   constrains it. A normalised compare means the author did not read the exact
   bytes that the write replaces.
3. The cheaper answer to the lifecycle half (question 4) needs no code: write
   one governing rule per document, so the unit of supersession, the unit of
   change and the unit of CAS are the same file.

## What the current check does

`check_cas` in `src/data_olympus/write_gate.py` is called from
`_commit_in_worktree` in `src/data_olympus/tools_write.py`, the one place that
commits an edit for propose, memory and resolve. It compares:

- `base_blob_sha` with the git blob id of the target's current bytes,
- `target_file_hash` with their sha256,
- for an enforceable `base_commit` (anything but the `HEAD` sentinel), the
  target's blob at that commit with its current blob.

Any difference returns `rejected_stale_base`. If an enforceable marker was
supplied and the base refresh fails, the write is also rejected, because the
marker cannot be checked against a stale base. With no marker the check is a
no-op.

## Whitespace-only edit and real change, now and under the options

"Normalised compare" means the compare would ignore formatting that does not
change meaning (YAML key order, quoting and indentation in frontmatter). The
body would stay a byte-exact compare, because normalising prose re-opens the
gap described in the answer to question 2.

| Concurrent change to the target | Current check | Normalised compare, frontmatter only | Section or field unit |
|---|---|---|---|
| Whitespace-only edit in frontmatter formatting | Rejected as stale | Passes | Passes if outside the unit, else rejected |
| Whitespace-only edit in the body | Rejected as stale | Rejected (body is still compared byte for byte) | Passes if outside the unit, else rejected |
| Real change in the field or section being written | Rejected as stale | Rejected | Rejected |
| Real change in a different section or field | Rejected as stale | Rejected | Passes |

The only rows that gain are the ones where the author's edit and the other
change do not touch the same content. Those are the writes where a merge, not a
compare, is the right tool, and this service commits a full postimage rather
than a patch.

## Answers to the research questions

1. **A unit smaller than the file.** Possible, but the identifier is the hard
   part. A field name is stable only until it is renamed; a heading is stable
   only until it is reworded. The postimage is a whole file, so a section-level
   pass would also have to prove that the postimage changed only that section,
   or a write could alter text outside the unit the marker vouched for. That
   is new validation code on the enforcement path for an unmeasured gain.
2. **YAML-normalised comparison.** For a corpus that governs through
   frontmatter this is the closer analogue of the AST proposal: parse with
   PyYAML (already a dependency), compare the resulting mapping, and ignore
   key order, quoting and indentation. The prose body would still need a rule.
   Comparing it byte for byte keeps the benign body reflow rejected, and
   normalising it re-opens the "did the author read this" gap. Parsers also
   differ on edge cases (duplicate keys, anchors, timestamps), so a normalised
   equality is a weaker and harder to explain guarantee than a hash.
3. **Interaction with the refresh rule and existing CAS guarantees.** The rule
   that a failed refresh rejects when an enforceable marker was supplied stays
   correct under any finer unit, since it is about being unable to compare at
   all. What would change is the meaning of the three markers. `base_blob_sha`
   and `target_file_hash` are defined as whole-file identities that clients
   already compute, so a finer compare would need new marker fields, and the old
   ones must keep their meaning. The default must stay the strict whole-file
   check so that existing clients are not loosened without opting in.
4. **One governing rule per document.** Yes, as authoring guidance. It removes
   the supersession problem without touching CAS and makes the whole-file unit
   fine enough. This is a documentation change for the corpus authors, to be
   raised against company-knowledge rather than made here.

## Evidence considered

- The three external observations in the issue. They show the trade-off exists
  in other tools; none measures it here.
- The code paths above, which show a single commit point, so a future change
  would be small to place but sits directly on the enforcement path.
- No rejection-rate data exists in the repository. The audit log records writes
  that are committed; this note did not find a count of `rejected_stale_base`
  split by whether the competing change touched the same content.

## What would change this recommendation

Data showing that benign `rejected_stale_base` rejections are common for real
users, for example from the audit log or client reports. If that appears, open a
follow-up issue for an opt-in compare (strict stays the default). Its scope is
frontmatter only: the body stays a byte-exact compare. Suggested acceptance
criteria and test pair:

- With the option on, a write whose base differs from the current file only by
  frontmatter formatting (key order, quoting, whitespace) commits. Test: reflow
  the target's frontmatter after the base is read, then propose (the reflow
  that passes).
- With the option on, a write whose base differs by a changed frontmatter value,
  or by any body byte, is rejected as `rejected_stale_base`. Test: change a
  value after the base is read, then propose (the real drift that fails).
- With the option off, both cases are rejected exactly as today.
- A failed base refresh with a marker supplied still rejects.

No follow-up issue is opened now, because the recommendation is not to change
the behaviour. The current behaviour is pinned by the tests in
`tests/test_write_gate.py` (`test_cas_whole_file_compare_per_marker`, which
runs each marker (blob id, file hash, base commit) against an unchanged file,
a whitespace edit, a frontmatter reflow, a real change and an unrelated-section edit).
