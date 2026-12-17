/** Run: npx --yes tsx gateway/units-json-columns.selftest.ts
 * Every gateway write to /v1/units must keep the JSON_VALID columns valid ('' fails the live CHECK). */
process.env.S_MART_API_TOKEN = "t";
process.env.S_MART_API_BASE = "https://api.test/v1";
delete process.env.EBAY_SELL_PATCH_ENABLED;

import { JSON_COLUMNS, normalizeJsonColumns } from "./envelope-core";
import { patchListingField, snapFromRow } from "./listing-edit";
import { patchUnitStatusOnDecision, unitsClientFor } from "./listing-draft-approval";

const assert = (c: unknown, m: string) => { if (!c) throw new Error(m); };

// --- normalizer ---
const upd = normalizeJsonColumns({
  item_specifics: "", source_payload: null, ebay_inventory_item: "not json", ebay_offer: {},
  ebay_offer_listing: "[]", ebay_product_compatibility: '{"a":1}', ebay_sync_meta: { intake: { state: "x" } }, title: "",
});
assert(!("item_specifics" in upd) && !("source_payload" in upd), "update: '' / null dropped");
assert(!("ebay_inventory_item" in upd) && !("ebay_offer" in upd) && !("ebay_offer_listing" in upd), "update: invalid / empty dropped");
assert(JSON.stringify(upd.ebay_product_compatibility) === '{"a":1}', "update: valid JSON text parsed");
assert(JSON.stringify(upd.ebay_sync_meta) === '{"intake":{"state":"x"}}' && upd.title === "", "update: objects kept, other columns untouched");
const ins = normalizeJsonColumns({ ebay_inventory_item: "", ebay_offer: null, item_specifics: { Brand: ["x"] } }, { create: true });
assert(ins.ebay_inventory_item === "{}" && ins.ebay_offer === "{}", "create: NOT NULL columns -> '{}'");
for (const c of JSON_COLUMNS) assert(ins[c] !== "" && ins[c] !== undefined && ins[c] !== null, `create: ${c} present and not blank`);
assert(JSON.stringify(ins.item_specifics) === '{"Brand":["x"]}', "create: real value kept");
assert(normalizeJsonColumns({ source_payload: "5" }).source_payload === "5", "valid JSON scalar passes through");

// --- listing-edit PATCH path ---
const bodies: any[] = [];
(globalThis as any).fetch = async (_u: string, init: any) => {
  bodies.push({ method: init.method, body: JSON.parse(init.body) });
  return new Response("{}", { status: 200 });
};
const snap = snapFromRow({ id: 24, unit_id: "RAM_X", title: "t", qty_on_hand: 1, list_price: "5.00", status: "listed", item_specifics: { Brand: ["a"] } }, "units");
for (const [field, value] of [["title", "New"], ["specifics", "Speed: 3200 MHz"], ["qty", "2"]] as const) {
  bodies.length = 0;
  const r = await patchListingField({ snapshot: snap, field, value });
  assert(r.ok && bodies.length === 1, `listing-edit ${field} patched`);
  for (const c of JSON_COLUMNS) {
    const v = bodies[0].body[c];
    assert(v === undefined || (typeof v === "object" && v !== null && Object.keys(v).length > 0), `listing-edit ${field}: ${c} valid`);
  }
}

// --- draft approval status PATCH ---
bodies.length = 0;
const sor = await patchUnitStatusOnDecision({ unitId: "24" } as any, "hold");
assert(sor.attempted && bodies.length === 1 && Object.keys(bodies[0].body).join() === "status", "draft status patch is status only");

// --- publish units client PATCH (live status + offer listing + sync meta) ---
bodies.length = 0;
const client = unitsClientFor("24", "t", (globalThis as any).fetch);
await client.patch({ status: "live", ebay_offer_listing: "", ebay_sync_meta: {}, ebay_offer: null, source_payload: "x{" });
const sent = bodies[0].body;
assert(sent.status === "live", "publish patch keeps status");
for (const c of ["ebay_offer_listing", "ebay_sync_meta", "ebay_offer", "source_payload"]) assert(!(c in sent), `publish patch drops blank ${c}`);
bodies.length = 0;
await client.patch({ ebay_offer_listing: { offerId: "1", listing: { listingId: "2" } }, ebay_sync_meta: { publish: { listing_id: "2" } } });
assert(bodies[0].body.ebay_offer_listing.offerId === "1" && bodies[0].body.ebay_sync_meta.publish.listing_id === "2", "publish patch keeps real JSON");

console.log("ok units JSON columns (gateway write paths)");
