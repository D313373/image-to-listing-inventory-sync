/**
 * eBay Sell Inventory / Offer revise client for Discord listing-edit.
 *
 * Uses EBAY_REFRESH_TOKEN + EBAY_CLIENT_ID / EBAY_CLIENT_SECRET (Windows/VPS
 * tools/.env key names). Never invents Sold / qty. Status edits stay SoR-only.
 *
 * Call only when EBAY_SELL_PATCH_ENABLED=1 AND S-Mart units PATCH succeeded.
 */

import { parsePackage } from "./envelope-core";
import { ensureResaleDisclaimer, reviewListingTitle } from "./listing-compliance";
import type { EditableField, ListingSnapshot } from "./listing-edit";

const DEFAULT_SCOPES = [
  "https://api.ebay.com/oauth/api_scope/sell.inventory",
  "https://api.ebay.com/oauth/api_scope/sell.account",
  "https://api.ebay.com/oauth/api_scope/sell.fulfillment",
  "https://api.ebay.com/oauth/api_scope/sell.marketing",
  "https://api.ebay.com/oauth/api_scope",
].join(" ");

const EBAY_HTTP_TIMEOUT_MS = 12_000;

export type SellReviseResult = {
  attempted: boolean;
  stubbed: boolean;
  enabled: boolean;
  status?: number;
  message: string;
  steps?: string[];
};

export type SellReviseDeps = {
  fetch?: typeof fetch;
  now?: () => number;
};

type TokenCache = { accessToken: string; expiresAtMs: number };
let tokenCache: TokenCache | null = null;

function env(name: string, fallback = ""): string {
  return (process.env[name] ?? fallback).trim();
}

export function ebayCredentialsPresent(): boolean {
  return Boolean(
    env("EBAY_CLIENT_ID") &&
      env("EBAY_CLIENT_SECRET") &&
      env("EBAY_REFRESH_TOKEN")
  );
}

export function ebayApiBase(): string {
  const mode = env("EBAY_ENV", "production").toLowerCase();
  const mock = env("EBAY_MOCK_URL").replace(/\/$/, "");
  if (mode === "mock") return mock || "http://127.0.0.1:8765";
  if (mode === "sandbox") return "https://api.sandbox.ebay.com";
  return "https://api.ebay.com";
}

function ebayCurrency(): string {
  return env("EBAY_CURRENCY", "USD") || "USD";
}

function resolveSku(snap: ListingSnapshot): string {
  return String(snap.ebaySku || snap.sku || "").trim();
}

function resolveOfferId(snap: ListingSnapshot): string {
  return String(snap.ebayOfferId || "").trim();
}

/** Which Sell surfaces a field touches. status → none (SoR only). */
export function sellSurfacesForField(
  field: EditableField
): Array<"inventory_item" | "offer" | "bulk_price_qty"> {
  if (field === "status") return [];
  if (field === "price" || field === "qty") return ["bulk_price_qty"];
  if (field === "category") return ["offer"];
  if (field === "description") return ["inventory_item", "offer"];
  return ["inventory_item"];
}

async function fetchTimed(
  url: string,
  init: RequestInit | undefined,
  fetchImpl: typeof fetch
): Promise<Response> {
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), EBAY_HTTP_TIMEOUT_MS);
  try {
    return await fetchImpl(url, { ...init, signal: ac.signal });
  } finally {
    clearTimeout(timer);
  }
}

async function readJson(
  res: Response
): Promise<{ status: number; body: unknown; text: string }> {
  const text = await res.text().catch(() => "");
  let body: unknown = {};
  if (text.trim()) {
    try {
      body = JSON.parse(text);
    } catch {
      body = { raw: text.slice(0, 400) };
    }
  }
  return { status: res.status, body, text };
}

