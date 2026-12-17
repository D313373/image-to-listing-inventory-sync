import { prompt } from "@grok/agent-sdk";
import { defineTool } from "@grok/agent-sdk/tools";
import * as z from "zod/v4";
import { gatewayCall } from "../lib/gateway-client.js";

export default defineTool({
  description: prompt`
    System status digest from the gateway: service checks (units API, agent, intake worker, Discord socket, mail poller),
    units by status, pending drafts, feature flags and recent alert counts. Use for "is everything up", "status", "why no alerts".
    Report the text as returned; do not add health claims of your own.
  `,
  inputSchema: z.object({}),
  effect: "read",
  async execute() {
    const r = await gatewayCall("GET", "/v1/status");
    if (!r.ok) return { ok: false, message: `Gateway status failed: ${r.error}` };
    return { ok: true, text: String(r.data?.text ?? ""), pendingDrafts: Number(r.data?.pending_drafts ?? 0) };
  },
});
