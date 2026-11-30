---
product: data-olympus
profile: open source
owner: the maintainer
last_reviewed: 2026-11-30
---

# data-olympus

<!-- DRAFT for maintainer review, 2026-11-30, from WHY.md, ROADMAP.md, SPEC.md and README.md at release 0.12.1.
     Lines marked "Maintainer:" need a correction or a choice. Nothing here is decided until the maintainer edits it. -->

This file is the product brief: why data-olympus exists, for whom, and what it will and will not do. It guides what
gets built next. Changes to it are decided by the maintainer on an issue first and delivered by a reviewed pull
request.

## Purpose
data-olympus keeps coding agents aligned with the decisions a team has already made. When an agent is about to choose a
library, a pattern or a migration path, it surfaces the standard or decision that governs that choice, and says whether
it is still in force, so the agent treats it as a decision rather than a suggestion.

## Users
- Developers and small teams who work with coding agents (Claude Code, Codex, Cursor, Continue and other MCP clients)
  and have written down how things should be done, but find the agents half-remember, mix up or ignore it.
- Platform or engineering leads who want one governed knowledge base served to every agent in a team.
- The maintainers themselves: their own knowledge base and their projects' agents run on it, which makes them the
  first and largest user.

## Problem
Long prompt files stop working as they grow: the important rule gets buried, and the model cannot tell a current
decision from one retired a year ago. Keyword search hands agents superseded rules (75 percent of the time on
supersession topics in our benchmark). Several agents writing to the same notes collide or drift.

## Positioning
- Governs decisions, not code: not a code-search or reference tool (LSP, grep and Sourcegraph do that).
- Plain Markdown with YAML front matter in git, readable by Open Knowledge Format (OKF) v0.2 consumers, with governance
  on top: stable ids, status, tier, `supersedes` chains, validity windows.
- An MCP server with a single-writer pipeline, so many agents can propose safely and a human promotes what governs.
- Curated over automatic: nothing is ingested in the background.
- Alternatives we watch: OKF and its reference producer; agent memory features built into coding tools; plain rules
  files (`AGENTS.md`, `CLAUDE.md`); vector-store memory servers.
- Maintainer: confirm the list, and whether agent memory products are competitors or integration targets.

## Goals for this quarter
Maintainer: choose at most three. Candidates drawn from ROADMAP.md and recent issues:
1. Trust in what governs: provenance per document and audit verify against git (issues 515, 516, 517), so a team can
   prove its knowledge base changed only through the pipeline. Sign: `kb_health` reports direct changes; verify
   against git passes on a real knowledge base.
2. Consultation telemetry and reporting, privacy-gated (roadmap piece C, issue 32). Sign: per-project consult
   coverage visible without reading logs.
3. Curation and pattern promotion (roadmap piece B, issue 31). Sign: repeated patterns proposed upward and resolved
   by a human.
4. Adoption: first external teams running it. Sign: external issues, discussions or contributions per month.

## Non-goals
- Code search, symbol lookup or "where is this used".
- Background ingestion of outside sources without human review.
- A proprietary database or schema; the git bundle stays the source of truth.
- Hosting other people's knowledge bases as a service. Maintainer: confirm.
- Indexing several repositories as one knowledge base. Remote read-only consultation (RFC, issue 287) stays open.

## Guardrails
- Data: holds a team's internal standards and decisions, which can be confidential; never sends knowledge-base content
  to third parties; secrets are refused on write.
- Legal and licence: Apache-2.0; OKF fixtures used under their licence with recorded provenance.
- Brand and tone: honest about limits. Benchmarks are produced by the maintainers and say so; where a measurement
  made a claim smaller, the claim changes.
- Business: open source with no paid tier today. Maintainer: state any cost or commercial constraint.

## Release profile
Open source. Releases are public: GitHub Releases, the PyPI package and the GHCR image, run on the maintainers' own
deployment before stable publication. Every release is announced in developer terms: what changed and how to use it.

## Evidence sources
- The repository's issues, discussions and reactions.
- MCP registry and marketplace listings.
- PyPI and GHCR download trends.
- Coding-agent tool trackers where agent memory and rules are discussed.
- OKF repository changes and its consumers.
- The maintainers' own deployment: consult coverage, gate bypasses and pending-review volume, from its audit log.

## Measures
Maintainer: confirm two to four.
- Serves-stale rate on the benchmark stays 0.000 and recall does not regress from release to release.
- Share of in-force documents in a real knowledge base last changed through the pipeline.
- Consult coverage: share of governed agent actions preceded by a consult.
- External adoption: monthly downloads and external issues or contributions.
