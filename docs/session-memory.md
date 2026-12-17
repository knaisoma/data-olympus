# Data Olympus beside a session-memory store

Coding agents increasingly run two kinds of persistent context at once: a
session-memory store (agent-written notes and facts, recalled by relevance,
cleaned up by dedup or replacement) and a governed knowledge base. This page
says how Data Olympus sits beside the first kind. It names no specific shell
or memory product; the division of labour holds for any of them.

## A separate server, not a backend slot

Data Olympus is a separate MCP server that runs beside a session-memory store.
It is deliberately not a backend for one. The two stores have different
contracts: memory is agent-written, relevance-searched, and overwritten when a
newer observation replaces an older one; governed knowledge is reviewed,
authoritative, and retired explicitly through the
[propose/pending/commit pipeline](serving.md), never overwritten in place.
Folding governed documents into a memory slot would expose them to the
overwrite and dedup behaviour that memory is designed to apply, which is
exactly the drift the governance model exists to prevent. An integration
therefore registers Data Olympus as its own server and lets memory call it
like any other tool surface.

## Precedence when the two disagree

An in-force governed rule wins over a remembered fact. When a recalled
memory and a `kb_search` result under the in-force filter disagree, the
agent follows the governed document and treats the memory as suspect. The
governed half of that decision is mechanical: the [in-force
predicate](okf-profile.md) excludes retired, expired, and superseded
documents, so a document returned as in force is the current state of what
the team decided. Memory carries no equivalent guarantee: nothing in a
session-memory store proves when a fact was true, and a note can silently
outlive the rule it restates.

When a memory conflicts with an in-force rule, the conflict is input for a
proposal, not an override. The agent routes it through
`kb_propose_memory` or `kb_propose_edit` like any other agent write: a
proposal at or above the confidence threshold from a principal with the
auto-commit capability is committed directly, otherwise it is parked as
pending for an operator to resolve (see [serving.md](serving.md) for the
full write rules). The rule stays in force while the proposal is pending.
A remembered fact never demotes a governed document by itself.

## Write notes as pointers, not copies

A memory that repeats the text of a governed rule goes stale with the rule;
a memory that points at the rule does not. Prefer storing the document id
plus one line of context ("see STD-U-001 for the retry policy") over
copying the policy's text into a note. `kb_get` always resolves an id, even
after expiry, and reports `superseded_by` and the freshness indicator, so
the current state is one call away at the moment it matters. A copied rule
found in memory is a pruning candidate, and a second source of truth in the
meantime.

## Capture into the governed store

How a captured or recalled memory becomes a governed document (provenance
envelope, promotion path) is tracked separately in [issue
#141](https://github.com/knaisoma/data-olympus/issues/141); this page takes
no position on it and changes no behaviour.

## See also

- [`docs/comparison.md`](comparison.md#agent-memory--knowledge-layers-cognee-zepgraphiti-and-peers):
  how Data Olympus compares to memory engines as products.
- [`docs/serving.md`](serving.md): the write pipeline, confidence threshold,
  and pending queue referenced above.
- [`docs/okf-profile.md`](okf-profile.md): the `in_force` predicate and
  freshness semantics.
