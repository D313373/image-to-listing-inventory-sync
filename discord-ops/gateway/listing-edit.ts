/**
 * Zero-inference Discord listing edit UX (gateway-native).
 *
 * Flow: Checkout button → field buttons → prefilled modal → inventory PATCH
 *       (+ optional Sell revise gated by EBAY_SELL_PATCH_ENABLED; default off).
 *
 * Rules:
 * - One checkout per staff; one staff per listing.
 * - No emoji checkout — buttons only.
 * - S-Mart API is SoR; never invent listing fields / Sold.
 * - When EBAY_SELL_PATCH_ENABLED=1, call real Sell revise only after units PATCH 2xx.
 */

import { reviseSellListing } from "./ebay-sell-revise";
import { reviewListingTitle, ensureResaleDisclaimer } from "./listing-compliance";
import {
  asObj,
  deepMerge,
  packageColumns,
  parseSpecifics,
  patchBodyForField,
  promoteFromEnvelopes,
  promotedOnly,
  unitMatches,
  unitRef,
  CONDITION_ENUM,
  type Obj,
} from "./envelope-core";
import { ResolveError, unitResolver } from "./unit-resolver";

const DISCORD_API = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";

const API_BASE =
  process.env.S_MART_API_BASE?.replace(/\/$/, "") ||
  "https://api.example.com/v1";

/** Per-request timeout so Discord interaction ACKs stay under 3s. */
const FETCH_TIMEOUT_MS = 2_000;

async function fetchTimed(
  url: string,
  init?: RequestInit
): Promise<Response> {
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), FETCH_TIMEOUT_MS);
  try {
    return await fetch(url, { ...init, signal: ac.signal });
  } finally {
    clearTimeout(timer);
  }
}

/** Prefix for all listing-edit custom_ids (≤100 chars total). */
export const LE_PREFIX = "le:";

export type EditableField =
  | "title"
  | "price"
  | "qty"
  | "status"
  | "description"
  | "condition"
  | "category"
  | "specifics"
  | "package";

/** Ops fields (first button row). Sell revise may follow these when gated on. */
export const BASIC_FIELDS: EditableField[] = ["title", "price", "qty", "status"];
/** Listing-content fields (second row): units + envelope PATCH, then the matching Sell inventory-item/offer revise when gated on. */
export const CONTENT_FIELDS: EditableField[] = [
  "description",
  "condition",
  "category",
  "specifics",
  "package",
];
export const EDITABLE_FIELDS: EditableField[] = [...BASIC_FIELDS, ...CONTENT_FIELDS];

const FIELD_RE = EDITABLE_FIELDS.join("|");

export type ListingSnapshot = {
  id: string;
  /** unit_id, else sku, else source_item_id, else id (live rows often have unit_id NULL). */
  ref?: string;
  sourceItemId?: string;
  unitId?: string;
  sku?: string;
  title: string;
  /** Display / patch price in major units (e.g. "55.99"). */
  price: string;
  priceMinor?: number;
  qty: string;
  status: string;
  category?: string;
  /** Promoted listing columns (read from the units row; envelope fallbacks). */
  description?: string;
  conditionId?: string;
  categoryId?: string;
  specifics?: Record<string, string[]>;
  /** Free-text package, e.g. "8 oz 6x3x1 in" (rendered from the envelope). */
  packageText?: string;
  ebayItemId?: string;
  ebaySku?: string;
  ebayOfferId?: string;
  source: "public-catalog" | "units" | "stub";
};

export type CheckoutRecord = {
  listingId: string;
  staffId: string;
  staffTag?: string;
  channelId: string;
  messageId?: string;
  checkedOutAt: number;
  snapshot: ListingSnapshot;
};

type CheckoutStore = {
  byListing: Map<string, CheckoutRecord>;
  byStaff: Map<string, string>;
};

const store: CheckoutStore = {
  byListing: new Map(),
  byStaff: new Map(),
};

function checkoutTtlMs(): number {
  const raw = process.env.LISTING_EDIT_CHECKOUT_TTL_MS;
  const n = raw ? Number(raw) : 900_000;
  return Number.isFinite(n) && n > 0 ? n : 900_000;
}

export function sellPatchEnabled(): boolean {
  return process.env.EBAY_SELL_PATCH_ENABLED === "1";
}

function apiToken(): string | undefined {
  const t =
    process.env.S_MART_API_TOKEN || process.env.S_MART_MCP_TOKEN;
  return t && t.length > 0 ? t : undefined;
}

function now(): number {
  return Date.now();
}

