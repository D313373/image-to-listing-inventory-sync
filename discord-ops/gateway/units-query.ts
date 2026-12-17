/**
 * Read-only questions about the inventory (search / count / by-category / by-status / availability / one unit).
 * Rows come from the units HTTP API through the shared resolver (paged, numeric ids, JSON columns normalized by
 * `mapUnitRow`); nothing here writes, and nothing reads the database directly. The agent's tools and the gateway's
 * `/status` use the same functions, so every surface answers from the same rows with the same rules.
 */
import { asObj, coverageMissing, type Obj } from "./envelope-core";
import { mapUnitRow, normalizeCategoryFilter, type StockUnit } from "./stock-slash";
import { unitResolver, type UnitResolver } from "./unit-resolver";

/** Statuses that mean "not for sale / not on the shelf" even when qty_on_hand > 0. */
export const OFF_SHELF_STATUSES = ["sold", "held", "archived", "deleted", "skipped", "retired", "returned"];
export const LIVE_STATUSES = ["live", "listed", "active"];

export type UnitView = StockUnit & {
  price?: string;
  brand?: string;
  item_type?: string;
  ebay_item_id?: string;
  /** In stock: qty_on_hand > 0 and the status is not an off-shelf one. */
  available: boolean;
  /** Published: status is live/listed. */
  live: boolean;
};

export type UnitFilter = {
  q?: string;
  category?: string;
  status?: string;
  minQty?: number;
  availableOnly?: boolean;
  liveOnly?: boolean;
};

const lc = (v: unknown): string => String(v ?? "").trim().toLowerCase();

export function viewOf(row: Obj): UnitView {
  const u = mapUnitRow(row);
  const status = lc(u.status);
  const qty = typeof u.qty_on_hand === "number" ? u.qty_on_hand : 0;
  const text = (k: string): string | undefined => {
    const v = row[k];
    return v == null || typeof v === "object" || String(v).trim() === "" ? undefined : String(v).trim();
  };
  return {
    ...u,
    price: u.list_price,
    brand: text("brand"),
    item_type: text("item_type"),
    ebay_item_id: text("ebay_item_id"),
    available: qty > 0 && !OFF_SHELF_STATUSES.includes(status),
    live: LIVE_STATUSES.includes(status),
  };
}

function haystack(v: UnitView, row: Obj): string {
  return [v.id, v.ref, v.title, v.sku, v.brand, v.item_type, v.category, v.status, v.ebay_item_id, row.model_name, row.model_number, row.source_item_id, row.unit_id, row.mpn]
    .map(lc)
    .filter(Boolean)
    .join(" ");
}

export function matches(row: Obj, f: UnitFilter): boolean {
  const v = viewOf(row);
  if (f.q) {
    const hay = haystack(v, row);
    for (const tok of lc(f.q).split(/\s+/).filter(Boolean)) if (!hay.includes(tok)) return false;
  }
  if (f.category) {
    const { matchSet } = normalizeCategoryFilter(f.category);
    if (matchSet && !matchSet.has(lc(v.category)) && !matchSet.has(lc(v.item_type))) return false;
  }
  if (f.status) {
    const wanted = f.status.split(",").map(lc).filter(Boolean);
    if (wanted.length && !wanted.includes(lc(v.status) || "(blank)")) return false;
  }
  if (f.minQty != null && (v.qty_on_hand ?? 0) < f.minQty) return false;
  if (f.availableOnly && !v.available) return false;
  if (f.liveOnly && !v.live) return false;
  return true;
}

export type SortKey = "qty_desc" | "price_asc" | "price_desc" | "title";

const num = (s: string | undefined): number => (s && Number.isFinite(Number(s)) ? Number(s) : Number.POSITIVE_INFINITY);

