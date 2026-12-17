/** Run: npx --yes tsx gateway/message-center.selftest.ts */
import { mkdtempSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  BUYER_COLOR,
  SELLER_COLOR,
  handleMessageCenterInteraction,
  handleMessageCenterMessage,
  isMessageCenterCustomId,
  messageLine,
  syncMessageCenter,
  type McDeps,
} from "./message-center";

const assert = (c: unknown, m: string) => {
  if (!c) throw new Error(m);
};

const dir = mkdtempSync(join(tmpdir(), "mc-"));
const dataPath = join(dir, "mc.json");
const csStatePath = join(dir, "cs.json");
const threadsPath = join(dir, "threads.json");
const outbox = join(dir, "outbox");
const calls: Array<{ method: string; path: string; body?: Record<string, unknown> }> = [];
let nextId = 100;
const fakeFetch = (async (url: string, init?: RequestInit) => {
  const path = String(url).replace("https://discord.test/api", "");
  const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
  calls.push({ method: String(init?.method ?? "GET"), path, body });
  const data =
    path === "/channels/CM" && init?.method === "GET"
      ? { id: "CM", type: 0 }
      : path.startsWith("/channels/OLD/messages?")
        ? [{ id: "900", content: messageLine({ id: "q:7001", message_id: "7001", role: "buyer", body: "Old question", created: "2026-12-10T00:00:00.000Z" }) }]
        : { id: String(nextId++) };
  return new Response(JSON.stringify(data), { status: 200 });
}) as typeof fetch;

const deps: McDeps = {
  botToken: "x",
  env: { DISCORD_API_BASE: "https://discord.test/api", DISCORD_CHANNEL_CUSTOMER_MESSAGES: "CM" },
  fetch: fakeFetch,
  dataPath,
  csStatePath,
  threadsPath,
  outbox,
  approvalsChannel: "AP",
  staffRoleIds: ["staff"],
};

const conv = (msgs: Array<[string, "buyer" | "seller", string]>) => ({
  conversations: {
    "111:bob": {
      item_id: "111",
      buyer: "bob",
      title: "SK hynix 16GB",
      messages: msgs.map(([id, role, body], i) => ({ id: `${role === "buyer" ? "q" : "r"}:${id}`, message_id: id, role, body, created: `2026-12-17T0${i}:00:00.000Z` })),
      latest_message_id: msgs.filter((m) => m[1] === "buyer").slice(-1)[0][0],
      updated: "x",
    },
  },
});

