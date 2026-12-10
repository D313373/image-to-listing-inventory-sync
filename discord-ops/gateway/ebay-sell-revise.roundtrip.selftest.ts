/**
 * Round-trip self-test: title PUT body keeps every GET key except GET-only ones.
 * Run: npx --yes tsx gateway/ebay-sell-revise.roundtrip.selftest.ts
 */
import { inventoryPutBodyFromGet, offerPutBodyFromGet } from "./ebay-sell-revise";

const got = {
  sku: "S1",
  locale: "en_US",
  availability: {
    shipToLocationAvailability: { quantity: 2 },
    pickupAtLocationAvailability: [{ merchantLocationKey: "L" }],
  },
  condition: "USED_EXCELLENT",
  conditionDescription: "light wear",
  conditionDescriptors: [{ name: "40001", values: ["400010"] }],
  packageWeightAndSize: { weight: { value: 3, unit: "POUND" } },
  product: {
    title: "old",
    aspects: { Brand: ["Dell"] },
    brand: "Dell",
    mpn: "X",
    upc: ["1"],
    epid: "9",
    videoIds: ["v"],
    imageUrls: ["u"],
    futureKey: { a: 1 },
  },
  someFutureTopLevel: [1, 2],
};

const fail = (m: string): never => {
  throw new Error(m);
};
const put = inventoryPutBodyFromGet(got, "new title", 5) as any;
if (put.sku !== undefined || put.locale !== undefined) fail("GET-only keys leaked");
if (put.product.title !== "new title") fail("title not applied");
if (put.availability.shipToLocationAvailability.quantity !== 5) fail("qty not applied");
for (const k of ["conditionDescriptors", "packageWeightAndSize", "someFutureTopLevel", "conditionDescription"]) {
  if (put[k] === undefined) fail(`lost ${k}`);
}
for (const k of ["brand", "mpn", "upc", "epid", "videoIds", "imageUrls", "futureKey", "aspects"]) {
  if (put.product[k] === undefined) fail(`lost product.${k}`);
}
if (!put.availability.pickupAtLocationAvailability) fail("lost pickup availability");
if ((got.product as any).title !== "old") fail("input mutated");

const offerGot = {
  offerId: "O1",
  sku: "S1",
  marketplaceId: "EBAY_US",
  format: "FIXED_PRICE",
  status: "PUBLISHED",
  listing: { listingId: "123" },
  availableQuantity: 2,
  categoryId: "170083",
  listingDescription: "old desc",
  listingDuration: "GTC",
  merchantLocationKey: "LOC",
  listingPolicies: { paymentPolicyId: "p", fulfillmentPolicyId: "f", returnPolicyId: "r" },
  pricingSummary: { price: { value: "12.34", currency: "USD" } },
  quantityLimitPerBuyer: 2,
};
const offerPut = offerPutBodyFromGet(offerGot) as any;
for (const k of ["offerId", "sku", "marketplaceId", "format", "status", "listing"]) {
  if (offerPut[k] !== undefined) fail(`immutable/response offer key leaked: ${k}`);
}
for (const k of ["availableQuantity", "categoryId", "listingDescription", "listingDuration", "merchantLocationKey", "listingPolicies", "pricingSummary", "quantityLimitPerBuyer"]) {
  if (offerPut[k] === undefined) fail(`lost offer.${k}`);
}
if ((offerGot.listingPolicies as any).paymentPolicyId !== "p") fail("offer input mutated");
console.log("ok round-trip inventoryPutBodyFromGet + offerPutBodyFromGet");