export function searchRows(rows: Obj[], f: UnitFilter, opts: { limit?: number; sort?: SortKey } = {}): { total: number; units: UnitView[]; qty: number } {
  const hits = rows.filter((r) => matches(r, f)).map(viewOf);
  const sort = opts.sort;
  if (sort === "qty_desc") hits.sort((a, b) => (b.qty_on_hand ?? 0) - (a.qty_on_hand ?? 0));
  else if (sort === "price_asc") hits.sort((a, b) => num(a.price) - num(b.price));
  else if (sort === "price_desc") hits.sort((a, b) => (num(b.price) === Infinity ? -1 : num(b.price)) - (num(a.price) === Infinity ? -1 : num(a.price)));
  else if (sort === "title") hits.sort((a, b) => String(a.title ?? "").localeCompare(String(b.title ?? "")));
  const limit = Math.max(1, Math.min(opts.limit ?? 15, 50));
  return { total: hits.length, units: hits.slice(0, limit), qty: hits.reduce((n, u) => n + (u.qty_on_hand ?? 0), 0) };
}

export type GroupBy = "status" | "category" | "item_type" | "available";

export function countRows(rows: Obj[], groupBy: GroupBy, f: UnitFilter = {}): { total: number; qty: number; groups: Array<{ key: string; units: number; qty: number }> } {
  const picked = rows.filter((r) => matches(r, f)).map(viewOf);
  const acc = new Map<string, { units: number; qty: number }>();
  for (const v of picked) {
    const key =
      groupBy === "available" ? (v.available ? "available" : "not available") : lc(groupBy === "status" ? v.status : groupBy === "category" ? v.category : v.item_type) || "(blank)";
    const g = acc.get(key) ?? { units: 0, qty: 0 };
    g.units++;
    g.qty += v.qty_on_hand ?? 0;
    acc.set(key, g);
  }
  return {
    total: picked.length,
    qty: picked.reduce((n, v) => n + (v.qty_on_hand ?? 0), 0),
    groups: [...acc.entries()].map(([key, g]) => ({ key, ...g })).sort((a, b) => b.units - a.units || a.key.localeCompare(b.key)),
  };
}

export function detailOf(row: Obj): Obj {
  const v = viewOf(row);
  return {
    ...v,
    condition: row.condition_id ?? asObj(row.ebay_inventory_item).condition ?? undefined,
    sold_price: row.sold_price ?? undefined,
    missing_fields: coverageMissing(row),
    photos: Array.isArray(row.media) ? row.media.length : undefined,
  };
}

const CACHE_MS = 15_000;
let cache: { key: string; at: number; rows: Obj[] } | undefined;

export function _resetUnitsCacheForTests(): void {
  cache = undefined;
}

export type LoadOpts = { base?: string; token?: string; resolver?: UnitResolver; now?: () => number; pageSize?: number; maxPages?: number };

/** All unit rows through the shared paged resolver. `truncated` when the page cap was hit. */
export async function loadUnitRows(o: LoadOpts = {}): Promise<{ rows: Obj[]; truncated: boolean }> {
  const base = (o.base ?? process.env.S_MART_API_BASE ?? "https://api.example.com/v1").replace(/\/$/, "");
  const token = o.token ?? process.env.S_MART_API_TOKEN ?? process.env.S_MART_MCP_TOKEN ?? "";
  if (!o.resolver && !token) throw new Error("S_MART_API_TOKEN (or S_MART_MCP_TOKEN) is not set for the agent service");
  const now = (o.now ?? Date.now)();
  const key = `${base}|${token}`;
  const pageSize = o.pageSize ?? 200;
  const maxPages = o.maxPages ?? 10;
  if (!o.resolver && cache && cache.key === key && now - cache.at < CACHE_MS) return { rows: cache.rows, truncated: cache.rows.length >= pageSize * maxPages };
  const resolver = o.resolver ?? unitResolver(base, token);
  const rows = await resolver.listRows({}, pageSize, maxPages);
  if (!o.resolver) cache = { key, at: now, rows };
  return { rows, truncated: rows.length >= pageSize * maxPages };
}

export async function findUnit(ref: string, o: LoadOpts = {}): Promise<Obj | null> {
  const base = (o.base ?? process.env.S_MART_API_BASE ?? "https://api.example.com/v1").replace(/\/$/, "");
  const token = o.token ?? process.env.S_MART_API_TOKEN ?? process.env.S_MART_MCP_TOKEN ?? "";
  if (!o.resolver && !token) throw new Error("S_MART_API_TOKEN (or S_MART_MCP_TOKEN) is not set for the agent service");
  return (o.resolver ?? unitResolver(base, token)).lookup(ref);
}
