/** Run: npx --yes tsx gateway/stock-board.selftest.ts */
process.env.S_MART_API_TOKEN = "t";
process.env.S_MART_API_BASE = "https://api.test/v1";

import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { StockBoard, STOCK_BOARD_MARKER } from "./stock-board";

const assert = (c: unknown, m: string) => { if (!c) throw new Error(m); };

type Call = { method: string; args: unknown[] };
const calls: Call[] = [];
const pins: Array<{ id: string; embeds?: Array<{ footer?: { text?: string } }> }> = [];
const discord = {
  async postMessage(_channel: string, body: Record<string, unknown>) {
    calls.push({ method: "post", args: [body] });
    return { id: "M1" };
  },
  async editMessage(_channel: string, messageId: string, body: Record<string, unknown>) {
    calls.push({ method: "edit", args: [messageId, body] });
  },
  async pin(_channel: string, messageId: string) {
    calls.push({ method: "pin", args: [messageId] });
    pins.push({ id: messageId, embeds: [{ footer: { text: STOCK_BOARD_MARKER } }] });
  },
  async listPins() {
    return pins;
  },
};

let qty = 2;
const unit = {
  id: 17,
  unit_id: "U17",
  title: "Samsung RAM",
  qty_on_hand: qty,
  list_price: "7.99",
  status: "active",
  ebay_offer: {},
  ebay_inventory_item: {},
};
(globalThis as any).fetch = async (url: string) => {
  if (url.endsWith("/public/catalog")) return new Response(JSON.stringify([]));
  return new Response(JSON.stringify({ items: [{ ...unit, qty_on_hand: qty }] }));
};

const board = new StockBoard(discord, "CH", () => {});
await board.refresh();
assert(calls.filter((c) => c.method === "post").length === 1, "posts board once");
assert(calls.filter((c) => c.method === "pin").length === 1, "pins board");
const firstBody = calls.find((c) => c.method === "post")?.args[0] as any;
assert(String(firstBody.embeds[0].footer.text).includes(STOCK_BOARD_MARKER), "marker footer");
assert(JSON.stringify(firstBody.components).includes("stockboard:page") === false, "one page has no pager");
assert(JSON.stringify(firstBody.components).includes("inv:view:") === false, "no per-row view button");

await board.refresh();
assert(calls.filter((c) => c.method === "edit").length === 0, "no edit when inventory unchanged");

qty = 1;
await board.refresh();
assert(calls.filter((c) => c.method === "edit").length === 1, "edits when quantity changes");

await board.setPage(0);
assert(calls.filter((c) => c.method === "edit").length === 1, "same page click is a no-op after forced refresh race settles");

const stateFile = join(mkdtempSync(join(tmpdir(), "stock-board-")), "state.json");
writeFileSync(stateFile, JSON.stringify({ messageId: "M1" }));
const recovered = new StockBoard(discord, "CH", () => {}, stateFile);
await recovered.refresh();
assert(calls.filter((c) => c.method === "post").length === 1, "recovered board edits the existing message instead of reposting");
assert(calls.filter((c) => c.method === "edit").length === 2, "recovered board refreshes its signature once");

console.log("stock-board.selftest: ok");
