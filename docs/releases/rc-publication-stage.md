# Trusted release candidate publication (stage 2)

`rc-publish-stage.yml` publishes a candidate built by `rc-build.yml`. It is
disabled unless the repository variable `SDLC_PIPELINE` is exactly `enabled`.
Stage 2 itself needs no bot credential: it uses only the job's `GITHUB_TOKEN`
and OIDC (PyPI Trusted Publishing and Sigstore) and never falls back to a
personal token. The W9 machine identity is not a stage-2 credential. It is
needed for what surrounds this workflow: the R6 `release/new` ruleset with
code-owner review of `.github/`, `scripts/`, `release/` and the vendored
amendment `docs/releases/std-u-821-amendment-1.3.md` (or owner action to create it),
and the unattended merges, recuts and pushes of the pipeline. The old-path
workflows `rc-publish.yml`, `tag-release.yml` and `set-channel.yml` were
retired in 2026-10.

## Unpublished candidates

The [RC15 build](https://github.com/knaisoma/data-olympus/actions/runs/51655607179)
stopped at the pause check before artifact upload. The
[publisher](https://github.com/knaisoma/data-olympus/actions/runs/51655863042)
skipped that build. RC15 remains unpublished. Leave both runs untouched.

The version engine counts the [RC15 source commit](https://github.com/knaisoma/data-olympus/commit/2e0cc7b0b560cdbe76d2ec5672bb984ec0d64307)
even though publication stopped. A single squash on that parent yields
`0.13.0-rc.16`. Verify the complete recovery change against that parent,
including the changes inherited from [#633](https://github.com/knaisoma/data-olympus/pull/633).
Apply the prerequisites below before merging. Only the first push build
on the reviewed parent can upload artifacts for RC16.

The [RC16 build](https://github.com/knaisoma/data-olympus/actions/runs/51745559198)
completed. Its [publisher](https://github.com/knaisoma/data-olympus/actions/runs/51745814474)
skipped publication. The image review found CVE-2026-154739 and CVE-2026-154740.
Leave both runs untouched. The only eligible RC21 build is the first push of
one reviewed squash on `965a82c7b35c858b0a757b7a8b6437336ef02d8a`.

### RC21 SQLite evidence

Both architectures must install `sqlite-libs=3.55.0_p20261216-r1`, a local
backport based on SQLite 3.55.0. Verify the source archive against the
[Alpine recipe](https://github.com/alpinelinux/aports/blob/12c6628b9d04bec1a3c85bf890b62ff1731f8761/main/sqlite/APKBUILD)
and the four source changes against upstream
[2e21a28](https://github.com/sqlite/sqlite/commit/2e21a28e8d6f579abceae3e995797a866e83356e),
[2f98790](https://github.com/sqlite/sqlite/commit/2f98790dd224128726c92a5771334d50fbab5f3a),
[3504ed0](https://github.com/sqlite/sqlite/commit/3504ed01978e059f6cdc1610d91e6ce77b59cd2b)
and [028c36f](https://github.com/sqlite/sqlite/commit/028c36f0c9d947aae67fe00aa37b7464c6596d7a).
The build verifies inputs and the six patched files before compiling. The
temporary package key is scoped to the offline install. It does not establish
upstream provenance. Python still reports 3.55.0, so that string alone cannot
prove remediation. A package scanner can miss advisories for the upstream
version when it compares the local revision. Also check the upstream 3.55.0
advisories directly. The four commits cover CVE-2026-152923 and
CVE-2026-154739 through CVE-2026-154742. Check both SBOMs, the loaded library, FTS5, the absence
of the SQLite shell, fresh scans and upgrade and restore tests. Stop on any
unresolved High finding. The optional dependency review cannot cover SQLite.
RC21 expects Alpine 3.24 to supply `sqlite-libs=3.54.1-r2` on both platforms.
[Alpine's revision](https://github.com/alpinelinux/aports/commit/c8c8b7b2a136ace03f105eb46d0004b03bf2a18c)
backports the prefix and near fixes. It does not establish coverage for
the two cursor fixes. Keep the four upstream patches on SQLite 3.55.0.
The build stops if Alpine changes its sqlite-libs revision on either platform.
Reassess that revision and retire this backport once both Alpine 3.24
architectures ship verified fixes.

## Activation prerequisites (MUST)

These carry the R8 boundary ("code merged to `release/new` must never run with
publish credentials"). `SDLC_PIPELINE` MUST NOT be set to `enabled` until every
item holds:

Set `SDLC_PIPELINE=enabled` only while no `rc-build` run is in progress: the
lock group is evaluated when a run is queued and the job gate when it starts,
so a run admitted across the switch would execute outside the shared lock.
Re-run skipped `rc-publish-stage` runs only after checking the matching build and its publication authority.

Before merging a preview, verify the current [publisher and repository settings](repository-settings.md), including the PyPI publisher's environment, the main-only deployment policy, immutable releases and code-owner review. Record the results for the artifact review. Check all pages of each workflow's run history for active runs and competing builds or publishers, including reruns of older builds. Stop if a page is missing or the counts disagree.

**One-use procedure for each 0.13.x release candidate.** RC21 requires patched packages on both architectures. Reject the old ARM64 package exception for this cut. Earlier previews used only the exact affected package set listed in the changelog when the exception applied. Each cut requires a fresh review of its candidate number and parent in the build guard. Other 0.13.x candidates cannot upload until both pins are updated. Hotfixes cannot use the affected packages. Pause `SDLC_PIPELINE` before merging the reviewed cut. Check that build, publication, hotfix, promotion and recut workflows are idle immediately before and after each switch change. Leave the floating channel unset. Keep publication disabled throughout the first build, the matching publisher skip and the entire independent artifact review. Restore the pipeline only after authorization, with an exclusive operator and no competing publication activity. Freeze other release activity during verification. Never rerun the build for this cut.

Before enabling publication, check the repository alert report. The
[RC21 review](../../.rules/release-routine.md#optional-dependency-review-for-rc21)
is the only alternative to zero open alerts for this preview. Record any
eligible findings separately with the independent artifact review. A failed
lookup always blocks. This review grants no publication authority and has
no effect on the stable promotion workflow.

Before the single publisher rerun, require independent approval of the source and the actual unpublished artifacts. Bind the decision to the exact build and skipped publisher run IDs, source, uploaded archive, index, both platform manifests, inventories, fresh scans and separate isolated test results. Confirm the public ARM64 warning before distribution. Reject additional blocking findings, known exploitation, changed inputs or ambiguous runs. Verify the warning on the public pull request. Record the one-use claim before enabling the pipeline and requesting the rerun. Check the release text and links immediately after publication. If a failure interrupts publication after enabling the switch, immediately disable it again and reconcile any active runs. A failed or partial publication requires a new decision. Success leaves the original enabled state in place. This procedure grants no authority for stable promotion or deployment. Reassess the exception before the final release. Require patched packages and fresh scans on both platforms for stable.

- The PyPI Trusted Publisher for `data-olympus` MUST be owner `knaisoma`,
  repository `data-olympus`, workflow `rc-publish-stage.yml`, environment
  `pypi-rc`. PyPI matches repository and workflow file name, not the ref, so
  without the environment pin any branch could add a push-triggered file of
  that name and publish.
- The `pypi-rc` environment MUST allow deployments from `main` only.
- `promote-release` (Task 5) MUST verify every reused object with
  `gh attestation verify ... --signer-workflow
  knaisoma/data-olympus/.github/workflows/rc-publish-stage.yml --source-ref
  refs/heads/main` (see the contract below) and MUST NOT treat the existence of
  the `rc` tag, a version tag, a candidate Git tag or a GitHub prerelease as
  evidence. Push workflows can write all of those with `GITHUB_TOKEN`.
- GitHub immutable releases stay enabled on the repository. Stage 2 relies on
  them (a published candidate release can never change) and is built for them:
  see [Release ordering under immutable releases](#release-ordering-under-immutable-releases).
- The R6 ruleset on `release/new` (pull request required, code-owner review of
  `.github/`, `scripts/`, `release/` and
  `docs/releases/std-u-821-amendment-1.3.md`) MUST exist. Activation is blocked until it does,
  because only that review stops merged `release/new` code from adding a
  workflow that self-grants `contents: write` or `packages: write`.

The GitHub repository and organization settings this pipeline requires are
listed, with read-back commands, in [repository settings](repository-settings.md).

## Admission and trust

The workflow is triggered by `workflow_run`, so its definition is always the
one on `main`. Every job checks out that same `main` commit (`github.sha`) for
the scripts. Publication accepts only a successful `push` run of
`.github/workflows/rc-build.yml` from this repository's `release/new` or
`hotfix/new`, and downloads the artifact of that exact run and attempt.
Candidate history is fetched without credentials into a bare repository and is
read as Git data only. Nothing from `H` is checked out, built, installed or
executed. Downloaded wheels, sdists and the OCI archive are hashed and parsed
but never extracted to disk or run.

## Verification

The `main` copy of the version engine recomputes `B`, `H`, `M`, `N`, the
candidate tag and the Python version from `H`'s history. These must equal the
provenance, which must also say `promotable: true` and `dry_run: false`. Cut
builds (`N=0`), dry runs and unratified adoption cuts never publish. The
verifier then checks the wheel and sdist SHA256, file names and embedded
metadata, the OCI archive SHA256, and its root manifest digest. It also checks
every blob the descriptor graph references.

Identities are `X.Y.Z-rc.N` (PyPI `X.Y.ZrcN`) for `release/new` and
`X.Y.Z-hotfix.rc.N` (PyPI `X.Y.Z.devN`) for `hotfix/new`.

## Phases and permissions

An admitted run (enabled, successful `push` build of this repository's
`release/new` or `hotfix/new`, the same conditions as the `reserve` gate) holds
the shared `data-olympus-promotion` lock with cancellation disabled. Every
other run gets a private group `rc-publish-noop-<run id>` and never touches the
shared lock. Each verifying job fetches history again and repeats the full
verification, so a moved branch head or a moved `main` fails closed.

| Job | Permissions | Action |
|---|---|---|
| `reserve` | `actions: read`, `contents: write`, `packages: read` | Creates an annotated tag at `H` and a draft prerelease, uploads the wheel, sdist, `release-provenance.json` and the per-artifact SBOMs and reads every asset back byte for byte; the release stays a draft |
| `pypi` | `actions: read`, `contents: read`, `packages: read`, `id-token: write`, environment `pypi-rc` | Stages only the files missing from PyPI and uploads them with Trusted Publishing |
| `publish` | `actions: read`, `contents: read`, `packages: write` | Waits for the PyPI readback, copies the OCI archive with `skopeo copy --all --preserve-digests`, reads the remote digest back, moves `rc` by digest for `release/new` only when `SDLC_RC_CHANNEL` is `enabled`, writes the staging selection, and outputs the validated image digest and the wheel and sdist names and SHA256 |
| `attest` | `actions: read`, `attestations: write`, `id-token: write`, `packages: write` | Runs no repository code and parses no archive; re-checks the wheel, sdist and SBOM documents with `sha256sum --check` against the `publish` outputs, then attests those copies and the image digest, and signs one SPDX SBOM attestation per wheel, sdist and image platform manifest ([per-artifact SBOMs](sbom.md)) |
| `finalize` | `actions: read`, `contents: write`, `packages: read` | Runs last (after `publish` and `attest`); repeats the full draft-aware verification, requires every release asset, every PyPI file and the image digest, then publishes the draft as a prerelease and reads it back as published |

Before any write, every surface is read. A Git tag at another `H`, different
PyPI file hashes, a different image digest, or release assets with different
bytes are duplicate identities and fail the run. Objects that already exist
must carry the same `H` provenance. Registry errors other than an explicit
"not found" are outages and also fail closed.

## Release ordering under immutable releases

The repository has GitHub immutable releases enabled. Once a release is
published, its assets can never be added, replaced or deleted, and its tag is
locked. Drafts stay mutable. The stage therefore runs in this order:

1. `reserve`: annotated tag at `H` whose message binds every asset hash (see
   below), then a draft prerelease
   (`gh release create --draft --verify-tag --prerelease`), read back at once
   and refused unless it is still a draft, then every missing asset uploaded
   without `--clobber`, then a byte-for-byte readback of every asset against
   the verified files. All of this happens before `pypi` starts.
2. `pypi`: Trusted Publishing upload of the missing Python files.
3. `publish`: PyPI readback, image push by digest, optional `rc` move,
   staging selection.
4. `attest`: provenance attestations for the image and the Python files.
5. `finalize`: full re-verification, then the draft is published
   (`draft: false`, still a prerelease, never marked latest).

`attest` and `finalize` carry explicit conditions
(`!cancelled() && needs.publish.result == 'success'`, and for `finalize` also
`needs.attest.result == 'success'`). Without them a skipped `pypi` job (PyPI
already holds the files, for example after "Re-run all jobs") would skip both,
and the run would end green with an unpublished draft and no attestation.

A published candidate release therefore always means a complete publication,
and promotion, which requires a published prerelease, never sees a partial one.

Drafts are not returned by `GET releases/tags/{tag}`, so the stage finds the
release by listing `releases` page by page and matching `tag_name` exactly; more
than one match fails closed. Assets are read by asset id. An asset whose upload
was interrupted (state other than `uploaded`) or whose bytes differ from the
verified file is never repaired automatically: the run fails and names the
draft asset for an operator to review and delete.

Draft releases are listed only to tokens with push access. `pypi` and
`publish` hold `contents: read`, so for them a missing release is not proof of
absence. They bind the reservation through the annotated candidate tag, which
`contents: read` can read, and refuse any published release that is
incomplete. The tag message is exactly these lines joined by a newline, with
no trailing newline (Git may append one, which is the only tolerated
difference):

```text
Candidate <version>
H: <H>

sha256 <64 lowercase hex>  <asset name>
```

with one `sha256` line per asset (wheel, sdist, `release-provenance.json` and,
for a candidate built with SBOMs, the four SBOM documents),
sorted by name. Every phase requires an existing tag to carry exactly the
message computed from this run's verified files, so the bytes that PyPI and
GHCR receive are bound to the reservation even when the draft is invisible.
A tag in the older format (`Candidate <version>` and `H:` only, as on
`0.11.1-rc.2`) or with other hashes is refused; such a tag either belongs to a
burned candidate or to a reservation of other bytes for the same `H`.
`reserve` and `finalize` hold `contents: write` and always see the draft, so
the full byte comparison against the release assets is done before PyPI and
again before publication.

`attestations: write` exists only on `attest`. `id-token: write` exists on
`pypi` (PyPI OIDC) and on `attest` (Sigstore signing), and nowhere else. The
job that parses the untrusted zip, tar, gzip and JSON (`publish`) never holds
the signing identity that promotion trusts.

## The `rc` channel

Stage 2 owns the GHCR `rc` channel for `release/new` heads, but only while the
repository variable `SDLC_RC_CHANNEL` is `enabled`. It is unset (default off),
so stage 2 never moves `rc`. The old `set-channel.yml`, formerly the only writer
of `rc`, was retired in 2026-10, so the channel is frozen on an old candidate
and is not a supported channel. Whether to enable `SDLC_RC_CHANNEL` or remove
the `rc` tag is an open operator decision. A hotfix head never moves `rc`. The staging selection record carries
`rc_channel_moved`.

The `rc` move and the staging selection run in `publish`, before `attest` and
`finalize`. A published candidate release implies a complete publication, but
the reverse does not hold: if `attest` or `finalize` fails, or a head moves,
`rc` (once enabled) and the selection can point at a candidate whose release
is still a draft without attestations. The completion evidence is a
successful `finalize`. This is dormant while `SDLC_RC_CHANNEL` is unset.
Enabling `SDLC_RC_CHANNEL` therefore requires moving the `rc` move (and the
selection, if consumers treat it as completion) into a job that runs after
`finalize`, or enabling it only together with that change.

## Action pins

`actions/checkout`, `astral-sh/setup-uv`, `actions/attest-build-provenance`,
`actions/attest` and `pypa/gh-action-pypi-publish` (including the moving `release/v1` branch)
are pinned by full commit SHA with the tag in a trailing comment, and a test
enforces those exact SHAs. `actions/download-artifact` and
`actions/upload-artifact` keep tag pins.

## Secrets and environments

The workflow uses no secret today, and stage 2 needs no GitHub App token: its
writes are covered by `GITHUB_TOKEN` and OIDC. If a job ever needs an App
token, it follows the pipeline convention: the single `sdlc-bot` environment
(deployment branch policy `main` only, no required reviewers), the App id as
the non-secret variable `vars.SDLC_APP_ID`, and the private key as the
environment secret `SDLC_APP_PRIVATE_KEY`, declared only by the job that uses
it. A repository-wide Actions secret is not allowed. The `pypi-rc` environment
stays the PyPI environment and is restricted to `main` in the same way.
`workflow_run` jobs run with the `main` ref, so these policies admit this
workflow and reject a definition from any other branch.
`tests/test_rc_verify_and_publish.py` enforces that a job referencing
`secrets.` declares an approved environment.

## Build provenance attestations (contract)

After the `publish` job succeeds, the separate `attest` job downloads the
same artifact, copies the wheel and sdist named by the `publish` outputs,
refuses symlinks, checks the copies with `sha256sum --check --strict` against
the verified SHA256 values, logs in to GHCR with `GITHUB_TOKEN` for the
registry push, and runs `actions/attest-build-provenance` twice:

- The image: subject `ghcr.io/knaisoma/data-olympus` at the verified and
  published digest, with the attestation also pushed to the registry. Since
  v4 the action is a wrapper on `actions/attest`, which would also create an
  organization artifact metadata storage record for this attestation; the step
  sets `create-storage-record: false` because the job does not hold
  `artifact-metadata: write`. The predicate (SLSA provenance) and the signer
  workflow are unchanged.
- The wheel and sdist: subjects are the checked copies, byte-identical to the
  files that were hash-verified against provenance and uploaded to PyPI.

Promotion (`promote-release.yml`, its `prove` job) verifies each object
before reusing it, and fails closed otherwise:

```bash
gh attestation verify oci://ghcr.io/knaisoma/data-olympus@<digest> \
  --repo knaisoma/data-olympus \
  --signer-workflow knaisoma/data-olympus/.github/workflows/rc-publish-stage.yml \
  --source-ref refs/heads/main --deny-self-hosted-runners
gh attestation verify <wheel-or-sdist> --repo knaisoma/data-olympus \
  --signer-workflow knaisoma/data-olympus/.github/workflows/rc-publish-stage.yml \
  --source-ref refs/heads/main --deny-self-hosted-runners
```

The attestation proves that the trusted stage-two workflow on `main` verified
and published those bytes. It describes the stage-two run, not the stage-one
build. The link from the digest to `H`, `B` and `M` is the staging selection
record and `release-provenance.json`. A rerun of `attest` adds another
attestation for the same subjects, which is harmless.

## Retries

To retry a partial publication, re-run the failed `rc-publish-stage` jobs.
Existing objects are verified and reused, and only missing ones are written.
Do not re-run `rc-build` for a partially published `H`: wheel and sdist bytes
are not reproducible, so the rebuilt files collide with those already on PyPI
and are refused. If `main` or the branch head moved, publication of that `H`
is refused, and the next candidate is the way forward.

A draft release can exist while publication is incomplete; it is invisible to
the public and reused (missing assets only) by a retry. A published release is
complete by construction.

The release listing can lag a moment behind `gh release create --draft` and
`gh release upload`: the first live run once failed with `draft release was
not created` right after the create, and a re-run passed. `reserve` therefore
polls the listing after the create until the draft appears, and the readback
after the upload until every asset is listed, with delays of 1, 2, 4, 8, 15
and 30 seconds (about 60 seconds in total); after that it fails closed with
the same messages as before. A collision or a burned release found by a read
is never retried. Stable promotion (`release_record.py release`) applies the
same bound to its first read of the draft and to the read after its upload.
Stage 2's definition comes from `main` (`workflow_run`), so this takes effect
for stage 2 only after the next squash into `main`; until then, re-running
the failed job remains the workaround.

A published candidate release that lacks an asset or carries different bytes
cannot be repaired under immutable releases. Every phase refuses it with a
message that the candidate is burned. Its tag and release are permanent; the
next push to `release/new` (or `hotfix/new`) yields the next rc number, and
that candidate is the way forward.

When a `gh` or `skopeo` command fails, the refusal carries a sanitized excerpt
of its stderr: one line of printable ASCII, at most 300 characters, with
credential-shaped text and the `GH_TOKEN`/`GITHUB_TOKEN` values redacted and
workflow-command markers (`::`, `##[`) broken up. Stdout, arguments and input
are never shown.

## Known burned candidate: 0.11.1-rc.2 (empty immutable release and tag, created by the first live run before the draft-first fix)

The first live run created and published the `0.11.1-rc.2` prerelease
(release id 407441249) before uploading any asset, the order used before the
draft-first fix. Immutability then refused the asset upload, so that release
is published, immutable and empty, and its tag is permanent. It is never
reused: every phase refuses it as burned. The first complete candidate this
stage can publish under the adoption sequence is therefore `0.11.1-rc.3` or
later, from the next push to `release/new`.

## Staging selection

The `publish` job uploads `staging-selection.json` as a workflow artifact and
writes it to the job summary. The record lists `H`, `B`, `M`, branch, version,
Python version, image reference by digest, build run, and `selected`. While
`hotfix/new` exists, only its current head is selected (STD-U-821 1.2), and a
`release/new` candidate records `selected: false`. Consumers must recheck the
current heads under the same lock before using the record. This workflow
never deploys.

## Known limits

- GitHub keeps at most one pending run per concurrency group and cancels the
  older pending one, whatever `cancel-in-progress` says. Disabled, failed,
  dry-run and other-branch runs no longer enter `data-olympus-promotion`, so
  they cannot cause this. Genuine contention still can: a pending `hotfix/new`
  publication can be cancelled by a later admitted `release/new` run, and once
  Tasks 5 and 6 join the group, a pending promotion or recut can be cancelled
  by an admitted stage-2 run (and the reverse). The cancelled run publishes
  nothing (fails closed), but a hotfix candidate that STD-U-821 1.2 says
  staging MUST run would then not publish. Recovery: re-run the cancelled
  `rc-publish-stage` run. It repeats the full verification and is refused if
  its head or `main` has moved, in which case the newer candidate is the way
  forward.
- The Skopeo copy from a multi-platform Buildx OCI archive, the GHCR digest
  readback, and the attestation steps have only been exercised against fakes
  and structure tests. The first enabled run after
  the R6 prerequisites is the live verification.

## Adoption cycle

Both stages pass the same pinned ratifications, so they compute the same
identity for an adoption cut. This stage imports `RATIFIED`, `STANDARD_FILE`,
`EXTENSION_RATIFIED` and `EXTENSION_STANDARD_FILE` from
`scripts/adoption_ratification.py` in its own `main` checkout and resolves both
vendored amendments (1.3 and 1.5) relative to it; stage 1 reads the module and
both amendments as blobs of `origin/main`, and promotion as blobs of the
recorded `M`. Nothing comes from `H`, the artifacts or workflow
inputs, and this stage has no adoption dry-run mode. The cut build (`N=0`) and
the head after the R4 placeholder (record still at `H`, not promotable) are
refused here; the first candidate this stage can publish is the head after the
record is retired (`0.11.1-rc.2` in the planned sequence; that candidate is
burned, see above, so the first complete candidate is `0.11.1-rc.3` or later). The threat model and
the cut sequence are in [the adoption cut runbook](adoption-cut-runbook.md).
`SDLC_RC_CHANNEL` stays unset until the first new-model release.
