import { prompt } from "@grok/agent-sdk";
import { defineTool } from "@grok/agent-sdk/tools";
import * as z from "zod/v4";
import { loadUnitRows, searchRows } from "../../gateway/units-query";

export default defineTool({
  description: prompt`
    Search live inventory through the S-Mart units API (read-only). Use for "do we have ...", "what is in stock",
    "what is live", "show held items", price/qty lookups. Text query matches title, sku, brand, model, item type,
    category, status and eBay item id (all words must match). Filters: category (ram, laptops, ssd, or any category),
    status (comma list, e.g. "live,draft"), minQty, availableOnly (in stock and not sold/held/archived), liveOnly.
    Report only returned rows. "available" means qty_on_hand > 0 and status not sold/held/archived/deleted/skipped/retired/returned;
    "live" means status live/listed. Never invent a unit, price or quantity; if ok is false say the API failed.
  `,
  inputSchema: z.object({
    q: z.string().optional().describe("Words to look for (title, sku, brand, model, status...)."),
    category: z.string().optional(),
    status: z.string().optional().describe('One status or a comma list, e.g. "live" or "draft,ready_to_list". Blank status is "(blank)".'),
    minQty: z.number().int().min(0).optional(),
    availableOnly: z.boolean().optional(),
    liveOnly: z.boolean().optional(),
    sort: z.enum(["qty_desc", "price_asc", "price_desc", "title"]).optional(),
    limit: z.number().int().min(1).max(50).optional(),
  }),
  effect: "read",
  async execute({ limit, sort, ...filter }) {
    try {
      const { rows, truncated } = await loadUnitRows();
      const r = searchRows(rows, filter, { limit, sort });
      return {
        ok: true,
        source: "units-api",
        totalMatches: r.total,
        shown: r.units.length,
        totalQtyOnHand: r.qty,
        unitsScanned: rows.length,
        truncated,
        units: r.units.map((u) => ({
          id: u.id,
          ref: u.ref ?? null,
          title: u.title ?? null,
          sku: u.sku ?? null,
          category: u.category ?? null,
          status: u.status ?? "",
          qty: u.qty_on_hand ?? null,
          price: u.price ?? null,
          available: u.available,
          live: u.live,
          ebayItemId: u.ebay_item_id ?? null,
          missingFields: u.missing?.length ?? 0,
        })),
      };
    } catch (e) {
      return { ok: false, source: "units-api", error: e instanceof Error ? e.message.slice(0, 200) : String(e), units: [] };
    }
  },
});
