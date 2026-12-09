// Permissions: what's blocked outright, what needs the person's approval, and
// what a (site-chat) session may not touch.
// - deny: never run (git history rewrites, reading the secrets folder)
// - ask: the person decides, through the harness MCP server's `approve` tool
//   (it sends an Approve/Deny message on their chat and waits)
// - keep-out paths (site chats): never touch anything outside the page's folder
//
// pi runs every tool call through the `tool_call` hook; blocking it stops the
// call. Everything not matched here just runs: pi never asks on its own.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const MCP_URL = process.env.MCP_URL || "http://127.0.0.1:8001/mcp";
const ASK_BASH: RegExp[] = [/^\s*git push\b/, /^\s*npm publish\b/, /^\s*docker push\b/, /^\s*podman push\b/];
const DENY_BASH: RegExp[] = [/^\s*git reset\b/, /^\s*git rebase\b/, /^\s*git commit --amend\b/];
const SECRETS_DIR = "/run/agent-secrets";

// Site chats set PI_HARNESS_APPROVALS=off (nobody is around to answer an ask;
// outright denies still apply) and PI_HARNESS_KEEP_OUT="tool:glob,..." entries.
const asksOff = process.env.PI_HARNESS_APPROVALS === "off";
const keepOut = (process.env.PI_HARNESS_KEEP_OUT || "")
  .split(",")
  .map((entry) => entry.trim())
  .filter(Boolean)
  .map((entry) => {
    const tool = entry.slice(0, entry.indexOf(":"));
    const pattern = entry.slice(entry.indexOf(":") + 1);
    const source = pattern
      .replace(/[.+?^${}()|[\]\\]/g, "\\$&")
      .replace(/\*\*/g, ".*")
      .replace(/\*/g, "[^/]*");
    return { tool, regex: new RegExp(`^${source}$`) };
  });

// --- our MCP server, over streamable HTTP ------------------------------------

let mcpSession: string | null = null;
let mcpReady = false;
let nextRequestId = 1;

function mcpHeaders(): Record<string, string> {
  return {
    "Content-Type": "application/json",
    Accept: "application/json, text/event-stream",
    // Which project this session works in, so the person is asked about it there.
    "X-Pi-Project": process.env.HARNESS_PROJECT || "",
    ...(mcpSession ? { "mcp-session-id": mcpSession } : {}),
  };
}

async function mcpRequest(method: string, params?: object, timeoutMs = 60000): Promise<any> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(MCP_URL, {
      method: "POST",
      headers: mcpHeaders(),
      body: JSON.stringify({ jsonrpc: "2.0", id: nextRequestId++, method, params }),
      signal: controller.signal,
    });
    const session = response.headers.get("mcp-session-id");
    if (session) mcpSession = session;
    const contentType = response.headers.get("content-type") || "";
    const body = await response.text();
    let message: any = null;
    if (contentType.includes("text/event-stream")) {
      for (const line of body.split("\n")) {
        if (!line.startsWith("data:")) continue;
        try {
          const event = JSON.parse(line.slice(5).trim());
          if (event && event.id !== undefined) message = event;
        } catch {
          // not a response record
        }
      }
    } else if (body) {
      message = JSON.parse(body);
    }
    if (message && message.error) throw new Error(message.error.message || "MCP error");
    return message ? message.result : null;
  } finally {
    clearTimeout(timer);
  }
}

async function mcpNotify(method: string): Promise<void> {
  await fetch(MCP_URL, {
    method: "POST",
    headers: mcpHeaders(),
    body: JSON.stringify({ jsonrpc: "2.0", method }),
  });
}

async function ensureMcpReady(): Promise<void> {
  if (mcpReady) return;
  await mcpRequest("initialize", {
    protocolVersion: "2025-06-18",
    capabilities: {},
    clientInfo: { name: "neural-agent-approvals", version: "1.0" },
  });
  await mcpNotify("notifications/initialized");
  mcpReady = true;
}

// The harness asks the person (Approve/Deny buttons on their chat) and waits,
// up to five minutes. Returns {behavior: "allow"} or {behavior: "deny", message}.
async function askApproval(toolName: string, input: object): Promise<any> {
  await ensureMcpReady();
  const result = await mcpRequest("tools/call", {
    name: "approve",
    arguments: { tool_name: toolName, input },
  }, 340000);
  const content = result && result.content && result.content[0];
  const verdict = content && content.type === "text" ? JSON.parse(content.text) : result;
  if (!verdict || !verdict.behavior) throw new Error("the approval check returned nothing useful");
  return verdict;
}

// -----------------------------------------------------------------------------

export default function (pi: ExtensionAPI) {
  pi.on("tool_call", async (event) => {
    const tool = event.toolName;
    const input = (event.input || {}) as Record<string, any>;

    // Never touch the secrets folder's files (use them through with-secrets).
    if (tool === "read" && typeof input.path === "string" && input.path.startsWith(SECRETS_DIR)) {
      return { block: true, reason: "Never read the secret files themselves; use with-secrets." };
    }

    for (const rule of keepOut) {
      if (rule.tool === tool && typeof input.path === "string" && rule.regex.test(input.path)) {
        return { block: true, reason: "That file is out of bounds for this conversation." };
      }
    }

    if (tool === "bash" && typeof input.command === "string") {
      for (const pattern of DENY_BASH) {
        if (pattern.test(input.command)) {
          return { block: true, reason: `${input.command.trim().split(/\s+/).slice(0, 2).join(" ")} is not allowed: it rewrites history the person can use to undo things.` };
        }
      }
      if (!asksOff) {
        for (const pattern of ASK_BASH) {
          if (pattern.test(input.command)) {
            let verdict;
            try {
              verdict = await askApproval("bash", { command: input.command });
            } catch (error) {
              return { block: true, reason: `The approval check failed (${String(error)}), so the command didn't run.` };
            }
            if (verdict.behavior !== "allow") {
              return { block: true, reason: verdict.message || "The person said no." };
            }
          }
        }
      }
    }
  });
}
