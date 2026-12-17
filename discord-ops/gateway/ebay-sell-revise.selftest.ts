/**
 * Self-test for Sell revise client (mocked fetch — no live eBay / no secrets).
 * Run: npx --yes tsx gateway/ebay-sell-revise.selftest.ts
 */
import {
  _resetEbayTokenCacheForTests,
  ebayApiBase,
  ebayCredentialsPresent,
  getUserAccessToken,
  reviseSellListing,
  sellSurfacesForField,
} from "./ebay-sell-revise";
import type { ListingSnapshot } from "./listing-edit";

function assert(cond: unknown, msg: string): asserts cond {
  if (!cond) throw new Error(msg);
}

async function main(): Promise<void> {
  _resetEbayTokenCacheForTests();

  assert(sellSurfacesForField("status").length === 0, "status → no Sell");
  assert(
    sellSurfacesForField("title").includes("inventory_item"),
    "title → inventory"
  );
  assert(
    sellSurfacesForField("price").includes("bulk_price_qty"),
    "price → bulk"
  );
  assert(sellSurfacesForField("qty").includes("bulk_price_qty"), "qty → bulk");

  assert(ebayApiBase().includes("ebay.com"), "default prod api base");

  const prev = { ...process.env };
  delete process.env.EBAY_CLIENT_ID;
  delete process.env.EBAY_CLIENT_SECRET;
  delete process.env.EBAY_REFRESH_TOKEN;
  assert(ebayCredentialsPresent() === false, "creds absent");

  process.env.EBAY_CLIENT_ID = "id";
  process.env.EBAY_CLIENT_SECRET = "secret";
  process.env.EBAY_REFRESH_TOKEN = "refresh";
  process.env.EBAY_ENV = "mock";
  process.env.EBAY_MOCK_URL = "http://127.0.0.1:8765";
  assert(ebayCredentialsPresent() === true, "creds present");
  assert(ebayApiBase() === "http://127.0.0.1:8765", "mock base");

  const snap: ListingSnapshot = {
    id: "17",
    sku: "RAMTEST",
    ebaySku: "RAMTEST",
    ebayOfferId: "OFFER1",
    ebayItemId: "110000",
    title: "Samsung 4GB",
    price: "12.34",
    qty: "2",
    status: "listed",
    source: "units",
  };

  {
    const r = await reviseSellListing({ field: "status", snapshot: snap });
    assert(r.attempted === false && r.stubbed === true, "status stubbed");
    assert(/SoR-only/i.test(r.message), "status message");
  }

  const calls: Array<{ url: string; method: string; body?: string; headers?: unknown }> = [];
  const mockFetch: typeof fetch = async (input, init) => {
    const url = String(input);
    const method = String(init?.method || "GET").toUpperCase();
    const body =
      typeof init?.body === "string"
        ? init.body
        : init?.body != null
          ? String(init.body)
          : undefined;
    calls.push({ url, method, body, headers: init?.headers });

    if (url.includes("/identity/v1/oauth2/token")) {
      return new Response(
        JSON.stringify({ access_token: "atok", expires_in: 7200 }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }
    if (url.includes("/bulk_update_price_quantity")) {
      const headers = calls.at(-1)?.headers as Record<string, string> | undefined;
      assert(headers?.["Accept-Language"] === "en-US", "Sell request sends explicit Accept-Language");
      assert(headers?.["Content-Language"] === "en-US", "Sell request sends Content-Language");
      assert(body != null && body.includes("OFFER1"), "offer in bulk");
      // price revise includes pricing; qty revise includes quantity fields
      const hasPrice = body!.includes('"value":"12.34"');
      const hasQty = body!.includes('"quantity":3');
      assert(hasPrice || hasQty, "bulk body has price or qty");
      return new Response(
        JSON.stringify({ responses: [{ statusCode: 200 }] }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }
    if (url.includes("/inventory_item/") && method === "GET") {
      return new Response(
        JSON.stringify({
          sku: "RAMTEST",
          condition: "USED_EXCELLENT",
          availability: { shipToLocationAvailability: { quantity: 2 } },
          product: { title: "Old", imageUrls: ["https://example.com/a.jpg"] },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }
    if (url.includes("/inventory_item/") && method === "PUT") {
      assert(body != null && body.includes('"product"'), "inventory PUT keeps product object");
      // undici rejects Response body with 204 — use null body
      return new Response(null, { status: 204 });
    }
    if (url.includes("/offer/OFFER1") && method === "GET") {
      return new Response(
        JSON.stringify({
          offerId: "OFFER1",
          sku: "RAMTEST",
          marketplaceId: "EBAY_US",
          format: "FIXED_PRICE",
          status: "PUBLISHED",
          listing: { listingId: "110000" },
          availableQuantity: 2,
          categoryId: "170083",
          listingDescription: "<p>old</p>",
          listingDuration: "GTC",
          merchantLocationKey: "LOC",
          listingPolicies: { paymentPolicyId: "p", fulfillmentPolicyId: "f", returnPolicyId: "r" },
          pricingSummary: { price: { value: "12.34", currency: "USD" } },
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }
    if (url.includes("/offer/OFFER1") && method === "PUT") {
      assert(body != null && !body.includes('"offerId"'), "offerId stripped from offer PUT");
      assert(body != null && !body.includes('"listing"'), "listing stripped from offer PUT");
      assert(body != null && body.includes('"paymentPolicyId"'), "offer PUT preserves policies");
      return new Response(null, { status: 204 });
    }
    if (url.includes("/publish") && method === "POST") {
      return new Response(JSON.stringify({ listingId: "110000" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response(JSON.stringify({ error: "unexpected " + url }), {
      status: 500,
    });
  };

  _resetEbayTokenCacheForTests();
  {
    const token = await getUserAccessToken({ fetch: mockFetch, now: () => 0 });
    assert(token === "atok", "oauth token");
  }

  _resetEbayTokenCacheForTests();
  calls.length = 0;
  {
    const r = await reviseSellListing({
      field: "price",
      snapshot: snap,
      deps: { fetch: mockFetch, now: () => 1 },
    });
    assert(r.attempted === true && r.stubbed === false, "price attempted");
    assert(r.status === 200, "price status 200");
    assert(/price revise ok/i.test(r.message), "price ok msg");
    assert(
      calls.some((c) => c.url.includes("bulk_update_price_quantity")),
      "bulk called"
    );
  }

  _resetEbayTokenCacheForTests();
  calls.length = 0;
  {
    const r = await reviseSellListing({
      field: "title",
      snapshot: snap,
      deps: { fetch: mockFetch, now: () => 2 },
    });
    assert(r.attempted === true && r.stubbed === false, "title attempted");
    assert(/inventory_item title update ok/i.test(r.message), "title ok msg");
    const titlePut = calls.find((c) => c.method === "PUT" && c.url.includes("inventory_item"))?.body;
    assert(titlePut != null && titlePut.includes("Samsung 4GB"), "title put body");
    assert(
      !calls.some((c) => c.url.includes("/publish")),
      "published offers are not re-published"
    );
  }

  _resetEbayTokenCacheForTests();
  calls.length = 0;
  {
    const r = await reviseSellListing({
      field: "qty",
      snapshot: { ...snap, qty: "3" },
      deps: { fetch: mockFetch, now: () => 3 },
    });
    assert(r.attempted === true, "qty attempted");
    assert(/qty revise ok/i.test(r.message), "qty ok");
    const bulkBody = calls.find((c) =>
      c.url.includes("bulk_update_price_quantity")
    )?.body;
    assert(bulkBody != null && bulkBody.includes('"quantity":3'), "qty=3");
    assert(bulkBody!.includes('"availableQuantity":3'), "offer qty");
  }

  const contentSnap: ListingSnapshot = {
    ...snap,
    description: "<p>new description</p>",
    conditionId: "USED_GOOD",
    categoryId: "175128",
    specifics: { Brand: ["Crucial"], Speed: ["3200 MHz"] },
    packageText: "8 oz 6x3x1 in",
  };

  const inventoryCases: Array<{
    field: "condition" | "specifics" | "package";
    expect: string;
  }> = [
    { field: "condition", expect: '"condition":"USED_GOOD"' },
    { field: "specifics", expect: '"Speed":["3200 MHz"]' },
    { field: "package", expect: '"packageWeightAndSize"' },
  ];
  for (const c of inventoryCases) {
    _resetEbayTokenCacheForTests();
    calls.length = 0;
    const r = await reviseSellListing({
      field: c.field,
      snapshot: contentSnap,
      deps: { fetch: mockFetch, now: () => 4 },
    });
    assert(r.attempted === true, `${c.field} attempted`);
    assert(!/unsupported|SoR only/i.test(r.message), `${c.field} is sent to Sell`);
    const put = calls.find((x) => x.method === "PUT" && x.url.includes("inventory_item"))?.body;
    assert(put != null && put.includes(c.expect), `${c.field} inventory body ${put}`);
  }

  _resetEbayTokenCacheForTests();
  calls.length = 0;
  {
    const r = await reviseSellListing({
      field: "category",
      snapshot: contentSnap,
      deps: { fetch: mockFetch, now: () => 5 },
    });
    assert(r.attempted === true && /live listing revised/i.test(r.message), "category offer update");
    const put = calls.find((x) => x.method === "PUT" && x.url.includes("/offer/OFFER1"))?.body;
    assert(put != null && put.includes('"categoryId":"175128"'), `category offer body ${put}`);
  }

  _resetEbayTokenCacheForTests();
  calls.length = 0;
  {
    const r = await reviseSellListing({
      field: "description",
      snapshot: contentSnap,
      deps: { fetch: mockFetch, now: () => 6 },
    });
    assert(r.attempted === true, "description attempted");
    const itemPut = calls.find((x) => x.method === "PUT" && x.url.includes("inventory_item"))?.body;
    const offerPut = calls.find((x) => x.method === "PUT" && x.url.includes("/offer/OFFER1"))?.body;
    assert(itemPut != null && itemPut.includes("new description"), `description inventory body ${itemPut}`);
    assert(offerPut != null && offerPut.includes("new description"), `description offer body ${offerPut}`);
  }

  {
    const r = await reviseSellListing({
      field: "price",
      snapshot: { ...snap, sku: undefined, ebaySku: undefined },
      deps: { fetch: mockFetch },
    });
    assert(r.stubbed === true, "no sku stub");
    assert(/no ebay_sku/i.test(r.message), "no sku msg");
  }

  for (const k of Object.keys(process.env)) {
    if (!(k in prev)) delete process.env[k];
  }
  Object.assign(process.env, prev);

  console.log("ebay-sell-revise.selftest: ok");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