function purgeExpired(): void {
  const ttl = checkoutTtlMs();
  const t = now();
  for (const [listingId, rec] of store.byListing) {
    if (t - rec.checkedOutAt > ttl) {
      store.byListing.delete(listingId);
      if (store.byStaff.get(rec.staffId) === listingId) {
        store.byStaff.delete(rec.staffId);
      }
    }
  }
}

export function getCheckout(listingId: string): CheckoutRecord | undefined {
  purgeExpired();
  return store.byListing.get(listingId);
}

export function getStaffCheckout(staffId: string): CheckoutRecord | undefined {
  purgeExpired();
  const listingId = store.byStaff.get(staffId);
  if (!listingId) return undefined;
  return store.byListing.get(listingId);
}

export function releaseCheckout(
  listingId: string,
  staffId?: string
): { ok: boolean; error?: string; record?: CheckoutRecord } {
  purgeExpired();
  const rec = store.byListing.get(listingId);
  if (!rec) return { ok: false, error: "Not checked out." };
  if (staffId && rec.staffId !== staffId) {
    return {
      ok: false,
      error: `Checked out by <@${rec.staffId}> — only they can release.`,
    };
  }
  store.byListing.delete(listingId);
  if (store.byStaff.get(rec.staffId) === listingId) {
    store.byStaff.delete(rec.staffId);
  }
  return { ok: true, record: rec };
}

/** Repair byStaff ↔ byListing desync (orphans that broke one-checkout-per-staff). */
function repairCheckoutIndexes(): void {
  for (const [staffId, listingId] of [...store.byStaff]) {
    const rec = store.byListing.get(listingId);
    if (!rec || rec.staffId !== staffId) {
      store.byStaff.delete(staffId);
    }
  }
  for (const [listingId, rec] of store.byListing) {
    const mapped = store.byStaff.get(rec.staffId);
    if (mapped !== listingId) {
      // Prefer live byListing as source of truth when staff has only this listing.
      if (!mapped) {
        store.byStaff.set(rec.staffId, listingId);
      }
    }
  }
}

export function claimCheckout(args: {
  listingId: string;
  staffId: string;
  staffTag?: string;
  channelId: string;
  messageId?: string;
  snapshot: ListingSnapshot;
}): { ok: boolean; error?: string; record?: CheckoutRecord } {
  purgeExpired();
  repairCheckoutIndexes();

  // One staff per listing
  const existing = store.byListing.get(args.listingId);
  if (existing && existing.staffId !== args.staffId) {
    return {
      ok: false,
      error: `Already checked out by <@${existing.staffId}> (${existing.staffTag ?? "staff"}). One staff per listing.`,
    };
  }

  // One listing per staff — scan byListing (not only byStaff map)
  for (const [lid, rec] of store.byListing) {
    if (rec.staffId === args.staffId && lid !== args.listingId) {
      return {
        ok: false,
        error: `You already have listing \`${lid}\` checked out. Release it first (one checkout per staff).`,
      };
    }
  }
  const staffListing = store.byStaff.get(args.staffId);
  if (staffListing && staffListing !== args.listingId) {
    return {
      ok: false,
      error: `You already have listing \`${staffListing}\` checked out. Release it first (one checkout per staff).`,
    };
  }

  const record: CheckoutRecord = {
    listingId: args.listingId,
    staffId: args.staffId,
    staffTag: args.staffTag,
    channelId: args.channelId,
    messageId: args.messageId,
    checkedOutAt: now(),
    snapshot: args.snapshot,
  };
  store.byListing.set(args.listingId, record);
  store.byStaff.set(args.staffId, args.listingId);
  return { ok: true, record };
}

export function updateCheckoutSnapshot(
  listingId: string,
  patch: Partial<ListingSnapshot>
): void {
  const rec = store.byListing.get(listingId);
  if (!rec) return;
  rec.snapshot = { ...rec.snapshot, ...patch };
  rec.checkedOutAt = now(); // refresh TTL on activity
}

/** custom_id helpers — keep under 100 chars. */
export function cidCheckout(listingId: string): string {
  return `${LE_PREFIX}co:${listingId}`;
}
export function cidRelease(listingId: string): string {
  return `${LE_PREFIX}rel:${listingId}`;
}
export function cidField(listingId: string, field: EditableField): string {
  return `${LE_PREFIX}f:${listingId}:${field}`;
}
export function cidModal(listingId: string, field: EditableField): string {
  return `${LE_PREFIX}m:${listingId}:${field}`;
}

export type ParsedLeId =
  | { kind: "checkout"; listingId: string }
  | { kind: "release"; listingId: string }
  | { kind: "field"; listingId: string; field: EditableField }
  | { kind: "modal"; listingId: string; field: EditableField };

