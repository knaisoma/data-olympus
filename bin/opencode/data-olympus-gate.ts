// data-olympus-enforce (managed) v3 -- installed by `kb enforce install --agent opencode`.
// Gates file-mutating tools through the data-olympus gate. Remove via
// `kb enforce uninstall --agent opencode`.
import { execFile, execFileSync } from "node:child_process"
import { basename } from "node:path"
import type { Plugin, Hooks } from "@opencode-ai/plugin"
import type { Plugin as CurrentPlugin } from "@opencode/plugin"

// The installer binds the CLI path. Never resolve an executable in the project.
const AGORA_CLI: string = "__DATA_OLYMPUS_CLI__"
const ENDPOINT = process.env.KB_ENDPOINT ?? "http://localhost:8080"
const FAIL_MODE = process.env.KB_ENFORCE_FAIL_MODE ?? "open"
const TOKEN = process.env.KB_AUTH_TOKEN ?? ""
// Gate mutating tools. "bash" is included because shell-driven writes surface as bash.
const GATED = new Set(["edit", "write", "patch", "multiedit", "bash", "shell"])

// Resolve the workspace key the SAME way bin/kb-enforce-hook's resolve_workspace
// does: the MAIN git worktree basename (worktree-invariant, so a consult recorded
// from the main checkout clears the gate from any linked worktree too), matching
// the basename key used by every other surface. Falls back to the basename of the
// worktree/directory path, then the raw path, so the key is never empty.
// Previously this sent the raw absolute `worktree ?? directory` path, which could
// never match consults recorded under the basename key everywhere else.
export function resolveWorkspace(dir: string): string {
  try {
    const out = execFileSync("git", ["-C", dir, "worktree", "list", "--porcelain"], {
      encoding: "utf-8",
      stdio: ["ignore", "pipe", "ignore"],
    })
    // First NON-bare worktree record; the main worktree is listed first. Skip a
    // leading bare record (a bare repo's first entry is the bare git dir).
    let path: string | undefined
    let bare = false
    for (const line of out.split("\n")) {
      if (line.startsWith("worktree ")) {
        path = line.slice("worktree ".length)
        bare = false
      } else if (line === "bare") {
        bare = true
      } else if (line === "") {
        if (path && !bare) return basename(path)
        path = undefined
        bare = false
      }
    }
    if (path && !bare) return basename(path)
  } catch {
    // not a git repo / git unavailable -> fall through to basename of the path
  }
  return basename(dir) || dir
}

