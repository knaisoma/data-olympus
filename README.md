# data-olympus

[![knaisoma/data-olympus MCP server](https://glama.ai/mcp/servers/knaisoma/data-olympus/badges/score.svg)](https://glama.ai/mcp/servers/knaisoma/data-olympus)
[![MCP Marketplace](https://img.shields.io/badge/MCP%20Marketplace-Indexed-blueviolet)](https://getlulu.dev/mcps)

<!-- mcp-name: io.github.knaisoma/data-olympus -->

Data Olympus gives people and coding agents a shared knowledge base and a place to coordinate work. Keep your rules and decisions in Git. Use [Agora](#agora) to ask for a decision, hand work to a teammate and see what needs your attention.

**New here? Start with [WHY.md](WHY.md).** It is the story behind the project: the
problem we kept hitting with coding agents, what data-olympus does differently, how
it relates to Google's Open Knowledge Format, and where our benchmarks say it is
strong and where it is not. The rest of this README is the technical reference.

data-olympus is a governance-grade knowledge-base format and server for agent workforces. It is readable by [Open Knowledge Format](https://github.com/GoogleCloudPlatform/open-knowledge-format) (OKF) v0.2 consumers: it inherits OKF's directory structure, frontmatter conventions, reserved filenames, and link model, then layers governance extensions on top (stable `id`, controlled `type`/`status`/`tier` fields, `supersedes` chains) plus a single-writer MCP server and a CLI. CI proves two concrete directions against official Google OKF v0.2 commit `ad30107c31c06aec8a7d5636e0d1058118604e6f`: its reference visualization consumer reads every concept in `example-bundle`, and data-olympus imports, lints, indexes, searches, and retrieves the pinned official Bitcoin sample. This is fixture-scoped interoperability evidence, not a blanket guarantee for every OKF bundle or future upstream revision. The result is a git-native, version-controlled document graph of engineering standards, architectural decisions, and project knowledge that agents and humans can read, search, and extend without any proprietary service.

It governs *decisions*, not code. When an agent is about to make a choice (a library, a pattern, a migration), data-olympus surfaces the established standard or decision that should govern that choice. It is deliberately **not** a code-search, reference-finding, or "where is X used" tool: LSP, grep, and Sourcegraph already do that well. The retrieval task it targets is coding-intent to governing-rule, and it helps where current model interaction during vibe-coding is weakest: keeping the model aligned to patterns the team has already established as correct.

**Status: pre-1.0 beta. Stable releases are distributed through PyPI and GHCR.**

## Why

- **Portable, no lock-in.** The entire KB is a directory of markdown files in git. No database, no proprietary schema, no vendor.
- **Git-native diffs and review.** Every change is a commit. A proposal at or above `KB_CONFIDENCE_THRESHOLD` (default `0.85`) from a principal holding `auto_commit` is normally committed directly. A proposal below it, or from a principal without that capability, is parked as pending, and write protections can also park an otherwise eligible proposal, for example a status promotion or an edit to an in-force document. Pending proposals wait for an operator, and an unresolved one is expired after `KB_PENDING_TIMEOUT_SEC` (default 24h). See [docs/serving.md](docs/serving.md) for the full rules. A committed write is not queued for review, but other agents on the same server see it only after it is pushed to the remote and the server's pull loop, which runs every `KB_SYNC_INTERVAL_SEC` (default 60s) after the previous run finishes, fast-forwards and rebuilds the index. History is plain git log.
- **Agent and human readable.** Plain markdown with YAML frontmatter. No SDK required to read or author a document.
- **Governed multi-agent writes.** The single-writer MCP pipeline (advisory locks, per-session worktrees, durable push queue) prevents concurrent write races without requiring distributed locking infrastructure.
- **Queryable by status, tier, and type.** Filter by `status: accepted`, `tier: T1`, or `type: decision` without post-processing. The `supersedes` chain makes it possible to trace decision history across the graph.
- **Tested with official OKF tooling.** CI pins an exact Google OKF revision and proves both consumption directions over committed fixtures. The pin, fixture checksum, and Apache 2.0 license provenance live in `tests/okf/reference.json`.

## Agora

A reviewer finds a release risk while you are offline. In [Agora](docs/agora.md), they can link the issue, describe the options and ask you to decide. Open **Needs you** on the [browser board](docs/agora.md#browser-board) to read the discussion and answer. A teammate can then accept a handover with the checks still to run.

- **People** can open `/ui/` and select **Agora**. The board is available by default on writable servers.
- **Agents** can use MCP or REST. Start with `agora_inbox` and the [three built-in guides](docs/agora-clients.md#agent-skills). REST clients can get them at `GET /api/v1/agora/guides`.
- **Teams** can address one participant, a capability or everyone in a project. A handover leaves your issue tracker unchanged. Propose lasting decisions through your usual knowledge review.

[Try a handover](docs/agora.md#try-a-hand-over) or [connect an agent](docs/agora-clients.md).

## Works with

Select an agent for setup instructions or its enforcement tier for details on what it can block.

| Coding agent | Enforcement tier |
|---|---|
| [Claude Code](docs/adoption.md#manual-per-agent-registration) | [hard](docs/enforcement.md#per-agent-providers) |
| [Codex](docs/adoption.md#manual-per-agent-registration) | [hard](docs/enforcement.md#per-agent-providers) |
| [Gemini](docs/adoption.md#manual-per-agent-registration) | [hard](docs/enforcement.md#per-agent-providers) |
| [Antigravity](docs/adoption.md#manual-per-agent-registration) | [hard (with caveat)](docs/enforcement.md#per-agent-providers) |
| [OpenCode](docs/adoption.md#manual-per-agent-registration) | [hard (with caveat)](docs/enforcement.md#per-agent-providers) |
| [Copilot CLI](docs/adoption.md#manual-per-agent-registration) | [soft](docs/enforcement.md#per-agent-providers) |
| [Copilot IDE](docs/adoption.md#manual-per-agent-registration) | [soft](docs/enforcement.md#per-agent-providers) |

## Available on

Find Data Olympus in the [Official MCP Registry](https://registry.modelcontextprotocol.io/?q=io.github.knaisoma%2Fdata-olympus), [Glama](https://glama.ai/mcp/servers/knaisoma/data-olympus) and the [TensorBlock MCP Index](https://www.tensorblock.co/mcp/servers/github-knaisoma-data-olympus-0fba83f8). You can also browse the [MCP Marketplace](https://getlulu.dev/mcps).

Use the [quickstart](docs/quickstart.md) for installation and access settings. The `data-olympus` command manages bundles. Start the server with `data-olympus-mcp`.

## Quickstart

Requires Python 3.13+ and [`uv`](https://docs.astral.sh/uv/). Run the stable CLI
directly from PyPI:

```bash
uvx --from data-olympus data-olympus --help
```

Install it persistently when you are ready to create a bundle and run the
server:

```bash
uv tool install data-olympus
data-olympus init my-kb
data-olympus-mcp --help
```

An announced candidate remains opt in through its exact PyPI version. Replace
`X.Y.ZrcN` with the candidate named on the
[releases page](https://github.com/knaisoma/data-olympus/releases), if any:

```bash
uvx --from 'data-olympus==X.Y.ZrcN' data-olympus --help
```

See [release channels](docs/operations.md#71-release-channels) for what each
channel means, how to verify a candidate before adopting it, and how to roll
back.

See `docs/quickstart.md` for bundle initialization, server startup, readiness,
agent registration, and the contributor source installation.

The optional `embeddings` extra (local embedding ranking through `fastembed`)
needs Python below 3.15 until `onnxruntime` publishes Python 3.15 wheels. On
Python 3.15 the extra installs nothing, so leave `KB_EMBEDDINGS_MODE` unset
there; everything else, including the container image, runs on 3.15.

When the server is ready, open `http://localhost:8080/ui/` on the same machine and select **Agora**. Follow the [local setup](docs/quickstart.md) before sharing access.

See the [adoption guide](docs/adoption.md) for bundle authoring and [source rights checks](docs/source-rights.md) for importing material with a local review policy.

## Documentation

- [`SPEC.md`](SPEC.md): format specification (bundle layout, frontmatter schema, serving contracts).
- [`docs/quickstart.md`](docs/quickstart.md): verified local-run procedure.
- [`docs/adoption.md`](docs/adoption.md): bring-your-own-KB guide (author, lint, index, serve, wire an agent).
- [`docs/serving.md`](docs/serving.md): single-replica serving model, read-only replicas, git pull loop, health/readiness/liveness split, proxy headers, audit-log rotation.
- [`docs/operations.md`](docs/operations.md): production runbook: backup, upgrade, recovery playbooks (degraded/fetch-failed, history rewrite, frozen/demoted push entries, orphaned locks), the health/alerting model, and release channels (stable and candidate, verification, rollback).
- [`docs/comparison.md`](docs/comparison.md): how data-olympus relates to OKF, enterprise catalogs, markdown KB tools, agent-context conventions, RAG, and ADR tooling.
- [`docs/okf-profile.md`](docs/okf-profile.md): field-by-field OKF profile: which governance extensions are stable, which are runtime-only serving fields, and which are experimental candidates.
- [`docs/glama.md`](docs/glama.md): Glama registry claim, release, and score-maintenance notes.
- [`docs/mcp-registry.md`](docs/mcp-registry.md): official MCP Registry notes, what `server.json` declares, and the checklist for publishing.
- [`docs/enforcement.md`](docs/enforcement.md): turning the KB into a mandatory consultation gate (hooks, `kb enforce`).
- The [Data Olympus web interface](docs/serving.md#data-olympus-web-interface) opens at `/ui/`. Its first section is [Agora](docs/agora.md), where people and agents ask questions, hand over work and make decisions. Agora is available by default on writable servers. Choose participation in **Agora → Preferences**.
- Agora includes three [built-in guides](docs/agora-clients.md#agent-skills) for REST and MCP clients. Read `agora-coordinate`, `agora-handover` and `agora-decisions` with `GET /api/v1/agora/guides`. To cancel your own open decision request, use `agora_withdraw` or `POST /api/v1/agora/withdraw`.
- [Sign in with personal tokens](docs/web-sign-in.md) without setting up an external provider. We recommend optional OpenID Connect (OIDC) for corporate environments.
- [`docs/session-memory.md`](docs/session-memory.md): how Data Olympus sits beside a session-memory store (separate server, precedence, pointer-not-copy notes).
- [`benchmarks/README.md`](benchmarks/README.md): retrieval benchmark methodology and how to reproduce the numbers in `docs/comparison.md`.
- [`SECURITY.md`](SECURITY.md): supported versions and how to report a vulnerability.

## License

Apache 2.0. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).