export function parseLeCustomId(customId: string): ParsedLeId | null {
  if (!customId.startsWith(LE_PREFIX)) return null;
  const rest = customId.slice(LE_PREFIX.length);
  const co = /^co:(.+)$/.exec(rest);
  if (co) return { kind: "checkout", listingId: co[1] };
  const rel = /^rel:(.+)$/.exec(rest);
  if (rel) return { kind: "release", listingId: rel[1] };
  const f = new RegExp(`^f:([^:]+):(${FIELD_RE})$`).exec(rest);
  if (f) {
    return {
      kind: "field",
      listingId: f[1],
      field: f[2] as EditableField,
    };
  }
  const m = new RegExp(`^m:([^:]+):(${FIELD_RE})$`).exec(rest);
  if (m) {
    return {
      kind: "modal",
      listingId: m[1],
      field: m[2] as EditableField,
    };
  }
  return null;
}

function isEditableField(v: string): v is EditableField {
  return (EDITABLE_FIELDS as string[]).includes(v);
}

function dollarsFromMinor(minor: number | undefined): string {
  if (minor == null || !Number.isFinite(minor)) return "";
  return (minor / 100).toFixed(2);
}

function minorFromDollars(input: string): number | null {
  const cleaned = input.trim().replace(/^\$/, "");
  if (!/^\d+(\.\d{1,2})?$/.test(cleaned)) return null;
  const n = Number(cleaned);
  if (!Number.isFinite(n) || n < 0) return null;
  return Math.round(n * 100);
}

/**
 * Same qty parse as stock_summary / stock-slash `mapCatalogItem`:
 * prefer number `qty_on_hand` → `quantity` → `qty`. Digit strings accepted
 * (API sometimes JSON-strings integers); never invent a default.
 */
export function stockQtyFromRow(row: Record<string, unknown>): number | undefined {
  const raw =
    typeof row.qty_on_hand === "number"
      ? row.qty_on_hand
      : typeof row.quantity === "number"
        ? row.quantity
        : typeof row.qty === "number"
          ? row.qty
          : undefined;
  if (typeof raw === "number" && Number.isFinite(raw) && raw >= 0) {
    return Math.trunc(raw);
  }
  // Numeric strings (not used by stock formatter, but units payloads may stringify)
  for (const key of ["qty_on_hand", "quantity", "qty"] as const) {
    const v = row[key];
    if (typeof v === "string" && /^\d+$/.test(v.trim())) {
      return Number(v.trim());
    }
  }
  return undefined;
}

function sorQtyString(row: Record<string, unknown>): string {
  const n = stockQtyFromRow(row);
  return n == null ? "" : String(n);
}

function rowMatchesKey(row: Record<string, unknown>, key: string): boolean {
  return unitMatches(row, key) || String(row.item_id ?? "") === key;
}

function strOrUndef(v: unknown): string | undefined {
  return v != null && String(v).trim() !== "" ? String(v) : undefined;
}

function packageTextFrom(pkg: Obj): string | undefined {
  const parts: string[] = [];
  const w = pkg.weight as Obj | undefined;
  if (w && w.value != null) {
    parts.push(`${w.value} ${String(w.unit ?? "OUNCE").toUpperCase() === "POUND" ? "lb" : "oz"}`);
  }
  const d = pkg.dimensions as Obj | undefined;
  if (d && d.length != null && d.width != null && d.height != null) {
    parts.push(
      `${d.length}x${d.width}x${d.height} ${String(d.unit ?? "INCH").toUpperCase() === "CENTIMETER" ? "cm" : "in"}`
    );
  }
  return parts.length ? parts.join(" ") : undefined;
}

export function specificsText(s: Record<string, string[]> | undefined): string {
  return Object.entries(s ?? {})
    .map(([k, v]) => `${k}: ${(Array.isArray(v) ? v : [String(v)]).join(", ")}`)
    .join("\n");
}

