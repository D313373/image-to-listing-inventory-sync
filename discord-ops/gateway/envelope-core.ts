/**
 * Units <-> eBay envelope helpers for the Discord gateway (pure, no I/O).
 * Port of ebay/ebay/envelope_core.py; both run against fixtures/envelope/*.json.
 *
 * Writes go through PATCH /v1/units/{id} only: a promoted column plus the matching
 * envelope fragment (the API deep-merges, so sibling / unknown keys survive).
 */

export type Json = null | boolean | number | string | Json[] | { [k: string]: Json };
export type Obj = Record<string, unknown>;

export const CONDITION_ENUM = new Set([
  "NEW",
  "LIKE_NEW",
  "NEW_OTHER",
  "NEW_WITH_DEFECTS",
  "MANUFACTURER_REFURBISHED",
  "CERTIFIED_REFURBISHED",
  "EXCELLENT_REFURBISHED",
  "VERY_GOOD_REFURBISHED",
  "GOOD_REFURBISHED",
  "SELLER_REFURBISHED",
  "USED_EXCELLENT",
  "USED_VERY_GOOD",
  "USED_GOOD",
  "USED_ACCEPTABLE",
  "FOR_PARTS_OR_NOT_WORKING",
]);

const WEIGHT_TO_OZ: Record<string, number> = {
  OUNCE: 1,
  POUND: 16,
  GRAM: 1 / 28.349523125,
  KILOGRAM: 1000 / 28.349523125,
};
const LENGTH_TO_IN: Record<string, number> = {
  INCH: 1,
  FEET: 12,
  CENTIMETER: 1 / 2.54,
  MILLIMETER: 1 / 25.4,
  METER: 100 / 2.54,
};

const isObj = (v: unknown): v is Obj =>
  v != null && typeof v === "object" && !Array.isArray(v);

export function isBlank(v: unknown): boolean {
  if (v == null) return true;
  if (typeof v === "string") return v.trim() === "";
  if (Array.isArray(v)) return v.length === 0;
  if (isObj(v)) return Object.keys(v).length === 0;
  return false;
}

export function dig(o: unknown, path: string[]): unknown {
  let cur: unknown = o;
  for (const k of path) {
    if (!isObj(cur)) return undefined;
    cur = cur[k];
  }
  return cur;
}

export function setPath(o: Obj, path: string[], value: unknown): void {
  let cur = o;
  for (const k of path.slice(0, -1)) {
    if (!isObj(cur[k])) cur[k] = {};
    cur = cur[k] as Obj;
  }
  cur[path[path.length - 1]] = value;
}

const clone = <T>(v: T): T => JSON.parse(JSON.stringify(v)) as T;

/** Object-merge; arrays/scalars replaced; null in overlay never wipes. */
export function deepMerge(base: unknown, overlay: unknown): unknown {
  if (isObj(base) && isObj(overlay)) {
    const out: Obj = clone(base);
    for (const [k, v] of Object.entries(overlay)) {
      if (v === null || v === undefined) continue;
      out[k] = k in out ? deepMerge(out[k], v) : clone(v);
    }
    return out;
  }
  return clone(overlay);
}

/** Live rows can have unit_id / sku / ebay_* all null; only the numeric id is guaranteed. */
export const UNIT_IDENTIFIER_FIELDS = ["unit_id", "sku", "source_item_id", "id"] as const;
export const UNIT_MATCH_FIELDS = [
  ...UNIT_IDENTIFIER_FIELDS,
  "ebay_sku",
  "ebay_offer_id",
  "ebay_item_id",
] as const;

function ident(v: unknown): string {
  if (v == null || typeof v === "object" || typeof v === "boolean") return "";
  return String(v).trim();
}

/** unit_id, else sku, else source_item_id, else numeric id ("" if none). */
export function unitRef(row: Obj): string {
  for (const f of UNIT_IDENTIFIER_FIELDS) {
    const s = ident(row[f]);
    if (s) return s;
  }
  return "";
}

