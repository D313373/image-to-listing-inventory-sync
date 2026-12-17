/**
 * Boots the real gateway process against a fake Discord REST + fake units API + fake agent, and drives the worker-facing
 * routes: /v1/alert (auth, routing to #agent-alerts, dedupe, rate limit, redaction), /v1/status, /v1/listing-edit,
 * /v1/listing-draft (restart persistence), units-API failure alerts, and the monitor's down/up transitions.
 * Run: npx tsx gateway/gateway-ops.e2e.selftest.ts
 */
import { spawn, type ChildProcess } from "node:child_process";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { mkdtempSync, writeFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import nacl from "tweetnacl";

const assert = (c: unknown, m: string) => {
  if (!c) throw new Error(m);
};
const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

type Posted = { channel: string; content: string; components?: any[]; id?: string };
const posted: Posted[] = [];
const edited: Array<{ message: string; body: any }> = [];
const webhookEdits: string[] = [];
const unitPatches: Array<{ id: string; body: any }> = [];
const keys = nacl.sign.keyPair();
const hex = (u: Uint8Array) => Buffer.from(u).toString("hex");
const reactions: string[] = [];
let msgSeq = 0;
const flags = { unitsDown: false, agentDown: false };
const ROWS = [
  { id: 63, sku: "ITEM_DISC_52630D_1", title: "Crucial 16GB DDR4 SODIMM", category_id: "170083", status: "live", qty_on_hand: 2, list_price: "39.99", ebay_sync_meta: "{}" },
  { id: 64, title: "Dell Latitude 5420", category_id: "177", status: "draft", qty_on_hand: 1, list_price: "350" },
  { id: 65, title: "Kingston 8GB DDR4", category_id: "170083", status: "sold", qty_on_hand: 0, list_price: "20" },
];

function readBody(req: IncomingMessage): Promise<string> {
  return new Promise((resolve) => {
    let b = "";
    req.on("data", (c) => (b += c));
    req.on("end", () => resolve(b));
  });
}

const fake = createServer(async (req: IncomingMessage, res: ServerResponse) => {
  const url = req.url ?? "";
  const send = (code: number, obj: unknown) => {
    res.writeHead(code, { "Content-Type": "application/json" });
    res.end(JSON.stringify(obj));
  };
  const body = await readBody(req);
  if (req.method === "PATCH" && url.includes("/webhooks/")) {
    webhookEdits.push(String(JSON.parse(body || "{}").content ?? ""));
    return send(200, {});
  }
  const m = /^\/discord\/channels\/(\d+)\/messages(?:\/([\w-]+))?(?:\/reactions\/([^/]+)\/@me)?/.exec(url);
  if (m) {
    if (req.method === "POST") {
      const parsedBody = JSON.parse(body || "{}");
      const id = `msg-${++msgSeq}`;
      posted.push({ channel: m[1], content: String(parsedBody.content ?? ""), components: parsedBody.components, id });
      return send(200, { id });
    }
    if (req.method === "PATCH") {
      edited.push({ message: String(m[2]), body: JSON.parse(body || "{}") });
      return send(200, { id: m[2] });
    }
    if (req.method === "PUT") {
      reactions.push(`${m[2]}:${decodeURIComponent(m[3] ?? "")}`);
      res.writeHead(204);
      return res.end();
    }
    return send(200, { id: m[2] });
  }
  if (url.startsWith("/agent/healthz")) return flags.agentDown ? send(503, { error: "down" }) : send(200, { ok: true });
  if (url.startsWith("/v1/units")) {
    if (flags.unitsDown) return send(500, { error: "db gone away" });
    const one = /^\/v1\/units\/(\w+)/.exec(url);
    if (one) {
      const row = ROWS.find((r) => String(r.id) === one[1]);
      if (row && req.method === "PATCH") {
        const patch = JSON.parse(body || "{}");
        unitPatches.push({ id: one[1], body: patch });
        Object.assign(row, patch);
      }
      return row ? send(200, row) : send(404, { error: "not_found" });
    }
    return send(200, { items: ROWS, total: ROWS.length });
  }
  if (url.startsWith("/v1/public/catalog")) return send(200, ROWS);
  send(404, {});
});

async function listen(server: ReturnType<typeof createServer>): Promise<number> {
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
  return (server.address() as { port: number }).port;
}

async function freePort(): Promise<number> {
  const s = createServer();
  const p = await listen(s);
  await new Promise((r) => s.close(r));
  return p;
}

async function main() {
  const fakePort = await listen(fake);
  const port = await freePort();
  const dir = mkdtempSync(join(tmpdir(), "gw-e2e-"));
  const hb = join(dir, "hb.json");
  writeFileSync(hb, JSON.stringify({ at: new Date().toISOString(), ok: true }));
  const env = {
    ...process.env,
    DISCORD_BOT_TOKEN: "x",
    DISCORD_PUBLIC_KEY: hex(keys.publicKey),
    DISCORD_STAFF_ROLE_IDS: "STAFF",
    DISCORD_GUILD_ID: "g1",
    DISCORD_APPLICATION_ID: "",
    GATEWAY_PORT: String(port),
    DISCORD_GATEWAY_ENABLED: "0",
    DISCORD_CHANNEL_BEARER: "bearer-secret-value",
    DISCORD_API_BASE: `http://127.0.0.1:${fakePort}/discord`,
    S_MART_API_BASE: `http://127.0.0.1:${fakePort}/v1`,
    S_MART_API_TOKEN: "t",
    AGENT_BASE_URL: `http://127.0.0.1:${fakePort}/agent`,
    GATEWAY_STATE_DIR: dir,
    STATUS_DIGEST_HOURS: "0",
    OPS_CHECK_INTERVAL_SEC: "1",
    MAIL_INTAKE_HEARTBEAT_FILE: hb,
    DISCORD_CHANNEL_INTAKE: "",
    INTAKE_WORKER_URL: "",
    EBAY_LIST_ENABLED: "0",
    EBAY_SELL_PATCH_ENABLED: "0",
  } as NodeJS.ProcessEnv;
  for (const k of ["DISCORD_CHANNEL_INVENTORY", "DISCORD_CHANNEL_LISTINGS", "DISCORD_CHANNEL_ORDERS_CS", "DISCORD_CHANNEL_AGENT_ALERTS", "DISCORD_CHANNEL_APPROVALS"]) delete env[k];

  const stop = (c: ChildProcess) => {
    try {
      process.kill(-(c.pid as number), "SIGKILL");
    } catch {
      c.kill("SIGKILL");
    }
  };
  const start = async (): Promise<ChildProcess> => {
    const child = spawn("npx", ["tsx", "gateway/discord-gateway.ts"], { cwd: join(import.meta.dirname, ".."), env, stdio: ["ignore", "pipe", "pipe"], detached: true });
    child.stdout?.on("data", (d) => logs.push(String(d)));
    child.stderr?.on("data", (d) => logs.push(String(d)));
    for (let i = 0; i < 80; i++) {
      try {
        const r = await fetch(`http://127.0.0.1:${port}/healthz`);
        if (r.ok) return child;
      } catch {
        /* not up yet */
      }
      await sleep(250);
    }
    stop(child);
    throw new Error("gateway did not start");
  };
  const call = (method: string, path: string, body?: unknown, auth = true) =>
    fetch(`http://127.0.0.1:${port}${path}`, {
      method,
      headers: { "Content-Type": "application/json", ...(auth ? { Authorization: "Bearer bearer-secret-value" } : {}) },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  const ALERTS = "1000000000000000101";
  const APPROVALS = "1000000000000000105";
  const LISTINGS = "1000000000000000104";
  const INVENTORY = "1000000000000000103";
  const logs: string[] = [];
  const alerts = () => posted.filter((p) => p.channel === ALERTS).map((p) => p.content);

  let gw = await start();
  try {
    const health = (await (await fetch(`http://127.0.0.1:${port}/healthz`)).json()) as Record<string, unknown>;
    assert(health.alerts === true, "healthz: alerts wired");
    assert(JSON.stringify(health.channels) === JSON.stringify(["agent-alerts", "approvals", "inventory", "listings", "orders-cs"]), `channel map defaults: ${JSON.stringify(health.channels)}`);

    // --- /v1/alert: auth, routing, redaction, dedupe ---
    assert((await call("POST", "/v1/alert", { source: "intake", text: "x" }, false)).status === 401, "alert needs the bearer");
    assert((await call("POST", "/v1/alert", { source: "intake" })).status === 400, "alert needs text");
    const first = (await (await call("POST", "/v1/alert", { source: "intake", key: "intake:fail:X", text: "pipeline error on 63: boom Bearer abcdefghijklmnop" })).json()) as { sent: boolean };
    assert(first.sent, "alert sent");
    const line = alerts().find((l) => l.includes("pipeline error on 63"));
    assert(line && line.startsWith("[ERR] intake: ") && !line.includes("abcdefghijklmnop") && line.includes("[redacted]"), `one short redacted line in #agent-alerts: ${line}`);
    const dup = (await (await call("POST", "/v1/alert", { source: "intake", key: "intake:fail:X", text: "pipeline error on 63: boom again" })).json()) as { sent: boolean; why: string };
    assert(!dup.sent && dup.why === "deduped", "same key is deduped");
    const before = alerts().length;
    const results: string[] = [];
    for (let i = 0; i < 10; i++) results.push(((await (await call("POST", "/v1/alert", { source: "ebay", key: `k${i}`, text: `eBay GET /x HTTP 518 ${i}` })).json()) as { why?: string; sent: boolean }).why ?? "sent");
    assert(results.filter((r) => r === "sent").length === 4 && results.filter((r) => r === "rate_limited").length === 6, `6 per window then held back: ${results.join(",")}`);
    assert(alerts().length - before === 4, "only sent ones are posted");

    // --- /v1/status ---
    const st = (await (await call("GET", "/v1/status")).json()) as { text: string; pending_drafts: number };
    assert(st.text.includes("S-Mart status") && st.text.includes("units: 3 total") && st.text.includes("live 1"), `status digest: ${st.text}`);
    assert(st.text.includes("EBAY_LIST_ENABLED=off") && st.text.includes("EBAY_SELL_PATCH_ENABLED=off"), "flags stay off");

    // --- /v1/listing-edit (proposal card in #approvals) ---
    assert((await call("POST", "/v1/listing-edit", { unit: "63", changes: { status: "live" } })).status === 400, "status live refused");
    assert((await call("POST", "/v1/listing-edit", { unit: "63", changes: { bogus: "1" } })).status === 400, "unknown field refused");
    assert((await call("POST", "/v1/listing-edit", { unit: "nope", changes: { price: "1.00" } })).status === 404, "unknown unit is a 404");
    const prop = (await (await call("POST", "/v1/listing-edit", { unit: "63", changes: { price: "49.99", qty: "3" }, reason: "comps dropped", requestedBy: "staff" })).json()) as { ok: boolean; messageId: string; channelId: string };
    assert(prop.ok && prop.channelId === APPROVALS, "proposal posted to #approvals");
    const card = posted.find((p) => p.channel === APPROVALS)!.content;
    assert(card.includes("Listing change proposed") && card.includes("Price: $39.99 -> **49.99**") && card.includes("Qty: 2 -> **3**") && card.includes("comps dropped"), `card shows before -> after: ${card}`);
    assert(reactions.includes(`${prop.messageId}:👍`) && reactions.includes(`${prop.messageId}:❌`), "👍/❌ seeded");
    const listed = (await (await call("GET", "/v1/listing-edit")).json()) as { proposals: Array<{ status: string }> };
    assert(listed.proposals.length === 1 && listed.proposals[0].status === "pending", "proposal listed as pending");

    // --- listing draft survives a gateway restart ---
    const draft = await call("POST", "/v1/listing-draft", { unitId: "64", title: "Dell Latitude 5420", price: "350", qty: "1", imageUrls: ["https://img.test/64.jpg"] });
    assert(draft.status === 200, `draft posted: ${draft.status}`);
    const draftJson = (await draft.json()) as { messageId: string };
    assert(posted.some((p) => p.channel === LISTINGS), "draft card went to #listings");
    const draftCard = posted.find((p) => p.id === draftJson.messageId)!;
    const draftLabels = (draftCard.components?.[0]?.components ?? []).map((c: any) => c.label).join("|");
    assert(draftLabels === "Approve for listing|Reject", `draft card carries the buttons: ${draftLabels}`);
    assert(unitPatches.some((p) => p.id === "64" && p.body.status === "pending_approval"), `posting a draft marks the unit pending_approval: ${JSON.stringify(unitPatches)}`);
    assert(existsSync(join(dir, "drafts.json")) && existsSync(join(dir, "edits.json")), "state files written");
    stop(gw);
    await sleep(800);
    gw = await start();
    const pend = (await (await call("GET", "/v1/listing-draft")).json()) as { pending: Array<{ unitId: string; title: string }> };
    assert(pend.pending.some((d) => d.unitId === "64" && d.title.includes("Dell")), "pending draft restored after restart");
    for (let i = 0; i < 20 && !edited.some((e) => e.message === draftJson.messageId && e.body.components?.length === 1); i++) await sleep(150);
    assert(edited.some((e) => e.message === draftJson.messageId && e.body.components?.[0]?.components?.length === 2), "restart puts the buttons on cards posted by the previous version");
    const edits2 = (await (await call("GET", "/v1/listing-edit")).json()) as { proposals: unknown[] };
    assert(edits2.proposals.length === 1, "pending proposal restored after restart");

    // --- Approve / Reject buttons (signed interactions, instant ack, staff-gated, same publish gate) ---
    const interact = async (payload: Record<string, unknown>) => {
      const raw = JSON.stringify(payload);
      const ts = String(Math.floor(Date.now() / 1000));
      const sig = hex(nacl.sign.detached(Buffer.from(ts + raw), keys.secretKey));
      const r = await fetch(`http://127.0.0.1:${port}/interactions`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Signature-Ed25519": sig, "X-Signature-Timestamp": ts },
        body: raw,
      });
      return { status: r.status, json: (await r.json().catch(() => ({}))) as any };
    };
    const draftMsg = draftJson.messageId;
    const click = (action: "ok" | "no", roles: string[], msgId = draftMsg, user = "u-staff") =>
      interact({ type: 3, token: "tok", channel_id: LISTINGS, guild_id: "g1", message: { id: msgId }, member: { roles, user: { id: user, username: "staff" } }, data: { custom_id: `ldr:${action}:64`, component_type: 2 } });

    const asked = await interact({ type: 2, token: "tok-a", application_id: "app1", guild_id: "g1", member: { roles: ["STAFF"], user: { id: "u-staff" } }, data: { name: "approve" } });
    assert(asked.json.type === 5, "/approve acks instantly (deferred)");
    for (let i = 0; i < 20 && !webhookEdits.some((t) => t.includes("Dell Latitude")); i++) await sleep(150);
    assert(webhookEdits.some((t) => t.includes("Listing drafts awaiting approval (1)") && t.includes("64") && t.includes("Approve for listing")), `/approve lists the awaiting draft: ${webhookEdits.join(" | ")}`);

    const nope = await click("ok", ["OTHER"]);
    assert(nope.json.type === 4 && nope.json.data.flags === 64 && /Only staff/.test(nope.json.data.content), "non-staff Approve gets an ephemeral refusal");
    assert(!unitPatches.some((p) => p.body.status === "ready_to_list"), "non-staff click changed nothing");
    const stale = await click("ok", ["STAFF"], "msg-does-not-exist");
    assert(stale.json.type === 4 && /no longer active/.test(stale.json.data.content), "stale/unknown card is refused");

    const ok = await click("ok", ["STAFF"]);
    assert(ok.json.type === 7 && ok.json.data.components.length === 0 && /APPROVED/.test(ok.json.data.content), `Approve answers instantly by updating the card (no buttons): ${JSON.stringify(ok.json).slice(0, 200)}`);
    const twice = await click("ok", ["STAFF"]);
    assert(twice.json.type === 4 && /Already approved/.test(twice.json.data.content), "double click is refused, not re-published");
    const rej = await click("no", ["STAFF"]);
    assert(rej.json.type === 4 && /Already approved/.test(rej.json.data.content), "Reject after Approve is refused");
    for (let i = 0; i < 30 && !unitPatches.some((p) => p.body.status === "ready_to_list"); i++) await sleep(150);
    assert(unitPatches.some((p) => p.id === "64" && p.body.status === "ready_to_list"), "approve PATCHes status=ready_to_list through the units API");
    for (let i = 0; i < 30 && !edited.some((e) => e.message === draftMsg && /stubbed|EBAY_LIST_ENABLED=0/.test(String(e.body.content))); i++) await sleep(150);
    const finalCard = edited.filter((e) => e.message === draftMsg).at(-1);
    assert(finalCard && finalCard.body.components.length === 0 && /EBAY_LIST_ENABLED=0/.test(finalCard.body.content), `publish stays gated, card refreshed: ${JSON.stringify(finalCard)?.slice(0, 200)}`);

    const d2 = (await (await call("POST", "/v1/listing-draft", { unitId: "66", title: "Reject me", price: "10", qty: "1", imageUrls: ["https://img.test/66.jpg"] })).json()) as { messageId: string };
    const rj = await interact({ type: 3, token: "tok", channel_id: LISTINGS, guild_id: "g1", message: { id: d2.messageId }, member: { roles: ["STAFF"], user: { id: "u-staff" } }, data: { custom_id: "ldr:no:66" } });
    assert(rj.json.type === 7 && /HELD/.test(rj.json.data.content), "Reject holds the draft");
    stop(gw);
    await sleep(800);
    gw = await start();
    const afterRestart = (await (await call("GET", "/v1/listing-draft")).json()) as { pending: Array<{ unitId: string }> };
    assert(!afterRestart.pending.some((d) => d.unitId === "64"), "approved draft is not pending after restart");

    // --- /listing modal save ACKs instantly as a deferred update, then PATCHes units and edits the card ---
    const member = { roles: ["STAFF"], user: { id: "u-staff", username: "staff" } };
    const checkout = await interact({ type: 3, token: "tok-co", application_id: "app1", channel_id: INVENTORY, guild_id: "g1", message: { id: "m-card-63" }, member, data: { custom_id: "le:co:63" } });
    assert(checkout.json.type === 7, `checkout updates card: ${JSON.stringify(checkout.json).slice(0, 160)}`);
    const field = await interact({ type: 3, token: "tok-field", application_id: "app1", channel_id: INVENTORY, guild_id: "g1", message: { id: "m-card-63" }, member, data: { custom_id: "le:f:63:price" } });
    assert(field.json.type === 9, `field opens modal: ${JSON.stringify(field.json).slice(0, 160)}`);
    const modal = await interact({
      type: 5,
      token: "tok-modal",
      application_id: "app1",
      channel_id: INVENTORY,
      guild_id: "g1",
      message: { id: "m-card-63" },
      member,
      data: { custom_id: "le:m:63:price", components: [{ type: 1, components: [{ type: 4, custom_id: "value", value: "41.99" }] }] },
    });
    assert(modal.json.type === 6, `modal submit is acknowledged immediately as deferred update: ${JSON.stringify(modal.json)}`);
    for (let i = 0; i < 30 && !unitPatches.some((p) => p.id === "63" && p.body.list_price === "41.99"); i++) await sleep(150);
    assert(unitPatches.some((p) => p.id === "63" && p.body.list_price === "41.99"), "async modal save PATCHed units SoR");
    for (let i = 0; i < 30 && !webhookEdits.some((t) => t.includes("Saved **price**")); i++) await sleep(150);
    assert(webhookEdits.some((t) => t.includes("Saved **price**") && t.includes("EBAY_SELL_PATCH_ENABLED=0")), `card edited after async save: ${webhookEdits.join(" | ")}`);

    // --- units API failure becomes an alert; agent / mail-poll monitors ---
    flags.unitsDown = true;
    await call("GET", "/v1/status");
    flags.unitsDown = false;
    await sleep(300);
    assert(alerts().some((l) => /units-api: GET \/units HTTP 500/.test(l)), `units 5xx alerted: ${alerts().slice(-3).join(" | ")}`);
    writeFileSync(hb, JSON.stringify({ at: new Date(Date.now() - 3 * 3_600_000).toISOString(), ok: true }));
    flags.agentDown = true;
    for (let i = 0; i < 30 && !alerts().some((l) => l.includes("agent is down")); i++) await sleep(500);
    assert(alerts().some((l) => /\[ERR\] agent: agent is down/.test(l)), "agent down alerted after consecutive failures");
    assert(alerts().some((l) => /mail-poll is down: last poll \d+m ago/.test(l)), "stale mail poll alerted");
    flags.agentDown = false;
    for (let i = 0; i < 30 && !alerts().some((l) => l.includes("agent is back up")); i++) await sleep(500);
    assert(alerts().some((l) => /\[OK\] agent: agent is back up/.test(l)), "recovery line posted once");
  } catch (e) {
    console.error(logs.join("").slice(-2500));
    throw e;
  } finally {
    stop(gw);
    fake.close();
  }
  console.log("ok gateway ops e2e (alerts, status, edit proposals, draft persistence, monitors)");
}

main().then(
  () => process.exit(0),
  (e) => {
    console.error(e);
    process.exit(1);
  }
);