/** Map public-catalog or /units row → listing snapshot (stock-compatible field keys). */
export function snapFromRow(
  row: Record<string, unknown>,
  source: ListingSnapshot["source"] = "public-catalog"
): ListingSnapshot {
  const id = String(row.id ?? row.unit_id ?? row.sku ?? row.source_item_id ?? "unknown");
  const priceMinor =
    typeof row.price_minor === "number"
      ? row.price_minor
      : typeof row.list_price === "number"
        ? Math.round(row.list_price * 100)
        : typeof row.list_price === "string" && row.list_price.trim() !== ""
          ? Math.round(Number(row.list_price) * 100)
          : undefined;
  const priceFromList =
    row.list_price != null && String(row.list_price).trim() !== ""
      ? String(row.list_price)
      : undefined;
  const statusRaw = row.status;
  const env = promoteFromEnvelopes(
    asObj(row.ebay_inventory_item),
    asObj(row.ebay_offer),
    asObj(row.ebay_offer_listing)
  );
  const specificsObj = asObj(row.item_specifics);
  const specifics = Object.keys(specificsObj).length
    ? (specificsObj as Record<string, string[]>)
    : (env.item_specifics as Record<string, string[]> | undefined);
  const pkgEnv = asObj(asObj(row.ebay_inventory_item).packageWeightAndSize);
  return {
    id,
    ref: unitRef(row) || id,
    sourceItemId: row.source_item_id != null ? String(row.source_item_id) : undefined,
    unitId: row.unit_id != null ? String(row.unit_id) : undefined,
    sku: row.sku != null ? String(row.sku) : undefined,
    title: row.title != null ? String(row.title) : "",
    price: priceFromList ?? dollarsFromMinor(priceMinor),
    priceMinor,
    qty: sorQtyString(row),
    // Blank status stays blank (same as /stock).
    status: statusRaw == null ? "" : String(statusRaw),
    category: row.category != null ? String(row.category) : undefined,
    description: strOrUndef(row.description_html ?? env.description_html),
    conditionId: strOrUndef(row.condition_id ?? env.condition_id),
    categoryId: strOrUndef(row.category_id ?? env.category_id),
    specifics,
    packageText: packageTextFrom(pkgEnv),
    ebayItemId:
      row.ebay_item_id != null
        ? String(row.ebay_item_id)
        : row.item_id != null
          ? String(row.item_id)
          : undefined,
    ebaySku: row.ebay_sku != null ? String(row.ebay_sku) : undefined,
    ebayOfferId:
      row.ebay_offer_id != null ? String(row.ebay_offer_id) : undefined,
    source,
  };
}

type UnitFetchResult =
  | { ok: true; row: Record<string, unknown>; via: string }
  | { ok: false; status?: number; via: string; detail: string };

/**
 * Same SoR source /stock uses for qty_on_hand: authenticated units API, resolved through the shared
 * unit resolver (direct GET, source_item_id / unit_id / sku filters, paged scan). Never invents qty.
 */
async function fetchUnitRowSor(
  idOrSku: string,
  token: string
): Promise<UnitFetchResult> {
  const key = idOrSku.trim();
  const via = `units resolver (${key})`;
  try {
    const row = await unitResolver(API_BASE, token).lookup(key);
    if (row) return { ok: true, row, via };
    return { ok: false, status: 404, via, detail: `No unit matching \`${key}\`.` };
  } catch (err) {
    return {
      ok: false,
      status: err instanceof ResolveError ? err.status : undefined,
      via,
      detail: err instanceof Error ? err.message : String(err),
    };
  }
}

/**
 * Discover via public catalog, then **require** units SoR enrich for qty_on_hand
 * (public catalog omits it — that is why Qty was blank→coerced to 0 before).
 */
export async function fetchListingSnapshot(
  idOrSku: string
): Promise<
  | { ok: true; snapshot: ListingSnapshot }
  | { ok: false; error: string }
> {
  const key = idOrSku.trim();
  if (!key) return { ok: false, error: "Listing id/sku required." };

  try {
    let catalogSnap: ListingSnapshot | undefined;
    const catalogRes = await fetchTimed(`${API_BASE}/public/catalog`, {
      headers: { Accept: "application/json" },
    });
    if (catalogRes.ok) {
      const payload = (await catalogRes.json()) as
        | unknown[]
        | { items?: unknown[]; units?: unknown[]; data?: unknown[] };
      const raw = Array.isArray(payload)
        ? payload
        : payload.items ?? payload.units ?? payload.data ?? [];
      const match = raw.find((row) => {
        const u = row as Record<string, unknown>;
        return rowMatchesKey(u, key);
      }) as Record<string, unknown> | undefined;
      if (match) {
        catalogSnap = snapFromRow(match, "public-catalog");
      }
    }

    const token = apiToken();
    if (!token) {
      return {
        ok: false,
        error:
          "S_MART_API_TOKEN (or S_MART_MCP_TOKEN) missing in **gateway** env. Public `/v1/public/catalog` has no `qty_on_hand` — SoR qty is `GET /v1/units` (same as /stock). Bind token on the gateway unit, restart, re-Checkout.",
      };
    }

    const unitKey = catalogSnap?.unitId || catalogSnap?.id || key;
    let fetched = await fetchUnitRowSor(unitKey, token);
    if (!fetched.ok && unitKey !== key) {
      fetched = await fetchUnitRowSor(key, token);
    }
    if (!fetched.ok) {
      return {
        ok: false,
        error: `Units SoR enrich failed (${fetched.via}: ${fetched.detail}${
          fetched.status != null ? ` status=${fetched.status}` : ""
        }). Public catalog has no qty_on_hand — cannot invent qty. Fix gateway API token /units access.`,
      };
    }

    const unitSnap = snapFromRow(fetched.row, "units");
    if (!unitSnap.sku && catalogSnap?.sku) unitSnap.sku = catalogSnap.sku;
    if (!unitSnap.ebayItemId && catalogSnap?.ebayItemId) {
      unitSnap.ebayItemId = catalogSnap.ebayItemId;
    }
    if (!unitSnap.category && catalogSnap?.category) {
      unitSnap.category = catalogSnap.category;
    }
    if (!unitSnap.title && catalogSnap?.title) unitSnap.title = catalogSnap.title;
    if (!unitSnap.price && catalogSnap?.price) {
      unitSnap.price = catalogSnap.price;
      unitSnap.priceMinor = catalogSnap.priceMinor;
    }

    return { ok: true, snapshot: unitSnap };
  } catch (err) {
    return {
      ok: false,
      error: `API unreachable: ${err instanceof Error ? err.message : String(err)}`,
    };
  }
}