export function unitAliases(row: Obj): string[] {
  const out: string[] = [];
  for (const f of UNIT_MATCH_FIELDS) {
    const s = ident(row[f]);
    if (s && !out.includes(s)) out.push(s);
  }
  // intake mints config_key = "<prefix>|<source>|<unit_id>"; the tail is the unit_id the API may not have stored
  const ck = ident(row.config_key).split("|");
  const tail = ck.length >= 3 ? ck[ck.length - 1].trim() : "";
  if (tail && !out.includes(tail)) out.push(tail);
  // intake also records the id it minted inside ebay_sync_meta.intake (survives an API that drops unit_id/config_key)
  const intake = asObj(asObj(row.ebay_sync_meta).intake);
  for (const k of ["unit_key", "minted_id"]) {
    const m = ident(intake[k]);
    if (m && !out.includes(m)) out.push(m);
  }
  return out;
}

export function unitMatches(row: Obj, key: unknown): boolean {
  const k = ident(key);
  return k !== "" && unitAliases(row).includes(k);
}

/** Live MariaDB columns with CHECK (JSON_VALID(col)): '' fails them. First two are NOT NULL. */
export const JSON_COLUMNS = [
  "item_specifics",
  "source_payload",
  "ebay_inventory_item",
  "ebay_offer",
  "ebay_offer_listing",
  "ebay_product_compatibility",
  "ebay_sync_meta",
] as const;
export const JSON_NOT_NULL_COLUMNS: readonly string[] = ["ebay_inventory_item", "ebay_offer"];

/** Bodies built on purpose by the json_valid ladder (explicit '{}' fills); normalization leaves them alone. */
const rawBodies = new WeakSet<object>();
export function rawBody(body: Obj): Obj {
  rawBodies.add(body);
  return body;
}

/** HTTP error that is MariaDB's json_valid CHECK (SQLSTATE 4025), whatever the server truncated. */
export function isJsonCheckError(status: number, text: string): boolean {
  if (status < 400) return false;
  const low = String(text).toLowerCase();
  return low.includes("4025") || low.includes("json_valid") || low.includes("check constraint") || (low.includes("sqlstate[23000]") && low.includes("constraint"));
}

/** JSON columns of a row: the known ones plus anything named `*_json`. */
export function jsonColumnNames(row: Obj): string[] {
  const names: string[] = [...JSON_COLUMNS];
  for (const k of Object.keys(row)) if (k.endsWith("_json") && !names.includes(k)) names.push(k);
  return names;
}

function parseContainer(s: string): Obj | unknown[] | null | "scalar" {
  if (!s.trim()) return null;
  try {
    const p = JSON.parse(s);
    return p && typeof p === "object" ? (p as Obj) : p === null ? null : "scalar";
  } catch {
    return null;
  }
}

/** Columns of a GET row whose stored value is not a valid JSON object/array (needs a heal PATCH). */
export function unhealthyJsonColumns(row: Obj): string[] {
  return jsonColumnNames(row).filter((c) => {
    if (!(c in row)) return false;
    const v = row[c];
    if (v === null || v === undefined) return JSON_NOT_NULL_COLUMNS.includes(c);
    if (typeof v === "object") return false;
    if (typeof v === "string") return typeof parseContainer(v) !== "object" || parseContainer(v) === null;
    return true;
  });
}

/** Every JSON column of a stored row as an explicit valid value ('{}' for blank/NULL). */
export function jsonFillFromRow(row: Obj): Obj {
  const out: Obj = {};
  for (const c of jsonColumnNames(row)) {
    let v = row[c];
    if (typeof v === "string") {
      const p = parseContainer(v);
      v = p && p !== "scalar" ? p : null;
    }
    const full = v && typeof v === "object" && (Array.isArray(v) ? v.length > 0 : Object.keys(v as Obj).length > 0);
    out[c] = full ? v : "{}";
  }
  return out;
}

