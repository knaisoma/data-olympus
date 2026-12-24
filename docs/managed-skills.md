# Publish a reviewed skill from the KB

An instruction can point directly to a procedure. The author names the skill and its
revision, and the server checks that an operator approved those exact bytes.
A client can then read the procedure without guessing from a search result.

Publishing is optional. It works independently of Agora. The three
[bundled Agora skills](agora-clients.md#agent-skills) keep their own names, permissions
and opt-out. A KB entry cannot replace them.

## 1. Write and review the procedure

Start with a repeated task, for example one identified by `kb_suggest_skills`.
Save the following as `skills/kb-review/SKILL.md` under the KB root.

```markdown
---
id: kb-review
name: kb-review
description: Check a change before review
type: skill
status: active
---
Review the acceptance tests.
```

Choose a unique ID and matching name starting with `kb-`, at most 64 characters
including the prefix. Use lowercase ASCII letters and digits with single hyphens
between words. Use the exact path and case shown above. Only the single Markdown
file is published, up to 32 KiB including frontmatter. There is no script runner,
attachment lookup, installation step or external registry.

Review the complete file through your normal KB process. From the KB root, compute
the digest over the UTF-8 text including frontmatter and the final newline.
This command matches the indexer's conversion of CRLF and CR to LF.

```sh
python -c 'import hashlib, pathlib; print(hashlib.sha256(pathlib.Path("skills/kb-review/SKILL.md").read_text(encoding="utf-8").encode()).hexdigest())'
```

## 2. Approve a revision on the server

After the file is indexed, set the following environment variable and restart
each server. The digest here matches the example above with one final newline.

```sh
export KB_MANAGED_SKILLS='[{"name":"kb-review","sha256":"75954dfdc417e5ae71a8ef8bca5e68aaa2b4b9526113803dd67ad4934c5d2d32"}]'
```

Use a JSON array with up to 32 distinct names and one lowercase SHA-256 per name.
Invalid configuration stops startup. An unset, empty or `[]` setting disables
the managed catalog, its tool and consultation annotations. Only an authenticated
principal with `read` can use it when authentication is configured. Without
authentication, use stdio, an in-process client or a trusted loopback connection.

## 3. Reference it from an instruction

Add a top-level `skill_refs` list to the instruction's YAML frontmatter. Include an
explicit cue in the instruction body so the agent knows when to use the procedure.

```markdown
---
id: REVIEW-01
title: Prepare a change for review
status: active
skill_refs:
  - name: kb-review
    sha256: "75954dfdc417e5ae71a8ef8bca5e68aaa2b4b9526113803dd67ad4934c5d2d32"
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

## Update or withdraw a skill

Review the new file and update both pins. While they disagree, the old instruction
cannot resolve to the new revision. Each request checks the current index. Edits,
moves, removals and supersession take effect on reindex. Validity dates are
checked on each request. Only explicitly active, in-force skills are eligible.
To withdraw approval independently of a KB change, remove the pin and restart
each server. Previously issued links stop working on the next read.

Withdrawal ends catalog publication. The underlying Markdown remains subject to
ordinary KB indexing, search and access rules. Previously downloaded copies
cannot be recalled. Keep secrets out of the KB.
