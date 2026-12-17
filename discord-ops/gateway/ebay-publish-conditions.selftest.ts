/**
 * Pure self-test for category condition fallback.
 * Run: npx --yes tsx gateway/ebay-publish-conditions.selftest.ts
 */
import { pickAllowedCondition } from "./ebay-publish-requirements";
import { parseDraftButtonId } from "./listing-draft-approval";

function assert(cond: unknown, msg: string): void {
  if (!cond) throw new Error(`FAIL: ${msg}`);
}
const ssd = ["1000", "1500", "3000", "7000"];
assert(pickAllowedCondition("USED_GOOD", ssd) === "USED_EXCELLENT", "used grades fall back to Used (3000)");
assert(pickAllowedCondition("USED_EXCELLENT", ssd) === "USED_EXCELLENT", "allowed condition unchanged");
assert(pickAllowedCondition("NEW", ssd) === "NEW", "new stays new");
assert(pickAllowedCondition("NEW_OTHER", ["1000", "3000"]) === "USED_EXCELLENT", "open box never becomes New");
assert(pickAllowedCondition("SELLER_REFURBISHED", ssd) === "USED_EXCELLENT", "refurb falls back to Used");
assert(pickAllowedCondition("FOR_PARTS_OR_NOT_WORKING", ["1000", "3000"]) === null, "parts never relabeled");
assert(pickAllowedCondition("USED_GOOD", ["5000", "3000"]) === "USED_GOOD", "graded categories keep the grade");
const retry = parseDraftButtonId("ldr:ok:ITEM_X");
assert(retry?.action === "approve" && retry.unitId === "ITEM_X", "intake Retry publish id is a draft approve button");
console.log("ebay-publish-conditions.selftest ok");
