# Position: should supersession exclusion require an attributed affirmation?

Status: research position for issue #374. No behavior change is proposed or made
by this document.

## Today

`in_force=true` excludes the target of a `supersedes` edge when the edge's
source is itself in force (active status class, open validity window, not a
memory-inbox record). See "Supersession-graph exclusion" in
[serving.md](serving.md) and SPEC.md section 8. `kb_get` reports
`superseded_by` as the union of the document's own claim and any reverse edge.

That rule decides whether a source may retire something. It does not record that
a person or process affirmed this particular retirement.

## Question 1: is source eligibility plus git history the right stopping point?

Position: yes, as the default, for a corpus with one write path. Reasons:

- In a git-native corpus, a `supersedes` line on the successor is a recorded
  change. Git history names who committed it and when, and where the repository
  enforces review (branch protection, required approvals) the pull request also
  records who approved it. Git does not guarantee any of that: `git blame` names
  the commit author, not the reviewer, and a direct push, a squash or a rewritten
  history can leave no review trace. So the history is evidence of who made the
  edit, not an attributed affirmation of the retirement, and this position does
  not rely on it being one. What it relies on is that the edit is visible and
  reversible after the fact.
- The failure the rule exists to close is the forgotten status flip: A replaces
  B, and nobody edits B. Requiring a second write on B reopens that gap. B would
  stay in force beside its own successor, which is the worse failure for an
  enforcement product, because `kb_consult` would return both. (A mandatory
  field on the edge would not close this gap either: it adds a second thing the
  author can forget, and the edge author is the one who fills it in.)
- Safe direction: the guard only ever removes documents from `in_force=true`
  results. A wrong or forged retirement hides a rule, which is visible through
  `kb_get`, `superseded_by` and the `graph_excluded_docs` health counter. It never
  makes an unreviewed document govern.

The position changes when one index carries in-force documents owned by
different teams. There, the edge is written on a document the incumbent's owner
does not control, so the existing write governance of the incumbent does not
cover the retirement. That is an authority problem, not an attribution
problem, and it is better answered by scoping (below) than by a second act.

## Question 2: which form of affirmation fits a git-native corpus?

Compared against the same three criteria: does it keep the forgotten-flip case
working, does it carry authority across a project boundary, and what does it
cost an existing corpus.

| Option | Forgotten flip | Across a project boundary | Cost to existing corpora |
|---|---|---|---|
| Attributed status change on the target (`status: deprecated` or `superseded`) | Not covered: the edge alone no longer excludes | Strong: the incumbent's own write governance decides, so another team's successor records lineage but cannot retire | Every edge-only retirement stops excluding until the target is edited |
| Entry in a log (an append-only retirement log) | Not covered unless the log is also written | Weak: a new file with its own owner, and logs from two projects need merging | New file format, lint rules, write-gate rules |
| Field on the edge (reason, `decided_by`, `decided_at`) | Not covered: optional means unaffirmed edges still exist, and mandatory means a forgotten field stops the exclusion, which recreates the gap | Weak: the field sits on the successor, so its author asserts their own affirmation | Needs per-edge metadata, which SPEC.md section 4.2 defers until the upstream OKF relationship discussion settles |
| Scoped eligibility (the alternative raised in the issue discussion): only a successor in the same tier, path prefix or owner may exclude | Covered: a same-owner successor excludes with one write | Strong: a foreign successor is recorded as lineage but does not exclude | Depends on scope data: `owner` is optional and unchecked today (SPEC.md section 4.2), so a corpus that leaves it blank has no scope to compare. Needs a rule for missing owners (treat as same scope) and a lint pass first |

Position: if a change is made, prefer scoped eligibility over an affirmation. It
is the only option that keeps the forgotten-flip case working and still answers
the cross-team authority concern. An attributed status change on the target is
the right form for a cross-project retirement, and it already works today:
`status: deprecated` or `superseded` on the target excludes it regardless of any
edge. So the cross-boundary route needs no new mechanism, only guidance that a
team retiring another team's document asks its owner for the status change.

The scope key should be an explicit owner field if one is added, not a path
prefix or tier, because tier and path say where a document sits, not who may
retire it. Defining that field is a format decision (SPEC.md versioning) and is
not made here.

Matching `owner` values are only as strong as the control over who may write
them. Today `owner` is free text that any author of a document can set, so a
foreign successor could copy the incumbent's `owner` and pass the check. Scoped
eligibility is therefore a guard against mistakes and accidental cross-team
retirement, not against a hostile author, unless the change also says how
`owner` is controlled. Options for that, to be chosen with the format decision:
a corpus-level owner registry (a reviewed file listing valid owner values and
the paths each may write), a path-ownership rule such as CODEOWNERS that the
write gate checks against `owner`, or a lint error when a document's `owner`
disagrees with the owner of its path. Without one of these, the position does
not claim that scoping gives cross-project authority, and the status change on
the target stays the only route that rests on the incumbent's own write
governance. Invariant 12 below covers this.

## Question 3: eligible but unaffirmed edge, excluded or annotated?

Position: keep excluding. An enforcement surface must fail toward not presenting
a retired rule as governing, and `kb_consult` hard-filters on `in_force`. Keeping
a probably retired document in `in_force=true` results would put both the old
and the new rule in front of an agent.

