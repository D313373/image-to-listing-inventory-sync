import { prompt } from "@grok/agent-sdk";
import { defineTool } from "@grok/agent-sdk/tools";
import * as z from "zod/v4";
import type { EscalationRecord } from "../lib/s-mart.js";
import { postDiscordMessage } from "../lib/discord-rest.js";
import { channelId } from "../../gateway/channels";

export default defineTool({
  description: prompt`
    Open or record a CS escalation for #orders-cs /approve flow.
    Use for /escalate. Does not invent buyer history.
    Prefer S-Mart MCP record_agent_event when available; otherwise store in host kv.
  `,
  inputSchema: z.object({
    summary: z.string().min(1).describe("Short description of the buyer issue."),
    buyer: z.string().optional(),
    itemId: z.string().optional(),
    urgency: z.enum(["low", "normal", "high"]).optional(),
  }),
  effect: "idempotent",
  dryRunResult: ({ summary, buyer, itemId, urgency }) => ({
    source: "mock" as const,
    ok: true,
    escalationId: "dry-run",
    summary,
    buyer: buyer ?? null,
    itemId: itemId ?? null,
    urgency: urgency ?? "normal",
    recordedAt: new Date(0).toISOString(),
    dryRun: true,
  }),
  async execute({ summary, buyer, itemId, urgency }, ctx) {
    const recordedAt = new Date().toISOString();
    const escalationId = `esc_${recordedAt.replace(/[:.]/g, "-")}_${(buyer || "anon").slice(0, 24)}`;
    const payload = {
      event_type: "cs_escalation",
      payload: {
        escalationId,
        summary,
        buyer: buyer ?? null,
        itemId: itemId ?? null,
        urgency: urgency ?? "normal",
        recordedAt,
        channel: "discord-admin-ops",
      },
    };

    let source: EscalationRecord["source"] = "kv";
    let mcpOk = false;

    try {
      const names = ctx.host.mcp.names();
      if (names.includes("s-mart")) {
        const result = await ctx.host.mcp.callTool(
          "s-mart",
          "record_agent_event",
          payload
        );
        mcpOk = result.isError !== true;
        if (mcpOk) source = "mcp";
      }
    } catch {
      // MCP optional — fall through to kv.
    }

    const record: EscalationRecord = {
      source,
      ok: true,
      escalationId,
      summary,
      buyer,
      itemId,
      recordedAt,
    };

    await ctx.host.kv.put(`cs:escalation:${escalationId}`, {
      ...record,
      urgency: urgency ?? "normal",
      mcpOk,
    });

    const listKey = "cs:escalations:pending";
    const existing = (await ctx.host.kv.get(listKey)) as
      | { ids?: string[] }
      | null;
    const ids = Array.isArray(existing?.ids) ? existing.ids : [];
    if (!ids.includes(escalationId)) {
      ids.unshift(escalationId);
      await ctx.host.kv.put(listKey, { ids: ids.slice(0, 100) });
    }

    let postedToOrdersCs = false;
    try {
      const posted = await postDiscordMessage({
        channelId: channelId("orders-cs"),
        content: `**CS escalation** (${urgency ?? "normal"}) ${summary.slice(0, 600)}${buyer ? ` | buyer ${buyer}` : ""}${itemId ? ` | item ${itemId}` : ""} [${escalationId}]`,
      });
      postedToOrdersCs = posted.ok;
    } catch {
      postedToOrdersCs = false;
    }

    return {
      ...record,
      urgency: urgency ?? "normal",
      mcpOk,
      postedToOrdersCs,
      nextStep: postedToOrdersCs
        ? "Posted to #orders-cs. Wait for a human approve/deny in #approvals when money or a public reply is involved."
        : "Could not post to #orders-cs (Discord/gateway unreachable); tell the admin and give the escalation id.",
    };
  },
});