/**
 * Copy of a POST/PATCH /v1/units body that can never violate JSON_VALID (mirror of
 * `normalize_json_columns` in envelope_core.py): containers stay, valid JSON text is parsed,
 * ''/null/invalid text/empty containers become '{}' on create and are dropped on update.
 */
export function normalizeJsonColumns(body: Obj, opts: { create?: boolean } = {}): Obj {
  if (rawBodies.has(body)) return body;
  const create = !!opts.create;
  const out: Obj = { ...body };
  for (const col of JSON_COLUMNS) {
    if (!(col in out)) {
      if (create) out[col] = "{}";
      continue;
    }
    let v: unknown = out[col];
    if (typeof v === "string") {
      let parsed: unknown = null;
      try {
        parsed = v.trim() ? JSON.parse(v) : null;
      } catch {
        parsed = null;
      }
      if (parsed === null || parsed === undefined) v = null;
      else if (typeof parsed === "object") v = parsed;
      else continue;
    } else if (typeof v === "boolean" || (typeof v === "number" && Number.isFinite(v))) {
      out[col] = JSON.stringify(v);
      continue;
    } else if (typeof v !== "object") {
      v = null;
    }
    const empty = v === null || (Array.isArray(v) ? v.length === 0 : Object.keys(v as Obj).length === 0);
    if (empty) {
      if (create) out[col] = "{}";
      else delete out[col];
    } else {
      out[col] = v;
    }
  }
  return out;
}

/** POST body with unit_id, sku and source_item_id all present (mirror of `with_unit_identity`). */
export function withUnitIdentity(payload: Obj): Obj {
  const out: Obj = { ...payload };
  const uid = ident(out.unit_id), sku = ident(out.sku), sid = ident(out.source_item_id);
  const base = uid || sku || sid;
  if (!base) return out;
  out.unit_id = uid || base;
  out.sku = sku || (out.unit_id as string);
  out.source_item_id = sid || (out.unit_id as string);
  return out;
}

/** Numeric primary key of a unit row ('' when absent). Never a string unit_id. */
export function numericIdOf(row: unknown): string {
  if (row && typeof row === "object" && !Array.isArray(row)) {
    for (const k of ["id", "unitId", "inventory_unit_id"]) {
      const s = ident((row as Obj)[k]);
      if (/^\d+$/.test(s)) return s;
    }
  }
  return "";
}

/** Rows of a list / detail response (array, {items|units|data|results|item}, or a bare row). */
export function unitRows(data: unknown): Obj[] {
  if (Array.isArray(data)) return data.filter((x): x is Obj => !!x && typeof x === "object");
  if (!data || typeof data !== "object") return [];
  const o = data as Obj;
  for (const k of ["items", "units", "data", "results", "item"]) {
    const v = o[k];
    if (Array.isArray(v)) return v.filter((x): x is Obj => !!x && typeof x === "object");
    if (v && typeof v === "object") return [v as Obj];
  }
  return ["id", "unit_id", "source_item_id", "sku"].some((k) => k in o) ? [o] : [];
}

/** Key for /v1/units/{key} writes: numeric id when present, else unit_id. */
export function unitPathKey(row: Obj): string {
  return ident(row.id) || ident(row.unit_id);
}

export function asObj(v: unknown): Obj {
  if (isObj(v)) return clone(v);
  if (typeof v === "string" && v.trim()) {
    try {
      const p = JSON.parse(v);
      return isObj(p) ? p : {};
    } catch {
      return {};
    }
  }
  return {};
}

export function normalizeCondition(
  raw?: string | null,
  conditionId?: string | null
): string {
  const text = (raw ?? "").trim().toLowerCase();
  if (text) {
    if (text.includes("refurb")) return "refurbished";
    if (text.includes("part")) return "for_parts";
    if (text === "new" || text === "brand new") return "new";
    return text.includes("new") ? "new_other" : "used";
  }
  const cid = (conditionId ?? "").trim().toUpperCase();
  if (!cid) return "";
  if (cid === "NEW") return "new";
  if (cid.includes("REFURBISHED")) return "refurbished";
  if (cid === "FOR_PARTS_OR_NOT_WORKING") return "for_parts";
  return "used";
}