export async function getUserAccessToken(
  deps: SellReviseDeps = {}
): Promise<string> {
  if (!ebayCredentialsPresent()) {
    throw new Error(
      "eBay credentials missing — set EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, EBAY_REFRESH_TOKEN"
    );
  }
  const fetchImpl = deps.fetch ?? fetch;
  const nowMs = (deps.now ?? Date.now)();
  if (
    tokenCache &&
    tokenCache.accessToken &&
    nowMs < tokenCache.expiresAtMs - 60_000
  ) {
    return tokenCache.accessToken;
  }

  const clientId = env("EBAY_CLIENT_ID");
  const clientSecret = env("EBAY_CLIENT_SECRET");
  const refresh = env("EBAY_REFRESH_TOKEN");
  const basic = Buffer.from(`${clientId}:${clientSecret}`).toString("base64");
  const scopes = env("EBAY_OAUTH_SCOPES") || DEFAULT_SCOPES;
  const body = new URLSearchParams({
    grant_type: "refresh_token",
    refresh_token: refresh,
    scope: scopes,
  });

  const res = await fetchTimed(
    `${ebayApiBase()}/identity/v1/oauth2/token`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        Authorization: `Basic ${basic}`,
      },
      body: body.toString(),
    },
    fetchImpl
  );
  const parsed = await readJson(res);
  if (!res.ok) {
    throw new Error(
      `eBay token refresh failed HTTP ${parsed.status}: ${parsed.text.slice(0, 180)}`
    );
  }
  const access = (parsed.body as { access_token?: string })?.access_token;
  if (!access) {
    throw new Error("eBay token response missing access_token");
  }
  const expiresIn = Number(
    (parsed.body as { expires_in?: number })?.expires_in ?? 7200
  );
  tokenCache = {
    accessToken: access,
    expiresAtMs: nowMs + (Number.isFinite(expiresIn) ? expiresIn : 7200) * 1000,
  };
  return access;
}

/** Test helper — clear cached OAuth token. */
export function _resetEbayTokenCacheForTests(): void {
  tokenCache = null;
}

export async function ebayJson(
  method: string,
  path: string,
  token: string,
  body: unknown | undefined,
  fetchImpl: typeof fetch
): Promise<{ status: number; body: unknown; text: string }> {
  const url = path.startsWith("http") ? path : `${ebayApiBase()}${path}`;
  const headers: Record<string, string> = {
    Authorization: `Bearer ${token}`,
    Accept: "application/json",
    "Accept-Language": "en-US",
    "Content-Language": "en-US",
  };
  let payload: string | undefined;
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    payload = JSON.stringify(body);
  }
  const res = await fetchTimed(
    url,
    { method, headers, body: payload },
    fetchImpl
  );
  return readJson(res);
}

async function findOfferForSku(
  token: string,
  sku: string,
  fetchImpl: typeof fetch
): Promise<Record<string, unknown> | null> {
  const res = await ebayJson(
    "GET",
    `/sell/inventory/v1/offer?sku=${encodeURIComponent(sku)}`,
    token,
    undefined,
    fetchImpl
  );
  if (res.status >= 300 || !res.body || typeof res.body !== "object") {
    return null;
  }
  const offers = (res.body as { offers?: Array<Record<string, unknown>> }).offers;
  if (!Array.isArray(offers) || !offers.length) return null;
  const marketplace = env("EBAY_MARKETPLACE_ID", "EBAY_US") || "EBAY_US";
  return [...offers].sort((a, b) => {
    const score = (o: Record<string, unknown>): number =>
      (String(o.status ?? "").toUpperCase() === "PUBLISHED" ? 0 : 2) +
      (String(o.marketplaceId ?? marketplace) === marketplace ? 0 : 1);
    return score(a) - score(b);
  })[0];
}

async function findOfferIdForSku(
  token: string,
  sku: string,
  fetchImpl: typeof fetch
): Promise<string> {
  const offer = await findOfferForSku(token, sku, fetchImpl);
  return String(offer?.offerId || "").trim();
}

/** GET-only keys eBay returns but PUT inventory_item does not accept. */
const INVENTORY_GET_ONLY_KEYS = ["sku", "locale", "groupIds", "inventoryItemGroupKeys"];

/**
 * PUT replaces the whole inventory item, so start from the full GET body
 * (denylist, not allowlist): conditionDescriptors, packageWeightAndSize,
 * product.* (brand/mpn/upc/epid/videoIds/aspects) and any future key survive.
 */
export function inventoryPutBodyFromGet(
  existing: Record<string, unknown>,
  title?: string,
  qty?: number
): Record<string, unknown> {
  const body = JSON.parse(JSON.stringify(existing)) as Record<string, unknown>;
  for (const k of INVENTORY_GET_ONLY_KEYS) delete body[k];

  if (title != null) {
    const product =
      body.product && typeof body.product === "object"
        ? (body.product as Record<string, unknown>)
        : {};
    product.title = title;
    body.product = product;
  }
  if (qty != null) {
    const availability =
      body.availability && typeof body.availability === "object"
        ? (body.availability as Record<string, unknown>)
        : {};
    const ship =
      availability.shipToLocationAvailability &&
      typeof availability.shipToLocationAvailability === "object"
        ? (availability.shipToLocationAvailability as Record<string, unknown>)
        : {};
    ship.quantity = qty;
    availability.shipToLocationAvailability = ship;
    body.availability = availability;
  }
  return body;
}

