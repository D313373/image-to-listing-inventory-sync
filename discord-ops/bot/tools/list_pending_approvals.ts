import { prompt } from "@grok/agent-sdk";
import { defineTool } from "@grok/agent-sdk/tools";
import * as z from "zod/v4";
import { gatewayCall } from "../lib/gateway-client.js";

export default defineTool({
  description: prompt`
    List what is waiting for a human 👍/❌ right now, straight from the Discord gateway (the real queue, not memory):
    listing drafts in #listings (kind "listing") and listing edit proposals in #approvals (kind "edit").
    Use for /approve and "what is pending" questions. Never invent approvals and never approve anything yourself:
    only a staff reaction on the card decides.
  `,
  inputSchema: z.object({
    kind: z.enum(["listing", "edit", "all"]).optional(),
  }),
  effect: "read",
  async execute({ kind }) {
    const want = kind ?? "all";
    const [drafts, edits] = await Promise.all([
      want === "edit" ? null : gatewayCall("GET", "/v1/listing-draft"),
      want === "listing" ? null : gatewayCall("GET", "/v1/listing-edit"),
    ]);
    const failed = [drafts, edits].find((r) => r && !r.ok);
    if (failed) {
      return { source: "gateway", ok: false, message: `Gateway query failed: ${failed.error}. Do not guess the queue.`, approvals: [] };
    }
    const approvals: Array<{ kind: string; unit: string; title: string; detail: string; messageId: string | null; channelId: string | null }> = [];
    for (const d of ((drafts?.data?.pending as Array<Record<string, unknown>> | undefined) ?? [])) {
      approvals.push({
        kind: "listing",
        unit: String(d.unitId ?? ""),
        title: String(d.title ?? ""),
        detail: `$${String(d.price ?? "?")} qty ${String(d.qty ?? "?")}`,
        messageId: d.messageId ? String(d.messageId) : null,
        channelId: d.channelId ? String(d.channelId) : null,
      });
    }
    for (const p of ((edits?.data?.proposals as Array<Record<string, unknown>> | undefined) ?? [])) {
      if (p.status !== "pending") continue;
      approvals.push({
        kind: "edit",
        unit: String(p.unit ?? ""),
        title: `edit ${String(p.id ?? "")}`,
        detail: `fields: ${((p.fields as string[] | undefined) ?? []).join(", ")}`,
        messageId: p.messageId ? String(p.messageId) : null,
        channelId: null,
      });
    }
    return { source: "gateway", ok: true, message: `${approvals.length} item(s) waiting for a staff 👍/❌.`, approvals };
  },
});
