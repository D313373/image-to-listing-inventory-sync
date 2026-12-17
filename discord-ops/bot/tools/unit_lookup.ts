import { prompt } from "@grok/agent-sdk";
import { defineTool } from "@grok/agent-sdk/tools";
import * as z from "zod/v4";
import { detailOf, findUnit } from "../../gateway/units-query";

export default defineTool({
  description: prompt`
    Look up ONE unit by any identifier: numeric id, unit_id, sku, source_item_id or eBay item id (read-only, units API,
    shared identity resolver). Returns status, qty, price, category, eBay item id, which listing fields are still
    missing, and photo count. Use before proposing an edit so the unit is confirmed to exist.
  `,
  inputSchema: z.object({ ref: z.string().min(1).describe("Unit id / sku / eBay item id / numeric id.") }),
  effect: "read",
  async execute({ ref }) {
    try {
      const row = await findUnit(ref);
      if (!row) return { ok: true, found: false, source: "units-api", message: `No unit matches "${ref}".` };
      return { ok: true, found: true, source: "units-api", unit: JSON.parse(JSON.stringify(detailOf(row))) };
    } catch (e) {
      return { ok: false, found: false, source: "units-api", error: e instanceof Error ? e.message.slice(0, 200) : String(e) };
    }
  },
});
