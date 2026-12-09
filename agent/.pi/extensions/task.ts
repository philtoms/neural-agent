// The subagent. pi has no built-in Task/subagent tool, so this registers one:
// it starts a fresh one-shot pi session on a stronger model, gives it the brief,
// and returns its final report. The session is persisted, so `progress
// <session-id>` (bin/progress) can show what it's doing while it runs.
import { Type } from "typebox";
import { execFile, spawn } from "node:child_process";
import { promisify } from "node:util";
import { appendFileSync, existsSync, readFileSync, readdirSync } from "node:fs";
import { join, resolve } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const run = promisify(execFile);

// The agent's own workspace (HARNESS_WORKSPACE, set by the harness). When this
// session runs in one of the person's projects instead, the subagent there
// needs the workspace's extensions and skills passed explicitly (below).
const WORKSPACE = process.env.HARNESS_WORKSPACE || process.cwd();

const SUBAGENT_PROMPT = `You are handling a task handed over by the person's assistant. You get a brief,
not the conversation: work from it, and use your tools to find anything else.
Do the work fully. Finish with what you did and what you found, written for the
assistant to pass on to the person.`;

// Model roles -> provider/model. Roles are the interface (the DB, timers and
// site chats speak in roles); which model each role means comes from MODEL_*,
// so any role can run on any provider. This mirrors harness/agent.py.
const DEFAULT_MODELS: Record<string, string> = {
  fast: process.env.MODEL_FAST || "zai/glm-5.3-flash",
  heavy: process.env.MODEL_HEAVY || "devu/halogen-qwen3.8-27b",
  mini: process.env.MODEL_MINI || "gufu/Inkling-2-Mini",
};

function resolveModel(role?: string): string {
  const legacy: Record<string, string> = { sonnet: "fast", opus: "heavy" };
  const name = role ? (legacy[role] ?? role) : "heavy";
  return DEFAULT_MODELS[name] || name;
}

function log(msg: string): void {
  try { appendFileSync("/tmp/task-spawn.log", `${new Date().toISOString()} ${msg}\n`); } catch {}
}

/** CPU ticks of a process, or null if it's gone. */
function cpu(pid: number): number | null {
  try {
    const stat = readFileSync(`/proc/${pid}/stat`, "utf8");
    const rest = stat.slice(stat.lastIndexOf(")") + 2).split(" ");
    return Number(rest[11]) + Number(rest[12]);   // utime + stime
  } catch { return null; }
}

/** Is anything holding an open HTTPS connection right now? (streaming models do) */
function httpsActive(): boolean {
  for (const table of ["/proc/net/tcp", "/proc/net/tcp6"]) {
    try {
      for (const line of readFileSync(table, "utf8").split("\n"))
        if (line.includes(":01BB") && line.split(/\s+/)[3] === "01") return true;
    } catch {}
  }
  return false;
}

/** The spawn context matters: a pi spawned directly by another pi can come up
 * parked (idle, no model call, no session file). Attempt 2 detaches it into
 * its own session, which is the difference between every working spawn and
 * every wedged one we've measured. */
function startPi(args: string[], detached: boolean) {
  const child = spawn("pi", args, {
    cwd: process.cwd(),
    env: { ...process.env, PI_HARNESS_APPROVALS: "off" },
    timeout: 30 * 60 * 1000,          // hard ceiling per attempt
    killSignal: "SIGKILL",            // a wedged pi ignores SIGTERM
    detached,
    stdio: ["ignore", "pipe", "pipe"],
  });
  child.stdout?.on("data", () => {}); // drain, so the pipes can't fill
  child.stderr?.on("data", () => {});
  return child;
}

/** Run one pi -p; if it goes genuinely silent (no CPU, no network), kill and
 * say so, and let the caller retry. Resolves with stdout, or throws. */
