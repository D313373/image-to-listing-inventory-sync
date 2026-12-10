/** Run: npx --yes tsx gateway/json-check-recovery.selftest.ts
 * A 4025 (json_valid CHECK) on PATCH /units/{id} is recovered by the shared resolver ladder: fill -> scalar+fill -> scalar. */
process.env.S_MART_API_TOKEN = "t";
process.env.S_MART_API_BASE = "https://api.test/v1";
delete process.env.EBAY_SELL_PATCH_ENABLED;

import { isJsonCheckError, jsonFillFromRow, unhealthyJsonColumns, JSON_COLUMNS, type Obj } from "./envelope-core";
import { patchListingField, snapFromRow } from "./listing-edit";
import { UnitResolver, resetUnitResolvers } from "./unit-resolver";

const assert = (c: unknown, m: string) => { if (!c) throw new Error(m); };
const FAIL = JSON.stringify({ error: "SQLSTATE[23000]: Integrity constraint violation: 4025 CONSTRAINT `inventory_units.ebay_offer` failed" });

function server(q: { bindsOmitted?: boolean; jsonBreaks?: boolean; metaBreaks?: boolean; objectsBreak?: boolean } = {}) {
  const row: Obj = { id: 63, unit_id: null, source_item_id: "discord-9-item-1", title: "RAM", status: "draft", ebay_offer: "{}", extra_json: { is_lot: false }, ebay_sync_meta: { intake: { state: "received" } } };
  const patches: string[][] = [];
  const fetchImpl = (async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const u = new URL(url);
    const path = u.pathname.replace("/v1", "");
    const res = (st: number, body: unknown) => new Response(typeof body === "string" ? body : JSON.stringify(body), { status: st });
    if (path === "/units/63" && method === "GET") return res(200, row);
    if (path === "/units/63" && method === "PATCH") {
      const b = JSON.parse(String(init?.body)) as Obj;
      patches.push(Object.keys(b).sort());
      const cols = Object.keys(b).filter((k) => (JSON_COLUMNS as readonly string[]).includes(k));
      if (q.jsonBreaks && cols.length) return res(500, FAIL);
      if (q.metaBreaks && "ebay_sync_meta" in b) return res(500, FAIL);
      if (q.objectsBreak && cols.some((c) => typeof b[c] === "object")) return res(500, FAIL);
      if (q.bindsOmitted && JSON_COLUMNS.some((c) => !(c in b))) return res(500, FAIL);
      if (row.ebay_offer === "") {
        if (!("ebay_offer" in b)) return res(500, FAIL); // stored blank re-validated on every UPDATE
      }
      Object.assign(row, b);
      return res(200, { ok: true });
    }
    if (path === "/units") return res(200, { items: [row], total: 1 });
    return res(404, { error: "not_found" });
  }) as typeof fetch;
  return { row, patches, fetchImpl };
}

assert(isJsonCheckError(500, FAIL) && !isJsonCheckError(500, "boom") && !isJsonCheckError(200, FAIL), "isJsonCheckError");
const fill = jsonFillFromRow({ ebay_offer: "", extra_json: { a: 1 }, ebay_sync_meta: '{"x":1}', item_specifics: null, x_json: "" });
assert(fill.ebay_offer === "{}" && (fill.extra_json as Obj).a === 1 && (fill.ebay_sync_meta as Obj).x === 1 && fill.x_json === "{}", "jsonFillFromRow");
assert(unhealthyJsonColumns({ ebay_offer: "", ebay_inventory_item: null, extra_json: {}, ebay_sync_meta: "{}" }).join() === "ebay_inventory_item,ebay_offer", "unhealthyJsonColumns");