The consumer already gets the annotation it needs: `kb_get` and compact
`kb_search` hits carry `superseded_by` with the reverse edge, verbose responses
carry computed `in_force: false`, and `graph_excluded_docs` counts the exclusions.
If scoped eligibility is later adopted, an edge from an out-of-scope successor
should be annotated (for example a `superseded_by` entry that does not exclude)
and the target stays in force. That is the one case where "annotated and kept"
is right, because the retirement was never authorized.

## Compatibility effect on existing corpora

- Recommended today (no change): none.
- Requiring an affirmation (status change, log or edge field): breaking for
  every edge-only retirement, meaning a target whose own `status` is still in
  force and which is excluded only because an in-force document supersedes it.
  Those targets would start returning in `in_force=true` results and in
  `kb_consult`. The `graph_excluded_docs` counter does not track that number
  directly: today it counts every distinct target of a `supersedes` edge from an
  in-force source, whatever the target's own status (`graph_excluded_ids_sql`
  does not look at the target's status), so it also counts targets that are
  already retired by their own status, such as the example bundle's STD-U-003
  (`status: superseded`). Its new value depends on how the change redefines the
  rule. If the counter keeps its current definition it would not move at all and
  would stop matching what retrieval excludes, so the change must redefine the
  counter and the filter together (invariant 7). If it counts only targets that
  are really excluded, it falls by the number of edge-only retirements, and it
  reaches zero only when no edge-only retirement remains and no affirmed edge
  targets a document still in force. Targets that already carry their own
  retired status stay excluded by that status even without the graph rule. A change would
  need a format version bump, a migration lint that lists edge-only retirements,
  and a deprecation period.
- Scoped eligibility: no change when scoping is off. When on, the effect depends
  on the scope data. A corpus where every document has the same `owner`, or where
  `owner` is blank on both sides and blank is treated as same scope, sees no
  change. A corpus with mixed or partly filled owners could see edges stop
  excluding, and `owner` is optional and unchecked today, so a lint pass must
  list the affected edges before the rule is switched on. It should ship opt-in,
  off by default, for one release.

## Invariants any change must keep

Each has a test that checks it today, or a test the change must add.

| # | Invariant | Test |
|---|---|---|
| 1 | A draft, upcoming, expired or memory-inbox source never retires a target | `test_draft_source_does_not_exclude_target`, `test_expired_source_does_not_exclude_target`, `test_upcoming_source_does_not_exclude_target`, `test_inbox_source_does_not_exclude_target` in `tests/test_graph_exclusion.py` |
| 2 | The forgotten-flip case still excludes with a single write (same owner) | `test_forgotten_flip_excluded_from_in_force` |
| 3 | Exclusion applies only under `in_force=true`; default search still returns the target | `test_forgotten_flip_present_in_default_search` |
| 4 | `kb_consult` never returns an excluded document | `test_kb_consult_never_returns_graph_excluded_doc` |
| 5 | `kb_get` always resolves a retired document and reports `superseded_by` as the union of own claim and reverse edge, without duplicates | Partial today: `test_kb_get_surfaces_computed_superseded_by_from_reverse_edge` covers a reverse edge alone, and `test_example_bundle_std_u_003_excluded_via_status_and_graph` covers an own claim that matches the reverse edge (one entry). New tests required for an own claim alone and for an own claim naming a different document than the reverse edge |
| 6 | A dangling edge excludes nothing and does not crash | `test_dangling_edge_excludes_nothing_and_does_not_crash` |
| 7 | The health counter and the retrieval filter use one definition | `test_graph_excluded_ids_matches_counter`, `test_graph_excluded_count_tracks_date_not_build_time` |
| 8 | Validity windows are evaluated per query, including the boundary day | `test_boundary_day_source_still_excludes_target` |
| 9 | Compact responses are unchanged for documents with no supersession | `test_compact_hit_omits_superseded_by_when_absent`, `test_kb_get_omits_superseded_by_contradicts_contradicted_by_when_absent` |
| 10 | A cross-owner successor (if scoping is adopted) records lineage in `superseded_by` but does not exclude, and a same-owner successor still excludes | New test required with the change; none exists today |
| 11 | With scoping off, behavior is identical to today | Partial today: `test_example_bundle_std_u_003_excluded_via_status_and_graph` must pass unchanged, but STD-U-003 is also excluded by its own status, so it cannot show the graph rule alone. New test required: with scoping off, a foreign-owner successor still excludes an edge-only target (the forgotten-flip fixture with differing `owner` values) |
| 12 | A document cannot gain exclusion authority by copying another document's `owner`, if scoping is adopted | New test required with the change: a document whose `owner` disagrees with the registry or path owner is rejected by lint or does not exclude; none exists today |

## Related reports

The three linked projects (OKF#22, substrate#87, anthesis-governance-lab#59)
describe different mechanisms. Only OKF#22 bears on this decision, through its
deprecated-status-on-target form, which is option 1 above. substrate#87
(verification copied onto a replacement) does not apply: this product never
copies `status` or review state onto a successor. anthesis-governance-lab#59 is a
conformance fixture for authority, and invariants 1 and 4 are this product's
equivalent.

## Left for the product manager

The issue is labelled `needs-decision`. This document records a recommendation
(keep today's rule, consider opt-in owner scoping later, no affirmation). Posting
it as a comment on the issue and on the linked threads, and the decision itself,
are outside this repository.
