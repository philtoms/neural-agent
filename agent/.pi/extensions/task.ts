// The subagent. pi has no built-in Task/subagent tool, so this registers one:
// it starts a fresh one-shot pi session on a stronger model, gives it the brief,
// and returns its final report. The session is persisted, so `progress
// <session-id>` (bin/progress) can show what it's doing while it runs.
import { Type } from "typebox";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { appendFileSync } from "node:fs";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const run = promisify(execFile);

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
        // No MCP: a headless subagent has nobody to ask for approvals, and
        // one less connection to hang on at spawn.
        "-p", "--no-mcp", "--session-id", sessionId, "--model", model,
        "--tools", "read,bash,edit,write,grep,find,ls,web_fetch,web_search",
        "--append-system-prompt", SUBAGENT_PROMPT,
        params.prompt,
      ];
      try {
        // Spawn through a tiny shell intermediary: a pi spawned directly by
        // another pi can come up parked (idle, no model call, no session
        // file), while the same command line from a shell works. `exec`
        // replaces the shell with pi, so timeout and SIGKILL still land on
        // pi itself.
        const running = run("/bin/sh",
          ["-c", 'exec pi "$@"', "sh", ...args],
          { cwd: process.cwd(),
            env: { ...process.env, PI_HARNESS_APPROVALS: "off" },
            timeout: 30 * 60 * 1000,
            maxBuffer: 64 * 1024 * 1024,
            // A wedged pi ignores SIGTERM (its graceful shutdown waits on the
            // very request that is stuck), so the timeout needs to be lethal.
            killSignal: "SIGKILL",
          });
        try {
          appendFileSync("/tmp/task-spawn.log",
            `${new Date().toISOString()} spawn ${sessionId} pid ${running.child.pid}
`);
        } catch {}
        const { stdout } = await running;
        return {
          content: [{ type: "text", text: `${stdout.trim()}\n\n(session of this task: ${sessionId})` }],
          details: { sessionId },
        };
      } catch (err: any) {
        const output = (err.stdout ?? "").trim();
        return {
          content: [{ type: "text", text: output || `The subagent failed: ${err.message ?? String(err)}` }],
          details: {},
          isError: !output,
        };
      }
    },
  });
}
