/**
 * Self-test for the approved-unit publisher and the draft gate wiring (mocked fetch; no live eBay, no secrets).
 * Run: npx --yes tsx gateway/ebay-sell-publish.selftest.ts
 */
import { _resetEbayTokenCacheForTests } from "./ebay-sell-revise";
import {
  buildPublishBodies,
  ebayListingUrl,
  publishApprovedUnit,
  storeListingUrl,
  type PublishUnits,
} from "./ebay-sell-publish";
import {
  _resetDraftsForTests,
  enqueuePublish,
  evaluateReaction,
  formatDraftContent,
  getDraftByUnit,
  registerPendingDraft,
  resolveDraft,
  REACTION_APPROVE,
  REACTION_REJECT,
} from "./listing-draft-approval";

function assert(cond: unknown, msg: string): asserts cond {
  if (!cond) throw new Error(msg);
}

type Obj = Record<string, unknown>;
type Call = { method: string; url: string; body: unknown };

function baseRow(over: Obj = {}): Obj {
  return {
    id: 17,
    unit_id: null,
    status: "ready_to_list",
    source: "discord",
    title: "Crucial 16GB DDR4-3200 SODIMM",
    description_html: "<p>16GB DDR4 laptop memory.</p>",
    item_specifics: { Brand: ["Crucial"], Type: ["DDR4 SDRAM"] },
    condition_id: "USED_GOOD",
    condition_description: "Tested, light wear.",
    category_id: "170083",
    qty_on_hand: 2,
    list_price: "55.5",
    ebay_sku: "ITEMDISC1",
    ebay_inventory_item: {
      availability: { shipToLocationAvailability: { quantity: 1 } },
      product: { title: "old", aspects: { Brand: ["Crucial"] } },
      packageWeightAndSize: {
        weight: { value: 1, unit: "OUNCE" },
        dimensions: { length: 6, width: 3, height: 1, unit: "INCH" },
      },
    },
    ebay_offer: { sku: "ITEMDISC1", marketplaceId: "EBAY_US", listingPolicies: {} },
    media: [
      { id: 1, url: "/uploads/inventory/17/b.jpg", sort_order: 1, media_type: "image" },
      { id: 2, url: "/uploads/inventory/17/a.jpg", sort_order: 0, media_type: "image" },
    ],
    ebay_sync_meta: { intake: { state: "approved" }, keep: "me" },
    ...over,
  };
}

class FakeUnits implements PublishUnits {
  patches: Obj[] = [];
  failPatchWith: number | null = null;
  constructor(public row: Obj | null) {}
  async get() {
    return this.row ? (JSON.parse(JSON.stringify(this.row)) as Obj) : null;
  }
  async patch(body: Obj) {
    this.patches.push(body);
    if (this.failPatchWith && "status" in body) return { ok: false, status: this.failPatchWith, text: "boom" };
    if (this.row) this.row = { ...this.row, ...JSON.parse(JSON.stringify(body)) };
    return { ok: true, status: 200, text: "" };
  }
}

