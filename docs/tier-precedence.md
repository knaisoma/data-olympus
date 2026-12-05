# Precedence between in-force documents at different tiers

Status: position paper for issue #299. It changes no behavior.

## The question

A `T1` standard and a `T4` component rule are both in force. They give
conflicting guidance. Which one governs?

## Position

**The agent's judgement governs today, guided by a default order, and an
explicit edge is the only way the corpus itself may say otherwise.** In
detail:

1. **Retrieval does not decide.** `kb_consult` and `kb_search` return both
   documents. The tier is a search facet and a listing key, and a hit does not
   carry a tier field. Nothing in the format or in retrieval orders
   documents by tier. This stays true.
2. **The default order for the reader is the company rule: broader tier wins**
   (`T1` over `T2` over `T3` over `T4`, most specific wins within a tier, see
   GDEC-017 and `AGENTS.md`). A narrower document does not override a broader
   one just by being narrower or newer. A reviewed universal standard must not
   be quietly overridden by an unreviewed component note, which is the case
   the governed write lane exists to prevent.
3. **Tier order alone is not enough, and a per-document claim is the right
   exception.** A component rule that legitimately narrows a universal
   standard is normal, so the corpus needs a way to say so. That way is an
   explicit, reviewed claim by the narrower document that names the broader
   one and the scope in which it applies. It is not a property of the tier
   ordering, because tier order would make every narrow note win, which is the
   opposite of the default above.
4. **The existing edges do not fit.**
   - `supersedes` retires the target from `in_force=true` results everywhere.
     Using it for "narrows here, and nowhere else" would retire the universal
     standard for every other project. It must not be used this way.
   - `contradicts` records an open disagreement. It never filters or ranks,
     and it says nothing about which side governs.
   Until a new claim exists, a narrowing is written in prose in the narrower
   document, and the reader treats the broader document as governing unless
   that prose points at a reviewed decision.
5. **Status and authority come before scope.** Precedence between tiers only
   applies between documents that are both in force. A document that is
   draft, expired, retired or graph-excluded never competes. Where authority
   differs (a reviewed document against an unreviewed one), the reviewed one
   is preferred whatever the tiers are. Do not sort by scope and authority in
   one key: the external design discussed in the issue shows how a combined
   ordering ends up ranking the broadest scope first by accident. Keep the
   steps separate: in force or not, then authority, then explicit narrowing
   claim, then tier default.

## Effect on existing corpora and on `kb_consult`

- No existing document, field, lint rule or index changes.
- `kb_consult` and `kb_search` results are **unchanged**: same documents, same
  order, same fields, same ranking. Corpora without the recommended field
  behave exactly as before.

## Recommendation

A change is recommended, but a small and surfacing-only one: an optional
`narrows` field (target concept IDs, like `supersedes`, tolerated as an
unknown key by plain OKF consumers) that is annotation only. It would never
filter or rank. `kb_consult` would mark a conflicting pair from different
tiers, saying which one the corpus claims governs and which default applies
when no claim exists. It would land through `SPEC.md` as a staged migration,
in the same way as the relationship fields in section 4.2, and the write
path would hold a `narrows` claim from a lower tier to the governed lane.

Follow-up issue (to be filed from this text; it is the body of the issue),
with its own acceptance criteria:

- `SPEC.md` defines `narrows` (shape, normalization, lint errors and
  warnings, forward compatibility), and `docs/okf-profile.md` lists it.
- A test has a `T1` document and a `T4` document that conflict. With no
  `narrows` claim, `kb_consult` marks the pair and names the `T1` document as
  governing by the default order. With a reviewed `T4` document that narrows
  the `T1` one, the pair is marked with the `T4` document governing in the
  stated scope, and the `T1` document is still returned and still in force.
- A test shows corpora without the field return identical `kb_consult` and
  `kb_search` results.
- A test shows a `narrows` claim from an unreviewed or draft document is
  ignored for marking.
- Lint reports an unresolved `narrows` target and a `narrows` cycle.
