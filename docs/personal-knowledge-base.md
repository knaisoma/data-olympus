# Getting started with a personal or scientific knowledge base

This guide is for one person who wants a small, searchable set of notes, such as
lab notes, experiment results or reading notes. You do not need a team, a
governance process or an agent workforce. You need a folder of markdown files,
git, and a few commands. The CLI commands below were run with data-olympus 0.11.4. Later
releases (0.12.x) are expected to behave the same; tell us if they do not.

You need Python 3.13, [`uv`](https://docs.astral.sh/uv/) and git. Install the
tool once (see [the quickstart](quickstart.md#1-install) for other options):

```bash
uv tool install data-olympus
```

## 1. Create a bundle

A bundle is a folder of markdown notes. Create one in a new, empty directory:

```bash
data-olympus init my-notes
```

Expected output:

```
scaffolded my-notes (tiers: universal, tech-stacks, projects, decisions, workflows, tooling; 10 file(s) written, 6 index(es) generated)
```

The scaffold writes example notes so that lint and search work straight away.
Delete the ones you do not need. Read `my-notes/template.md` for the shape of a
note.

## 2. Write one note

Put each research project in its own folder under `projects/`. Create the
folder and a note:

```bash
mkdir -p my-notes/projects/protein-assay
cat > my-notes/projects/protein-assay/EXP-001-buffer-choice.md <<'NOTE'
---
id: EXP-001
type: memory
status: active
tier: T3
title: Buffer choice for the protein assay
description: Why the assay uses phosphate buffer at pH 7.4 and what failed with Tris.
tags: [domain-experiment, assay, buffer]
generated:
  by: "human:me"
  at: "2026-12-01T09:00:00Z"
---
# Buffer choice for the protein assay

Phosphate buffer at pH 7.4 gave stable readings across three runs.
Tris drifted by about 5 percent over an hour.
NOTE
```

The four required fields are `id`, `type`, `status` and `tier`. The rest are
recommended because they improve search and the generated indexes. The full
list is in [adoption.md](adoption.md#2-author-a-bundle) and `SPEC.md`.

### Supported metadata

| Field | Allowed values |
|---|---|
| `id` | Any stable, unique string. It does not change if you move the file. |
| `type` | `standard`, `decision`, `workflow`, `project`, `memory`, `reference` |
| `status` | `draft`, `active`, `deprecated`, `superseded`, `proposed`, `accepted`, `rejected` |
| `tier` | `T1`, `T2`, `T3`, `T4`, `meta` |

Other keys you can use: `title`, `description`, `tags`, `generated`,
`applies_when`, `supersedes`, `superseded_by`, `derived_from`, `contradicts`,
`owner` and `validity`.

### Domain types: the current workaround

The `type` list is fixed, and there is no `experiment` or `paper` type today.
Unknown types are a lint error. Until that changes, pick the closest supported
type and record your own category in `tags`:

- `memory` for observations, results and lab notes
- `reference` for papers, protocols and datasets
- `decision` for choices you made and why
- `project` for the overview note of one research project

The note above uses `type: memory` with the tag `domain-experiment`. Search
finds tags, so you can search for `domain-experiment` later.

### Tiers describe scope, not confidence

A tier says how widely a note applies. It does not say how sure you are, and it
is not a statement about scientific validity.

| Tier | Scope | Example |
|---|---|---|
| `T1` | Everything you do | Your lab-notebook conventions |
| `T2` | One technology or method | How you run a particular assay |
| `T3` | One project | The protein assay notes above |
| `T4` | One component of a project | A single instrument inside that project |
| `meta` | Tooling and housekeeping | Notes about the notes |

You do not need all of them. A small knowledge base can use only `T3`. To record
how reliable a result is, write it in the note body or add a tag of your own,
such as `replicated` or `unreviewed`. The `status` field is about the life of
the note (`draft`, `active`, `deprecated` and so on), so do not use it as a
measure of scientific reliability either.

### Links

Link notes with ordinary markdown links that start from the bundle root, such as
`[the project](/projects/protein-assay/README.md)`. These links become edges in
the graph. Current limitations:

- Wikilinks such as `[[EXP-002]]` are not understood. They are kept as plain
  text, they are not graph edges, and lint does not report them.
- Lint does not check whether a body link points at a file that exists.
- Fields such as `supersedes` take note ids, not paths.

## 3. Lint

```bash
data-olympus lint my-notes
```

Expected output:

```
0 errors across 0 files (10 linted)
```

The first number counts errors, and the count in brackets is the number of notes
checked. The command exits non-zero if there are errors, so you can run it in a
git hook or in CI.

## 4. Commit, start the server and search

The server serves a git repository, so commit the bundle first:

```bash
git -C my-notes init -b main
git -C my-notes config user.name "Local Operator"
git -C my-notes config user.email "operator@localhost"
git -C my-notes add .
git -C my-notes commit -m "docs: first note"
```

Start the server. Its working files go in `.data-olympus`, outside the bundle:

```bash
mkdir -p .data-olympus
KB_MAIN_PATH="$PWD/my-notes" \
KB_INDEX_PATH="$PWD/.data-olympus/kb.db" \
KB_REMOTE_URL="" \
KB_WORKTREE_ROOT="$PWD/.data-olympus/worktrees" \
KB_PENDING_ROOT="$PWD/.data-olympus/pending" \
KB_PUSH_QUEUE_ROOT="$PWD/.data-olympus/push-queue" \
KB_AUDIT_LOG_PATH="$PWD/.data-olympus/audit.log" \
data-olympus-mcp
```

In a second terminal, wait until it is ready, then run one search:

```bash
curl -fsS http://localhost:8080/readyz
curl -fsS "http://localhost:8080/api/v1/search?q=phosphate+buffer&limit=1"
```

The search returns your note first. The `source_commit` is your own commit:

```json
{"hits":[{"id":"EXP-001","title":"Buffer choice for the protein assay","snippet":"# [Buffer] choice for the protein assay\n\n[Phosphate] [buffer] at pH 7.4 gave stable readings across...","type":"memory"}],"source_commit":"<your commit id>","total_returned":1}
```

The bracketed words are the matches. Stop the server with Ctrl+C when you are
done.

## What works without the server

Most of the command line tool needs no server and no MCP client. It reads and
writes files only:

| Command | What it does |
|---|---|
| `data-olympus init` | Scaffold a bundle |
| `data-olympus lint` | Check front matter |
| `data-olympus index` | Regenerate the `index.md` navigation files |
| `data-olympus visualize` | Write a self-contained HTML graph |
| `data-olympus validity-report` | List notes past or near their `validity.valid_until` date |
| `data-olympus import` | Turn existing rule files into a draft bundle |

Search, retrieval and proposals need the running server. You can then reach it
over REST, as above, or over MCP from an agent.

## When one person benefits from the server and MCP

A plain folder, an editor and `grep` are enough for many notes. The server
earns its place when:

- You want an AI assistant to look things up in your notes through MCP, ranked
  by relevance, instead of pasting files into a chat.
- You want an assistant to propose new notes or edits, and you want to review
  each one before it becomes a commit.

"Single writer" means one coordinating server process owns all writes to a
bundle. It does not mean one user. One person with several assistants still
uses one server, and that is what stops two assistants from overwriting each
other. Connecting assistants is covered in [the quickstart](quickstart.md#3-connect-coding-agents).

## Keep approval with you

An assistant can propose a note and park it as pending until a human resolves
it. Defaults do not guarantee that. With no authentication configured, every
caller is fully trusted, including the `resolve` and `auto_commit` permissions,
so an assistant can approve its own work. To make approval human only:

1. Set `KB_AUTH_TOKEN` to a secret only you hold. It creates an `operator`
   principal with every permission.
2. Give each assistant its own token through `KB_AUTH_PRINCIPALS`, and list
   only `read` and `propose` as its permissions. Leave out `resolve` and
   `auto_commit`. This is also what an entry gets if you leave `capabilities`
   out. Without `auto_commit`, an assistant's proposals are always parked as
   pending, whatever confidence it claims.
3. Resolve pending proposals yourself with the operator token (shown below).

Proposals need a write-capable server, and the server only accepts writes when
`KB_REMOTE_URL` is set (the search example above leaves it empty, so it is read
only). For a purely local setup, make a bare git repository as the remote and
push your bundle to it once:

```bash
git init --bare my-notes-remote.git
git -C my-notes remote add origin "$PWD/my-notes-remote.git"
git -C my-notes push origin main
```

Stop the earlier server, then start it again with the remote and the tokens.
Everything is the same as in step 4 except `KB_REMOTE_URL` and the two auth
variables:

```bash
export KB_AUTH_TOKEN="a-long-random-secret-only-you-know"
export KB_AUTH_PRINCIPALS='[{"name":"notes-assistant","token":"another-long-random-secret","capabilities":["read","propose"]}]'
KB_MAIN_PATH="$PWD/my-notes" \
KB_INDEX_PATH="$PWD/.data-olympus/kb.db" \
KB_REMOTE_URL="$PWD/my-notes-remote.git" \
KB_WORKTREE_ROOT="$PWD/.data-olympus/worktrees" \
KB_PENDING_ROOT="$PWD/.data-olympus/pending" \
KB_PUSH_QUEUE_ROOT="$PWD/.data-olympus/push-queue" \
KB_AUDIT_LOG_PATH="$PWD/.data-olympus/audit.log" \
data-olympus-mcp
```

In a second terminal, act as the assistant and propose a note. Even with a
confidence of 0.99 the proposal is parked, because this principal has no
`auto_commit`:

```bash
curl -sS -X POST "http://localhost:8080/api/v1/propose/memory" \
  -H "Authorization: Bearer another-long-random-secret" \
  -H "Content-Type: application/json" \
  -d '{"text":"Tris drifted 5 percent in an hour.","tags":["domain-experiment"],"source_session":"s1","agent_identity":"assistant","confidence":0.99}'
```

The response has `"status":"pending_confirmation"` and a `pending_id`. Copy
the id into a shell variable (replace the example value with your own):

```bash
PENDING_ID="paste-the-pending-id-here"
```

Now check
that the assistant cannot approve it (this returns HTTP 403, and the message
says the principal lacks `resolve`):

```bash
curl -sS -X POST "http://localhost:8080/api/v1/resolve/${PENDING_ID}" \
  -H "Authorization: Bearer another-long-random-secret" \
  -H "Content-Type: application/json" -d '{"decision":"approve"}'
```

Then approve it yourself with the operator token. The response has
`"status":"committed"`:

```bash
curl -sS -X POST "http://localhost:8080/api/v1/resolve/${PENDING_ID}" \
  -H "Authorization: Bearer a-long-random-secret-only-you-know" \
  -H "Content-Type: application/json" -d '{"decision":"approve"}'
```

To list what is waiting, use `GET /api/v1/pending` with either token. Use
`{"decision": "reject"}` to throw a proposal away. Read routes stay open when
authentication is on, so keep the server on a trusted network. The full model
is in [serving.md](serving.md#authentication-and-network-security) and
`SECURITY.md`.

## Visualization today, editing UI later

`data-olympus visualize` already exists. It writes a read-only HTML page that
draws your notes and their links:

```bash
data-olympus visualize my-notes -o my-notes-graph.html --name "My notes"
```

Open the file in a browser. It does not edit anything. An integrated editing
interface does not exist yet. Edit the markdown files in any editor.

## Planned, not released

Reading other people's knowledge bases from your own is planned work. It is an
open RFC, [issue #287](https://github.com/knaisoma/data-olympus/issues/287),
and nothing in it is available in a release. This guide does not depend on it.

## Where to go next

- [adoption.md](adoption.md): the full authoring, import and deployment guide
- [quickstart.md](quickstart.md): installation options, agent setup and Docker
- [serving.md](serving.md): how the server behaves and every setting
- `SPEC.md`: the format specification