function ebayErrorSummary(res: { status: number; body: unknown; text: string }): string {
  const errors = (res.body as { errors?: Array<{ errorId?: number; message?: string; longMessage?: string }> } | null)?.errors;
  if (Array.isArray(errors) && errors.length) {
    return errors
      .slice(0, 2)
      .map((e) => `${e.errorId ?? ""} ${e.longMessage || e.message || ""}`.trim())
      .join(" | ")
      .slice(0, 220);
  }
  return res.text.slice(0, 160);
}

/** Fields accepted by updateOffer (PUT /offer/{offerId}). GET-only identifiers/status/listing are stripped. */
const OFFER_UPDATE_KEYS = [
  "availableQuantity",
  "categoryId",
  "charity",
  "extendedProducerResponsibility",
  "hideBuyerDetails",
  "includeCatalogProductDetails",
  "listingDescription",
  "listingDuration",
  "listingPolicies",
  "listingStartDate",
  "lotSize",
  "merchantLocationKey",
  "pricingSummary",
  "quantityLimitPerBuyer",
  "regulatory",
  "secondaryCategoryId",
  "storeCategoryNames",
  "tax",
] as const;

/**
 * PUT offer replaces the whole offer, so start from GET and keep every writable
 * field. `offerId`, `status`, `listing`, `sku`, `marketplaceId`, and `format`
 * are response/immutable fields, not updateOffer fields.
 */
export function offerPutBodyFromGet(
  existing: Record<string, unknown>
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const key of OFFER_UPDATE_KEYS) {
    if (key in existing) {
      out[key] = JSON.parse(JSON.stringify(existing[key]));
    }
  }
  return out;
}

function objectAt(parent: Record<string, unknown>, key: string): Record<string, unknown> {
  const cur = parent[key];
  if (cur && typeof cur === "object" && !Array.isArray(cur)) {
    return cur as Record<string, unknown>;
  }
  const next: Record<string, unknown> = {};
  parent[key] = next;
  return next;
}

function applyInventoryField(
  body: Record<string, unknown>,
  field: EditableField,
  snap: ListingSnapshot
): string | null {
  if (field === "condition") {
    if (!snap.conditionId) return "condition missing after validation";
    body.condition = snap.conditionId;
    return null;
  }
  if (field === "package") {
    const pkg = parsePackage(snap.packageText ?? "");
    if (!pkg) return "package missing/unparseable after validation";
    // eBay replaces the entire inventory item. Keep package fields omitted by this edit.
    Object.assign(objectAt(body, "packageWeightAndSize"), pkg);
    return null;
  }

  const product = objectAt(body, "product");
  if (field === "title") {
    const aspects = product.aspects as Record<string, unknown> | undefined;
    const review = reviewListingTitle(snap.title, [product.mpn, aspects?.MPN, aspects?.Model, aspects?.['Manufacturer Part Number'], snap.specifics?.MPN]);
    if (review.issue) return review.issue;
    product.title = review.title;
    return null;
  }
  if (field === "description") {
    product.description = ensureResaleDisclaimer(snap.description ?? "");
    return null;
  }
  if (field === "specifics") {
    if (!snap.specifics || !Object.keys(snap.specifics).length) {
      return "specifics missing after validation";
    }
    product.aspects = snap.specifics;
    return null;
  }
  return `field ${field} is not an inventory-item field`;
}

/** Inventory-item revise. Published Inventory-API listings pick up inventory-item changes automatically; do not call publishOffer again. */
async function reviseInventoryField(
  token: string,
  sku: string,
  field: EditableField,
  snap: ListingSnapshot,
  fetchImpl: typeof fetch,
  steps: string[]
): Promise<{ status: number; ok: boolean; message: string }> {
  const getRes = await ebayJson(
    "GET",
    `/sell/inventory/v1/inventory_item/${encodeURIComponent(sku)}`,
    token,
    undefined,
    fetchImpl
  );
  steps.push(`GET inventory_item → ${getRes.status}`);
  if (getRes.status >= 300 || !getRes.body || typeof getRes.body !== "object") {
    return {
      status: getRes.status,
      ok: false,
      message: `GET inventory_item failed (${getRes.status}): ${ebayErrorSummary(getRes)}`,
    };
  }
  const putBody = inventoryPutBodyFromGet(getRes.body as Record<string, unknown>);
  const invalid = applyInventoryField(putBody, field, snap);
  if (invalid) {
    return { status: 400, ok: false, message: `Sell ${field} revise aborted — ${invalid}.` };
  }
  const putRes = await ebayJson(
    "PUT",
    `/sell/inventory/v1/inventory_item/${encodeURIComponent(sku)}`,
    token,
    putBody,
    fetchImpl
  );
  steps.push(`PUT inventory_item ${field} → ${putRes.status}`);
  if (putRes.status >= 300) {
    return {
      status: putRes.status,
      ok: false,
      message: `PUT inventory_item failed (${putRes.status}): ${ebayErrorSummary(putRes)}`,
    };
  }
  return {
    status: putRes.status || 204,
    ok: true,
    message: `Sell inventory_item ${field} update ok (sku ${sku}).`,
  };
}

