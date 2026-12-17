/**
 * Publish one approved unit to eBay (Sell Inventory: inventory_item + offer + publish) and flip the
 * S-Mart unit to `live` on the units API.
 *
 * Only ever called from the Discord draft gate after a staff 👍 (see listing-draft-approval.ts) and
 * only when EBAY_LIST_ENABLED=1. Idempotent: every step looks before it writes, `ebay_offer_id` is saved
 * as soon as it exists, and a unit that is already live (or whose offer is already PUBLISHED on eBay)
 * is reconciled instead of published twice.
 */

import { ebayCredentialsPresent, ebayJson, getUserAccessToken, type SellReviseDeps } from "./ebay-sell-revise";
import { asObj, dig, isBlank, unitMissingForReady, type Obj } from "./envelope-core";
import { categoryConditionIds, pickAllowedCondition, publicationIssues } from "./ebay-publish-requirements";
import { ensureResaleDisclaimer, escapeHtml, reviewListingTitle, sanitizeListingTitle } from "./listing-compliance";

export type PublishUnits = {
  get(): Promise<Obj | null>;
  patch(body: Obj): Promise<{ ok: boolean; status: number; text: string }>;
};

export type PublishResult = {
  ok: boolean;
  stubbed: boolean;
  alreadyLive: boolean;
  message: string;
  sku?: string;
  offerId?: string;
  listingId?: string;
  listingUrl?: string;
  storeUrl?: string;
  steps: string[];
};

export type PublishArgs = {
  approvedBy?: { id?: string } | null;
  units: PublishUnits;
  deps?: SellReviseDeps;
  env?: Record<string, string | undefined>;
  mediaBase?: string;
  now?: () => Date;
};

const LIVE_STATUS_DEFAULT = "live";

function str(v: unknown): string {
  return v == null || typeof v === "object" ? "" : String(v).trim();
}

export function liveStatus(env: Record<string, string | undefined> = process.env): string {
  const raw = (env.LISTING_PUBLISHED_STATUS ?? "").trim();
  return raw && raw.length <= 40 ? raw : LIVE_STATUS_DEFAULT;
}

export function ebayListingUrl(listingId: string, env: Record<string, string | undefined> = process.env): string {
  const host = (env.EBAY_ENV ?? "production").toLowerCase() === "sandbox" ? "www.sandbox.ebay.com" : "www.ebay.com";
  return `https://${host}/itm/${encodeURIComponent(listingId)}`;
}

export function storeListingUrl(
  row: Obj,
  listingId: string,
  env: Record<string, string | undefined> = process.env
): string {
  const tpl = (env.S_MART_STORE_URL_TEMPLATE ?? "").trim();
  if (!tpl) return "";
  const map: Record<string, string> = {
    id: str(row.id),
    unit_id: str(row.unit_id) || str(row.id),
    sku: str(row.ebay_sku) || str(row.sku),
    item_id: listingId,
  };
  return tpl.replace(/\{(id|unit_id|sku|item_id)\}/g, (_m, k: string) => encodeURIComponent(map[k] ?? ""));
}

