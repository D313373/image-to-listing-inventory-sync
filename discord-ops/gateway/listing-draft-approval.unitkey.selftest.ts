/** Run: npx --yes tsx gateway/listing-draft-approval.unitkey.selftest.ts */
process.env.S_MART_API_TOKEN = "t";
import { resolveUnitPathKey } from "./listing-draft-approval";

const assert = (c: unknown, m: string) => { if (!c) throw new Error(m); };
const live = { id: "24", unit_id: null, sku: null, source_item_id: "RAM_X" };
const urls: string[] = [];
(globalThis as any).fetch = async (url: string) => {
  urls.push(url);
  if (/\/units\/RAM_X$/.test(url)) return new Response("{}", { status: 404 });
  if (url.includes("source_item_id=RAM_X")) return new Response(JSON.stringify({ items: [{ id: "99", source_item_id: "other" }, live] }));
  return new Response("{}", { status: 404 });
};
assert((await resolveUnitPathKey("24", "t")) === "24" && urls.length === 0, "numeric id needs no lookup");
assert((await resolveUnitPathKey("RAM_X", "t")) === "24", "source_item_id resolves to the numeric id");
urls.length = 0;
(globalThis as any).fetch = async () => new Response("{}", { status: 500 });
assert((await resolveUnitPathKey("GONE", "t")) === "GONE", "falls back to the given key");
console.log("ok unit key resolution");
