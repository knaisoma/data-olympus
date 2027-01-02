# Enforcement (mandatory consultation gate)

data-olympus can act as an enforced gate for code and architectural decisions,
not only an advisory knowledge base. Enforcement is per-agent: it runs in each
agent's hook surface, driven by a shared policy core in the server.

## Gate policy: only an explicit consult clears the gate

The gate means "the agent explicitly consulted the governing rules for this
work", not merely "an HTTP call to /consult happened recently in this session".
Two kinds of consult are recorded:

- **Explicit consult** (`trigger: "explicit"`, the default): a deliberate
  `kb_consult` MCP call (or a `POST /api/v1/consult` with no `trigger`, since an
  old client sending a bare consult is always a real agent action). Only an
  explicit consult that is still fresh (within `KB_CONSULT_TTL_SEC`) satisfies
  the gate for its `(session_id, workspace)` pair.
- **Prompt-hook consult** (`trigger: "prompt_hook"`): the auto-consult the
  per-agent installers fire on every user turn (Claude/Codex `UserPromptSubmit`,
  Gemini `BeforeAgent`) to inject governing rules into the turn's context. It is
  recorded for audit/compliance and its rules are still injected, but it **never
  clears the gate**. Otherwise every user prompt would refresh the ledger and the
  gate would fire only during autonomous stretches longer than the TTL.

A prompt-hook consult never downgrades a still-fresh explicit consult on the same
`(session, workspace)`: the ledger tracks the last explicit consult separately, so
interleaved prompt-hook consults cannot un-clear a gate an explicit consult
cleared.

`kb_gate_check` only requires a consult for actions the classifier deems
governed. Which explicit consults clear a governed action depends on
`KB_GATE_CLEARANCE`, described in the next section.

Command fragments such as `pip install` count for actions with no file path
(Bash, OpenCode `patch`) and for any action whose tool is not a known file-write
tool (`Write`, `Edit`, `MultiEdit`, `NotebookEdit`, `write_file`, `replace`),
including a request with no tool name. A known file-write tool is classified by
its path, so a document that quotes an install command is not governed for that
reason.

## Clearance is bound to the consulted intent (issue #296)

Under `KB_GATE_CLEARANCE=intent`, the default, a fresh explicit consult clears
only the governed actions its intent covers. A consult about the database schema
no longer clears a `pip install` that follows it inside the TTL.

Each explicit consult records a coverage set computed from its `intent` text:

- the keyword signals (`keyword:<kw>`) the classifier finds in the intent;
- a `command:<fragment>` signal for each governed command fragment the intent
  contains, by the same substring rule the gate applies to a Bash command;
- a `path:<glob>` signal for each whitespace or quote delimited token of the
  intent, computed by the same path matcher the gate applies to `action_path`.
  A quoted span counts as one token, so a path containing spaces can be named.

A consult uses at most the first 4000 characters of `intent` for
classification, coverage and rule retrieval; the rest is ignored. The prompt
hook (`kb-enforce-hook user-prompt`) also posts at most the first 4000
characters of the prompt. Name the paths, commands and topics a consult must
cover at the start of the intent.

Coverage accumulates per `(session_id, workspace)`: several fresh consults on
different topics all count, and each signal expires on its own TTL. A
prompt-hook consult never adds coverage. A governed action is allowed when
EVERY one of its signals is covered by a fresh coverage signal, either directly
or through the family mapping below. An action that is both a dependency
manifest edit and an install command needs both covered; one dependency consult
does that through the mapping.

Path signals are compared by family, the glob with one leading `*/` removed, so
`path:*/go.mod` (a nested `services/api/go.mod`) and `path:go.mod` are the same
family, `go.mod`.

The family mapping lets a topical consult cover the actions it plainly governs,
without the agent reciting file paths:

| Action signal | Covered by any of |
| --- | --- |
| `path:` dependency manifest families (`pyproject.toml`, `package.json`, `requirements*.txt`, `go.mod`, `Cargo.toml`, `pom.xml`) | `keyword:dependency`, `dependencies`, `package`, `library` |
| `command:` built-in install fragments | the same four keywords |
| `path:` families `migrations/*` and `migration/*` | `keyword:migration`, `migrate`, `schema` |
| `path:` families `schema/*`, `schema.sql` and `*.sql` | `keyword:schema`, `migration`, `migrate` |
| `path:` families `Dockerfile` and `docker-compose*.yml` | the same family only |
| `keyword:<kw>` from a Bash action | the same keyword only |

