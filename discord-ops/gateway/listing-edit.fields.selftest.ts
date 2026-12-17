/** Run: npx --yes tsx gateway/listing-edit.fields.selftest.ts */
process.env.S_MART_API_TOKEN = "test-token";
process.env.S_MART_API_BASE = "https://api.test/v1";
delete process.env.EBAY_SELL_PATCH_ENABLED;

import {
  buildModal,
  EDITABLE_FIELDS,
  inventoryPatchBody,
  listingComponents,
  parseLeCustomId,
  patchListingField,
  snapFromRow,
  cidField,
  cidModal,
  formatListingCard,
} from "./listing-edit";

const assert = (c: unknown, m: string) => { if (!c) throw new Error(m); };

const row = {
  id: 24, unit_id: "RAM_X", title: "Crucial 16GB", qty_on_hand: 2, list_price: "55.99", status: "listed",
  category_id: "170083", condition_id: "NEW_OTHER", description_html: "<p>d</p>",
  item_specifics: { Brand: ["Crucial"], Capacity: ["16 GB"] },
  ebay_inventory_item: { packageWeightAndSize: { weight: { value: 1, unit: "OUNCE" }, dimensions: { length: 6, width: 3, height: 1, unit: "INCH" } } },
  ebay_offer: {},
};
const snap = snapFromRow(row, "units");
assert(snap.categoryId === "170083" && snap.conditionId === "NEW_OTHER", "category/condition read from units row");
assert(snap.packageText === "1 oz 6x3x1 in", `package text ${snap.packageText}`);
assert(snap.specifics?.Brand?.[0] === "Crucial", "specifics");
// envelope-only row (promoted columns empty) still yields a snapshot
const envOnly = snapFromRow({ id: 1, ebay_offer: { categoryId: "177" }, ebay_inventory_item: { condition: "USED_GOOD", product: { description: "x" } } }, "units");
assert(envOnly.categoryId === "177" && envOnly.conditionId === "USED_GOOD" && envOnly.description === "x", "envelope fallbacks");

for (const f of EDITABLE_FIELDS) {
  assert(parseLeCustomId(cidField("L1", f))?.kind === "field", `field id ${f}`);
  assert(parseLeCustomId(cidModal("L1", f))?.kind === "modal", `modal id ${f}`);
  const m = buildModal("L1", f, snap) as any;
  assert(m.custom_id.length < 100 && m.components[0].components[0].max_length <= 4000, `modal ${f}`);
}
const rows = listingComponents("L1", true) as any[];
assert(rows.length === 3 && rows.every((r) => r.components.length <= 5), "3 rows max 5 buttons");
assert(formatListingCard(snap).includes("Condition: NEW_OTHER"), "card shows condition");

const calls: Array<{ method: string; body: any; url?: string }> = [];
let reject = false;
(globalThis as any).fetch = async (_url: string, init: any) => {
  const body = JSON.parse(init.body);
  calls.push({ method: init.method, body, url: _url });
  if (reject && (body.ebay_offer || body.ebay_inventory_item)) return new Response("nope", { status: 422 });
  return new Response("{}", { status: 200 });
};

const cases: Array<[any, string, (b: any) => boolean]> = [
  ["title", "New title", (b) => b.title === "New title" && b.ebay_inventory_item.product.title === "New title"],
  ["price", "$19.5".replace("$", ""), (b) => b.list_price === "19.50" && b.ebay_offer.pricingSummary.price.value === "19.50"],
  ["qty", "3", (b) => b.qty_on_hand === 3 && b.ebay_offer.availableQuantity === 3],
  ["description", "<p>new</p>", (b) => b.description_html.startsWith("<p>new</p>") && b.description_html.includes("<strong>Disclaimer:</strong>") && b.ebay_offer.listingDescription === b.description_html],
  ["condition", "used_good", (b) => b.condition_id === "USED_GOOD" && b.condition_normalized === "used" && b.ebay_inventory_item.condition === "USED_GOOD"],
  ["category", "175128", (b) => b.category_id === "175128" && b.ebay_offer.categoryId === "175128"],
  ["specifics", "Speed: 3200 MHz", (b) => b.item_specifics.Brand[0] === "Crucial" && b.item_specifics.Speed[0] === "3200 MHz" && b.ebay_inventory_item.product.aspects.Speed[0] === "3200 MHz"],
  ["package", "8 oz 6x3x1 in", (b) => b.package_weight_oz === 8 && b.ebay_inventory_item.packageWeightAndSize.weight.value === 8],
];
for (const [field, value, check] of cases) {
  calls.length = 0;
  const r = await patchListingField({ snapshot: snap, field, value });
  assert(r.ok, `${field} patch ok: ${r.inventory.message}`);
  assert(calls.length === 1 && calls[0].method === "PATCH", `${field}: one PATCH`);
  assert(check(calls[0].body), `${field} body ${JSON.stringify(calls[0].body)}`);
  assert(r.sell.stubbed && !r.sell.attempted, `${field}: Sell stays gated`);
}

for (const [field, value] of [["condition", "mint"], ["category", "abc"], ["specifics", "no colon"], ["package", "heavy"], ["description", " "]] as const) {
  calls.length = 0;
  const r = await patchListingField({ snapshot: snap, field, value });
  assert(!r.ok && calls.length === 0, `${field} invalid rejected before any PATCH`);
}

reject = true;
calls.length = 0;
const fb = await patchListingField({ snapshot: snap, field: "qty", value: "5" });
assert(fb.ok && calls.length === 2 && JSON.stringify(Object.keys(calls[1].body)) === '["qty_on_hand"]', "422 → promoted-only retry");
assert(JSON.stringify(inventoryPatchBody("status", snapFromRow({ id: 1, status: "" }))) === '{"status":""}', "blank status allowed");
// live row shape: numeric id, unit_id / sku / ebay_* all null, only source_item_id
const live = snapFromRow({ id: "24", unit_id: null, sku: null, source_item_id: "RAM_CRUCIAL_16GB_3200_7F153E", title: "Crucial 16GB", status: "draft" }, "units");
assert(live.id === "24" && live.ref === "RAM_CRUCIAL_16GB_3200_7F153E" && live.sourceItemId === "RAM_CRUCIAL_16GB_3200_7F153E", "null unit_id snapshot");
assert(live.unitId === undefined, "unit_id stays undefined, never invented");
assert(formatListingCard(live).includes("`24` · `RAM_CRUCIAL_16GB_3200_7F153E`"), "card shows id and ref");
assert(snapFromRow({ id: "7" }, "units").ref === "7", "ref falls back to numeric id");
calls.length = 0;
reject = false;
const lr = await patchListingField({ snapshot: live, field: "qty", value: "2" });
assert(lr.ok && String(calls[0].url).endsWith("/v1/units/24"), `PATCH by numeric id: ${calls[0]?.url}`);
console.log("ok listing-edit fields");
