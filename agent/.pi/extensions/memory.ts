// Loads the agent's memory files (memory/instructions.md and memory/index.md)
// into every session, like context files would. pi has no @-imports, so this
// extension injects them as one hidden message before each run starts.
import { readFileSync } from "node:fs";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

export default function (pi: ExtensionAPI) {
  pi.on("before_agent_start", async () => {
    const read = (name: string) => {
      try {
        return readFileSync(join(process.cwd(), "memory", name), "utf8");
      } catch {
        return "";
      }
    };
    const instructions = read("instructions.md");
    const index = read("index.md");
    if (!instructions.trim() && !index.trim()) return;
    return {
      message: {
        customType: "memory",
        display: false,
        content:
          "Your memory, loaded at the start of this session (how memory works is in AGENTS.md):\n\n" +
          instructions + "\n\n" + index,
      },
    };
  });
}
