import { createServer } from "node:http";
import { mkdtempSync, writeFileSync, readdirSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { DevinAgent, handleTool, splitForDiscord, sessionPrompt, type Deps } from "./devin-agent";

function assert(cond: unknown, msg: string): void {
  if (!cond) throw new Error(msg);
}

type Call = { method: string; url: string; body: Record<string, unknown> | null };
const calls: Call[] = [];
const messages: Record<string, Array<Record<string, unknown>>> = {};
let seq = 0;
let rejectMessages = false;
const fakeFetch: typeof fetch = async (input, init) => {
  const url = String(input);
  const method = String(init?.method ?? "GET");
  const body = typeof init?.body === "string" ? JSON.parse(init.body) : null;
  calls.push({ method, url, body });
  const json = (o: unknown, status = 200) => new Response(JSON.stringify(o), { status });
  if (method === "POST" && /\/v3\/organizations\/org-x\/sessions$/.test(url)) {
    const id = `devin-${++seq}`;
    messages[id] = [{ event_id: `${id}-u0`, source: "user", message: body.prompt, created_at: 1 }];
    return json({ devin_id: id, url: "u" });
  }
  const m = url.match(/sessions\/(devin-\d+)\/messages/);
  if (m && method === "POST") return rejectMessages ? json({ detail: "suspended" }, 409) : json({});
  if (m && method === "GET") return json({ items: messages[m[1]] ?? [], has_next_page: false, end_cursor: null });
  return json({ error: "unhandled" }, 500);
};

let clock = 1_000_000;
const posts: Array<{ channel: string; text: string; replyTo?: string }> = [];
const reacts: string[] = [];
const deps: Deps = {
  fetch: fakeFetch,
  now: () => clock,
  postDiscord: async (channel, text, replyTo) => (posts.push({ channel, text, replyTo }), true),
  react: async (_c, m) => void reacts.push(m),
};
const cfg = {
  apiBase: "https://api.test", apiKey: "k", orgId: "org-x", toolBase: "https://ops.test/agent-api", toolToken: "tool-secret",
  stateFile: "", mode: "", maxAcu: 0, sessionTtlMs: 3_600_000, activeMs: 600_000,
};

async function main() {
  assert(splitForDiscord("a".repeat(4000)).length === 3, "split long text");
  assert(sessionPrompt({ channelId: "C", content: "hi" }, "https://b").includes("Turkey"), "prompt lists excluded countries");

  const agent = new DevinAgent(deps, cfg);
  await agent.inbound({ channelId: "C1", channelName: "inventory", content: "how many ram sticks?", messageId: "M1", authorTag: "dev" });
  const create = calls.find((c) => c.method === "POST" && c.url.endsWith("/sessions"));
  assert(create, "session created");
  const secrets = create!.body!.session_secrets as Array<Record<string, unknown>>;
  assert(secrets[0].key === "S_MART_AGENT_TOKEN" && secrets[0].value === "tool-secret" && secrets[0].sensitive === true, "tool token passed as sensitive session secret");
  assert(Array.isArray(create!.body!.repos) && (create!.body!.secret_ids as unknown[]).length === 0, "no repos or org secrets");
  assert(String(create!.body!.prompt).includes("how many ram sticks?"), "first message in prompt");
  assert(reacts.includes("M1"), "acknowledges with a reaction");

  messages["devin-1"].push({ event_id: "e1", source: "devin", message: "We have 12 RAM sticks.", created_at: 2 });
  assert((await agent.poll()) === 1, "one reply posted");
  assert(posts[0].channel === "C1" && posts[0].replyTo === "M1" && posts[0].text === "We have 12 RAM sticks.", "reply goes to channel");
  assert((await agent.poll()) === 0, "no duplicate reply");

  await agent.inbound({ channelId: "C1", content: "and laptops?", messageId: "M2", authorTag: "dev" });
  assert(calls.filter((c) => c.method === "POST" && c.url.endsWith("/sessions")).length === 1, "same session reused");
  const follow = calls.find((c) => c.method === "POST" && c.url.endsWith("/sessions/devin-1/messages"));
  assert(follow && String(follow.body!.message).includes("and laptops?"), "follow-up sent as message");

  await agent.inbound({ channelId: "C1", threadId: "T9", content: "thread q", messageId: "M3" });
  assert(agent.state.sessions["discord:thread:T9"].devinId === "devin-2", "threads get their own session");

  rejectMessages = true;
  await agent.inbound({ channelId: "C1", content: "after sleep", messageId: "M4" });
  assert(agent.state.sessions["discord:channel:C1"].devinId === "devin-3", "falls back to a new session when message is refused");
  rejectMessages = false;

  clock += 2 * 3_600_000;
  await agent.inbound({ channelId: "C1", content: "next day", messageId: "M5" });
  assert(agent.state.sessions["discord:channel:C1"].devinId === "devin-4", "stale session rotated");

  clock += 3_600_000;
  messages["devin-2"].push({ event_id: "late", source: "devin", message: "late", created_at: 3 });
  const before = posts.length;
  await agent.poll();
  assert(posts.length === before, "inactive sessions are not polled");

  const escalations: string[] = [];
  const edits: Array<Record<string, unknown>> = [];
  const dir = mkdtempSync(`${tmpdir()}/cs-`);
  writeFileSync(`${dir}/cs.json`, JSON.stringify({ messages: { m4: { status: "awaiting_approval", buyer: "b", item_id: "111", body: "refund?", draft: "We will check." }, m5: { status: "auto_replied" } } }));
  const server = createServer((req, res) => void handleTool(req, res, "tool-secret", {
    csState: `${dir}/cs.json`,
    csOutbox: `${dir}/outbox`,
    gateway: async (_m, path, body) => (path === "/v1/listing-edit" ? (edits.push(body!), { ok: true, status: 200, data: { ok: true, id: "P1" } }) : { ok: true, status: 200, data: { ok: true } }),
    escalate: async (t) => (escalations.push(t), true),
  }));
  await new Promise<void>((r) => server.listen(0, "127.0.0.1", () => r()));
  const port = (server.address() as { port: number }).port;
  const base = `http://127.0.0.1:${port}/agent-api`;
  const auth = { Authorization: "Bearer tool-secret", "Content-Type": "application/json" };
  assert((await fetch(`${base}/status`)).status === 401, "tool API requires token");
  assert((await fetch(`${base}/status`, { headers: { Authorization: "Bearer wrong" } })).status === 401, "wrong token refused");
  assert((await fetch(`${base}/status`, { headers: auth })).status === 200, "status ok");
  assert((await fetch(`${base}/listing-edit`, { method: "POST", headers: auth, body: "{}" })).status === 400, "edit needs unit+changes");
  const e = await fetch(`${base}/listing-edit`, { method: "POST", headers: auth, body: JSON.stringify({ unit: "61", changes: { price: "49.99" } }) });
  assert(e.status === 200 && edits[0].unit === "61" && edits[0].requestedBy === "Devin", "edit proposal forwarded");
  const x = await fetch(`${base}/escalate`, { method: "POST", headers: auth, body: JSON.stringify({ summary: "Buyer in Turkey asked to ship", urgency: "high" }) });
  assert(x.status === 200 && escalations[0].includes("(high)") && escalations[0].includes("Turkey"), "escalation posted");
  assert((await fetch(`${base}/nope`, { headers: auth })).status === 404, "unknown route 404");
  const pend = (await (await fetch(`${base}/cs/pending`, { headers: auth })).json()) as { pending: Array<{ messageId: string; draft: string }> };
  assert(pend.pending.length === 1 && pend.pending[0].messageId === "m4" && pend.pending[0].draft === "We will check.", "pending CS list");
  assert((await fetch(`${base}/cs/send`, { method: "POST", headers: auth, body: JSON.stringify({ messageId: "m5" }) })).status === 404, "cannot send non-pending");
  assert((await fetch(`${base}/cs/send`, { method: "POST", headers: auth, body: JSON.stringify({ messageId: "m4", approvedBy: "dev" }) })).status === 200, "send queued");
  const queued = readdirSync(`${dir}/outbox`);
  assert(queued.length === 1 && JSON.parse(readFileSync(`${dir}/outbox/${queued[0]}`, "utf8")).messageId === "m4", "outbox file written");
  server.close();
  console.log("devin-agent.selftest: ok");
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