/** Offer revise. updateOffer is the live-listing revise path; publishOffer is only for unpublished offers. */
async function reviseOfferField(
  token: string,
  offerId: string,
  field: EditableField,
  snap: ListingSnapshot,
  fetchImpl: typeof fetch,
  steps: string[]
): Promise<{ status: number; ok: boolean; message: string }> {
  const getRes = await ebayJson(
    "GET",
    `/sell/inventory/v1/offer/${encodeURIComponent(offerId)}`,
    token,
    undefined,
    fetchImpl
  );
  steps.push(`GET offer → ${getRes.status}`);
  if (getRes.status >= 300 || !getRes.body || typeof getRes.body !== "object") {
    return {
      status: getRes.status,
      ok: false,
      message: `GET offer failed (${getRes.status}): ${ebayErrorSummary(getRes)}`,
    };
  }
  const existing = getRes.body as Record<string, unknown>;
  const putBody = offerPutBodyFromGet(existing);
  if (field === "description") {
    putBody.listingDescription = ensureResaleDisclaimer(snap.description ?? "");
  } else if (field === "category") {
    putBody.categoryId = snap.categoryId ?? "";
  } else {
    return { status: 400, ok: false, message: `field ${field} is not an offer field` };
  }
  const putRes = await ebayJson(
    "PUT",
    `/sell/inventory/v1/offer/${encodeURIComponent(offerId)}`,
    token,
    putBody,
    fetchImpl
  );
  steps.push(`PUT offer ${field} → ${putRes.status}`);
  if (putRes.status >= 300) {
    return {
      status: putRes.status,
      ok: false,
      message: `PUT offer failed (${putRes.status}): ${ebayErrorSummary(putRes)}`,
    };
  }
  const published = String(existing.status ?? "").toUpperCase() === "PUBLISHED";
  return {
    status: putRes.status || 204,
    ok: true,
    message: published
      ? `Sell offer ${field} update ok (offer ${offerId}); live listing revised.`
      : `Sell offer ${field} update ok (offer ${offerId}), but the offer is not PUBLISHED — no live listing changed.`,
  };
}

async function revisePriceOrQty(
  token: string,
  sku: string,
  offerId: string,
  field: "price" | "qty",
  snap: ListingSnapshot,
  fetchImpl: typeof fetch,
  steps: string[]
): Promise<{ status: number; message: string }> {
  const currency = ebayCurrency();
  const qty = Number(snap.qty);
  if (field === "qty" && (!Number.isFinite(qty) || qty < 0 || !/^\d+$/.test(snap.qty))) {
    return {
      status: 400,
      message: "Sell qty revise aborted — qty must be a non-negative integer (no invented Sold).",
    };
  }

  const offerPatch: Record<string, unknown> = {
    offerId,
  };
  if (field === "price") {
    offerPatch.price = { value: snap.price, currency };
  }
  if (field === "qty") {
    offerPatch.availableQuantity = qty;
  }

  const request: Record<string, unknown> = {
    sku,
    offers: [offerPatch],
  };
  if (field === "qty") {
    request.shipToLocationAvailability = { quantity: qty };
  }

  const bulk = await ebayJson(
    "POST",
    "/sell/inventory/v1/bulk_update_price_quantity",
    token,
    { requests: [request] },
    fetchImpl
  );
  steps.push(`POST bulk_update_price_quantity → ${bulk.status}`);

  // bulk API often returns 200 with per-request status in body
  const responses =
    bulk.body && typeof bulk.body === "object"
      ? (bulk.body as { responses?: Array<{ statusCode?: number; errors?: unknown }> })
          .responses
      : undefined;
  const first = Array.isArray(responses) ? responses[0] : undefined;
  const innerStatus =
    typeof first?.statusCode === "number" ? first.statusCode : bulk.status;

  if (bulk.status >= 300 || (innerStatus != null && innerStatus >= 300)) {
    const detail = bulk.text.slice(0, 160);
    return {
      status: innerStatus ?? bulk.status,
      message: `Sell ${field} revise failed (${innerStatus ?? bulk.status}): ${detail}`,
    };
  }

  return {
    status: innerStatus ?? bulk.status,
    message: `Sell ${field} revise ok (sku ${sku}, offer ${offerId}).`,
  };
}

