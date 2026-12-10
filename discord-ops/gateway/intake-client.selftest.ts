/**
 * Offline self-test: worker client (auth, errors) and attachment spool (CDN-only, safe paths).
 * Run: npx --yes tsx gateway/intake-client.selftest.ts
 */
import { mkdtemp, readFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { WorkerClient, WorkerError, type FetchLike } from "./intake-client";
import { SpoolStore } from "./intake-runtime";

function assert(cond: unknown, msg: string): asserts cond {
  if (!cond) throw new Error(msg);
}

async function main() {
  // client: bearer + json + routes
  const seen: Array<{ url: string; method?: string; auth?: string; body?: string }> = [];
  const ok: FetchLike = async (url, init) => {
    seen.push({ url, method: init?.method, auth: init?.headers?.Authorization, body: init?.body });
    return { ok: true, status: 200, json: async () => ({ ok: true, units: [], counts: {}, total: 0 }), text: async () => "" };
  };
  const c = new WorkerClient("http://127.0.0.1:8788/", "s3cret", ok);
  await c.board();
  await c.upload({ message_id: "1", channel_id: "2", author: { id: "3" }, content: "x", attachments: [] });
  await c.threadMessage({ unit_id: "U", content: "qty:3", attachments: [], by: "u" });
  await c.action({ unit_id: "U", action: "skip" });
  await c.bind("U", { thread_id: "T" });
  assert(seen.map((s) => `${s.method} ${s.url}`).join("|") ===
    "GET http://127.0.0.1:8788/v1/intake/board|POST http://127.0.0.1:8788/v1/intake/upload|POST http://127.0.0.1:8788/v1/intake/thread-message|POST http://127.0.0.1:8788/v1/intake/action|POST http://127.0.0.1:8788/v1/intake/bind", "routes");
  assert(seen.every((s) => s.auth === "Bearer s3cret"), "bearer on every call");
  assert(JSON.parse(seen[4].body!).unit_id === "U" && JSON.parse(seen[4].body!).thread_id === "T", "bind body");
  assert(seen[0].body === undefined, "GET has no body");

  // unit_id NULL rows from the worker are keyed by the numeric id
  const nulls: FetchLike = async (url) => ({
    ok: true,
    status: 200,
    json: async () =>
      url.endsWith("/board")
        ? { ok: true, units: [{ unit_id: null, id: 60, state: "drafted" }, { unit_id: "ITEM_X", id: 61, state: "drafted" }], counts: {}, total: 2 }
        : { ok: true, units: [{ unit_id: "", id: "62", label: "item-1", state: "received" }], understood: "" },
    text: async () => "",
  });
  const nc = new WorkerClient("http://x", "b", nulls);
  assert((await nc.board()).units.map((u) => u.unit_id).join() === "60,ITEM_X", "board rows get a non-null key");
  assert((await nc.upload({ message_id: "1", channel_id: "2", author: { id: "3" }, content: "", attachments: [] })).units[0].unit_id === "62", "upload units get a key");

  // errors never leak the bearer
  const bad: FetchLike = async () => ({ ok: false, status: 401, json: async () => ({}), text: async () => "unauthorized" });
  try {
    await new WorkerClient("http://x", "s3cret", bad).board();
    assert(false, "should throw");
  } catch (e) {
    assert(e instanceof WorkerError && e.status === 401, "http error -> WorkerError with status");
    assert(!String((e as Error).message).includes("s3cret"), "bearer not in error text");
  }
  const refused: FetchLike = async () => {
    throw new Error("connect ECONNREFUSED 127.0.0.1:8788");
  };
  try {
    await new WorkerClient("http://x", "s3cret", refused).board();
    assert(false, "should throw");
  } catch (e) {
    assert(e instanceof WorkerError && e.status === 0 && String(e.message).includes("unreachable"), "network error -> status 0");
  }

  // spool: CDN only, size capped, safe file names
  const dir = await mkdtemp(path.join(tmpdir(), "intake-spool-"));
  const store = new SpoolStore(dir, 1000);
  const realFetch = globalThis.fetch;
  let fetched: string[] = [];
  globalThis.fetch = (async (url: string) => {
    fetched.push(String(url));
    return { ok: true, status: 200, arrayBuffer: async () => new Uint8Array([1, 2, 3]).buffer } as unknown as Response;
  }) as typeof fetch;
  try {
    const evil = await store.save("k", 0, { id: "1", filename: "a.jpg", url: "https://evil.example/a.jpg" });
    assert("error" in evil && fetched.length === 0, "non-CDN hosts are refused without fetching");
    const http = await store.save("k", 0, { id: "1", filename: "a.jpg", url: "http://cdn.discordapp.com/a.jpg" });
    assert("error" in http && fetched.length === 0, "plain http refused");
    const huge = await store.save("k", 0, { id: "1", filename: "a.jpg", size: 5000, url: "https://cdn.discordapp.com/a.jpg" });
    assert("error" in huge && fetched.length === 0, "oversized attachments refused up front");
    const good = await store.save("123/../x", 1, {
      id: "1",
      filename: "../../etc/pass wd.jpg",
      content_type: "image/jpeg",
      url: "https://cdn.discordapp.com/attachments/1/2/a.jpg?ex=1",
    });
    assert(!("error" in good), "CDN download accepted");
    if (!("error" in good)) {
      assert(good.path.startsWith(dir + path.sep), "file stays inside the spool dir");
      assert(!good.path.includes(".."), "no traversal in the path");
      assert((await readFile(good.path)).length === 3, "bytes written");
      assert(good.filename === "../../etc/pass wd.jpg", "original filename kept as metadata only");
    }
    globalThis.fetch = (async () => ({ ok: false, status: 404 }) as unknown as Response) as typeof fetch;
    const miss = await store.save("k", 0, { id: "1", filename: "a.jpg", url: "https://media.discordapp.net/a.jpg" });
    assert("error" in miss && miss.error.includes("404"), "download failure reported");
  } finally {
    globalThis.fetch = realFetch;
  }
  console.log("intake-client.selftest ok");
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
