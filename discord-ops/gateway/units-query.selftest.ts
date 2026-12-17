/** Read-only inventory questions: search / count / availability over rows as the live API returns them. Run: npx tsx gateway/units-query.selftest.ts */
import { countRows, detailOf, loadUnitRows, searchRows, viewOf, _resetUnitsCacheForTests } from "./units-query";
import { UnitResolver } from "./unit-resolver";

const assert = (c: unknown, m: string) => {
  if (!c) throw new Error(m);
};

// Live-shaped rows: numeric id, unit_id often null, JSON columns arrive as TEXT.
const ROWS = [
  { id: 63, unit_id: "ITEM_A_1", title: "Corsair 16GB DDR4 3200 RAM", item_type: "ram", status: "live", qty_on_hand: 2, list_price: "39.99", ebay_item_id: "1234", ebay_inventory_item: JSON.stringify({ condition: "USED_EXCELLENT" }) },
  { id: 64, unit_id: null, sku: "SKU-64", title: "Samsung 970 EVO 1TB NVMe", item_type: "ssd", status: "draft", qty_on_hand: 1, list_price: "", ebay_inventory_item: "" },
  { id: 65, unit_id: null, title: "Kingston 8GB DDR4 RAM", item_type: "ram", status: "sold", qty_on_hand: 0, list_price: "19" },
  { id: 66, unit_id: null, title: "Crucial 32GB DDR5 RAM", item_type: "ram", status: "held", qty_on_hand: 4, list_price: "88.5" },
  { id: 67, unit_id: null, title: "Blank status thing", item_type: "", status: "", qty_on_hand: 1 },
];

async function main() {
  const v = viewOf(ROWS[0]);
  assert(v.available && v.live && v.price === "39.99", "live in-stock row");
  assert(!viewOf(ROWS[3]).available, "held with qty>0 is not available");
  assert(!viewOf(ROWS[2]).available, "sold qty 0 is not available");

  const ram = searchRows(ROWS, { q: "ram" });
  assert(ram.total === 3 && ram.qty === 6, `ram total/qty ${ram.total}/${ram.qty}`);
  const ramAvail = searchRows(ROWS, { category: "ram", availableOnly: true });
  assert(ramAvail.total === 1 && ramAvail.units[0].id === "63", `available ram: ${JSON.stringify(ramAvail.units.map((u) => u.id))}`);
  assert(searchRows(ROWS, { q: "ddr4 corsair" }).total === 1, "every token must match");
  assert(searchRows(ROWS, { q: "sku-64" }).total === 1, "sku searchable");
  assert(searchRows(ROWS, { status: "draft,sold" }).total === 2, "status list");
  assert(searchRows(ROWS, { status: "(blank)" }).total === 1, "blank status searchable");
  assert(searchRows(ROWS, { liveOnly: true }).total === 1, "live only");
  assert(searchRows(ROWS, {}, { sort: "price_desc" }).units[0].id === "66", "sort by price desc");
  assert(searchRows(ROWS, {}, { limit: 2 }).units.length === 2 && searchRows(ROWS, {}, { limit: 2 }).total === 5, "limit trims, total stays");

  const byStatus = countRows(ROWS, "status");
  assert(byStatus.total === 5 && byStatus.groups.map((g) => g.key).sort().join() === "(blank),draft,held,live,sold", "group by status");
  const byAvail = countRows(ROWS, "available");
  assert(byAvail.groups.find((g) => g.key === "available")?.units === 3, "availability split");
  const byCat = countRows(ROWS, "item_type", { status: "live,draft,sold,held" });
  assert(byCat.groups[0].key === "ram" && byCat.groups[0].units === 3 && byCat.groups[0].qty === 6, "group by type with filter");

  const d = detailOf(ROWS[0]) as Record<string, unknown>;
  assert(d.condition === "USED_EXCELLENT", "condition read from a JSON-text envelope column");
  assert(Array.isArray(d.missing_fields), "missing_fields listed");

  // loadUnitRows pages through the shared resolver, caches for 15s and flags truncation.
  _resetUnitsCacheForTests();
  const calls: string[] = [];
  const fakeFetch = (async (url: string) => {
    calls.push(url);
    const off = Number(new URL(url).searchParams.get("offset") ?? 0);
    return new Response(JSON.stringify({ items: ROWS.slice(off, off + 2) }), { status: 200 });
  }) as unknown as typeof fetch;
  const resolver = new UnitResolver("http://x/v1", "t", fakeFetch);
  const all = await loadUnitRows({ resolver, pageSize: 2, maxPages: 10 });
  assert(all.rows.length === 5 && !all.truncated, `paged load got ${all.rows.length}`);
  const capped = await loadUnitRows({ resolver, pageSize: 2, maxPages: 2 });
  assert(capped.rows.length === 4 && capped.truncated, "page cap reported as truncated");
  let threw = false;
  try {
    await loadUnitRows({ base: "http://x", token: "" });
  } catch {
    threw = true;
  }
  assert(threw, "missing token is a clear error, not an empty inventory");
  assert(calls.every((u) => u.startsWith("http://x/v1/units")), "reads go to the units API only");

  console.log("ok units-query (search, count, availability, detail, paged load)");
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
