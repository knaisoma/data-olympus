# Precedence between in-force documents at different tiers

Status: position (issue #299). No behaviour changes with this note.

## Question

Two documents are both in force and they disagree. One is at a broad tier
(for example a `T1` universal standard) and one at a narrow tier (for example a
`T4` component rule). Which one governs?

## Position

**Neither tier order nor a new edge decides it. Tier does not carry precedence.
The reader arbitrates, using the explicit edges that already exist.**

- **Tier order does not govern.** `tier` classifies scope (SPEC.md section 2). It
  is a search facet, a listing key and a write-blocklist dimension. It is not a
  ranking and not a priority. "Narrower wins" would let an unreviewed component
  note quietly override a reviewed universal standard, which is the failure the
  governed write lane exists to prevent. "Broader wins" would make local
  exceptions impossible. Neither default is safe, so the format picks neither.
- **The agent's judgement is the default.** `kb_consult` returns both documents
  with their tiers, statuses and ids. The agent weighs them, and escalates to a
  person when the disagreement is real. Returning both is the honest answer: the
  corpus has not said which one governs.
- **Explicit edges are the only way the corpus says so.**
  - `supersedes` retires a document. It is global: the target leaves
    `in_force=true` results for every project. Use it only when the older
    document should stop governing everywhere. It is wrong for "this rule
    narrows that standard here and nowhere else".
  - `contradicts` records an open disagreement. It never filters or ranks, and
    `kb lint` warns when two in-force documents contradict each other. This is
    the correct record for a T4 rule that conflicts with a T1 standard and has
    not been resolved.
  - A conflict that is resolved without retiring the broad document is written
    in the narrow document's prose, and it is reviewed like any other change.

## Authority, status and scope

These are separate questions and must not share one ordering:

1. **Status and validity** decide whether a document is in force at all. They
   are applied first, and they are already enforced (SPEC.md sections 4.2 and 8).
2. **Authority** (reviewed and governed, versus proposed or inbox) is carried by
   status and by the write lane, not by tier. A proposed or memory-inbox
   document is never in force, so it cannot override anything.
3. **Scope** (tier) is context for the reader. It says where a document applies,
   not whether it wins.

Keeping them apart avoids the confusion seen in the external design that
motivated this issue, where the sort order for scope ran opposite to its
stated intent.

## Effect on existing corpora

None. No field, lint rule, index column or write check changes. Existing bundles
need no migration. `kb_consult` and `kb_search` results are unchanged: this note
recommends no change, so no result gains, loses or reorders a document.

## What was considered and not recommended

- **Rank by tier** in retrieval or consult output. Rejected for the reasons
  above, and because it changes results for every existing corpus.
- **A new per-document claim** such as "narrows `<id>` within this scope".
  Deferred, not rejected. It would need a scope vocabulary, lint rules, an
  authority check on who may write it, and a staged migration like the
  relationship fields in SPEC.md section 4.2. Nothing in the current corpus
  shows the cost of prose-only narrowing is high enough to justify that yet.
- **Marking a conflicting cross-tier pair in `kb_consult`.** This needs a way to
  detect a conflict, which the format cannot do without an explicit edge. The
  existing `contradicts` edge already surfaces the pair for those who record it.

## Revisit when

A real corpus shows repeated cross-tier conflicts that are being settled by
guesswork, or by `supersedes` used wrongly to get a local override. At that
point open a follow-up issue with its own acceptance criteria, including a test
with a `T1` and a `T4` document that conflict. No such issue is recommended
today.