async function main() {
  writeFileSync(dataPath, JSON.stringify(conv([["5001", "buyer", "Is this still available?"]])));
  writeFileSync(csStatePath, JSON.stringify({ messages: { "5001": { status: "awaiting_approval", category: "other_needs_human", draft: "Yes it is. Thanks, S-Mart" } } }));

  let r = await syncMessageCenter(deps);
  assert(r.threads === 1 && r.posted === 1 && r.cards === 1 && !r.errors.length, `first sync ${JSON.stringify(r)}`);
  assert(calls.some((c) => c.method === "POST" && c.path.endsWith("/threads") && String(c.body?.name).startsWith("bob · SK hynix")), "thread created from starter");
  const card = calls.filter((c) => c.method === "POST" && Array.isArray(c.body?.components)).pop();
  const ids = JSON.stringify(card?.body?.components);
  assert(ids.includes("msgc:send:5001") && ids.includes("msgc:edit:5001"), "card has buttons");

  const mirrored = calls.find((c) => c.method === "POST" && Array.isArray(c.body?.embeds) && !c.body?.components);
  const embed = (mirrored?.body?.embeds as Array<{ color?: number; author?: { name?: string } }>)[0];
  assert(embed.color === BUYER_COLOR && embed.author?.name === "Buyer · bob", "buyer message is a blue embed");
  assert(JSON.stringify(card?.body).includes('"label":"Reply"'), "Reply button");
  const before = calls.length;
  r = await syncMessageCenter(deps);
  assert(r.threads === 0 && r.posted === 0 && r.cards === 0 && calls.length === before, "second sync is a no-op");

  assert(isMessageCenterCustomId("msgc:send:5001") && !isMessageCenterCustomId("msgc:send:abc"), "custom id parse");
  const denied = await handleMessageCenterInteraction({ type: 3, data: { custom_id: "msgc:send:5001" }, member: { roles: [] } }, deps);
  assert(String((denied.json.data as { content?: string }).content).includes("staff-only"), "staff only");

  const sent = await handleMessageCenterInteraction({ type: 3, data: { custom_id: "msgc:send:5001" }, member: { roles: ["staff"], user: { username: "dev" } } }, deps);
  assert(sent.json.type === 7, "send updates card");
  const files = readdirSync(outbox);
  assert(files.length === 1, "one outbox job");
  const job = JSON.parse(readFileSync(join(outbox, files[0]), "utf8"));
  assert(job.messageId === "5001" && job.source === "thread" && job.buyer === "bob" && job.approvedBy === "dev", `job ${JSON.stringify(job)}`);

  const modal = await handleMessageCenterInteraction({ type: 3, data: { custom_id: "msgc:edit:5001" }, member: { roles: ["staff"] } }, deps);
  assert(modal.json.type === 9 && JSON.stringify(modal.json).includes("Yes it is."), "edit opens prefilled modal");
  await handleMessageCenterInteraction(
    { type: 5, data: { custom_id: "msgc:editsubmit:5001", components: [{ type: 1, components: [{ custom_id: "reply", value: "Custom words" }] }] }, member: { roles: ["staff"] } },
    deps,
  );
  const jobs = readdirSync(outbox).map((f) => JSON.parse(readFileSync(join(outbox, f), "utf8")));
  assert(jobs.some((j) => j.body === "Custom words"), "edited reply queued");

  // eBay shows the reply + a new buyer message: both mirrored, card moves to the new message.
  writeFileSync(dataPath, JSON.stringify(conv([["5001", "buyer", "Is this still available?"], ["5001", "seller", "Custom words"], ["5002", "buyer", "Great, will you take $40?"]])));
  writeFileSync(csStatePath, JSON.stringify({ messages: { "5001": { status: "sent_by_staff", sent: "Custom words" }, "5002": { status: "auto_replied", category: "haggle", sent: "Counter at $45" } } }));
  r = await syncMessageCenter(deps);
  assert(r.posted === 2 && r.cards === 1 && !r.errors.length, `third sync ${JSON.stringify(r)}`);
  const cleared = calls.filter((c) => c.method === "PATCH" && JSON.stringify(c.body) === '{"components":[]}');
  assert(cleared.length === 1, "old card loses its buttons");

  const sellerEmbed = calls.filter((c) => Array.isArray(c.body?.embeds)).map((c) => (c.body!.embeds as Array<{ color?: number }>)[0].color);
  assert(sellerEmbed.includes(SELLER_COLOR), "seller message is a green embed");

  // Discord Reply on the buyer's 5002 message queues an eBay reply to 5002; a plain message gets a hint once.
  const threads = JSON.parse(readFileSync(threadsPath, "utf8"));
  const t = threads.threads["111:bob"];
  const buyerDiscordId = Object.entries(t.discord as Record<string, string>).find(([, v]) => v === "q:5002")![0];
  const n = readdirSync(outbox).length;
  const ok = await handleMessageCenterMessage(
    { id: "D1", channel_id: t.threadId, content: "Sure, $42 works", author: { id: "u", username: "dev" }, member: { roles: ["staff"] }, message_reference: { message_id: buyerDiscordId } },
    deps,
  );
  const replyJob = readdirSync(outbox).map((f) => JSON.parse(readFileSync(join(outbox, f), "utf8"))).find((j) => j.body === "Sure, $42 works");
  assert(ok && readdirSync(outbox).length === n + 1 && replyJob?.messageId === "5002", "discord reply queued");
  assert(calls.some((c) => c.method === "PUT" && c.path.includes("/messages/D1/reactions/")), "reply acknowledged with a reaction");
  const plain = { id: "D2", channel_id: t.threadId, content: "hmm", author: { id: "u" }, member: { roles: ["staff"] } };
  await handleMessageCenterMessage(plain, deps);
  await handleMessageCenterMessage({ ...plain, id: "D3" }, deps);
  assert(calls.filter((c) => String(c.body?.content ?? "").startsWith("This was not sent")).length === 1, "hint posted once");
  assert((await handleMessageCenterMessage({ ...plain, channel_id: "elsewhere" }, deps)) === false, "other channels pass through");

  const esc = await handleMessageCenterInteraction({ type: 3, data: { custom_id: "msgc:esc:5002" }, member: { roles: ["staff"] } }, deps);
  await esc.after?.();
  assert(calls.some((c) => c.path === "/channels/AP/messages" && String(c.body?.content).includes("will you take $40")), "escalation posted to approvals");

  const done = await handleMessageCenterInteraction({ type: 3, data: { custom_id: "msgc:done:5002" }, member: { roles: ["staff"] } }, deps);
  await done.after?.();
  assert(calls.some((c) => c.method === "PATCH" && c.body?.archived === true), "resolve archives thread");
  assert(readdirSync(outbox).map((f) => JSON.parse(readFileSync(join(outbox, f), "utf8"))).some((j) => j.action === "resolve" && j.messageId === "5002"), "resolve job queued");
  // Threads mirrored before embeds get their old text messages restyled in place.
  writeFileSync(threadsPath, JSON.stringify({ channelType: 0, threads: { "333:old": { threadId: "OLD", posted: ["q:7001"] } } }));
  writeFileSync(dataPath, JSON.stringify({ conversations: { "333:old": { item_id: "333", buyer: "old", title: "T", messages: [{ id: "q:7001", message_id: "7001", role: "buyer", body: "Old question", created: "2026-12-10T00:00:00.000Z" }], latest_message_id: "7001", updated: "x" } } }));
  await syncMessageCenter(deps);
  assert(calls.some((c) => c.method === "PATCH" && c.path === "/channels/OLD/messages/900" && Array.isArray(c.body?.embeds)), "old message upgraded to embed");
  console.log("message-center.selftest: ok");
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