/** Re-fetch SoR into an existing checkout (Qty button). */
export async function refreshCheckoutFromSor(
  listingId: string
): Promise<
  | { ok: true; snapshot: ListingSnapshot }
  | { ok: false; error: string }
> {
  const fetched = await fetchListingSnapshot(listingId);
  if (!fetched.ok) return fetched;
  updateCheckoutSnapshot(listingId, fetched.snapshot);
  const rec = getCheckout(listingId);
  if (!rec) return { ok: false, error: "Checkout lost during SoR refresh." };
  return { ok: true, snapshot: rec.snapshot };
}

/**
 * Field-button response: for qty, refresh units SoR first; never open a modal
 * with invented qty. Discord interaction body to res.end(JSON.stringify(...)).
 * Always returns an ACK body (never throws) so Discord does not spin forever.
 */
export async function prepareFieldModalResponse(args: {
  listingId: string;
  field: EditableField;
  checkout: CheckoutRecord;
}): Promise<Record<string, unknown>> {
  try {
    let snap = args.checkout.snapshot;
    if (args.field === "qty") {
      const refreshed = await refreshCheckoutFromSor(args.listingId);
      if (!refreshed.ok) {
        return ephemeral(refreshed.error);
      }
      snap = refreshed.snapshot;
      if (snap.qty.trim() === "") {
        return ephemeral(
          `SoR \`qty_on_hand\` missing for \`${args.listingId}\` after units enrich (via ${snap.source}). /stock uses the same field — check the unit row. Not defaulting to 0.`
        );
      }
    }
    return modalResponse(buildModal(args.listingId, args.field, snap));
  } catch (err) {
    return ephemeral(
      `Field modal error: ${err instanceof Error ? err.message : String(err)}`
    );
  }
}

/**
 * Release button ACK — sync, always responds within the interaction window.
 * Root cause of hang: any throw / missing res.end left Discord spinning ("thinking").
 * Idempotent: if store has no checkout (stale UI / restart), still type-7 reset to Checkout.
 */
export function prepareReleaseResponse(args: {
  listingId: string;
  staffId: string;
}): Record<string, unknown> {
  try {
    const released = releaseCheckout(args.listingId, args.staffId);
    if (released.ok && released.record) {
      return updateMessage({
        content: formatListingCard(released.record.snapshot, null),
        components: listingComponents(args.listingId, false),
      });
    }
    if (released.error && /Checked out by/.test(released.error)) {
      return ephemeral(released.error);
    }
    // Not checked out — clear Release UI so the message is not stuck.
    return updateMessage({
      content: `**Listing** \`${args.listingId}\`\nReleased (no active gateway checkout). Press **Checkout** to edit (one staff / listing; buttons only).`,
      components: listingComponents(args.listingId, false),
    });
  } catch (err) {
    return ephemeral(
      `Release error: ${err instanceof Error ? err.message : String(err)}`
    );
  }
}

export type PatchResult = {
  ok: boolean;
  inventory: {
    attempted: boolean;
    stubbed: boolean;
    status?: number;
    message: string;
  };
  sell: {
    attempted: boolean;
    stubbed: boolean;
    enabled: boolean;
    message: string;
  };
  snapshot?: ListingSnapshot;
};