{ // server binds omitted JSON columns as ''
  const s = server({ bindsOmitted: true });
  const logs: string[] = [];
  const r = new UnitResolver("https://api.test/v1", "t", s.fetchImpl, { log: (m) => logs.push(m) });
  const out = await r.request("PATCH", "63", { status: "held", ebay_sync_meta: { intake: { state: "drafted" } } });
  assert(out.ok && s.row.status === "held", "fill rung lands the patch");
  assert(JSON.stringify(s.row.extra_json) === '{"is_lot":false}', "stored JSON survives the fill");
  assert(r.degraded.length === 1 && r.degraded[0].includes("'fill'") && logs.length === 1, "fill rung is reported");
}
{ // stored blank in a column the patch does not touch
  const s = server();
  s.row.ebay_offer = "";
  const r = new UnitResolver("https://api.test/v1", "t", s.fetchImpl, { log: () => {} });
  const out = await r.request("PATCH", "ITEM_X", { status: "held" }).catch(() => null);
  assert(out === null || out.status === 404 || out.ok, "unknown key does not throw");
  const out2 = await r.request("PATCH", "63", { status: "held" });
  assert(out2.ok && s.row.status === "held" && s.row.ebay_offer === "{}", "stored blank healed by the fill rung");
}
{ // any JSON in a PATCH is rejected: scalar-only lands status/title
  const s = server({ jsonBreaks: true });
  const r = new UnitResolver("https://api.test/v1", "t", s.fetchImpl, { log: () => {}, dropFirst: [], fillExclude: [] });
  const out = await r.request("PATCH", "63", { status: "held", title: "T", ebay_sync_meta: { intake: { state: "drafted" } } });
  assert(out.ok && s.row.status === "held" && s.row.title === "T", "scalar rung lands scalars");
  assert((s.row.ebay_sync_meta as Obj).intake && ((s.row.ebay_sync_meta as Obj).intake as Obj).state === "received", "JSON part did not land");
  assert(r.degraded[0].includes("'scalar'") && r.degraded[0].includes("ebay_sync_meta"), "scalar rung says what it dropped");
}
{ // nothing works: the original 500 comes back, once logged
  const s = server({ jsonBreaks: true });
  const logs: string[] = [];
  const r = new UnitResolver("https://api.test/v1", "t", s.fetchImpl, { log: (m) => logs.push(m) });
  const out = await r.request("PATCH", "63", { ebay_sync_meta: { intake: { state: "drafted" } } });
  assert(out.status === 500 && out.text.includes("4025"), "original error returned");
  assert(logs.some((m) => m.includes("not recoverable")), "logged");
}
{ // default config: ebay_sync_meta is dropped first without any opt-in
  const s = server({ metaBreaks: true });
  const r = new UnitResolver("https://api.test/v1", "t", s.fetchImpl, { log: () => {} });
  const out = await r.request("PATCH", "63", { status: "held", ebay_sync_meta: { x: 1 } });
  assert(out.ok && s.row.status === "held" && r.degraded[0].includes("no-ebay_sync_meta"), "default drop-first rung");
}
{ // live: any body carrying ebay_sync_meta 4025s; the configured drop-first rung lands the rest before anything else
  const s = server({ metaBreaks: true });
  const r = new UnitResolver("https://api.test/v1", "t", s.fetchImpl, { log: () => {}, dropFirst: ["ebay_sync_meta"], fillExclude: ["ebay_sync_meta"] });
  const out = await r.request("PATCH", "63", { status: "held", title: "T", ebay_sync_meta: { intake: { state: "drafted" } } });
  assert(out.ok && s.row.title === "T" && r.degraded[0].includes("no-ebay_sync_meta"), "meta dropped first");
}
{ // JSON text is accepted where objects are not: the data lands instead of being dropped
  const s = server({ objectsBreak: true });
  const r = new UnitResolver("https://api.test/v1", "t", s.fetchImpl, { log: () => {} });
  const out = await r.request("PATCH", "63", { status: "held", ebay_offer: { price: { value: "5" } } });
  assert(out.ok && s.row.status === "held" && String(s.row.ebay_offer).includes('"price"'), "string rung lands the JSON column");
  assert(r.degraded[0].includes("'string'") && !r.degraded[0].includes("dropped"), "string rung drops nothing");
}
{ // HTTP 400 no_editable_fields on a write is a successful no-op, not an error
  const f = (async () => new Response(JSON.stringify({ error: "no_editable_fields" }), { status: 400 })) as unknown as typeof fetch;
  const r = new UnitResolver("https://api.test/v1", "t", f, { log: () => {} });
  const out = await r.request("PATCH", "63", { photo_count: 1 });
  assert(out.ok && out.status === 200 && (out.data as Obj).noop === "no_editable_fields", "no_editable_fields is a no-op");
}
{ // clean PATCH is exactly one call
  const s = server();
  const r = new UnitResolver("https://api.test/v1", "t", s.fetchImpl, { log: () => {} });
  await r.request("PATCH", "63", { status: "held" });
  assert(s.patches.length === 1 && s.patches[0].join() === "status" && r.degraded.length === 0, "no extra calls when healthy");
}
{ // gateway write site (listing-edit) rides the same ladder
  resetUnitResolvers();
  const s = server({ bindsOmitted: true });
  (globalThis as any).fetch = s.fetchImpl;
  const snap = { ...snapFromRow({ ...s.row, id: "", unit_id: "ITEM_DISC_52630D_1" } as Obj, "units"), id: "63", unitId: "63" };
  const edit = await patchListingField({ snapshot: snap, field: "title", value: "Edited" });
  assert(edit.ok && s.row.title === "Edited", `listing-edit PATCH recovered: ${edit.inventory.message}`);
}
console.log("ok json_valid 4025 recovery (gateway)");