function createHooks(directory: string, worktree?: string) {
  const workspace = resolveWorkspace(worktree ?? directory)
  // A title request can race the working request. Share one startup, then
  // retain only a safety reminder, never stale permissions, counts or IDs.
  const reminders = new Map<string, Promise<string>>()
  const completed = new Set<string>()
  return {
    "experimental.chat.system.transform": async (input: { sessionID?: string }, output) => {
      const session = input.sessionID
      if (!session || !AGORA_CLI.startsWith("/")) return
      const prior = reminders.get(session)
      if (prior) {
        const reminder = await prior
        if (reminder && !output.system.includes(reminder)) output.system.push(reminder)
        return
      }
      if (reminders.size >= 256) {
        // Only a completed check with no safety reminder may be forgotten.
        const oldest = completed.values().next()
        if (oldest.done) {
          output.system.push("Pause Agora work. Check ownership and restart OpenCode before joining.")
          return
        }
        completed.delete(oldest.value)
        reminders.delete(oldest.value)
      }
      // Use the same time-bounded status and consent logic as the other clients.
      const startup = new Promise<string>((resolve) => {
        execFile(AGORA_CLI, ["agora", "status", "--agent", "opencode", "--attend",
          "--parent", String(process.pid)], {
            cwd: directory, timeout: 1900, maxBuffer: 16384,
            env: { ...process.env, KB_AGORA_HOOK_SESSION: session },
          },
          (err, stdout) => {
            // The CLI flushes stop instructions before confirming them. It can
            // be interrupted while waiting for the confirmation response.
            const line = stdout.trim()
            if (err) {
              if (!line.startsWith("Agora is on for ") || /[\r\n]/.test(line)) return resolve("")
              resolve(line + " Pause work and verify the session notices before continuing.")
            } else {
              // Preserve successful output exactly. Ordinary checks can be
              // evicted, while a real stop instruction keeps its reminder.
              resolve(line)
            }
          })
      })
      reminders.set(session, startup.then(line => {
        if (line.includes("Pause Agora work")) {
          return "Pause Agora work. Another worker may own this session. Do not act on its assignments."
        }
        if (/Pause (all )?work|Stop work on these hand-overs/.test(line)) {
          return "Pause work until you verify current Agora notices and handover ownership."
        }
        completed.add(session)
        return ""
      }))
      const status = await startup
      if (status.startsWith("Agora is on for ") && !/[\r\n]/.test(status)) output.system.push(status)
    },
    "tool.execute.before": async (input, output) => {
      if (!GATED.has(input.tool)) return
      const headers: Record<string, string> = { "content-type": "application/json" }
      if (TOKEN) headers["authorization"] = `Bearer ${TOKEN}`
      // action_diff: the change content, so the gate classifier sees a real signal
      // for bash (the command) and patch (the diff) which carry no file path.
      // Capped at 4000 chars to bound the request body (mirrors kb-enforce-hook).
      const args = output.args ?? {}
      const rawDiff =
        (args.content ?? args.newString ?? args.new_string ?? args.command ?? args.patch ?? "") as string
      const actionDiff = typeof rawDiff === "string" ? rawDiff.slice(0, 4000) : ""
      let verdict: string | undefined
      try {
        const res = await fetch(`${ENDPOINT}/api/v1/gate/check`, {
          method: "POST",
          headers,
          body: JSON.stringify({
            workspace,
            session_id: input.sessionID,
            tool_name: input.tool,
            action_path: (args.filePath ?? args.path) ?? "",
            action_diff: actionDiff,
          }),
          signal: AbortSignal.timeout(5000),
        })
        if (!res.ok) {
          if (FAIL_MODE === "closed")
            throw new Error(`data-olympus gate HTTP ${res.status}; blocking (fail-closed)`)
          return
        }
        verdict = ((await res.json()) as { verdict?: string }).verdict
      } catch (err) {
        if (err instanceof Error && err.message.startsWith("data-olympus gate")) throw err
        if (FAIL_MODE === "closed")
          throw new Error(`data-olympus gate unreachable; blocking (fail-closed)`)
        return // fail open
      }
      if (verdict === "consult_required") {
        // Actionable deny: echo the exact workspace key and session id (the one
        // value the agent cannot guess) so the clearing call is copy-pasteable.
        throw new Error(
          `BLOCKED by data-olympus: '${input.tool}' is a governed change with no ` +
          `explicit consultation on record. Call ` +
          `kb_consult(workspace='${workspace}', source_session='${input.sessionID}', ` +
          `intent='<what you are doing>') then retry.`,
        )
      }
    },
  } satisfies Hooks
}

export const DataOlympusGate: Plugin = async ({ directory, worktree }) =>
  createHooks(directory, worktree)

// OpenCode 2 loads the default definition and has separate session and tool hooks.
export default {
  id: "data-olympus",
  async setup(ctx) {
    const hooks = createHooks(ctx.location.directory)
    await ctx.session.hook("context", async (input) => {
      const system: string[] = []
      await hooks["experimental.chat.system.transform"](input, { system })
      for (const text of system) input.system.push({ type: "text", text })
    })
    await ctx.tool.hook("execute.before", async (input) => {
      await hooks["tool.execute.before"]({ ...input, callID: input.id }, { args: input.input })
    })
  },
} satisfies CurrentPlugin.Plugin