function applyLocalField(
  snap: ListingSnapshot,
  field: EditableField,
  value: string
): { ok: true; next: ListingSnapshot } | { ok: false; error: string } {
  const v = value.trim();
  if (field === "title") {
    if (!v) return { ok: false, error: "Title cannot be empty." };
    const review = reviewListingTitle(v, [snap.specifics?.MPN, snap.specifics?.Model, snap.specifics?.['Manufacturer Part Number']]);
    if (review.issue) return { ok: false, error: review.issue };
    return { ok: true, next: { ...snap, title: review.title } };
  }
  if (field === "price") {
    const minor = minorFromDollars(v);
    if (minor == null) {
      return { ok: false, error: "Price must look like 12.34 (USD)." };
    }
    return {
      ok: true,
      next: {
        ...snap,
        price: dollarsFromMinor(minor),
        priceMinor: minor,
      },
    };
  }
  if (field === "qty") {
    if (!/^\d+$/.test(v)) {
      return { ok: false, error: "Qty must be a non-negative integer." };
    }
    return { ok: true, next: { ...snap, qty: v } };
  }
  if (field === "description") {
    if (!v) return { ok: false, error: "Description cannot be empty." };
    return { ok: true, next: { ...snap, description: ensureResaleDisclaimer(v) } };
  }
  if (field === "condition") {
    const cid = v.toUpperCase();
    if (!CONDITION_ENUM.has(cid)) {
      return {
        ok: false,
        error: `Condition must be an eBay enum, e.g. NEW_OTHER, USED_GOOD, FOR_PARTS_OR_NOT_WORKING (got \`${v.slice(0, 30)}\`).`,
      };
    }
    return { ok: true, next: { ...snap, conditionId: cid } };
  }
  if (field === "category") {
    if (!/^\d{1,12}$/.test(v)) {
      return { ok: false, error: "Category must be the numeric eBay category id." };
    }
    return { ok: true, next: { ...snap, categoryId: v } };
  }
  if (field === "specifics") {
    const parsed = parseSpecifics(value);
    if (!parsed) {
      return { ok: false, error: "Specifics: one per line as `Name: value1, value2`." };
    }
    // Units PATCH deep-merges objects: names merge, value arrays replace.
    return { ok: true, next: { ...snap, specifics: { ...(snap.specifics ?? {}), ...parsed } } };
  }
  if (field === "package") {
    const body = patchBodyForField("package", v);
    if (!body) {
      return { ok: false, error: "Package: weight and/or dims, e.g. `8 oz 6x3x1 in` or `2 lb 10x5x3 cm`." };
    }
    const pkg = asObj(asObj(body.ebay_inventory_item).packageWeightAndSize);
    return { ok: true, next: { ...snap, packageText: packageTextFrom(pkg) } };
  }
  // status — allow blank (catalog sometimes blank)
  if (v.length > 40) return { ok: false, error: "Status max 40 characters." };
  return { ok: true, next: { ...snap, status: v } };
}

/**
 * PATCH /v1/units body: promoted column(s) + matching eBay envelope fragment
 * (API deep-merges, so sibling and unknown envelope keys survive).
 */
export function inventoryPatchBody(
  field: EditableField,
  snap: ListingSnapshot,
  raw?: string
): Record<string, unknown> {
  const v: Record<EditableField, string> = {
    title: snap.title,
    price: snap.price,
    qty: snap.qty,
    status: snap.status,
    description: snap.description ?? "",
    condition: snap.conditionId ?? "",
    category: snap.categoryId ?? "",
    specifics: specificsText(snap.specifics),
    package: raw ?? snap.packageText ?? "",
  };
  const body = patchBodyForField(field, v[field]);
  if (body) return body;
  // status may be blank (valid for catalog rows); everything else was validated earlier.
  return field === "status" ? { status: snap.status } : {};
}

