# Manage skills through the KB

Teams can create, edit and retire Markdown procedures through the same review
process as instructions. Instructions name an exact skill revision so an agent
can read it directly. The server checks the revision on every read.

## Enable team publication

Set `KB_MANAGED_SKILLS=team` once on each server and restart it. After that,
approved changes take effect on reindex without per-skill registration or restarts.
Team mode trusts the committed KB, including direct Git changes. Review existing
skills before enabling it and protect the source repository like your instructions.

The [bundled Agora skills](agora-clients.md#agent-skills) ship with Data Olympus.
Their names, files, permissions and opt-out are independent of KB writes. A team
can publish its own procedure with a distinct `kb-` name. Only a product update
changes the bundled files.

Publishing is optional and works independently of Agora. An unset, empty or
`[]` setting leaves the KB catalog, read tool and consultation annotations off.
With authentication, readers need `read`. Without it, use stdio, an in-process
client or a trusted loopback connection.

## 1. Create a skill

Start with a repeated task, for example one identified by `kb_suggest_skills`.
Use `kb_propose_edit` with `target_path` set to `skills/kb-review/SKILL.md`
and the complete file below as `postimage`. You can also start from the draft
created by `data-olympus init --tiers skills` in a new bundle.

```markdown
---
id: kb-review
name: kb-review
description: Check a change before review
type: skill
tier: meta
status: active
---
Review the acceptance tests.
```

Choose a unique ID and matching name starting with `kb-`, at most 64 characters
including the prefix. Use lowercase ASCII letters and digits with single hyphens
between words. Use the exact path and case shown above. Only the single Markdown
file is published, up to 32 KiB including frontmatter. There is no script runner,
attachment lookup, installation step or external registry.

The writer needs the usual proposal capability. If your deployment overrides
`KB_INDEXED_PREFIXES`, include `skills/` to allow proposals. The normal path
blocks, confidence checks, writing rules and audit log apply. With governed
lane protection on, making a skill active and changing an active skill go to
review even at high confidence. A reviewer uses `kb_resolve_pending` to approve
or reject a pending edit. Pending content stays out of the published catalog.
If governed lane protection is off, a writer with auto-commit permission can
publish active guidance at high confidence without a second review.

By default, only canonical skill manifests are writable under `skills/`.
An explicit prefix such as `skills/` still allows ordinary documents there,
including `skills/onboarding.md`. The filename `SKILL.md` under that directory
is reserved for team skills.

Team mode publishes up to 256 valid, active skills in name order. Only files
in the canonical location are eligible. Check `skills/list` after reindexing.

## 2. Identify the approved revision

From the KB root, compute the digest over the UTF-8 text including
frontmatter and the final newline.
This command matches the indexer's conversion of CRLF and CR to LF.

```sh
python -c 'import hashlib, pathlib; print(hashlib.sha256(pathlib.Path("skills/kb-review/SKILL.md").read_text(encoding="utf-8").encode()).hexdigest())'
```

### Optional fixed approval list

For deployments that require separate operator approval, a fixed list can
replace team mode. Set the following variable and restart each server. The
digest matches the example above with one final newline.

```sh
export KB_MANAGED_SKILLS='[{"name":"kb-review","sha256":"27410260060c7c62e9f86afb2e5ddc6eb72f5ba72e0f204a70716154f041a4e6"}]'
```

Use a JSON array with up to 32 distinct names and one lowercase SHA-256 per name.
Invalid configuration stops startup. In this mode, update the list and restart
each server when approving or withdrawing a revision.

## 3. Reference it from an instruction

Add a top-level `skill_refs` list to the instruction's YAML frontmatter. Include an
explicit cue in the instruction body so the agent knows when to use the procedure.

```markdown
---
id: REVIEW-01
title: Prepare a change for review
type: workflow
tier: meta
status: active
skill_refs:
  - name: kb-review
    sha256: "27410260060c7c62e9f86afb2e5ddc6eb72f5ba72e0f204a70716154f041a4e6"
---
Before requesting review, read the pinned kb-review skill and report which
acceptance tests you ran. If unavailable, flag it to the reviewer.
```

Use at most eight name and digest pairs per rule. Quote the digest so YAML
preserves it as text. A malformed list is ignored as a whole. Repeated identical
pairs on one rule appear once. After reindexing, consult an intent that returns
this instruction, or include its ID among your
[required scoped rules](enforcement.md#scoped-consultations).

## 4. Read the procedure

MCP `kb_consult` and REST `POST /api/v1/consult` include a top-level `skill_refs`
list when returned rules have valid references. Each entry contains `rule_id`,
`name`, `sha256` and `status`. An `available` entry also includes a `uri`.

* With MCP resources, read that exact `skill://kb/<sha256>/<name>/SKILL.md` URI.
  Clients supporting the Skills extension can also discover it with `skills/list`
  and inspect its manifest with `skills/get`.
* With tools only, call `kb_skill_get` with the returned `name` and `sha256`.
  Use `content` only when the response has `status: available`.
* If a reference is `unavailable` or the read fails, report it. Do not silently
  substitute another revision or use a raw KB search result as an approved skill.

References provide guidance. They never run tools, grant permissions, change
ranking or clear the consultation gate. Scope controls which instructions are
returned. Published skills are visible across workspaces to authorized KB readers.

## Update or retire a skill

Propose a replacement at the same path with `kb_propose_edit`. Supply the
current `target_file_hash` for a stale-edit check. After review and reindexing,
team mode publishes the new digest. Propose a separate update to each instruction's
`skill_refs` when you want it to use that revision. Until then, the reference
reports `unavailable`. Old links never follow the new content.

To remove a skill from the catalog, propose changing its status to `deprecated`.
This retains the document, Git history and review record, like retiring an
instruction. For physical removal, delete the file through the KB repository's
normal Git review. The catalog also drops moved, removed or superseded files
on reindex. Validity dates are checked on each request.

The underlying Markdown remains subject to ordinary KB indexing, search and
access rules. Previously downloaded copies cannot be recalled.
