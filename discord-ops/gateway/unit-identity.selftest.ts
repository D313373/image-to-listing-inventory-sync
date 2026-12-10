/** Run: npx --yes tsx gateway/unit-identity.selftest.ts
 * Every gateway path that reads/writes /v1/units/{key} goes through the shared resolver. The fake mimics the LIVE API:
 * numeric PK, unit_id NULL (and sku/config_key dropped), item routes accept only the numeric id, capped pages. */
process.env.S_MART_API_TOKEN = "t";
process.env.S_MART_API_BASE = "https://api.test/v1";
delete process.env.EBAY_SELL_PATCH_ENABLED;
delete process.env.LISTING_DRAFT_SOR_PATCH;
delete process.env.LISTING_DRAFT_REQUIRE_FIELDS;

import { unitAliases, withUnitIdentity, type Obj } from "./envelope-core";
import { fetchStockSummary } from "./stock-slash";
import { patchListingField, snapFromRow } from "./listing-edit";
import { patchUnitStatusOnDecision, resolveUnitPathKey, unitsClientFor } from "./listing-draft-approval";
import { UnitResolver, resetUnitResolvers, unitResolver } from "./unit-resolver";

const assert = (c: unknown, m: string) => { if (!c) throw new Error(m); };

type Row = Obj & { id: number };
function makeServer(opts: { dropCols?: string[]; pageCap?: number; ignoreFilters?: boolean } = {}) {
  const rows = new Map<number, Row>();
  const log: string[] = [];
  let next = 60;
  const drop = opts.dropCols ?? ["unit_id"];
  const cap = opts.pageCap ?? 200;
  const seed = (n: number) => { for (let i = 0; i < n; i++) rows.set(next, { id: next++, unit_id: null, source: "ebay", source_item_id: `old-${i}`, title: `old ${i}` }); };
  const create = (b: Obj) => {
    const row: Row = { id: next++, unit_id: null, sku: null, ...Object.fromEntries(Object.entries(b).filter(([k]) => !drop.includes(k))) } as Row;
    for (const k of drop) row[k] = null;
    rows.set(row.id, row);
  };
  const fetchImpl = (async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const u = new URL(url);
    const path = u.pathname.replace("/v1", "");
    log.push(`${method} ${path}${u.search}`);
    const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
    const body = init?.body ? (JSON.parse(String(init.body)) as Obj) : undefined;
    if (body) for (const k of ["item_specifics", "source_payload", "ebay_offer_listing", "ebay_product_compatibility", "ebay_sync_meta", "ebay_inventory_item", "ebay_offer"]) {
      assert(body[k] !== "" && body[k] !== null, `blank JSON column ${k} reached the API`);
    }
    if (method === "POST" && path === "/units") { create(body ?? {}); return json(201, { ok: true, written: 1 }); }
    const m = /^\/units\/([^/]+)$/.exec(path);
    if (m) {
      const row = /^\d+$/.test(decodeURIComponent(m[1])) ? rows.get(Number(m[1])) : undefined;
      if (!row) return json(404, { error: "not_found" });
      if (method === "GET") return json(200, row);
      if (method === "PATCH") { Object.assign(row, Object.fromEntries(Object.entries(body ?? {}).filter(([k]) => !drop.includes(k)))); return json(200, { ok: true }); }
    }
    if (method === "GET" && path === "/units") {
      let list = [...rows.values()].sort((a, b) => a.id - b.id);
      if (!opts.ignoreFilters) for (const f of ["source_item_id", "unit_id", "sku"]) { const v = u.searchParams.get(f); if (v) list = list.filter((r) => String(r[f] ?? "") === v); }
      const lim = Math.min(Number(u.searchParams.get("limit") ?? 50), cap);
      const off = Number(u.searchParams.get("offset") ?? 0);
      return json(200, { items: list.slice(off, off + lim), total: list.length });
    }
    if (path === "/public/catalog") return json(500, {});
    return json(404, { error: "not_found" });
  }) as typeof fetch;
  return { rows, log, seed, create, fetchImpl, setNext: (n: number) => { next = n; } };
}

