/** Run: npx --yes tsx gateway/envelope-core.selftest.ts  (shares fixtures with the Python tests) */
import { readFileSync, existsSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import {
  coverageMissing,
  deepMerge,
  normalizeCondition,
  overlayOps,
  packageColumns,
  parsePackage,
  parseSpecifics,
  patchBodyForField,
  promoteFromEnvelopes,
  promotedOnly,
  unitAliases,
  unitMatches,
  unitMissingForReady,
  unitPathKey,
  unitRef,
  type Obj,
} from "./envelope-core";

const here = dirname(fileURLToPath(import.meta.url));
const dir = [resolve(here, "../../fixtures/envelope"), resolve(here, "../fixtures/envelope")].find(existsSync);
if (!dir) {
  console.log("skip envelope-core fixtures (fixtures/ not alongside)");
  process.exit(0);
}
const load = (f: string) => JSON.parse(readFileSync(resolve(dir, f), "utf8"));
const eq = (a: unknown, b: unknown, msg: string) => {
  const x = JSON.stringify(a), y = JSON.stringify(b);
  if (x !== y) throw new Error(`${msg}\n  got:  ${x}\n  want: ${y}`);
};
const sortKeys = (v: unknown): unknown =>
  Array.isArray(v) ? v.map(sortKeys)
  : v && typeof v === "object" ? Object.fromEntries(Object.entries(v).sort(([a], [b]) => a < b ? -1 : 1).map(([k, x]) => [k, sortKeys(x)]))
  : v;
const same = (a: unknown, b: unknown, msg: string) => eq(sortKeys(a), sortKeys(b), msg);

const fns: Record<string, (...a: any[]) => unknown> = {
  deepMerge,
  normalizeCondition,
  packageColumns,
  promoteFromEnvelopes,
  patchBodyForField,
  overlayOps: (item: Obj, offer: Obj, row: Obj) => overlayOps(item, offer, row),
  unitRef,
  unitAliases,
  unitMatches,
  unitPathKey,
};
for (const c of load("core_cases.json")) {
  const got = fns[c.fn](...structuredClone(c.args));
  same(got, c.expect, `${c.fn}(${JSON.stringify(c.args)})`);
}

const fx = load("ram_listed.json");
const listing = { offerId: fx.ebay.offer.offerId, listing: fx.ebay.offer.listing };
const promoted = promoteFromEnvelopes(fx.ebay.item, fx.ebay.offer, listing);
for (const [k, want] of Object.entries(fx.expect_columns)) {
  eq(promoted[k], want, `promoteFromEnvelopes ${k}`);
}

// Round-trip: pushing a PATCH for every editable field never drops unknown envelope keys.
let item: Obj = structuredClone(fx.ebay.item);
let offer: Obj = structuredClone(fx.ebay.offer);
for (const [f, v] of [
  ["title", "New title"], ["price", "19.5"], ["qty", "2"], ["description", "<p>x</p>"],
  ["condition", "USED_GOOD"], ["category", "170083"],
  ["specifics", "Brand: Crucial\nCapacity: 16 GB"], ["package", "8 oz 6x3x1 in"],
] as const) {
  const body = patchBodyForField(f, v);
  if (!body) throw new Error(`patchBodyForField(${f}) null`);
  item = deepMerge(item, body.ebay_inventory_item ?? {}) as Obj;
  offer = deepMerge(offer, body.ebay_offer ?? {}) as Obj;
}
for (const k of Object.keys(fx.ebay.item)) {
  if (!(k in item)) throw new Error(`item key dropped: ${k}`);
}
for (const k of Object.keys(fx.ebay.offer)) {
  if (!(k in offer)) throw new Error(`offer key dropped: ${k}`);
}
eq((offer as any).pricingSummary.price.value, "19.50", "price overlay");
// objects merge on the API (aspect names are never removed by PATCH); value arrays replace
eq((item as any).product.aspects, { Brand: ["Crucial"], Type: ["DDR4 SDRAM"], Capacity: ["16 GB"], Speed: ["3200 MHz"] }, "specifics merge");
const after = promoteFromEnvelopes(item, offer, listing);
eq([after.title, after.list_price, after.qty_on_hand, after.category_id, after.package_weight_oz],
   ["New title", "19.50", 2, "170083", 8], "re-promoted after edits");

for (const bad of [["price", "abc"], ["qty", "-1"], ["condition", "mint"], ["category", "x"], ["specifics", "novalue"], ["package", "heavy"], ["title", " "]] as const) {
  eq(patchBodyForField(bad[0], bad[1]), null, `invalid ${bad[0]}`);
}
eq(parseSpecifics("A: 1, 2\n\nB: x"), { A: ["1", "2"], B: ["x"] }, "parseSpecifics");
eq(parsePackage("2 lb 10x5x3 cm"), { weight: { value: 2, unit: "POUND" }, dimensions: { length: 10, width: 5, height: 3, unit: "CENTIMETER" } }, "parsePackage");
eq(Object.keys(promotedOnly(patchBodyForField("qty", "1")!)).sort(), ["qty_on_hand"], "promotedOnly");

const missing = coverageMissing({ id: 1, title: "t" });
for (const k of ["qty_on_hand", "ebay_inventory_item", "ebay_sync_meta"]) {
  if (!missing.includes(k)) throw new Error(`coverageMissing should flag ${k}`);
}
eq(coverageMissing(fx.unit_before).length > 5, true, "live-like unit is mostly uncovered");
if (!unitMissingForReady({ ebay_inventory_item: "{}", ebay_offer: "{}" }).includes("title")) throw new Error("string envelopes");
console.log("ok envelope-core (fixtures + round-trip)");
