import { prompt } from "@grok/agent-sdk";
import { defineTool } from "@grok/agent-sdk/tools";
import * as z from "zod/v4";
import { countRows, loadUnitRows } from "../../gateway/units-query";

export default defineTool({
  description: prompt`
    Count inventory units grouped by status, category, item_type or availability (read-only, S-Mart units API).
    Use for "how many ...", "stock by category", "how many are live / draft / sold / held". Optional filters match
    units_search (q, category, status). Returns unit counts and summed qty_on_hand per group. Never estimate: report the groups returned.
  `,
  inputSchema: z.object({
    groupBy: z.enum(["status", "category", "item_type", "available"]),
    q: z.string().optional(),
    category: z.string().optional(),
    status: z.string().optional(),
    availableOnly: z.boolean().optional(),
    liveOnly: z.boolean().optional(),
  }),
  effect: "read",
  async execute({ groupBy, ...filter }) {
    try {
      const { rows, truncated } = await loadUnitRows();
      const r = countRows(rows, groupBy, filter);
      return { ok: true, source: "units-api", groupBy, totalUnits: r.total, totalQtyOnHand: r.qty, groups: r.groups, unitsScanned: rows.length, truncated };
    } catch (e) {
      return { ok: false, source: "units-api", error: e instanceof Error ? e.message.slice(0, 200) : String(e), groups: [] };
    }
  },
});
