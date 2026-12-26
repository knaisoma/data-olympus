# Release exception proposals

## DO-RC18-118-119

**Proposal only. No exception is in force.** The [RC18 pull request](https://github.com/knaisoma/data-olympus/pulls?q=is%3Apr+head%3Aagent%2Fissue-646)
proposes a review procedure. Record any grant separately before relying on it.

- Scope covers only Dependabot [118](https://github.com/knaisoma/data-olympus/security/dependabot/118)
  and [119](https://github.com/knaisoma/data-olympus/security/dependabot/119)
  on the first reviewed 0.13.0-rc.18 build on release/new. Stable, hotfixes,
  other previews, additional findings and missing reports remain blocked.
- The default branch awaits the Transformers fix. Optional FastEmbed installs
  can still bring in affected Pillow. Avoid the affected extras for this preview.
- Apply the [independent review and compensating controls](release-routine.md#optional-dependency-review-for-rc18).
  Stop on a changed advisory, available fix for Pillow, known exploitation,
  increased exposure or at 2027-01-07 00:00 UTC, whichever comes first.
- Before any grant, record the owner, operator authority and linked decision,
  decision date, status, exact reviewed revision, reviewer and verdict,
  build and publisher IDs, artifact digests, controls and remediation evidence
  in the linked review. Preserve dated history and link back to this record.

2026-12-26 — Proposed for independent review. No prior approval carries forward.