class FakeEbay {
  calls: Call[] = [];
  offers = new Map<string, Obj>();
  failPublish = false;
  failInventory = false;
  private seq = 0;
  fetch: typeof fetch = async (input, init) => {
    const url = String(input);
    const method = String(init?.method ?? "GET");
    let body: unknown = undefined;
    if (typeof init?.body === "string" && init.body) {
      try {
        body = JSON.parse(init.body);
      } catch {
        body = init.body;
      }
    }
    this.calls.push({ method, url, body });
    const json = (o: unknown, status = 200) =>
      new Response(JSON.stringify(o), { status, headers: { "Content-Type": "application/json" } });
    const empty = (status = 204) => new Response(null, { status });
    if (url.includes("/identity/v1/oauth2/token")) return json({ access_token: "tok", expires_in: 7200 });
    const pol = url.match(/\/sell\/account\/v1\/fulfillment_policy\/([^/?]+)/);
    if (method === "GET" && pol) return json({ fulfillmentPolicyId: pol[1], marketplaceId: "EBAY_US", shippingOptions: [{ costType: "FLAT_RATE" }] });
    if (method === "GET" && url.includes("/commerce/taxonomy/v1/get_default_category_tree_id")) return json({ categoryTreeId: "0" });
    if (method === "GET" && url.includes("/get_item_aspects_for_category")) return json({ aspects: [] });
    const m = url.match(/\/sell\/inventory\/v1\/(.*)$/);
    const path = m ? m[1] : "";
    if (method === "PUT" && path.startsWith("inventory_item/")) {
      return this.failInventory ? json({ errors: [{ errorId: 25002, message: "bad item" }] }, 400) : empty();
    }
    if (method === "GET" && path.startsWith("offer?sku=")) {
      const sku = decodeURIComponent(path.split("=")[1]);
      const hit = [...this.offers.values()].filter((o) => o.sku === sku);
      return hit.length ? json({ offers: hit, total: hit.length }) : json({ errors: [{ errorId: 25713, message: "no offer" }] }, 404);
    }
    const idm = path.match(/^offer\/([^/]+)(\/publish)?$/);
    if (method === "GET" && idm) {
      const o = this.offers.get(idm[1]);
      return o ? json(o) : json({ errors: [{ errorId: 25713, message: "no offer" }] }, 404);
    }
    if (method === "POST" && path === "offer") {
      const offerId = `OFF${++this.seq}`;
      this.offers.set(offerId, { ...(body as Obj), offerId, status: "UNPUBLISHED" });
      return json({ offerId }, 201);
    }
    if (method === "PUT" && idm && !idm[2]) {
      const cur = this.offers.get(idm[1]) ?? {};
      this.offers.set(idm[1], { ...cur, ...(body as Obj), offerId: idm[1] });
      return empty();
    }
    if (method === "POST" && idm && idm[2]) {
      if (this.failPublish) return json({ errors: [{ errorId: 25007, message: "No shipping policy", longMessage: "Fulfillment policy invalid" }] }, 400);
      const o = this.offers.get(idm[1]);
      if (!o) return json({ errors: [{ errorId: 25713, message: "no offer" }] }, 404);
      const listingId = "110000000001";
      this.offers.set(idm[1], { ...o, status: "PUBLISHED", listing: { listingId, listingStatus: "ACTIVE" } });
      return json({ listingId });
    }
    return json({ errors: [{ message: `unhandled ${method} ${path}` }] }, 500);
  };
  count(method: string, frag: string): number {
    return this.calls.filter((c) => c.method === method && c.url.includes(frag)).length;
  }
}

function setEnv(): void {
  Object.assign(process.env, {
    EBAY_CLIENT_ID: "id",
    EBAY_CLIENT_SECRET: "secret",
    EBAY_REFRESH_TOKEN: "refresh",
    EBAY_LIST_ENABLED: "1",
    EBAY_FULFILLMENT_POLICY_ID: "F1",
    EBAY_PAYMENT_POLICY_ID: "P1",
    EBAY_RETURN_POLICY_ID: "R1",
    EBAY_MERCHANT_LOCATION_KEY: "LOC1",
    S_MART_API_BASE: "https://api.test/v1",
    S_MART_STORE_URL_TEMPLATE: "https://store.test/item/{id}",
  });
  delete process.env.EBAY_ENV;
  delete process.env.LISTING_PUBLISHED_STATUS;
  delete process.env.S_MART_MEDIA_BASE;
  delete process.env.LISTING_PUBLISH_CALLBACK_URL;
}

const APPROVER = { id: "staff-1" };