export async function patchListingField(args: {
  snapshot: ListingSnapshot;
  field: EditableField;
  value: string;
}): Promise<PatchResult> {
  const applied = applyLocalField(args.snapshot, args.field, args.value);
  if (!applied.ok) {
    return {
      ok: false,
      inventory: {
        attempted: false,
        stubbed: false,
        message: applied.error,
      },
      sell: {
        attempted: false,
        stubbed: true,
        enabled: sellPatchEnabled(),
        message: "Skipped — validation failed.",
      },
    };
  }

  const next = applied.next;
  const token = apiToken();
  // Numeric id is always present and unique; unit_id may be NULL on live rows.
  const unitKey = /^\d+$/.test(next.id) ? next.id : next.unitId || next.id;

  let inventory: PatchResult["inventory"];
  if (!token) {
    inventory = {
      attempted: false,
      stubbed: true,
      message:
        "S_MART_API_TOKEN unset — inventory PATCH stubbed (UI OK). Bind token on VPS to write SoR.",
    };
  } else {
    try {
      const patchBody = inventoryPatchBody(args.field, next, args.value);
      const resolver = unitResolver(API_BASE, token);
      let res = await resolver.request("PATCH", unitKey, patchBody);
      let text = res.text;
      if (!res.ok && (res.status === 400 || res.status === 422)) {
        // API build that rejects envelope fragments: retry with promoted columns only.
        const fallback = promotedOnly(patchBody);
        if (Object.keys(fallback).length && Object.keys(fallback).length < Object.keys(patchBody).length) {
          res = await resolver.request("PATCH", unitKey, fallback);
          text = res.text;
        }
      }
      if (res.ok) {
        inventory = {
          attempted: true,
          stubbed: false,
          status: res.status,
          message: `Inventory PATCH ok (${res.status}).`,
        };
      } else {
        inventory = {
          attempted: true,
          stubbed: false,
          status: res.status,
          message: `Inventory PATCH failed (${res.status}): ${text.slice(0, 160)}`,
        };
      }
    } catch (err) {
      inventory = {
        attempted: true,
        stubbed: false,
        message: `Inventory PATCH error: ${
          err instanceof Error ? err.message : String(err)
        }`,
      };
    }
  }

  const inventoryOk =
    inventory.stubbed ||
    (inventory.attempted &&
      inventory.status != null &&
      inventory.status >= 200 &&
      inventory.status < 300);

  const sellEnabled = sellPatchEnabled();
  let sell: PatchResult["sell"];
  if (!sellEnabled) {
    sell = {
      attempted: false,
      stubbed: true,
      enabled: false,
      message:
        "EBAY_SELL_PATCH_ENABLED=0 — Sell API stubbed. Inventory path independent.",
    };
  } else if (!inventory.attempted || inventory.stubbed || !inventoryOk) {
    // Never call eBay unless S-Mart units PATCH actually succeeded.
    sell = {
      attempted: false,
      stubbed: true,
      enabled: true,
      message:
        "Sell skipped — S-Mart units PATCH did not succeed (SoR-first; no eBay call).",
    };
  } else {
    const revised = await reviseSellListing({
      field: args.field,
      snapshot: next,
    });
    sell = {
      attempted: revised.attempted,
      stubbed: revised.stubbed,
      enabled: true,
      message: revised.message,
    };
  }

  // Listing-edit ok tracks inventory SoR. Sell failures are reported but do not
  // roll back the units PATCH (eBay is follow-up).
  const ok = inventoryOk;
  console.log(`[listing-edit] unit=${args.snapshot.id} field=${args.field} inv=${inventory.status ?? "stub"} sell=${sell.message}`);

  return { ok, inventory, sell, snapshot: next };
}

export function formatListingCard(
  snap: ListingSnapshot,
  checkout?: CheckoutRecord | null
): string {
  const lines = [
    `**Listing** \`${snap.id}\`${snap.ref && snap.ref !== snap.id ? ` · \`${snap.ref}\`` : ""}${snap.sku ? ` · sku \`${snap.sku}\`` : ""}`,
    snap.title ? snap.title : "_(no title)_",
    `Price: $${snap.price || "—"} · Qty: ${snap.qty || "—"} · Status: ${
      snap.status === "" ? "(blank)" : snap.status || "—"
    }`,
  ];
  const content: string[] = [];
  if (snap.categoryId || snap.category) content.push(`Category: ${snap.categoryId ?? snap.category}`);
  if (snap.conditionId) content.push(`Condition: ${snap.conditionId}`);
  const nSpec = Object.keys(snap.specifics ?? {}).length;
  content.push(`Specifics: ${nSpec || "—"}`);
  content.push(`Package: ${snap.packageText ?? "—"}`);
  content.push(`Desc: ${snap.description ? "yes" : "—"}`);
  lines.push(content.join(" · "));
  if (snap.ebayItemId) lines.push(`eBay ItemID: \`${snap.ebayItemId}\``);
  lines.push(`Source: ${snap.source} (API SoR)`);
  if (checkout) {
    lines.push(
      `Checked out by <@${checkout.staffId}> — edit fields below. Release when done.`
    );
  } else {
    lines.push("Press **Checkout** to edit (one staff / listing; buttons only).");
  }
  return lines.join("\n");
}

function button(
  customId: string,
  label: string,
  style: 1 | 2 | 3 | 4 = 2
): Record<string, unknown> {
  return {
    type: 2,
    style,
    custom_id: customId,
    label: label.slice(0, 80),
  };
}

