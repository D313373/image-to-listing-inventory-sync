/** Run: npx --yes tsx gateway/listing-draft-approval.fields.selftest.ts */
import { unitMissingForReady } from "./listing-draft-approval";

const full = {
  qty_on_hand: 1,
  list_price: "12.00",
  media: [{ id: 1 }],
  ebay_inventory_item: {
    condition: "USED_GOOD",
    conditionDescription: "tested",
    packageWeightAndSize: {
      weight: { value: 1, unit: "OUNCE" },
      dimensions: { length: 6, width: 3, height: 1, unit: "INCH" },
    },
    product: { title: "t", description: "<p>d</p>", aspects: { Brand: ["x"] } },
  },
  ebay_offer: {
    categoryId: "170083",
    merchantLocationKey: "L",
    listingPolicies: { fulfillmentPolicyId: "f", paymentPolicyId: "p", returnPolicyId: "r" },
  },
};
const bare = { qty_on_hand: 1, list_price: "1.00", media: [{ id: 1 }], ebay_inventory_item: {}, ebay_offer: {} };

const a = unitMissingForReady(full);
if (a.length) throw new Error(`full unit flagged: ${a}`);
const b = unitMissingForReady(bare);
for (const k of ["title", "condition_id", "return_policy_id"]) {
  if (!b.includes(k)) throw new Error(`bare unit not flagged: ${k}`);
}
for (const k of ["item_specifics", "condition_description", "package_weight", "package_dimensions"]) {
  if (b.includes(k)) throw new Error(`optional eBay field incorrectly blocked readiness: ${k}`);
}
if (b.includes("photos") || b.includes("list_price")) throw new Error("false positive");
console.log("ok unitMissingForReady");
