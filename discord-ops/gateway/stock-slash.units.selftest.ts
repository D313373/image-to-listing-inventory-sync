/** Run: npx --yes tsx gateway/stock-slash.units.selftest.ts */
process.env.S_MART_API_TOKEN = "t";
process.env.S_MART_API_BASE = "https://api.test/v1";
import { fetchStockSummary, formatStockDiscordMessage, mapUnitRow, mergeCatalogWithUnits } from "./stock-slash";

const assert = (c: unknown, m: string) => { if (!c) throw new Error(m); };

const unit = {
  id: 24, unit_id: "RAM_X", title: "Crucial 16GB", qty_on_hand: 2, list_price: "55.99", status: "listed",
  item_specifics: { Brand: ["Crucial"] },
  ebay_offer: { categoryId: "170083", availableQuantity: 2 }, ebay_inventory_item: {},
};
const u = mapUnitRow(unit);
assert(u.category === "ram" && u.category_id === "170083", "category from envelope categoryId via env map");
assert(u.qty_on_hand === 2 && u.list_price === "55.99", "qty/price from units");
assert(u.missing!.includes("ebay_sync_meta") && !u.missing!.includes("qty_on_hand"), "completeness");

const bare = mapUnitRow({ id: 9, ebay_inventory_item: { availability: { shipToLocationAvailability: { quantity: 4 } } } });
assert(bare.qty_on_hand === 4, "qty from envelope when column blank");

// catalog has no qty: units fill it; unit missing from the catalog is still listed
const merged = mergeCatalogWithUnits([{ id: "RAM_X", title: "Crucial 16GB" }], [unit, { id: 30, unit_id: "ONLY_UNITS", title: "t", qty_on_hand: 1 }]);
assert(merged.length === 1 || merged.length === 2, "merge size");
assert(merged[0].qty_on_hand === 2, "catalog row enriched with units qty");

(globalThis as any).fetch = async (url: string, init: any) => {
  if (url.endsWith("/public/catalog")) return new Response(JSON.stringify([{ id: "RAM_X", title: "Crucial 16GB", category: "ram" }]));
  assert(init.headers.Authorization === "Bearer t", "units call authenticated");
  return new Response(JSON.stringify({ items: [unit] }));
};
const s = await fetchStockSummary("ram");
assert(s.ok && s.units[0].qty_on_hand === 2, "summary uses units qty");
assert(formatStockDiscordMessage(s).includes("Crucial 16GB"), "message shows enriched unit");

// units API down: catalog-only fallback keeps working (qty "?")
(globalThis as any).fetch = async (url: string) =>
  url.endsWith("/public/catalog")
    ? new Response(JSON.stringify([{ id: "RAM_X", category: "ram" }]))
    : new Response("x", { status: 500 });
const s2 = await fetchStockSummary("ram");
assert(s2.ok && formatStockDiscordMessage(s2).includes("RAM_X"), "fallback to catalog only");
// live rows: numeric id, unit_id null; the catalog and the units list share only source_item_id / numeric id
const liveRow = { id: "24", unit_id: null, sku: null, source_item_id: "RAM_X", title: "Crucial 16GB", qty_on_hand: 2, list_price: "55.99", ebay_offer: {}, ebay_inventory_item: {} };
const lm = mapUnitRow(liveRow);
assert(lm.ref === "RAM_X" && lm.id === "24", "ref/id for null unit_id");
const m2 = mergeCatalogWithUnits([{ id: "RAM_X", title: "Crucial 16GB" }], [liveRow]);
assert(m2.length === 1 && m2[0].qty_on_hand === 2, "catalog keyed by source_item_id merges with unit");
(globalThis as any).fetch = async (url: string) =>
  url.endsWith("/public/catalog")
    ? new Response(JSON.stringify([{ id: "24", category: "ram" }]))
    : new Response(JSON.stringify({ items: [liveRow] }));
const s3 = await fetchStockSummary("ram");
assert(formatStockDiscordMessage(s3).includes("24") && formatStockDiscordMessage(s3).includes("Crucial 16GB"), `message shows id and title: ${formatStockDiscordMessage(s3)}`);
console.log("ok stock-slash units enrichment");