Operator additions (`KB_GOVERNED_EXTRA_*`) have no mapping and are covered by
the same signal only.

**No deadlock.** Every governed action stays clearable: an intent that contains
the action's path exactly as the gate saw it, or the command fragment, or the
keyword, reproduces the action's signal through the same function. A basename
also works for a manifest family that has a bare twin (`Cargo.toml` clears a
nested `crates/x/Cargo.toml`), but not for `pom.xml`, which is governed only
when nested, or for a directory family such as `migrations/*`; name the full
path or use a mapped keyword for those.

**Denial.** The verdict stays `consult_required`, so hooks and installers are
unaffected. The `reason` lists every uncovered signal and ends with one
copy-pasteable `kb_consult(...)` call whose `intent` covers all of them
together, leading with the exact path when a path signal is uncovered and
quoting the command fragment when a command signal is. The path or fragment is
wrapped in a quote character it does not contain, and each argument of the call
is written as a Python string literal, so the call still parses when a path
holds a quote character. The `gate_block` audit
event keeps `status: consult_required` and adds an `uncovered` field holding the
signal list, so `kb_compliance` counts are unchanged and a mismatch is
countable. The pre-tool hook surfaces the server reason after `[KB] BLOCKED:`,
retains workspace and session details when missing, and caps the message at
1200 characters. An absent or empty reason falls back to generic consultation
guidance.