const ID = "ITEM_DISC_52630D_1";
const created = (srv: ReturnType<typeof makeServer>) => {
  srv.create(withUnitIdentity({ unit_id: ID, source: "discord", source_item_id: "discord-9-item-1", config_key: `component|discord|${ID}`, title: "RAM",
    ebay_sync_meta: { intake: { unit_key: ID, state: "received" } } }));
  return [...srv.rows.values()].find((r) => r.source === "discord")!;
};

// identity helpers
const w = withUnitIdentity({ unit_id: "A" });
assert(w.sku === "A" && w.source_item_id === "A" && withUnitIdentity({ sku: "S" }).unit_id === "S", "withUnitIdentity fills all three");
assert(unitAliases({ id: 5, ebay_sync_meta: { intake: { unit_key: ID } } }).includes(ID), "intake unit_key is an alias");

for (const [name, opts] of Object.entries({
  "unit_id NULL": { dropCols: ["unit_id"] },
  "unit_id/sku/config_key dropped": { dropCols: ["unit_id", "sku", "config_key"] },
  "capped pages + ignored filters": { dropCols: ["unit_id", "sku", "config_key"], pageCap: 7, ignoreFilters: true },
})) {
  resetUnitResolvers();
  const srv = makeServer(opts);
  srv.seed(25);
  const row = created(srv);
  const f = srv.fetchImpl;
  (globalThis as any).fetch = f;

  // resolver: lookup + key + request
  const r = new UnitResolver("https://api.test/v1", "t", f);
  assert(Number((await r.lookup(ID))?.id) === row.id, `${name}: lookup by minted id`);
  assert((await r.key(ID)) === String(row.id), `${name}: numeric key`);
  assert((await r.request("PATCH", ID, { status: "held", item_specifics: "" })).ok && row.status === "held", `${name}: PATCH by minted id`);

  // stale cache: re-created with a new numeric id -> 404 -> re-resolve
  const oldId = row.id;
  srv.rows.delete(oldId);
  row.id = 900;
  srv.rows.set(900, row);
  assert((await r.request("PATCH", ID, { title: "after" })).ok && row.title === "after", `${name}: 404 re-resolves a stale key`);

  // draft approval: key, status patch, publish client (get + patch)
  resetUnitResolvers();
  assert((await resolveUnitPathKey(ID, "t")) === "900", `${name}: resolveUnitPathKey`);
  const sor = await patchUnitStatusOnDecision({ unitId: ID } as any, "hold");
  assert(sor.attempted && sor.httpStatus === 200, `${name}: draft status PATCH ${sor.message}`);
  const units = unitsClientFor(ID, "t");
  assert((await units.get())?.id === 900, `${name}: publish client GET`);
  const pr = await units.patch({ status: "live", ebay_offer_listing: "", ebay_sync_meta: { publish: { listing_id: "1" } } });
  assert(pr.ok && row.status === "live", `${name}: publish client PATCH`);

  // listing edit: snapshot keyed by the minted id only
  const snap = { ...snapFromRow({ ...row, id: "", unit_id: ID, qty_on_hand: 1, list_price: "5.00" } as Obj, "units"), id: "", unitId: ID };
  const edit = await patchListingField({ snapshot: snap, field: "title", value: "Edited title" });
  assert(edit.ok && row.title === "Edited title", `${name}: listing-edit PATCH ${edit.inventory.message}`);
  console.log(`ok identity ${name}`);
}

// stock-slash paged listing (no keyed access, but the same resolver paging)
{
  resetUnitResolvers();
  const srv = makeServer({ pageCap: 50 });
  srv.seed(120);
  (globalThis as any).fetch = srv.fetchImpl;
  const sum = await fetchStockSummary(null);
  assert(sum.unitCount === 120, `stock-slash lists every page (got ${sum.unitCount})`);
  assert(unitResolver("https://api.test/v1", "t") === unitResolver("https://api.test/v1", "t"), "shared resolver is cached per base+token");
}
console.log("ok unit identity (gateway paths)");
