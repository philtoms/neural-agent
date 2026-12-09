// Web tools. pi has no built-in web search or fetch, so this registers them:
// web_search uses Tavily (TAVILY_API_KEY), web_fetch opens a page and returns
// readable text.
import { Type } from "typebox";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

function text(body: string) {
  return { content: [{ type: "text", text: body }], details: {} };
}

function error(body: string) {
  return { content: [{ type: "text", text: body }], details: {}, isError: true };
}

function htmlToText(html: string): string {
  return html
    .replace(/<(script|style)[^>]*>[\s\S]*?<\/\1>/gi, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;/gi, "'")
    .replace(/\s+/g, " ")
    .trim();
}

export default function (pi: ExtensionAPI) {
  pi.registerTool({
    name: "web_search",
    description:
      "Search the web. Returns each result's title, link and a short extract. " +
      "Follow up with web_fetch when an extract isn't enough.",
    parameters: Type.Object({
      query: Type.String({ description: "What to search for" }),
      max_results: Type.Optional(Type.Number({ description: "How many results (default 5)" })),
    }),
    async execute(_toolCallId, params) {
      const key = process.env.TAVILY_API_KEY;
      if (!key) {
        return error("web_search needs a TAVILY_API_KEY, which isn't set. Tell the person, " +
          "or fall back to web_fetch on a known URL.");
      }
      try {
        const response = await fetch("https://api.tavily.com/search", {
          method: "POST",
          headers: { "Content-Type": "application/json", Authorization: `Bearer ${key}` },
          body: JSON.stringify({ query: params.query, max_results: Math.round(params.max_results ?? 5) }),
        });
        if (!response.ok) {
          return error(`The search failed: HTTP ${response.status}.`);
        }
        const data = (await response.json()) as { results?: { title?: string; url?: string; content?: string }[] };
        const lines = (data.results ?? []).map(
          (result, i) => `${i + 1}. ${result.title ?? "(no title)"}\n   ${result.url ?? ""}\n   ${(result.content ?? "").slice(0, 600)}`,
        );
        return text(lines.join("\n\n") || "No results.");
      } catch (err) {
        return error(`The search failed: ${String(err)}`);
      }
    },
  });

  pi.registerTool({
    name: "web_fetch",
    description: "Open a web page and return its readable text (tags removed). " +
      "Fails politely on pages that don't answer; try another URL then.",
    parameters: Type.Object({
      url: Type.String({ description: "The URL to open" }),
      max_length: Type.Optional(Type.Number({ description: "Cut the text at this many characters (default 20000)" })),
    }),
    async execute(_toolCallId, params) {
      try {
        const response = await fetch(params.url, {
          headers: { "User-Agent": "Mozilla/5.0 (compatible; neural-agent)" },
          redirect: "follow",
        });
        const contentType = (response.headers.get("content-type") ?? "").split(";")[0];
        const raw = await response.text();
        const body = contentType.includes("html") || /^\s*</.test(raw) ? htmlToText(raw) : raw;
        const limit = Math.round(params.max_length ?? 20000);
        const cut = body.length > limit ? body.slice(0, limit) + "\n… [cut]" : body;
        return text(`${response.status} ${contentType || "text"}\n\n${cut || "(empty page)"}`);
      } catch (err) {
        return error(`Couldn't open ${params.url}: ${String(err)}`);
      }
    },
  });
}