const num = (v: unknown): number | null => {
  if (v == null || (typeof v === "string" && v.trim() === "")) return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
};

const round3 = (n: number) => Math.round(n * 1000) / 1000;
const tidy = (n: number) => n;

export function priceStr(v: unknown): string | null {
  const n = num(v);
  return n == null ? null : n.toFixed(2);
}

export function packageColumns(pkg: unknown): Record<string, number> {
  const out: Record<string, number> = {};
  if (!isObj(pkg)) return out;
  const w = pkg.weight;
  if (isObj(w)) {
    const val = num(w.value);
    const f = WEIGHT_TO_OZ[String(w.unit ?? "").toUpperCase()];
    if (val != null && f != null && val > 0) out.package_weight_oz = round3(val * f);
  }
  const d = pkg.dimensions;
  if (isObj(d)) {
    const f = LENGTH_TO_IN[String(d.unit ?? "").toUpperCase()];
    if (f != null) {
      for (const [src, col] of [
        ["length", "package_length_in"],
        ["width", "package_width_in"],
        ["height", "package_height_in"],
      ] as const) {
        const val = num(d[src]);
        if (val != null && val > 0) out[col] = round3(val * f);
      }
    }
  }
  return out;
}

export function promoteFromEnvelopes(
  item: Obj,
  offer: Obj,
  listing?: Obj | null
): Obj {
  const product = isObj(item.product) ? item.product : {};
  const policies = isObj(offer.listingPolicies) ? offer.listingPolicies : {};
  const ship = (dig(item, ["availability", "shipToLocationAvailability"]) ??
    {}) as Obj;
  const l = listing ?? {};
  const upcs = product.upc;
  const groups = item.inventoryItemGroupKeys ?? item.groupIds;
  const firstOf = (v: unknown) =>
    Array.isArray(v) && v.length ? v[0] : undefined;
  const cand: Obj = {
    title: product.title,
    description_html: product.description || offer.listingDescription,
    item_specifics: product.aspects,
    condition_id: item.condition,
    condition_description: item.conditionDescription,
    category_id: offer.categoryId,
    secondary_category_id: offer.secondaryCategoryId,
    brand: product.brand,
    mpn: product.mpn,
    upc: firstOf(upcs) ?? (typeof upcs === "string" ? upcs : undefined),
    epid: product.epid,
    fulfillment_policy_id: policies.fulfillmentPolicyId,
    payment_policy_id: policies.paymentPolicyId,
    return_policy_id: policies.returnPolicyId,
    merchant_location_key: offer.merchantLocationKey,
    marketplace_id: offer.marketplaceId,
    ebay_inventory_item_group_key: firstOf(groups),
    qty_on_hand: ship.quantity ?? offer.availableQuantity,
    list_price: priceStr(dig(offer, ["pricingSummary", "price", "value"])),
    ebay_sku: offer.sku || item.sku,
    ebay_offer_id: offer.offerId || l.offerId,
    ebay_item_id: isObj(l.listing) ? l.listing.listingId : l.listingId,
    ...packageColumns(item.packageWeightAndSize),
  };
  if (cand.condition_id) {
    cand.condition_normalized = normalizeCondition(null, String(cand.condition_id));
  }
  if (cand.qty_on_hand != null) {
    const n = num(cand.qty_on_hand);
    cand.qty_on_hand = n == null ? undefined : Math.trunc(n);
  }
  return Object.fromEntries(Object.entries(cand).filter(([, v]) => !isBlank(v)));
}