function absoluteMedia(url: string, base: string): string {
  if (/^https?:\/\//i.test(url)) return url;
  return `${base.replace(/\/$/, "")}/${url.replace(/^\//, "")}`;
}

function mediaOrigin(env: Record<string, string | undefined>): string {
  const explicit = (env.S_MART_MEDIA_BASE ?? "").trim();
  if (explicit) return explicit;
  const api = (env.S_MART_API_BASE ?? "https://api.example.com/v1").trim();
  try {
    return new URL(api).origin;
  } catch {
    return "https://api.example.com";
  }
}

export function ebayErrorText(res: { status: number; body: unknown; text: string }): string {
  const errs = (res.body as { errors?: Array<{ errorId?: number; message?: string; longMessage?: string }> } | null)?.errors;
  if (Array.isArray(errs) && errs.length) {
    return errs
      .slice(0, 3)
      .map((e) => `${e.errorId ?? ""} ${e.longMessage || e.message || ""}`.trim())
      .join(" | ")
      .slice(0, 300);
  }
  return res.text.slice(0, 200);
}

function policiesFrom(offer: Obj, env: Record<string, string | undefined>): Obj {
  const cur = asObj(offer.listingPolicies);
  const fill = (k: string, name: string) => {
    if (isBlank(cur[k]) && str(env[name])) cur[k] = str(env[name]);
  };
  fill("fulfillmentPolicyId", "EBAY_FULFILLMENT_POLICY_ID");
  fill("paymentPolicyId", "EBAY_PAYMENT_POLICY_ID");
  fill("returnPolicyId", "EBAY_RETURN_POLICY_ID");
  return cur;
}

function envNumber(env: Record<string, string | undefined>, name: string, fallback: number): number {
  const n = Number(str(env[name]));
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

function applyBestOfferTerms(policies: Obj, listPrice: number, env: Record<string, string | undefined>): void {
  const enabledRaw = str(env.EBAY_BEST_OFFER_ENABLED).toLowerCase();
  if (["0", "false", "no", "off"].includes(enabledRaw)) return;
  const maxDiscount = Math.min(0.5, Math.max(0, envNumber(env, "EBAY_BEST_OFFER_MAX_DISCOUNT", 0.15)));
  const autoAcceptPct = Math.min(1, Math.max(0.85, envNumber(env, "EBAY_BEST_OFFER_AUTO_ACCEPT_PCT", 0.97)));
  const declineAt = Number((listPrice * (1 - maxDiscount)).toFixed(2));
  const acceptAt = Math.max(declineAt, Number((listPrice * autoAcceptPct).toFixed(2)));
  const currency = str(env.EBAY_CURRENCY) || "USD";
  policies.bestOfferTerms = {
    bestOfferEnabled: true,
    autoAcceptPrice: { value: acceptAt.toFixed(2), currency },
    autoDeclinePrice: { value: declineAt.toFixed(2), currency },
  };
}

/** Inventory item + offer bodies from the unit row; promoted columns win over the envelopes. Never invents a field. */
export function buildPublishBodies(
  row: Obj,
  env: Record<string, string | undefined>,
  mediaBase: string
): { sku: string; inventory: Obj; offer: Obj; prepared: Obj } {
  const inv = asObj(row.ebay_inventory_item);
  const offer = asObj(row.ebay_offer);
  const product = asObj(inv.product);
  const sku = str(row.ebay_sku) || str(offer.sku);

  const title = sanitizeListingTitle(str(row.title) || str(product.title), env);
  if (title) product.title = title;
  let description = str(row.description_html) || str(product.description) || str(offer.listingDescription);
  if (!description && title) description = `<h2>${escapeHtml(title)}</h2>`;
  if (description) product.description = ensureResaleDisclaimer(description);
  const aspects = asObj(row.item_specifics);
  if (isBlank(product.aspects) && !isBlank(aspects)) product.aspects = aspects;
  if (str(row.brand) && isBlank(product.brand)) product.brand = str(row.brand);
  if (str(row.mpn) && isBlank(product.mpn)) product.mpn = str(row.mpn);

  const media = Array.isArray(row.media) ? (row.media as Obj[]) : [];
  const urls = media
    .filter((m) => str(m.media_type || "image") === "image" && str(m.url))
    .sort((a, b) => Number(a.sort_order ?? 0) - Number(b.sort_order ?? 0))
    .map((m) => absoluteMedia(str(m.url), mediaBase))
    .slice(0, 24);
  if (urls.length) product.imageUrls = urls;
  inv.product = product;

  if (str(row.condition_id)) inv.condition = str(row.condition_id);
  if (str(row.condition_description)) inv.conditionDescription = str(row.condition_description);

  const qty = Number(row.qty_on_hand);
  const quantity = Number.isFinite(qty) && qty >= 0 ? Math.trunc(qty) : Number(dig(inv, ["availability", "shipToLocationAvailability", "quantity"]));
  if (Number.isFinite(quantity)) {
    inv.availability = { shipToLocationAvailability: { quantity } };
    offer.availableQuantity = quantity;
  }

  offer.sku = sku;
  offer.marketplaceId = str(row.marketplace_id) || str(offer.marketplaceId) || str(env.EBAY_MARKETPLACE_ID) || "EBAY_US";
  offer.format = "FIXED_PRICE";
  offer.listingDuration = str(offer.listingDuration) || "GTC";
  offer.includeCatalogProductDetails = false;
  if (str(row.category_id)) offer.categoryId = str(row.category_id);
  if (str(row.secondary_category_id)) offer.secondaryCategoryId = str(row.secondary_category_id);
  if (str(product.description)) offer.listingDescription = str(product.description);
  const location = str(row.merchant_location_key) || str(offer.merchantLocationKey) || str(env.EBAY_MERCHANT_LOCATION_KEY);
  if (location) offer.merchantLocationKey = location;
  offer.listingPolicies = policiesFrom(offer, env);
  const price = str(row.list_price) || str(dig(offer, ["pricingSummary", "price", "value"]));
  if (price) {
    const n = Number(price);
    const currency = str(dig(offer, ["pricingSummary", "price", "currency"])) || str(env.EBAY_CURRENCY) || "USD";
    offer.pricingSummary = {
      price: {
        value: Number.isFinite(n) ? n.toFixed(2) : price,
        currency,
      },
    };
    if (Number.isFinite(n) && n > 0) applyBestOfferTerms(offer.listingPolicies as Obj, n, { ...env, EBAY_CURRENCY: currency });
  }

  const prepared: Obj = { ...row, ebay_inventory_item: inv, ebay_offer: offer };
  return { sku, inventory: inv, offer, prepared };
}

async function findOffer(
  token: string,
  row: Obj,
  sku: string,
  fetchImpl: typeof fetch,
  steps: string[]
): Promise<Obj | null> {
  const known = str(row.ebay_offer_id);
  if (known) {
    const r = await ebayJson("GET", `/sell/inventory/v1/offer/${encodeURIComponent(known)}`, token, undefined, fetchImpl);
    steps.push(`GET offer ${known} → ${r.status}`);
    if (r.status < 300 && r.body && typeof r.body === "object") return r.body as Obj;
  }
  const r = await ebayJson("GET", `/sell/inventory/v1/offer?sku=${encodeURIComponent(sku)}`, token, undefined, fetchImpl);
  steps.push(`GET offer?sku → ${r.status}`);
  if (r.status >= 300) return null;
  const offers = (r.body as { offers?: Obj[] } | null)?.offers;
  return Array.isArray(offers) && offers.length ? offers[0] : null;
}

function result(partial: Partial<PublishResult> & { message: string }, steps: string[]): PublishResult {
  return { ok: false, stubbed: false, alreadyLive: false, steps, ...partial };
}

export async function publishApprovedUnit(args: PublishArgs): Promise<PublishResult> {
  const env = args.env ?? process.env;
  const steps: string[] = [];
  const fetchImpl = args.deps?.fetch ?? fetch;

  if (!args.approvedBy?.id) {
    return result({ message: "Refused: no staff approval (👍) recorded for this draft." }, steps);
  }
  if (env.EBAY_LIST_ENABLED !== "1") {
    return result({ stubbed: true, message: "EBAY_LIST_ENABLED=0: approved, nothing was sent to eBay." }, steps);
  }
  if (!ebayCredentialsPresent()) {
    return result({ message: "EBAY_CLIENT_ID / EBAY_CLIENT_SECRET / EBAY_REFRESH_TOKEN missing: cannot publish." }, steps);
  }

  const row = await args.units.get();
  if (!row) return result({ message: "Unit GET failed: cannot publish." }, steps);
  const live = liveStatus(env);
  const mediaBase = args.mediaBase ?? mediaOrigin(env);

  const existingItem = str(row.ebay_item_id);
  if (existingItem && [live, "listed"].includes(str(row.status))) {
    steps.push("already live");
    return {
      ok: true,
      stubbed: false,
      alreadyLive: true,
      message: `Already live (eBay item ${existingItem}).`,
      sku: str(row.ebay_sku),
      offerId: str(row.ebay_offer_id),
      listingId: existingItem,
      listingUrl: ebayListingUrl(existingItem, env),
      storeUrl: storeListingUrl(row, existingItem, env),
      steps,
    };
  }

  const sourceProduct = asObj(asObj(row.ebay_inventory_item).product);
  const identifiers = [row.mpn, sourceProduct.mpn, ...[asObj(row.item_specifics), asObj(sourceProduct.aspects)].flatMap(a => [a.MPN, a.Model, a['Manufacturer Part Number']])];
  const review = reviewListingTitle(str(row.title) || str(sourceProduct.title), identifiers, env);
  if (review.issue) return result({ message: review.issue }, steps);
  const built = buildPublishBodies(row, env, mediaBase);
  const sku = built.sku;
  if (!sku) return result({ message: "Unit has no ebay_sku: cannot target an inventory item." }, steps);
  const missing = unitMissingForReady(built.prepared);
  if (missing.length) {
    return result(
      {
        message: `Not publishable yet: missing ${missing.join(", ")}. Policy ids and the merchant location come from EBAY_*_POLICY_ID / EBAY_MERCHANT_LOCATION_KEY (python3 -m ebay.discover_config); photos must be public https URLs.`,
        sku,
      },
      steps
    );
  }

  let token: string;
  try {
    token = await getUserAccessToken(args.deps);
    steps.push("oauth ok");
  } catch (e) {
    return result({ message: `eBay auth failed: ${e instanceof Error ? e.message.slice(0, 160) : String(e)}`, sku }, steps);
  }

  try {
    let offerRow = await findOffer(token, row, sku, fetchImpl, steps);
    let offerId = str(offerRow?.offerId);
    let listingId = "";
    if (offerRow && str(offerRow.status).toUpperCase() === "PUBLISHED") {
      listingId = str(asObj(offerRow.listing).listingId);
      steps.push(listingId ? `offer ${offerId} already PUBLISHED → listing ${listingId}` : `offer ${offerId} PUBLISHED, no listing id`);
    }

    if (!listingId) {
      if (offerRow && str(offerRow.status).toUpperCase() === "PUBLISHED") {
        return result({ message: "Published offer has no listing ID. Verify the existing listing before retrying.", sku, offerId }, steps);
      }
      const issues = await publicationIssues(built.inventory, built.offer, token, fetchImpl);
      if (issues.length) {
        return result({ message: `Not publishable yet: ${issues.join("; ")}.`, sku, offerId }, steps);
      }
      steps.push("Shipping policy and category requirements verified");
      const category = str(built.offer.categoryId);
      const condition = str(built.inventory.condition);
      let conditionFix = "";
      if (category && condition) {
        const allowed = await categoryConditionIds(category, str(built.offer.marketplaceId) || "EBAY_US", fetchImpl);
        if (allowed) {
          const picked = pickAllowedCondition(condition, allowed);
          if (!picked) {
            return result({ message: `Not publishable yet: condition ${condition} is not allowed in eBay category ${category}. Change the condition, then press Retry publish.`, sku, offerId }, steps);
          }
          if (picked !== condition) {
            built.inventory.condition = picked;
            conditionFix = picked;
            steps.push(`condition ${condition} → ${picked} (category ${category})`);
          }
        }
      }
      const put = await ebayJson("PUT", `/sell/inventory/v1/inventory_item/${encodeURIComponent(sku)}`, token, built.inventory, fetchImpl);
      steps.push(`PUT inventory_item → ${put.status}`);
      if (put.status >= 300) {
        return result({ message: `eBay rejected the inventory item (${put.status}): ${ebayErrorText(put)}`, sku }, steps);
      }

      if (offerId) {
        const upd = await ebayJson("PUT", `/sell/inventory/v1/offer/${encodeURIComponent(offerId)}`, token, built.offer, fetchImpl);
        steps.push(`PUT offer → ${upd.status}`);
        if (upd.status >= 300) {
          return result({ message: `eBay rejected the offer update (${upd.status}): ${ebayErrorText(upd)}`, sku, offerId }, steps);
        }
      } else {
        const created = await ebayJson("POST", "/sell/inventory/v1/offer", token, built.offer, fetchImpl);
        steps.push(`POST offer → ${created.status}`);
        offerId = str((created.body as { offerId?: string } | null)?.offerId);
        if (created.status >= 300 || !offerId) {
          return result({ message: `eBay rejected the offer (${created.status}): ${ebayErrorText(created)}`, sku }, steps);
        }
      }
      const saved = await args.units.patch({ ebay_sku: sku, ebay_offer_id: offerId, ...(conditionFix ? { ebay_inventory_item: { ...asObj(row.ebay_inventory_item), condition: conditionFix } } : {}) });
      steps.push(`PATCH unit offer id → ${saved.status}`);

      const pub = await ebayJson("POST", `/sell/inventory/v1/offer/${encodeURIComponent(offerId)}/publish`, token, {}, fetchImpl);
      steps.push(`POST offer/publish → ${pub.status}`);
      listingId = str((pub.body as { listingId?: string } | null)?.listingId);
      if (pub.status >= 300 || !listingId) {
        return result({ message: `eBay publish failed (${pub.status}): ${ebayErrorText(pub)}`, sku, offerId }, steps);
      }
    }

    const listingUrl = ebayListingUrl(listingId, env);
    const storeUrl = storeListingUrl(row, listingId, env);
    const done = await args.units.patch({
      status: live,
      ebay_sku: sku,
      ebay_offer_id: offerId,
      ebay_item_id: listingId,
      ebay_offer_listing: { offerId, listing: { listingId, listingStatus: "ACTIVE" } },
    });
    steps.push(`PATCH unit status=${live} → ${done.status}`);
    if (!done.ok) {
      return result(
        {
          message: `Live on eBay (item ${listingId}) but the S-Mart unit PATCH failed (${done.status}): ${done.text.slice(0, 120)}. React 👍 again to reconcile.`,
          sku,
          offerId,
          listingId,
          listingUrl,
        },
        steps
      );
    }
    return {
      ok: true,
      stubbed: false,
      alreadyLive: false,
      message: `Published: eBay item ${listingId}; S-Mart unit status ${live}.`,
      sku,
      offerId,
      listingId,
      listingUrl,
      storeUrl,
      steps,
    };
  } catch (e) {
    return result({ message: `Publish error: ${e instanceof Error ? e.message.slice(0, 200) : String(e)}`, sku }, steps);
  }
}
