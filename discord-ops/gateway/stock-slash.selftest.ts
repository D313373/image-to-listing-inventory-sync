/**
 * Offline smoke for gateway-native /stock helpers.
 * Run: npx --yes tsx gateway/stock-slash.selftest.ts
 */
import {
  buildStockRowComponents,
  formatStockDiscordMessage,
  normalizeCategoryFilter,
  type StockSummary,
} from "./stock-slash";

function assert(cond: unknown, msg: string): void {
  if (!cond) throw new Error(msg);
}

const all = normalizeCategoryFilter("all");
assert(all.key === "all" && all.matchSet === null, "all filter");

const ram = normalizeCategoryFilter("memory");
assert(ram.key === "ram" && ram.matchSet?.has("sodimm"), "ram aliases");

const empty: StockSummary = {
  ok: true,
  message: "No catalog rows for category=laptops. Available: ram.",
  categoryFilter: "laptops",
  availableCategories: ["ram"],
  unitCount: 0,
  units: [],
};
const emptyText = formatStockDiscordMessage(empty);
assert(emptyText.includes("Available categories: ram"), "empty lists cats");
assert(emptyText.includes("**Stock**"), "title");

const filled: StockSummary = {
  ok: true,
  message: "Live catalog (all categories): 1 item(s).",
  categoryFilter: "all",
  availableCategories: ["ram"],
  unitCount: 1,
  units: [
    {
      id: "u1",
      sku: "SKU1",
      title: "Test RAM",
      category: "ram",
      qty_on_hand: 2,
      status: "",
    },
  ],
};
const filledText = formatStockDiscordMessage(filled);
assert(filledText.includes("u1"), "unit id");
assert(filledText.includes("Test RAM"), "title");
assert(filledText.includes("| 2   |"), "qty column");
assert(filledText.includes("```ansi"), "ansi table");
const visibleRows = filledText.replace(/\u001b\[[0-9;]*m/g, "").split("\n").filter((line) => line.includes("|"));
assert(visibleRows.every((line) => line.length <= 46), "one narrow fixed-width line per row");


const singlePageComponents = buildStockRowComponents(filled.units, "all", 0);
assert(singlePageComponents.length === 0, "single-page stock has no buttons");
const pagedUnits = Array.from({ length: 16 }, (_, i) => ({ ...filled.units[0], id: `u${i}` }));
const components = buildStockRowComponents(pagedUnits, "all", 0);
const componentJson = JSON.stringify(components);
assert(componentJson.includes("inv:page:all:1"), "next-page button");
assert(!componentJson.includes("inv:view:") && !componentJson.includes("inv:edit:"), "no per-row action buttons");

console.log("stock-slash.selftest: ok");

import { isStockVisible, needsShipping } from "./stock-slash";
assert(!isStockVisible({ id: "s1", status: "sold:FULFILLED", qty_on_hand: 0 }), "fulfilled sold hidden");
assert(isStockVisible({ id: "s2", status: "sold:NOT_STARTED", qty_on_hand: 0 }), "unshipped sold visible");
assert(needsShipping({ id: "s2", status: "sold:NOT_STARTED", qty_on_hand: 0 }), "composite sold status needs shipping");
assert(!isStockVisible({ id: "z", status: "", qty_on_hand: 0 }), "zero qty blank-status row hidden");