export function listingComponents(
  listingId: string,
  checkedOut: boolean
): Array<Record<string, unknown>> {
  if (!checkedOut) {
    return [
      {
        type: 1,
        components: [button(cidCheckout(listingId), "Checkout", 1)],
      },
    ];
  }
  const fieldButtons = (fields: EditableField[]) => ({
    type: 1,
    components: fields.map((f) =>
      button(
        cidField(listingId, f),
        f === "qty" ? "Qty" : f[0].toUpperCase() + f.slice(1),
        2
      )
    ),
  });
  const fieldRow = fieldButtons(BASIC_FIELDS);
  const contentRow = fieldButtons(CONTENT_FIELDS);
  const releaseRow = {
    type: 1,
    components: [button(cidRelease(listingId), "Release", 4)],
  };
  return [fieldRow, contentRow, releaseRow];
}

export function buildModal(
  listingId: string,
  field: EditableField,
  snap: ListingSnapshot
): Record<string, unknown> {
  const labels: Record<EditableField, string> = {
    title: "Title",
    price: "Price (USD, e.g. 55.99)",
    qty: "Qty on hand",
    status: "Status (blank OK)",
    description: "Description (HTML ok)",
    condition: "Condition enum (USED_GOOD, NEW_OTHER...)",
    category: "eBay category id",
    specifics: "Item specifics: Name: v1, v2 (one per line)",
    package: "Package e.g. 8 oz 6x3x1 in",
  };
  // Never invent qty (no blank→"0"). Only prefill when SoR gave a real value.
  // Discord rejects type-9 if `value` length < min_length — omit `value` when blank.
  const values: Record<EditableField, string> = {
    // Leave overlong titles blank so submitting the form cannot save a partial identifier.
    title: snap.title.length <= 80 ? snap.title : "",
    price: snap.price,
    qty: snap.qty.trim(),
    status: snap.status,
    description: snap.description ?? "",
    condition: snap.conditionId ?? "",
    category: snap.categoryId ?? "",
    specifics: specificsText(snap.specifics),
    package: snap.packageText ?? "",
  };
  const maxLen: Record<EditableField, number> = {
    title: 80,
    price: 16,
    qty: 8,
    status: 40,
    description: 4000,
    condition: 40,
    category: 12,
    specifics: 4000,
    package: 60,
  };
  const style = field === "title" || field === "description" || field === "specifics" ? 2 : 1;
  const minLength = field === "status" ? 0 : 1;
  const value = values[field].slice(0, maxLen[field]);
  const textInput: Record<string, unknown> = {
    type: 4,
    custom_id: "value",
    label: labels[field].slice(0, 45),
    style,
    required: field !== "status",
    max_length: maxLen[field],
    min_length: minLength,
  };
  if (value.length >= minLength) {
    textInput.value = value;
  }
  return {
    custom_id: cidModal(listingId, field),
    title: `Edit ${field}`.slice(0, 45),
    components: [
      {
        type: 1,
        components: [textInput],
      },
    ],
  };
}

export function extractModalValue(
  data: Record<string, unknown> | undefined
): string {
  const components = (data?.components ?? []) as Array<{
    components?: Array<{ custom_id?: string; value?: string }>;
  }>;
  for (const row of components) {
    for (const c of row.components ?? []) {
      if (c.custom_id === "value") return String(c.value ?? "");
    }
  }
  // Fallback: first text input
  for (const row of components) {
    for (const c of row.components ?? []) {
      if (c.value != null) return String(c.value);
    }
  }
  return "";
}

export function ephemeral(content: string): Record<string, unknown> {
  return {
    type: 4,
    data: { content, flags: 64 },
  };
}

export function updateMessage(args: {
  content: string;
  components: Array<Record<string, unknown>>;
}): Record<string, unknown> {
  return {
    type: 7,
    data: {
      content: args.content,
      components: args.components,
    },
  };
}

export function modalResponse(
  modal: Record<string, unknown>
): Record<string, unknown> {
  return { type: 9, data: modal };
}

export async function postListingCard(args: {
  token: string;
  channelId: string;
  snapshot: ListingSnapshot;
}): Promise<{ ok: boolean; status: number; messageId?: string; error?: string }> {
  const content = formatListingCard(args.snapshot, null);
  const components = listingComponents(args.snapshot.id, false);
  const res = await fetch(
    `${DISCORD_API}/channels/${args.channelId}/messages`,
    {
      method: "POST",
      headers: {
        Authorization: `Bot ${args.token}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ content, components }),
    }
  );
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    return {
      ok: false,
      status: res.status,
      error: text.slice(0, 200) || res.statusText,
    };
  }
  const json = (await res.json()) as { id?: string };
  return { ok: true, status: res.status, messageId: json.id };
}

/** Test helper — clear in-memory checkouts. */
export function _resetCheckoutsForTests(): void {
  store.byListing.clear();
  store.byStaff.clear();
}

export { isEditableField };
