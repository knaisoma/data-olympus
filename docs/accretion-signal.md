# Accretion signal for a retrieved corpus (research, issue #301)

Status: recommendation only. No behaviour changes with this note.

## Recommendation

Yes, an accretion signal belongs in the product, but a small one. It should be a new advisory section of the **maintenance ledger** ([operations.md, section 5](operations.md)), computed at every index build next to `recently_expired` and `expiring_soon`. It should not be a new surface, tool or gate.

Reasoning on the research questions:

1. **Is a signal needed?** Retrieval already removes the context cost that motivates a budget in an always-loaded instruction file. What is left is ranking competition between near-duplicate in-force rules, and review effort for the people who curate the corpus. Both are real but modest, so the signal must be cheap and quiet. Nothing today asks whether an in-force rule should retire, so there is no forced-choice moment at all.
2. **What is measured?** Overlap, not usage (see below).
3. **Where does the forced choice live?** Two places: the ledger reports the overlap after the fact, and the write path later asks a proposer to name `supersedes`, `narrows` or `coexists` when a new in-force document overlaps an existing one. The write-path part is a separate follow-up and is not recommended in the first slice.
4. **How is a rare but correct rule protected?** The first slice does not use usage at all, so a quiet quarter can never count against a rule.

## What the signal measures

The first slice reports one measurement: **in-force documents that share an `applies_when` intent**.

Computed from data already in the index, at index build time:

- Take the in-force set, using the same rule the `in_force` filter uses (status in force, not the target of a `supersedes` edge whose source is in force, not past `valid_until`).
- For each in-force document, normalise its `applies_when` entries (lowercase, trimmed, whitespace collapsed).
- Group in-force documents by identical normalised entry. A group of two or more is a candidate overlap.
- Report the group count, a capped list of groups (50 groups, with the document ids in each) and the total, the same shape and cap the ledger uses for `missing_status` and the expiry lists.

A second figure is cheap from the same data and is worth reporting beside it: the size of the in-force set, so a reviewer can see growth between ledger commits. Growth without matching retirements is read from the ledger's git history, not stored separately.

It is deliberately not usage-based. "In-force documents never returned by any consult over a window" would need a durable record of returned ids. Today the consultation ledger is a freshness cache evicted after `KB_CONSULT_TTL_SEC`, and the `consult` audit event carries no ids. Adding that record is a privacy and storage decision, and a never-returned rule is exactly the rare but correct rule that must not be nagged. If it is ever added, it should be reported as information only and never feed a retirement prompt.

## What the signal never does

- It never filters, demotes or retires a document.
- It never changes `status` or `in_force`. Retirement stays a reviewed edit, as for #142.
- It adds no new tool and no gate. It appears in the ledger and in the existing `pending_actions` and `kb_health` verbose output only.
- It does not score a rule on how often it is used.

## Consolidation

If the signal points to a group, the action is either a plain retirement (add a `supersedes` edge) or a consolidation. Consolidation must keep what the graph guarantees today: ids that other records cite, the `supersedes` edges, the provenance of the retired decision, and correct answers for dates before the merge. The supported way to do this now is to write the merged record as a new document that names every folded record in `supersedes`, and to leave the folded records in place with their status changed. A default search still returns them, so as-of questions stay answerable.

A fixed set of current-state and as-of questions, run before and after the change, is a good retrieval-quality gate for a consolidation. It is best kept as a documented procedure for now, not product code, because the question set belongs to each corpus.

## Follow-up issue (to be filed)

Title: **Maintenance ledger: report in-force documents that share an `applies_when` intent**

Acceptance criteria:

- The ledger state gains an `applies_when_overlap` section: the number of groups of two or more in-force documents with the same normalised `applies_when` entry, and a list capped at 50 groups, each with the entry and its document ids.
- Only in-force documents are counted. A document retired by the supersession graph, or past `valid_until`, is not.
- The section is advisory. A test shows that building the index with overlapping documents changes no document's `status`, no `in_force` result and no search ranking.
- The ledger commit rules are unchanged: an overlap change alone commits a new ledger state, and an unchanged state does not.
- `docs/operations.md` section 5 documents the section, its cap and the fact that it is advisory.

Out of scope for that issue: usage-based reporting, any write-path prompt, any consolidation tool.