/**
 * Real Sell revise. Does not invent Sold. Skips status (S-Mart SoR only).
 */
export async function reviseSellListing(args: {
  field: EditableField;
  snapshot: ListingSnapshot;
  deps?: SellReviseDeps;
}): Promise<SellReviseResult> {
  const enabled = true; // caller gates; result.enabled always true when invoked
  const surfaces = sellSurfacesForField(args.field);
  if (surfaces.length === 0) {
    return {
      attempted: false,
      stubbed: true,
      enabled,
      message:
        `Sell skipped for ${args.field} — S-Mart ops status is SoR-only and has no eBay listing write.`,
    };
  }

  if (!ebayCredentialsPresent()) {
    return {
      attempted: false,
      stubbed: true,
      enabled,
      message:
        "EBAY_SELL_PATCH_ENABLED=1 but EBAY_CLIENT_ID / EBAY_CLIENT_SECRET / EBAY_REFRESH_TOKEN missing — Sell stubbed.",
    };
  }

  const sku = resolveSku(args.snapshot);
  if (!sku) {
    return {
      attempted: false,
      stubbed: true,
      enabled,
      message:
        "Sell skipped — unit has no ebay_sku/sku (cannot target inventory_item).",
    };
  }

  const fetchImpl = args.deps?.fetch ?? fetch;
  const steps: string[] = [];

  try {
    const token = await getUserAccessToken(args.deps);
    steps.push("oauth ok");

    const needsOffer = surfaces.includes("offer") || surfaces.includes("bulk_price_qty");
    let offerId = resolveOfferId(args.snapshot);
    if (needsOffer && !offerId) {
      offerId = await findOfferIdForSku(token, sku, fetchImpl);
      steps.push(offerId ? `offer lookup → ${offerId}` : "offer lookup → none");
    }

    if (surfaces.includes("bulk_price_qty") && (args.field === "price" || args.field === "qty")) {
      if (!offerId) {
        return {
          attempted: true,
          stubbed: false,
          enabled,
          message: `Sell ${args.field} revise needs offerId (ebay_offer_id on unit or GET /offer?sku=).`,
          steps,
        };
      }
      const out = await revisePriceOrQty(
        token,
        sku,
        offerId,
        args.field,
        args.snapshot,
        fetchImpl,
        steps
      );
      return {
        attempted: true,
        stubbed: false,
        enabled,
        status: out.status,
        message: out.message,
        steps,
      };
    }

    if (args.field === "description") {
      const itemOut = await reviseInventoryField(token, sku, args.field, args.snapshot, fetchImpl, steps);
      if (!offerId) {
        return {
          attempted: true,
          stubbed: false,
          enabled,
          status: itemOut.status,
          message: `${itemOut.message} Offer description skipped — no offerId.`,
          steps,
        };
      }
      const offerOut = await reviseOfferField(token, offerId, args.field, args.snapshot, fetchImpl, steps);
      const ok = itemOut.ok && offerOut.ok;
      return {
        attempted: true,
        stubbed: false,
        enabled,
        status: ok ? offerOut.status : offerOut.ok ? itemOut.status : offerOut.status,
        message: `${itemOut.message} ${offerOut.message}`,
        steps,
      };
    }

    if (args.field === "category") {
      if (!offerId) {
        return {
          attempted: true,
          stubbed: false,
          enabled,
          message: "Sell category revise needs offerId (ebay_offer_id on unit or GET /offer?sku=).",
          steps,
        };
      }
      const out = await reviseOfferField(token, offerId, args.field, args.snapshot, fetchImpl, steps);
      return {
        attempted: true,
        stubbed: false,
        enabled,
        status: out.status,
        message: out.message,
        steps,
      };
    }

    if (surfaces.includes("inventory_item")) {
      const out = await reviseInventoryField(token, sku, args.field, args.snapshot, fetchImpl, steps);
      return {
        attempted: true,
        stubbed: false,
        enabled,
        status: out.status,
        message: out.message,
        steps,
      };
    }

    return {
      attempted: false,
      stubbed: true,
      enabled,
      message: `Sell skipped — unsupported field ${args.field}.`,
      steps,
    };
  } catch (err) {
    return {
      attempted: true,
      stubbed: false,
      enabled,
      message: `Sell revise error: ${
        err instanceof Error ? err.message : String(err)
      }`,
      steps,
    };
  }
}
