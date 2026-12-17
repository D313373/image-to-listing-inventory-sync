import { prompt } from "@grok/agent-sdk";
import { defineTool } from "@grok/agent-sdk/tools";
import * as z from "zod/v4";
import { gatewayCall } from "../lib/gateway-client.js";

export default defineTool({
  description: prompt`
    Propose a change to an existing listing/unit. This does NOT change anything by itself: the gateway posts a
    before -> after card to #approvals and a staff member must react 👍 to apply it (❌ discards). Applies through the
    S-Mart units API only; the eBay Sell revise stays off unless EBAY_SELL_PATCH_ENABLED=1.
    Use when an admin asks to change price, qty, status, title, description, condition, category, specifics or package.
    Values: price as 12.34 (USD); qty as a whole number; condition as the eBay enum (USED_GOOD, NEW_OTHER, ...);
    category as the numeric eBay category id; specifics as "Name: v1, v2" lines; package like "8 oz 6x3x1 in".
    Never use it to publish or relist: status live/listed is refused (publishing is the draft 👍 flow). Call unit_lookup
    first and confirm the unit exists. Tell the admin the card is waiting for a staff 👍; never say it was applied.
  `,
  inputSchema: z.object({
    unit: z.string().min(1).describe("Unit id, sku, eBay item id or numeric id."),
    changes: z
      .object({
        title: z.string().optional(),
        price: z.string().optional(),
        qty: z.string().optional(),
        status: z.string().optional(),
        description: z.string().optional(),
        condition: z.string().optional(),
        category: z.string().optional(),
        specifics: z.string().optional(),
        package: z.string().optional(),
      })
      .describe("Only the fields to change."),
    reason: z.string().optional().describe("Why (shown on the card)."),
    requestedBy: z.string().optional().describe("Discord handle of the admin who asked."),
  }),
  effect: "write",
  dryRunResult: ({ unit }) => ({ ok: true, dryRun: true, unit, status: "pending", message: "dry run: nothing posted" }),
  async execute({ unit, changes, reason, requestedBy }) {
    const body: Record<string, unknown> = { unit, changes: Object.fromEntries(Object.entries(changes).filter(([, v]) => v != null && String(v).trim() !== "")), reason, requestedBy };
    const r = await gatewayCall("POST", "/v1/listing-edit", body);
    if (!r.ok) return { ok: false, message: `Proposal not created: ${r.error}`, status: r.status };
    return {
      ok: true,
      proposalId: String(r.data?.id ?? ""),
      unit: String(r.data?.unit ?? unit),
      status: "pending",
      message: "Posted to #approvals; waiting for a staff 👍 (nothing has changed yet).",
    };
  },
});