**Audit.** Every `consult` audit event records the consult's coverage set in a
`coverage` field (an empty list when it covers nothing) next to its `trigger`;
`reason` still holds the classifier signals of the intent. `kb enforce report`
reads this field to judge commits by the same rule as the gate (see "Detection
floor" below).

Consultation receipts are available through `kb_audit` and
`GET /api/v1/audit`. A new `consult` event carries `rule_ids` in the
order returned, `kb_commit` from the index that served the rules, and
`rule_revisions` in the same order. Each revision has an `id` and
`content_sha256`, the SHA-256 digest of the UTF-8 indexed Markdown,
including frontmatter. The index normalizes line endings on ingest.
A consult with no rules records empty arrays. A non-governed consult records
the current index commit. Older audit events report these fields as null.
The receipt stays with the event when another consult replaces the session's
entry in the enforcement ledger.

**Not a security boundary.** An agent can name every keyword in one intent and
cover everything. The gate makes consulting the governing rules the path of
least resistance; it does not authenticate intent. A consult still retrieves
the rules for the intent it states, so an over-broad intent returns a broad
rule set.

**Migration.** `KB_GATE_CLEARANCE=pair` restores the earlier rule exactly: any
fresh explicit consult for the `(session_id, workspace)` pair, governed or not,
clears every governed action. A ledger written before this change has no
recorded coverage, so under `intent` a session that consulted before the
upgrade needs one new consult before its next governed action.

## Retrieval is hard-filtered to the in-force class (issue #109)

The rules `kb_consult` returns for a governed intent are retrieved with
`in_force=true` (see `docs/serving.md`'s `in_force` section for the full
predicate), unconditionally: this is not a caller-facing parameter. So an
unreviewed agent-written memory (`status: proposed`, stamped automatically by
`kb_propose_memory`), a superseded/deprecated/rejected decision, an expired or
upcoming document, or a document under the memory-inbox prefix can never be
handed back as "the" governing rule for a decision, no matter what its
frontmatter claims. A document with no `status` field (or one outside the
in-force class) is likewise never returned here, even though it may still
surface via plain `kb_search`/`kb_get`.

## Scoped consultations

When a release review always needs the rollback rule, a search for the feature
name may miss it. An operator can name that rule in `KB_CONSULT_SCOPES`.
The server looks up required IDs directly before ranking other results.

For example, set the variable to this JSON after reviewing the referenced IDs.

```json
[
  {"required": ["STD-U-001"]},
  {"workspace": "shop", "stacks": ["python"], "required": ["SHOP-001"]},
  {"workspace": "shop", "component": "checkout", "step": "release",
   "required": ["CHECKOUT-ROLLBACK"]}
]
```

With a policy, include an entry for each supported workspace and component
pair. Omit `component` for the workspace itself. An omitted `step` matches
every step. If a component has only a release entry, requesting another step
for that component returns `unknown_scope`. All matching entries contribute
requirements and stacks, including
the global and workspace entries. The combined limit is 100 distinct required
IDs and 16 stacks per selection. Invalid configuration fails at startup.

Pass this object to `kb_consult` or `POST /api/v1/consult`.

```json
{
  "workspace": "shop",
  "source_session": "release-check",
  "agent_identity": "reviewer",
  "intent": "Can the new checkout go live?",
  "scope": {"component": "checkout", "step": "release", "limit": 5}
}
```

* Omit `scope` for the existing behavior. With a scope, an explicit consult
  searches even when the intent has no classifier keyword. The classifier
  still determines `is_governed_decision` and intent coverage. Scope selects
  guidance within the caller's corpus. It provides no access control.
* Use a workspace slug, with an optional component slug. Steps are `general`
  (default), `plan`, `design`, `implement`, `test`, `review`, `release` and
  `operate`. Slugs start with an ASCII letter, digit or underscore and can
  also contain dots and hyphens, up to 100 characters.
* The scope includes `universal/`, `decisions/`, `workflows/`, the selected
  `tech-stacks/<stack>/` trees, the project and only the named component.
  With no policy, scoped searches work without stacks or mandatory IDs.
* The first entries of `rules` match `required_ids` in order, from universal
  through stack, project and component. They have a neutral score. Read
  the full rule with `kb_get` before applying it. Optional hits follow.
  The optional filters `tier` (`T1` through `T4`), `doc_type` and `limit`
  (1 through 100, default 5) leave the required set intact.
* If `truncated` is true, repeat the request with a larger `scope.limit`
  and set `scope.expected_commit` to the returned `kb_commit`. The expanded
  result replaces the first one. At 100, narrow the optional filters or
  query. A local bundle without Git uses its index generation as the revision.
* Stop on `unresolved`. For `revision_changed`, consult again from scratch.
  Check the selection for `unknown_scope`, `empty_query` or
  `explicit_required`. Ask the operator to resolve `required_unavailable`,
  `required_conflict`, `policy_limit` or `index_unavailable`.
  Conflict detection uses declared `contradicts` edges between required
  IDs. Both sides of a conflict remain visible for review. Other unresolved
  results return no rules. All unresolved results have zero TTL, create no
  ledger entry and grant no new clearance. An enabled audit log records a separate
  `consult_unresolved` event. An unresolved consult leaves earlier clearance
  for the same session and workspace unchanged until its original expiry.
  The default intent gate still checks action coverage. In legacy `pair` mode,
  prior clearance covers the pair for its remaining lifetime.

## Review-only feedback

Feedback is off by default. To enable it on an authenticated writable
server, point `KB_CONSULT_FEEDBACK_PATH` at a dedicated SQLite file in a
private state directory outside the corpus, for example
`/state/feedback/consult.db`. Use a separate principal for each person and
agent. Voting requires `record_event` and summary access requires `resolve`.
Read-only replicas omit both tools and routes.

1. For a scoped consult, request `"feedback": true` inside `scope`. If
   eligible, the caller receives a private `feedback_receipt` bound to
   the authenticated principal and returned document revisions. Receipts
   live in that server process for up to one hour or 1,024 consultations
   requesting feedback. Consult again after a restart or if the receipt
   expires. Keep the receipt private.
2. Submit the following object as the `vote` argument to
   `kb_consult_feedback`, or as the body of `POST /api/v1/consult/feedback`.
   Use the returned receipt and one ID from `rules`.

   ```json
   {"receipt": "<feedback_receipt>", "document": "CHECKOUT-ROLLBACK",
    "rating": "helpful", "reason": "useful_example"}
   ```

   Ratings are `helpful` and `unhelpful`. Reasons are `wrong_scope`,
   `outdated`, `unclear`, `useful_example` and `other` (default).
   Check `recorded` before relying on submission.
3. Review `kb_feedback_summary` or `GET /api/v1/consult/feedback` weekly.
   The report shows the 100 most common groups by document ID, content
   hash, lifecycle step, principal kind, rating and reason. Check
   `truncated` for omitted groups. Compare recurring concerns against
   the current revision with `kb_get` and use `kb_curate` to plan edits.

The latest vote per principal, document revision and step replaces earlier
votes. The private file retains those votes and a hash of each principal's
kind and name until the operator removes the data. Treat it as sensitive.
The store omits prompts, session IDs, receipt tokens and free text.
Missing votes convey no preference. Ratings never change ranking, governing
rules, gate clearance or approvals.

## Server endpoints

- `POST /api/v1/consult`: record a consultation for `(source_session, workspace)`
  and return the governing rules for an intent. Body:
  - `workspace`
  - `intent`
  - `source_session`
  - `agent_identity`
  - `scope` (optional object, see [Scoped consultations](#scoped-consultations))
  - `trigger` (optional; `"explicit"` default, or `"prompt_hook"` for an
    installer auto-consult; see the gate policy above). Omitting it is treated as
    `"explicit"` for backward compatibility.
- `POST /api/v1/gate/check`: verdict (`allow` | `consult_required`) for a pending
  code action. Body:
  - `workspace`
  - `session_id`
  - `tool_name`
  - `action_path`
  - `action_diff` (optional)

  The response echoes `session_id` and `workspace` (the exact gate key) alongside
  the verdict and reason, so a blocked MCP caller can build the clearing
  `kb_consult` call without guessing the session id. When blocked, `reason`
  contains a copy-pasteable `kb_consult(...)` instruction and, under intent
  clearance, the uncovered signals and an intent that covers them.
- `GET /api/v1/compliance`: aggregated enforcement-event counts.

The same three are exposed as the `kb_consult`, `kb_gate_check`, and
`kb_compliance` MCP tools.

Over REST, `scope` accepts an object or null. The other fields must be JSON
strings when present, with null also accepted for `action_path`.
Any other value is refused with HTTP 400 naming the field, and nothing is
recorded (issue #310). `kb_audit` and `kb_compliance` (MCP and REST) skip an
audit line they cannot read, such as one an earlier release accepted with a
numeric field, and report how many in a `skipped` count instead of failing.

## Configuration

- `KB_CONSULT_TTL_SEC` (default 300): how long a consultation stays fresh.
- `KB_GATE_CLEARANCE` (default `intent`): what a fresh explicit consult clears.
  `intent` clears only the governed actions the consult's intent covers (see
  above); `pair` clears every governed action for the `(session_id, workspace)`
  pair, the behaviour before issue #296. Case-insensitive; blank means unset;
  any other value fails startup naming the setting.
- `KB_ENFORCE_FAIL_MODE` (default `open`): hook behaviour when the server is
  unreachable. `open` allows the action with a warning; `closed` blocks it.

## Installing the Claude Code gate

```bash
kb enforce install --agent claude-code   # idempotent; backs up settings first
kb enforce status                        # show install state, tier, version
kb enforce doctor                        # verify the wiring reaches the server
kb enforce uninstall --agent claude-code # surgical removal of the managed block
```

The installer writes a managed hook block (SessionStart, UserPromptSubmit,
PreToolUse, Stop) into `~/.claude/settings.json`, tagged so re-runs never
duplicate entries and uninstall never touches operator-authored settings.

`kb enforce doctor` verifies more than endpoint reachability. It also checks that
the managed marker at the current shim version is present in the live settings
file, that the hook dispatcher (`bin/kb-enforce-hook`, or the OpenCode plugin
file) exists and is executable, and it WARNS and fails when the dispatcher path
resolves inside a `.worktrees/` or `.claude/worktrees/` checkout: an install
performed from a worktree dangles after the worktree is pruned and then silently
fails open. If doctor warns about a worktree install, re-run
`kb enforce install` from the main checkout.

## Per-agent providers

Enforcement is installed per agent. Each agent has its own hook or
instructions surface, so the strength of the gate (its "tier") varies. The
tiers below are honest about what each surface can and cannot block.

| Agent | Tier | What it does |
|---|---|---|
| Claude Code | hard | PreToolUse hook blocks governed `Edit`/`Write`/`MultiEdit`/`NotebookEdit`/`Bash` (exit 2 deny). |
| Codex | hard | PreToolUse hook blocks governed `Edit`/`Write`/`MultiEdit`/`Bash` (exit 2 deny). See the trust note below. |
| Gemini | hard | BeforeTool hook blocks governed `write_file`/`replace`/`run_shell_command` (JSON-stdout deny). |
| OpenCode | hard (with caveat) | `tool.execute.before` plugin throws to abort governed `edit`/`write`/`patch`/`multiedit`/`bash`. See caveats below. |
| Copilot CLI | soft | Managed instructions block (advisory) plus MCP; compliance is observed via the audit log, not blocked. |
| Copilot IDE | soft | Managed instructions block in `.github/copilot-instructions.md` (advisory + audit, not blocking). Repo-scoped. |
| Antigravity | hard (with caveat) | PreToolUse hook blocks governed `write_file`/`edit_file`/`run_command` (JSON-stdout deny, exit 0). User/workspace hooks fail open on execution errors. See below. |

### Install commands

```bash
kb enforce install --agent codex        # hard, ~/.codex/hooks.json (merges)
kb enforce install --agent gemini       # hard, ~/.gemini/settings.json
kb enforce install --agent opencode     # hard, ~/.config/opencode/plugin/
kb enforce install --agent copilot-cli  # soft, ~/.copilot/copilot-instructions.md
kb enforce install --agent copilot-ide  # soft, .github/copilot-instructions.md (current repo)
kb enforce install --agent antigravity  # hard, ~/.gemini/config/hooks.json (merges)

kb enforce install --all                # install every supported provider at once
kb enforce status                       # fans out across all agents, one line each
```

`kb enforce status` with no `--agent` reports the install state, tier, and
version for every registered provider. `kb enforce install --all` installs
every supported provider into its default target and skips any provider that
is later registered as unsupported again, printing a per-agent tier summary.
The command returns a nonzero exit code if a supported provider fails. Other
providers may already be installed. If OpenCode is unavailable or its version
cannot be detected, set `KB_OPENCODE_MAJOR=1` or `2` to match your target
installation and retry. Use `--agent` to install a single provider instead.

### Codex trust note

Installing the Codex PreToolUse hook means Codex will prompt you to TRUST the
hook on its first run. Approve that prompt, or start Codex with
`--dangerously-bypass-hook-trust` for vetted automation. The trust hash
persists under `[hooks.state]` in `~/.codex/config.toml`, so you are only
prompted once per hook version. The installer MERGES the managed block into an
existing `~/.codex/hooks.json`, preserving any operator-authored hooks.

### Gating-coverage caveats

These caveats are deliberate and documented, not bugs:

- Codex gates `Edit`, `Write`, `MultiEdit`, AND `Bash`. Bash is gated so a
  shell-driven write or a dependency-install command run through Bash does not
  bypass the gate. (Bash carries no file path, so only diff/command signals such
  as install commands classify it; see the path note below.)
- Claude Code gates `Edit`, `Write`, `MultiEdit`, `NotebookEdit`, and `Bash`.
  The tool matchers are anchored (`^(...)$`) so they match exactly those tool
  names and do not substring-match unrelated tools such as `BashOutput`.
- OpenCode gates `edit`, `write`, `patch`, `multiedit`, and `bash`, but
  batch-tool writes are not gated. The plugin gates `bash` specifically to
  narrow this gap. Note that `bash` and `patch` actions carry no file path, so
  path-governed rules cannot classify them: for those two tools the gate keys off
  the command/patch content (passed as `action_diff`), not a file path.
  The OpenCode plugin resolves the workspace key to the main git worktree
  basename (the same worktree-invariant key every other surface uses), so a
  consult recorded from the main checkout clears the OpenCode gate too; it no
  longer sends the raw absolute directory path (which could never match a
  consult keyed by basename).

### Copilot IDE is repo-scoped (CWD side effect)

`copilot-ide` is SOFT (advisory plus audit, not blocking) and repo-scoped: it
writes `.github/copilot-instructions.md` relative to the CURRENT repo. Because
of this, `kb enforce install --all` creates or edits
`.github/copilot-instructions.md` in the CURRENT working directory, a
CWD-dependent side effect, unlike the home-rooted providers (Claude, Codex,
Gemini, OpenCode, Copilot CLI) whose targets live under `~`. Run `--all` from
the repo whose Copilot IDE instructions you intend to manage.

### Antigravity (hard, with a fail-open caveat)

Run `kb enforce install --agent antigravity` to install a named hook in
`~/.gemini/config/hooks.json`. To test one workspace, use
`--settings .agents/hooks.json` with install, doctor and uninstall from the
project root. An existing hook with the same name keeps its name and handlers.
The installer picks an unused name and uninstall removes only tagged handlers.

`PreInvocation` consults the KB before each model call. The same prompt can
appear in several calls. Automatic consultations provide context. Only an
explicit consultation with matching coverage clears the gate.
`PreToolUse` matches `write_file`, `edit_file` and `run_command` by exact name.
The dispatcher blocks an action by exiting successfully and returning
`{"decision":"deny","reason":"..."}` with the server's explanation.

The [Antigravity hook contract](https://antigravity.google/docs/hooks/)
documents that user and workspace hooks can fail open on execution errors.
A missing dispatcher, timeout or invalid response can let the action proceed.
Error handling [varies by CLI version](https://antigravity.google/docs/changelog/).
Run `kb enforce doctor --agent antigravity` after installation or upgrades.
It checks the endpoint, the enabled gate, the matcher, the installed command
and version, and whether the dispatcher is executable and outside a temporary
worktree. Use `/hooks` in the client to confirm it loaded the entry.

## Leaving a capped instruction file

Many teams arrive with an always-loaded instruction file (`CLAUDE.md`,
`AGENTS.md` and the like) that has outgrown the size cap their agent applies.
The hooks above are the replacement for most of what that file carries. They
deliver the governing rules for each turn, chosen from the request in hand, so
the rules no longer have to sit in the file all the time. Nothing in the server
changes for this; it is a way to use what the installers already add.

To migrate:

1. Move each rule into the corpus as its own document, with `applies_when` set
   so it is retrieved for the work it governs (see the
   [adoption guide](adoption.md#3-migrating-an-existing-rule-corpus) for the
   importer).
2. Cut the instruction file down to a short pointer: where the server is, and
   the habit of calling `kb_consult` before governed work. This is the only part
   that has to stay always loaded, because something must tell the agent the
   server exists. `kb_consult` returns in-force rules only, so retired rules
   never come back.
3. Run `kb enforce install --agent <agent>` (or `--all`) so the hooks deliver
   the rules. What each agent gets:

| Agent | Rules delivered each turn | Governed edits |
|---|---|---|
| Claude Code, Codex | `UserPromptSubmit` prompt hook injects the governing rules | `PreToolUse` hook denies a governed edit until an explicit consult covers it (hard) |
| Gemini | `BeforeAgent` prompt hook injects the governing rules | `BeforeTool` hook denies a governed edit until an explicit consult covers it (hard) |
| OpenCode | No prompt hook; the agent relies on the pointer and its own `kb_consult` calls | `tool.execute.before` plugin aborts a governed edit until an explicit consult covers it (hard, with caveats) |
| Copilot CLI, Copilot IDE | No prompt hook; a managed instructions block asks the agent to consult | Advisory only (soft): nothing blocks an edit, and compliance is observed through the audit log |
| Antigravity | `PreInvocation` injects any governing rules returned by the prompt consultation | `PreToolUse` hook denies a governed edit until an explicit consult covers it (hard, but user/workspace hooks fail open on execution errors) |

For the soft tier, the pointer in the instructions block is the delivery
mechanism, so keep it clear and short there. Copilot teams get the corpus and
the audit trail, but not per-turn injection or a block.

### Refresh guidance after compaction

The Claude Code and Codex hooks add one reminder when `SessionStart`
reports `source=compact`. It also appears when Agora is off or unreachable.
The reminder makes no request and cannot guarantee that an agent acts on it.
A search can refresh an article. A governed edit still requires the
explicit consultation described above.

For clients without that hook, add this sentence to the instruction file.

> After compaction, repeat `kb_search` with `in_force=true` or call
> `kb_consult` again before relying on earlier guidance, even if the only
> step left is the final answer.

To check the effect, use a test article and replace it with a new ID and
a unique marker after the first lookup. Try compaction once mid-task and
again in a separate session just before the final answer. Keep the model,
instruction and threshold fixed while comparing runs with and without
the reminder. Include a run without compaction. Check the server log for
a fresh lookup and the answer for the new ID and marker, without another
user prompt.

### Open question: how often is a rule needed before it is retrieved?

Per-turn delivery follows what the prompt describes. A rule that matters to a
step the prompt does not mention (for example a testing rule when the prompt
only says "add a field") can be missed until the agent makes its own consult,
and the pre-tool gate then stops a governed edit until it does. How often an
agent needs a rule before its turn's consult has retrieved it is worth
measuring, and no measurement exists yet. Until one does, treat the pointer and
the consult habit in the instruction file as the backstop for this case.

## Detection floor (un-hookable agents)

### Why it exists

Some agents cannot be hard-gated locally. Closed IDE apps such as
Copilot-in-VS-Code expose no local hook, instructions, or MCP
surface that the installer can wire, so a PreToolUse-style deny is impossible
for them. What every agent does share is git: every governed change eventually
becomes a commit. Git is therefore the common chokepoint. The detection floor
uses it not to block (the gating tiers above already do that where they can)
but to detect governed changes that have no consultation on record and report
them, so an un-hookable agent's work is at least observable after the fact.
It is also the backstop for gated agents whose hooks fail open (Antigravity
user/workspace hooks): a crashed dispatcher leaves no block, but the commit
still lands in git.

### `kb enforce report` (alias `data-olympus report`)

```bash
kb enforce report [--workspace W] [--range A..B | --since S] \
                  [--window-sec N] [--json] [--fail-on-unverified] [--staged]
```

`data-olympus report` is the same command (the `kb enforce report` route
delegates straight to it). The report parses governed commits from `git log`
(reusing the same path classifier the gates use), then correlates them against
`consult` events fetched from `GET /api/v1/audit`.

A governed commit is judged by the gate's clearance rule, read from
`KB_GATE_CLEARANCE` in the environment where the report runs:

- Under `intent` (the default), the commit is verified only when the explicit
  consults inside its window together cover every signal of its governed
  paths, by the same coverage and family rules as the live gate. Consults in
  the window combine as fresh consults do at the gate, and a prompt-hook
  consult covers nothing. An unverified commit lists its uncovered signals
  (`uncovered` in `--json`).
- A `consult` audit row written before coverage was recorded has no `coverage`
  field, so what it covered is unknown. When such a row is in the window and
  the recorded coverage does not settle the commit, the commit is verified by
  timing alone, as before, and the report says so: a `TIMING ONLY` line in the
  text output and the commit's sha in `timing_only` in `--json`.
- Under `pair`, any consult in the window verifies the commit, the behaviour
  before coverage was recorded.

The `--json` output also carries `clearance`, the rule it applied.

Flags:

- `--workspace W`: workspace label to correlate against (defaults to the main
  git worktree basename, identical from the main checkout and any linked
  worktree; falls back to the current directory name outside a git repository).
- `--range A..B`: a git revision range to scan (for example `HEAD~5..HEAD`).
- `--since S`: a git `--since` window when no `--range` is given.
- `--window-sec N`: the correlation window, in seconds, around each commit.
- `--json`: emit machine-readable JSON instead of the text summary.
- `--fail-on-unverified`: exit non-zero when an unverified governed change is
  found (see exit codes).
- `--staged`: classify the staged diff instead of `git log` (used by the
  pre-commit block hook).

Exit codes:

- `0`: normal completion (including the case where unverified changes exist but
  `--fail-on-unverified` was not passed).
- `3`: returned only with `--fail-on-unverified`, when at least one unverified
  governed change is found.
- `2`: a git error (for example a bad `--range`), or a `KB_GATE_CLEARANCE`
  value other than `intent` or `pair`. The command does not mistake a git
  failure for a clean repo.

### The opt-in git hook

```bash
kb enforce install --agent git           # post-commit WARN hook (detection only)
kb enforce install --agent git --block   # pre-commit hook that fails the commit
kb enforce uninstall --agent git         # surgical removal of the managed block
```

`kb enforce install --agent git` installs a post-commit hook that WARNs: it
cannot block (post-commit runs after the commit is already made), so it is pure
detection. `kb enforce install --agent git --block` instead installs a
pre-commit hook that fails the commit when the staged diff contains an
unverified governed change.

The git hooks are repo-scoped: they live in `.git/hooks` of the current repo,
not under `~`. The installer merges its managed block into any existing hook
content (preserving operator-authored lines) and uninstall removes only the
managed block. The git provider is opt-in: it is NOT installed by
`kb enforce install --all`. You must ask for it explicitly with `--agent git`.

### Requirement: `data-olympus` must be on PATH

Both `kb enforce report` and the git hooks call the `data-olympus` console
script. It must be on PATH at run time (for `report`) and at commit time (for
the hooks). Install the package, or activate the venv, so the script resolves.
A GUI git client whose environment lacks the venv PATH will see the warn hook
print `command not found` (harmless: the commit still lands), or, for the
`--block` pre-commit hook, fail the commit because the gate cannot run.

### Honest limits

Correlation is best-effort by workspace plus time window, not a hard
session-to-commit link. State the limits plainly:

- False positives (a governed change reported as unverified when a consult did
  happen): a consult recorded in a different session, a consult that fell
  outside the time window, or a consult recorded under a different workspace
  label.
- False negatives (a governed change that goes unreported): a change whose path
  the classifier does not consider governed, or a commit judged by timing only
  against a consult row written before coverage was recorded.
- The window is not a session. A consult by another agent in the same
  workspace and window counts toward a commit's coverage, where the live gate
  counts only the acting session's consults.
- `KB_GATE_CLEARANCE` is read where the report runs, not from the server. Set
  it to the server's value, or the report applies a different rule than the
  gate.

When the audit endpoint is unreachable, the command degrades to warn: it lists
the governed changes it found and marks the consult state as unknown rather
than crashing. A post-commit warn hook never crashes a commit. The
`--staged`/`--block` gate requires a consult within the window that covers the
staged governed paths (any consult in the window under `pair`), so neither a
stale consult (outside the window) nor one about another topic lets a governed
commit through.

## Hardening and observability (slice 4)

Slice 4 closes the enforcement follow-ups: it makes the compliance audit
capture gate bypass and degradation, feeds the gate a richer classification
signal, completes the installer CLI, persists the consultation ledger, and adds
a changelog CI gate.

### `gate_bypass` and `gate_degraded` are now recorded

Two new enforcement events make non-compliant or degraded paths observable:

- `gate_bypass`: recorded once per unverified governed change. `data-olympus
  report --emit-events` (and the post-commit git warn hook, which now passes
  `--emit-events`) post one `gate_bypass` per unverified governed change found
  in the scanned range.
- `gate_degraded`: recorded by the pre-tool hook when the gate is REACHABLE but
  degraded (a non-2xx response or an unparseable body). The hook does NOT record
  `gate_degraded` on a full connection failure: it cannot phone home when the
  server is down, so a hard outage leaves no degraded event (the action still
  fails open with a warning, per `KB_ENFORCE_FAIL_MODE`).

`kb_compliance` (and `GET /api/v1/compliance`) now surface both event types in
its aggregated counts. A new auth-guarded `POST /api/v1/audit/event` endpoint
(and the matching `kb_record_event` MCP tool) lets clients append these events.
The endpoint accepts ONLY `gate_bypass` and `gate_degraded`, so a client cannot
forge `consult`, `gate_allow`, or `gate_block` rows. Body:

- `event_type` (must be `gate_bypass` or `gate_degraded`)
- `workspace`
- `agent_identity`
- `source_session`
- `reason`

### Richer gate signal: `action_diff` + word-boundary classifier

The pre-tool hook now sends `action_diff` to the gate: the change content (a
Write's content, an Edit's new string, or a Bash command), capped at 4000
characters so the gate body stays bounded. With this content the classifier can
do two new things:

- Word-boundary keyword matching: keywords are matched on word boundaries, so
  "authored" no longer matches the "auth" keyword and "standardize" no longer
  matches "standard". This removes a class of substring false positives.
- Dependency-install command signals: install commands (`pip install`, `uv
  add`, `npm install`, `apt install`, `brew install`, `go get`, `cargo add`,
  and similar) in `action_diff` are recognized as governed. This lets the
  classifier handle Bash/shell governed actions, which carry their intent in the
  command rather than a file path.

To exercise this, Codex and Claude now also gate the `Bash` tool (added to the
PreToolUse matcher alongside the edit tools).

### `kb enforce install --mode off|soft|hard`

The installer now takes a `--mode` flag:

- `hard` (default): the full gate, including the blocking pre-tool gate.
- `soft`: installs the consult and inject hooks only (SessionStart,
  UserPromptSubmit), with NO blocking pre-tool gate.
- `off`: uninstalls the managed hooks.

`soft`/`hard` apply to the hook-file providers Claude, Codex, and Gemini. The
fixed-tier providers (OpenCode, Copilot CLI, Copilot IDE) accept `off` (to
uninstall) and note that `soft`/`hard` have no effect on their fixed tier:
`kb enforce install --agent opencode --mode soft` prints that note and installs
the hard gate.

### Persisted consultation ledger

The consultation ledger now persists to `KB_LEDGER_PATH` (default
`/state/ledger.json`), so recorded consultations survive a server restart. It
loads the file on startup and rewrites it atomically on every record. With no
path configured it stays purely in-memory (the original behavior), and a
corrupt or unreadable file degrades to empty (with a logged warning) rather than
crashing.

### Friendly PATH hint for `kb enforce report`

`kb enforce report` now prints a friendly hint and exits 127 when
`data-olympus` is not on PATH, instead of leaking a raw `command not found`. The
message points the operator at installing the package or activating its venv.

### Changelog CI gate

CI now guards that a pull request changing functional paths (`src/`, `bin/`,
`deploy/`, or `SPEC.md`) also updates `CHANGELOG.md`. The guard is skippable by
adding a `no-changelog` label to the PR. Docs-only and tests-only changes do not
trip the guard.