/** Write non-blank ops columns (title/qty/price) onto the envelopes in place. */
export function overlayOps(item: Obj, offer: Obj, row: Obj): { item: Obj; offer: Obj } {
  if (!isBlank(row.title)) setPath(item, ["product", "title"], row.title);
  const q = num(row.qty_on_hand);
  if (q != null && !isBlank(row.qty_on_hand)) {
    setPath(item, ["availability", "shipToLocationAvailability", "quantity"], Math.trunc(q));
    offer.availableQuantity = Math.trunc(q);
  }
  const p = priceStr(row.list_price);
  if (p != null && !isBlank(row.list_price)) {
    const cur = dig(offer, ["pricingSummary", "price", "currency"]) ?? "USD";
    setPath(offer, ["pricingSummary", "price", "currency"], cur);
    setPath(offer, ["pricingSummary", "price", "value"], p);
  }
  return { item, offer };
}

export function parseSpecifics(text: string): Record<string, string[]> | null {
  const out: Record<string, string[]> = {};
  for (const line of (text ?? "").split(/\r?\n/)) {
    if (!line.trim()) continue;
    const i = line.indexOf(":");
    if (i < 0) return null;
    const name = line.slice(0, i).trim().slice(0, 65);
    const values = line
      .slice(i + 1)
      .split(",")
      .map((v) => v.trim().slice(0, 65))
      .filter(Boolean);
    if (!name || !values.length) return null;
    out[name] = values;
  }
  return Object.keys(out).length ? out : null;
}

export function parsePackage(text: string): Obj | null {
  const pkg: Obj = {};
  const w = /(\d+(?:\.\d+)?)\s*(oz|ounces?|lbs?|pounds?)\b/i.exec(text ?? "");
  if (w) {
    pkg.weight = {
      value: tidy(Number(w[1])),
      unit: /^(lb|pound)/i.test(w[2]) ? "POUND" : "OUNCE",
    };
  }
  const d =
    /(\d+(?:\.\d+)?)\s*[x\u00d7]\s*(\d+(?:\.\d+)?)\s*[x\u00d7]\s*(\d+(?:\.\d+)?)\s*(in|inch(?:es)?|cm)?\b/i.exec(
      text ?? ""
    );
  if (d) {
    pkg.dimensions = {
      length: Number(d[1]),
      width: Number(d[2]),
      height: Number(d[3]),
      unit: (d[4] ?? "").toLowerCase() === "cm" ? "CENTIMETER" : "INCH",
    };
  }
  return Object.keys(pkg).length ? pkg : null;
}

export const ENVELOPE_FIELDS = [
  "title",
  "price",
  "qty",
  "status",
  "description",
  "condition",
  "category",
  "specifics",
  "package",
] as const;
export type EnvelopeField = (typeof ENVELOPE_FIELDS)[number];

/** PATCH /v1/units body for one edited field; null = invalid input. */
export function patchBodyForField(field: string, value: string): Obj | null {
  const v = (value ?? "").trim();
  switch (field) {
    case "title":
      return v ? { title: v, ebay_inventory_item: { product: { title: v } } } : null;
    case "price": {
      const s = priceStr(v);
      if (s == null || !/^\d+(?:\.\d{1,2})?$/.test(v)) return null;
      return {
        list_price: s,
        ebay_offer: { pricingSummary: { price: { value: s } } },
      };
    }
    case "qty": {
      if (!/^\d+$/.test(v)) return null;
      const n = Number(v);
      return {
        qty_on_hand: n,
        ebay_inventory_item: {
          availability: { shipToLocationAvailability: { quantity: n } },
        },
        ebay_offer: { availableQuantity: n },
      };
    }
    case "status":
      return v.length <= 40 ? { status: v } : null;
    case "description":
      return v
        ? {
            description_html: v,
            ebay_inventory_item: { product: { description: v } },
            ebay_offer: { listingDescription: v },
          }
        : null;
    case "condition": {
      const cid = v.toUpperCase();
      if (!CONDITION_ENUM.has(cid)) return null;
      return {
        condition_id: cid,
        condition_normalized: normalizeCondition(null, cid),
        ebay_inventory_item: { condition: cid },
      };
    }
    case "category":
      return /^\d{1,12}$/.test(v)
        ? { category_id: v, ebay_offer: { categoryId: v } }
        : null;
    case "specifics": {
      const aspects = parseSpecifics(value);
      return aspects
        ? {
            item_specifics: aspects,
            ebay_inventory_item: { product: { aspects } },
          }
        : null;
    }
    case "package": {
      const pkg = parsePackage(v);
      return pkg
        ? {
            ebay_inventory_item: { packageWeightAndSize: pkg },
            ...packageColumns(pkg),
          }
        : null;
    }
    default:
      return null;
  }
}