async function main(): Promise<void> {
  const saved = { ...process.env };
  setEnv();
  _resetEbayTokenCacheForTests();

  // --- bodies: columns win, policies/location from env, media absolute + ordered ---
  const built = buildPublishBodies(baseRow(), process.env, "https://api.test");
  const product = built.inventory.product as Obj;
  assert(product.title === "Crucial 16GB DDR4-3200 SODIMM", "title from the column");
  assert(JSON.stringify(product.imageUrls) === JSON.stringify(["https://api.test/uploads/inventory/17/a.jpg", "https://api.test/uploads/inventory/17/b.jpg"]), "photos ordered + absolute");
  assert((built.offer.listingPolicies as Obj).fulfillmentPolicyId === "F1", "policy from env");
  assert(built.offer.merchantLocationKey === "LOC1", "location from env");
  assert(built.offer.availableQuantity === 2, "qty from the column");
  assert(JSON.stringify(built.offer.pricingSummary) === JSON.stringify({ price: { value: "55.50", currency: "USD" } }), "price formatted");
  assert(built.offer.format === "FIXED_PRICE" && built.offer.listingDuration === "GTC", "fixed price GTC");
  assert(built.offer.categoryId === "170083", "category");
  assert(String(product.description).includes("<strong>Disclaimer:</strong>") && String(product.description).includes("independent resale"), "deterministic resale disclaimer in inventory description");
  assert(String(built.offer.listingDescription).includes("<strong>Disclaimer:</strong>"), "deterministic resale disclaimer in offer description");
  {
    const legal = buildPublishBodies(
      baseRow({ title: "Pacific Office Automation POA-CE410X Black High Yield Toner", description_html: "" }),
      process.env,
      "https://api.test"
    );
    const legalProduct = legal.inventory.product as Obj;
    assert(legalProduct.title === "POA-CE410X Black High Yield Toner", "blocked company phrase removed while POA item number survives");
    assert(String(legalProduct.description).includes("<strong>Disclaimer:</strong>"), "disclaimer is generated even without a source description");
  }
  assert(JSON.stringify((built.offer.listingPolicies as Obj).bestOfferTerms) === JSON.stringify({
    bestOfferEnabled: true,
    autoAcceptPrice: { value: "53.84", currency: "USD" },
    autoDeclinePrice: { value: "47.17", currency: "USD" },
  }), "Best Offer uses 97% accept / 15% max discount");
  {
    process.env.EBAY_BEST_OFFER_ENABLED = "0";
    const noOffers = buildPublishBodies(baseRow(), process.env, "https://api.test");
    delete process.env.EBAY_BEST_OFFER_ENABLED;
    assert(!("bestOfferTerms" in (noOffers.offer.listingPolicies as Obj)), "Best Offer terms respect the disable gate");
  }

  // --- gate: refuse without approval, stub when listing disabled; eBay never touched ---
  {
    const ebay = new FakeEbay();
    const units = new FakeUnits(baseRow());
    const noApproval = await publishApprovedUnit({ approvedBy: null, units, deps: { fetch: ebay.fetch } });
    assert(!noApproval.ok && /no staff approval/i.test(noApproval.message), "refuses without a recorded 👍");
    process.env.EBAY_LIST_ENABLED = "0";
    const off = await publishApprovedUnit({ approvedBy: APPROVER, units, deps: { fetch: ebay.fetch } });
    assert(!off.ok && off.stubbed, "EBAY_LIST_ENABLED=0 stubs");
    process.env.EBAY_LIST_ENABLED = "1";
    assert(ebay.calls.length === 0 && units.patches.length === 0, "no eBay call and no unit write when refused/stubbed");
  }

  // --- not publishable: missing fields stop before any eBay write ---
  {
    const ebay = new FakeEbay();
    const units = new FakeUnits(baseRow({ media: [], category_id: "", ebay_offer: { sku: "ITEMDISC1" } }));
    delete process.env.EBAY_MERCHANT_LOCATION_KEY;
    const r = await publishApprovedUnit({ approvedBy: APPROVER, units, deps: { fetch: ebay.fetch } });
    process.env.EBAY_MERCHANT_LOCATION_KEY = "LOC1";
    assert(!r.ok && /missing/.test(r.message) && /photos/.test(r.message) && /category_id/.test(r.message) && /merchant_location_key/.test(r.message), "lists what is missing");
    assert(ebay.calls.length === 0, "nothing sent to eBay");
  }

  // --- happy path: item + offer + publish, then unit live with ids and links ---
  {
    _resetEbayTokenCacheForTests();
    const ebay = new FakeEbay();
    const units = new FakeUnits(baseRow());
    const r = await publishApprovedUnit({ approvedBy: APPROVER, units, deps: { fetch: ebay.fetch }, now: () => new Date("2026-12-08T20:00:00Z") });
    assert(r.ok && !r.alreadyLive, `published: ${r.message}`);
    assert(r.listingId === "110000000001" && r.offerId === "OFF1" && r.sku === "ITEMDISC1", "ids returned");
    assert(r.listingUrl === "https://www.ebay.com/itm/110000000001", "ebay url");
    assert(r.storeUrl === "https://store.test/item/17", "store url from template");
    assert(ebay.count("PUT", "inventory_item/ITEMDISC1") === 1 && ebay.count("POST", "/offer") === 2, "item PUT once; offer POST + publish POST");
    const created = ebay.calls.find((c) => c.method === "POST" && /\/offer$/.test(c.url))!.body as Obj;
    assert(created.sku === "ITEMDISC1" && created.merchantLocationKey === "LOC1" && created.availableQuantity === 2, "offer body");
    const last = units.patches[units.patches.length - 1];
    assert(last.status === "live" && last.ebay_item_id === "110000000001" && last.ebay_offer_id === "OFF1" && last.ebay_sku === "ITEMDISC1", "unit live with ids");
    assert(!("ebay_sync_meta" in last) && units.patches.every((p) => !("ebay_sync_meta" in p)), "publish never writes ebay_sync_meta (links are derived from ebay_item_id)");
    assert(units.patches[0].ebay_offer_id === "OFF1" && !("status" in units.patches[0]), "offer id saved before publish");

    // idempotent: a second approval on the now-live unit makes no eBay call at all
    const before = ebay.calls.length;
    const again = await publishApprovedUnit({ approvedBy: APPROVER, units, deps: { fetch: ebay.fetch } });
    assert(again.ok && again.alreadyLive && again.listingId === "110000000001", "already live short-circuits");
    assert(ebay.calls.length === before, "no eBay calls when already live");
    assert(again.storeUrl === "https://store.test/item/17", "links survive");
  }

  // --- eBay publish failure, then retry reuses the offer (no duplicate) ---
  {
    _resetEbayTokenCacheForTests();
    const ebay = new FakeEbay();
    ebay.failPublish = true;
    const units = new FakeUnits(baseRow());
    const r1 = await publishApprovedUnit({ approvedBy: APPROVER, units, deps: { fetch: ebay.fetch } });
    assert(!r1.ok && /Fulfillment policy invalid/.test(r1.message) && r1.offerId === "OFF1", "publish error is reported with eBay's text");
    assert(!units.patches.some((p) => p.status === "live"), "unit not live after a failed publish");
    assert(units.row?.ebay_offer_id === "OFF1", "offer id persisted for the retry");
    ebay.failPublish = false;
    const r2 = await publishApprovedUnit({ approvedBy: APPROVER, units, deps: { fetch: ebay.fetch } });
    assert(r2.ok, `retry ok: ${r2.message}`);
    assert(ebay.offers.size === 1, "retry did not create a second offer");
    assert(ebay.calls.filter((c) => c.method === "POST" && /\/offer$/.test(c.url)).length === 1, "exactly one offer POST across both runs");
    assert(units.row?.status === "live", "unit live after retry");
  }

  // --- eBay inventory rejection stops before an offer exists ---
  {
    _resetEbayTokenCacheForTests();
    const ebay = new FakeEbay();
    ebay.failInventory = true;
    const units = new FakeUnits(baseRow());
    const r = await publishApprovedUnit({ approvedBy: APPROVER, units, deps: { fetch: ebay.fetch } });
    assert(!r.ok && /inventory item/.test(r.message) && /bad item/.test(r.message), "inventory error surfaced");
    assert(ebay.offers.size === 0 && units.patches.length === 0, "no offer, no unit write");
  }

  // --- published on eBay but the unit PATCH failed: retry reconciles without re-publishing ---
  {
    _resetEbayTokenCacheForTests();
    const ebay = new FakeEbay();
    const units = new FakeUnits(baseRow());
    units.failPatchWith = 503;
    const r1 = await publishApprovedUnit({ approvedBy: APPROVER, units, deps: { fetch: ebay.fetch } });
    assert(!r1.ok && r1.listingId === "110000000001" && /react .* again/i.test(r1.message), "partial success is reported honestly");
    units.failPatchWith = null;
    const publishCalls = ebay.count("POST", "/publish");
    const r2 = await publishApprovedUnit({ approvedBy: APPROVER, units, deps: { fetch: ebay.fetch } });
    assert(r2.ok && r2.listingId === "110000000001", "reconciled from the PUBLISHED offer");
    assert(ebay.count("POST", "/publish") === publishCalls, "no second publish call");
    assert(ebay.count("PUT", "inventory_item") === 1, "no second inventory write either");
    assert(units.row?.status === "live" && units.row?.ebay_item_id === "110000000001", "unit reconciled to live");
  }

  // --- helpers ---
  assert(ebayListingUrl("1", { EBAY_ENV: "sandbox" }).includes("sandbox"), "sandbox url");
  assert(storeListingUrl({ id: 3 }, "9", {}) === "", "no store url without a template");
  assert(storeListingUrl({ id: 3, ebay_sku: "A B" }, "9", { S_MART_STORE_URL_TEMPLATE: "https://s/{sku}/{item_id}" }) === "https://s/A%20B/9", "template placeholders encoded");

  // --- draft gate: nothing publishes without the reaction; approve publishes once; failure retries on 👍 ---
  {
    _resetDraftsForTests();
    _resetEbayTokenCacheForTests();
    const ebay = new FakeEbay();
    const units = new FakeUnits(baseRow());
    const draft = registerPendingDraft({
      input: { unitId: "17", sku: "ITEMDISC1", title: "Crucial", price: "55.50", qty: "2", imageUrls: ["https://img.test/17.jpg"] },
      channelId: "C",
      messageId: "M1",
    });
    const pre = await enqueuePublish(draft, { units, sell: { fetch: ebay.fetch } });
    assert(draft.status === "publish_failed" && /no staff approval/i.test(pre?.message ?? ""), "a pending (unapproved) draft is never published");
    assert(ebay.calls.length === 0, "no eBay call for an unapproved draft");
    draft.status = "pending";

    assert(evaluateReaction({ emojiName: REACTION_REJECT, userId: "s", currentStatus: "pending" }).action === "hold", "❌ holds");
    const ok = resolveDraft({ unitId: "17", action: "approve", userId: "staff-1", emoji: REACTION_APPROVE });
    assert(ok.ok, "approve resolves");
    ebay.failPublish = true;
    const bad = await enqueuePublish(getDraftByUnit("17")!, { units, sell: { fetch: ebay.fetch } });
    assert(getDraftByUnit("17")!.status === "publish_failed" && /Fulfillment policy invalid/.test(bad?.message ?? ""), "failure keeps the card retryable");
    assert(/Retry publish.*react 👍/.test(formatDraftContent(getDraftByUnit("17")!)), "card says how to retry");

    assert(evaluateReaction({ emojiName: REACTION_APPROVE, userId: "staff-2", currentStatus: "publish_failed" }).action === "approve", "👍 retries a failed publish");
    assert(evaluateReaction({ emojiName: REACTION_REJECT, userId: "staff-2", currentStatus: "publish_failed" }).action === "ignore", "❌ does not act on a failed publish");
    assert(evaluateReaction({ emojiName: REACTION_APPROVE, userId: "staff-2", currentStatus: "published" }).action === "ignore", "published cards ignore reactions");

    ebay.failPublish = false;
    const retry = resolveDraft({ unitId: "17", action: "approve", userId: "staff-2", emoji: REACTION_APPROVE });
    assert(retry.ok && retry.draft.resolvedBy?.id === "staff-2", "retry re-resolves with the new approver");
    const good = await enqueuePublish(getDraftByUnit("17")!, { units, sell: { fetch: ebay.fetch } });
    const d = getDraftByUnit("17")!;
    assert(d.status === "published" && good?.listingId === "110000000001", "published after retry");
    assert(ebay.offers.size === 1, "one offer in total");
    const card = formatDraftContent(d);
    assert(card.includes("**LIVE**") && card.includes("https://www.ebay.com/itm/110000000001") && card.includes("https://store.test/item/17"), "card shows both links");
    assert(!resolveDraft({ unitId: "17", action: "approve", userId: "x", emoji: REACTION_APPROVE }).ok, "no re-approve once published");

    process.env.EBAY_LIST_ENABLED = "0";
    _resetDraftsForTests();
    const stub = registerPendingDraft({ input: { unitId: "18", title: "t", price: "1", qty: "1", imageUrls: ["https://img.test/18.jpg"] }, channelId: "C", messageId: "M2" });
    resolveDraft({ unitId: "18", action: "approve", userId: "staff-1", emoji: REACTION_APPROVE });
    const before = ebay.calls.length;
    await enqueuePublish(stub, { units, sell: { fetch: ebay.fetch } });
    assert(stub.status === "publish_stubbed" && ebay.calls.length === before, "EBAY_LIST_ENABLED=0 stays the switch");
    process.env.EBAY_LIST_ENABLED = "1";
  }

  for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
  Object.assign(process.env, saved);
  console.log("ebay-sell-publish.selftest: ok");
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
