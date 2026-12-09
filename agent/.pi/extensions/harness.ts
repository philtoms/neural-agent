// The harness's MCP server (harness/mcp_server.py): send_message, timers,
// approvals, updates. Registered here, per session, rather than written into
// mcp.json by the harness, so the server can be told which project the session
// works in (X-Pi-Project, from HARNESS_PROJECT: '' in the agent's own
// workspace). What the session leaves behind then belongs to that project: a
// timer set here fires here, and what it sends says where it's from.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const MCP_URL = process.env.MCP_URL || "http://127.0.0.1:8001/mcp";

export default function (pi: ExtensionAPI) {
  pi.registerMcpServer("harness", {
    url: MCP_URL,
    headers: { "X-Pi-Project": process.env.HARNESS_PROJECT || "" },
    timeout: 400, // approve can wait five minutes for the person
    exposure: "direct",
    description:
      "Harness tools: message the person now, set follow-ups and schedules, list and cancel " +
      "timers, check and request updates, and the approval check.",
  });
}