/** Strip envelope keys (fallback PATCH when the API rejects envelope fragments). */
export function promotedOnly(body: Obj): Obj {
  const out: Obj = {};
  for (const [k, v] of Object.entries(body)) {
    if (!k.startsWith("ebay_inventory_item") && k !== "ebay_offer") out[k] = v;
  }
  return out;
}

const READY_CHECKS: Array<[string, (row: Obj, inv: Obj, offer: Obj) => unknown[]]> = [
  ["title", (r, i) => [r.title, dig(i, ["product", "title"])]],
  ["description_html", (r, i) => [r.description_html, dig(i, ["product", "description"])]],
  ["item_specifics", (r, i) => [asObj(r.item_specifics), dig(i, ["product", "aspects"])]],
  ["condition_id", (r, i) => [r.condition_id, dig(i, ["condition"])]],
  ["condition_description", (r, i) => [r.condition_description, dig(i, ["conditionDescription"])]],
  ["category_id", (r, _i, o) => [r.category_id, dig(o, ["categoryId"])]],
  ["package_weight", (_r, i) => [dig(i, ["packageWeightAndSize", "weight", "value"])]],
  ["package_dimensions", (_r, i) => [dig(i, ["packageWeightAndSize", "dimensions"])]],
  ["fulfillment_policy_id", (r, _i, o) => [r.fulfillment_policy_id, dig(o, ["listingPolicies", "fulfillmentPolicyId"])]],
  ["payment_policy_id", (r, _i, o) => [r.payment_policy_id, dig(o, ["listingPolicies", "paymentPolicyId"])]],
  ["return_policy_id", (r, _i, o) => [r.return_policy_id, dig(o, ["listingPolicies", "returnPolicyId"])]],
  ["merchant_location_key", (r, _i, o) => [r.merchant_location_key, dig(o, ["merchantLocationKey"])]],
  ["qty_on_hand", (r) => [r.qty_on_hand]],
  ["list_price", (r, _i, o) => [r.list_price, dig(o, ["pricingSummary", "price", "value"])]],
  ["photos", (r, i) => [r.media, dig(i, ["product", "imageUrls"]), r.photo_count || undefined]],
];

/** Listing fields still missing on a GET /v1/units/{id} row (column OR envelope path). */
export function unitMissingForReady(row: Obj): string[] {
  const inv = asObj(row.ebay_inventory_item);
  const offer = asObj(row.ebay_offer);
  return READY_CHECKS.filter(
    ([, f]) => !f(row, inv, offer).some((v) => !isBlank(v))
  ).map(([k]) => k);
}

export const COVERAGE_FIELDS = [
  "qty_on_hand",
  "list_price",
  "ebay_sku",
  "ebay_offer_id",
  "ebay_item_id",
  "description_html",
  "item_specifics",
  "category_id",
  "ebay_inventory_item",
  "ebay_offer",
  "ebay_offer_listing",
  "ebay_product_compatibility",
  "ebay_sync_meta",
] as const;

/** Which COVERAGE_FIELDS are empty on a units row (for /stock and card footers). */
export function coverageMissing(row: Obj): string[] {
  return COVERAGE_FIELDS.filter((f) => {
    const v = row[f];
    if (f === "qty_on_hand") return v == null || (typeof v === "string" && v.trim() === "");
    const jsonCol =
      f === "item_specifics" || f.startsWith("ebay_inventory") || f === "ebay_offer" ||
      f === "ebay_offer_listing" || f === "ebay_product_compatibility" || f === "ebay_sync_meta";
    return jsonCol ? isBlank(asObj(v)) : isBlank(v);
  });
}