function runOnce(args: string[], detached: boolean, label: string): Promise<string> {
  return new Promise((resolve, reject) => {
    const t0 = Date.now();
    const child = startPi(args, detached);
    let stdout = "", stderr = "";
    child.stdout?.on("data", (d) => { stdout += d; });
    child.stderr?.on("data", (d) => { stderr += d; });
    let lastCpu = cpu(child.pid!); let lastCpuChange = Date.now();
    let lastNetwork = httpsActive(); let lastNetworkSeen = lastNetwork ? Date.now() : t0;
    let done = false;
    const finish = (fn: () => void) => { if (!done) { done = true; clearInterval(monitor); fn(); } };
    const monitor = setInterval(() => {
      const c = cpu(child.pid!);
      if (c === null) return;                       // exited: close handler takes over
      if (c !== lastCpu) { lastCpu = c; lastCpuChange = Date.now(); }
      if (httpsActive()) lastNetworkSeen = Date.now();
      const quiet = Date.now() - Math.max(lastCpuChange, lastNetworkSeen);
      const age = Date.now() - t0;
      if (age > 60_000 && quiet > 15_000) {
        log(`${label} wedged (pid ${child.pid}, ${Math.round(age / 1000)}s, cpu-quiet ${Math.round(quiet / 1000)}s) - killing for retry`);
        child.kill("SIGKILL");
      }
    }, 5000);
    child.on("close", (code, signal) => {
      finish(() => {
        clearInterval(monitor);
        const out = (stdout + "\n" + stderr).trim();
        if (signal === "SIGKILL" && code === null)
          reject(new Error(`stalled ${label}`));
        else if (code === 0 || out)
          resolve(out);
        else
          reject(new Error(stderr.trim() || `pi exited ${code}`));
      });
    });
    child.on("error", (err) => finish(() => reject(err)));
  });
}

export default function (pi: ExtensionAPI) {
  pi.registerTool({
    name: "task",
    description:
      "Hand a task to a stronger subagent (a fresh pi session on a heavier model). It doesn't " +
      "see this chat: give it a complete brief - the goal, what the person said, links, " +
      "constraints. Returns its final report and its session id; `progress <session-id>` shows " +
      "what it's doing while it runs.",
    parameters: Type.Object({
      description: Type.String({ description: "A few words naming the task" }),
      prompt: Type.String({ description: "The complete brief" }),
      model: Type.Optional(Type.String({ description: "'heavy' (default), 'fast' or 'mini'" })),
    }),
    async execute(_toolCallId, params) {
      const model = resolveModel(params.model);
      const stamp = new Date().toISOString().replace(/[-:T]/g, "").slice(0, 14);
      const sessionId = `task-${stamp}-${process.pid}`;
      const args = [
        // Persistent (its own session id), so `progress <session-id>` works.
        // No MCP: a headless subagent has nobody to ask for approvals.
        "-p", "--no-mcp", "--session-id", sessionId, "--model", model,
        "--tools", "read,bash,edit,write,grep,find,ls,web_fetch,web_search",
        "--append-system-prompt", SUBAGENT_PROMPT,
      ];
      // In a project, the workspace's extensions (the web tools, approvals,
      // this one) and the skills that apply everywhere aren't in the working
      // directory's .pi: load them explicitly, one file each (-e takes a file,
      // or a package). Same as pi_command() in harness/agent.py.
      if (resolve(process.cwd()) !== resolve(WORKSPACE)) {
        const extensions = join(WORKSPACE, ".pi", "extensions");
        for (const file of readdirSync(extensions).filter((f) => f.endsWith(".ts")).sort())
          args.push("-e", join(extensions, file));
        args.push("--skill", join(WORKSPACE, ".pi", "skills", "secrets"),
                  "--skill", join(WORKSPACE, ".pi", "skills", "updating"));
      }
      args.push(params.prompt);
      let report = "", sessionNote = "", failure = "";
      for (const attempt of [false, true]) {
        try {
          log(`spawn ${sessionId} attempt ${attempt ? 2 : 1}${attempt ? " (detached)" : ""}`);
          report = await runOnce(args, attempt, sessionId);
          sessionNote = `\n\n(session of this task: ${sessionId})`;
          break;
        } catch (err: any) {
          failure = err.message ?? String(err);
          if (!failure.includes("stalled")) { report = ""; break; }
          report = "";
        }
      }
      const text = (report || `The subagent failed: ${failure}`).trim() + sessionNote;
      return {
        content: [{ type: "text", text }],
        details: { sessionId },
        isError: !report && !!failure,
      };
    },
  });
}
