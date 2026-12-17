/**
 * eBay message center -> #customer-messages threads.
 *
 * buyer_cs.py (10-min timer) writes state/message-center.json: Ask-Seller exchanges grouped by item+buyer.
 * The gateway mirrors each conversation into one thread (idempotent; posted ids in state/message-center-threads.json)
 * and keeps one action card per thread for the latest buyer message:
 *   Send draft / Edit & send -> buyer-cs outbox (buyer_cs.py sends it on its next run)
 *   Escalate -> #approvals, Mark resolved -> outbox resolve job + archive thread.
 */
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { dirname } from "node:path";

type Obj = Record<string, unknown>;
type FetchLike = typeof fetch;
type Env = Record<string, string | undefined>;

export const DEFAULT_CUSTOMER_MESSAGES_CHANNEL = "1000000000000000108";

export type McMessage = { id: string; message_id: string; role: "buyer" | "seller"; body: string; created: string };
export type McConversation = { item_id: string; buyer: string; title: string; messages: McMessage[]; latest_message_id: string; updated: string };
export type CsRecord = { status?: string; category?: string; draft?: string; sent?: string; reason?: string; approved_by?: string; resolved_by?: string };
type ThreadRec = {
  threadId: string;
  posted: string[];
  cardId?: string;
  cardFor?: string;
  cardSig?: string;
  resolved?: boolean;
  /** Discord message id -> mirrored message id (q:/r:), for embeds and Discord replies. */
  discord?: Record<string, string>;
  embedded?: boolean;
  hintAt?: number;
};
type Queued = { by: string; sent: string; status: string };
type ThreadState = { channelType?: number; threads: Record<string, ThreadRec>; queued?: Record<string, Queued> };

export type McDeps = {
  botToken: string;
  env?: Env;
  fetch?: FetchLike;
  dataPath?: string;
  csStatePath?: string;
  threadsPath?: string;
  outbox?: string;
  approvalsChannel?: string;
  staffRoleIds?: string[];
  now?: () => Date;
};

export type McOutcome = { status: number; json: Obj; after?: () => Promise<void> };

const e = (deps: McDeps) => deps.env ?? process.env;
const base = (env: Env) => String(env.DISCORD_API_BASE ?? "").replace(/\/$/, "") || "https://discord.com/api/v10";

export function customerMessagesChannel(env: Env = process.env): string {
  return String(env.DISCORD_CHANNEL_CUSTOMER_MESSAGES ?? "").trim() || DEFAULT_CUSTOMER_MESSAGES_CHANNEL;
}

function paths(deps: McDeps) {
  const env = e(deps);
  return {
    data: deps.dataPath ?? (env.MESSAGE_CENTER_STATE || "state/message-center.json"),
    cs: deps.csStatePath ?? (env.BUYER_CS_STATE || "state/buyer-cs.json"),
    threads: deps.threadsPath ?? (env.MESSAGE_CENTER_THREADS || "state/message-center-threads.json"),
    outbox: deps.outbox ?? (env.BUYER_CS_OUTBOX || "state/buyer-cs-outbox"),
  };
}

function readJson<T>(path: string, fallback: T): T {
  try {
    return JSON.parse(readFileSync(path, "utf8")) as T;
  } catch {
    return fallback;
  }
}

function writeJson(path: string, value: unknown): void {
  mkdirSync(dirname(path), { recursive: true });
  const tmp = `${path}.${process.pid}.tmp`;
  writeFileSync(tmp, `${JSON.stringify(value, null, 2)}\n`, "utf8");
  renameSync(tmp, path);
}

function loadConversations(deps: McDeps): Record<string, McConversation> {
  return readJson<{ conversations?: Record<string, McConversation> }>(paths(deps).data, {}).conversations ?? {};
}

function loadCs(deps: McDeps): Record<string, CsRecord> {
  return readJson<{ messages?: Record<string, CsRecord> }>(paths(deps).cs, {}).messages ?? {};
}

function loadThreads(deps: McDeps): ThreadState {
  const s = readJson<ThreadState>(paths(deps).threads, { threads: {} });
  s.threads ??= {};
  s.queued ??= {};
  return s;
}

async function discord(deps: McDeps, method: string, path: string, body?: Obj): Promise<{ ok: boolean; status: number; data: Obj }> {
  const f = deps.fetch ?? fetch;
  const call = () =>
    f(`${base(e(deps))}${path}`, {
      method,
      headers: { Authorization: `Bot ${deps.botToken}`, "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
  let res = await call();
  for (let i = 0; res.status === 429 && i < 3; i += 1) {
    const wait = Number((await res.clone().json().catch(() => ({}))).retry_after ?? 1);
    await new Promise((r) => setTimeout(r, Math.min(10, Math.max(0.2, wait)) * 1000));
    res = await call();
  }
  const text = await res.text().catch(() => "");
  let data: Obj = {};
  try {
    data = text ? (JSON.parse(text) as Obj) : {};
  } catch {
    data = { raw: text.slice(0, 200) };
  }
  return { ok: res.ok, status: res.status, data };
}

const clip = (s: string, n: number) => (s.length > n ? `${s.slice(0, n - 1)}…` : s);
const quote = (s: string) => clip(s.trim() || "(empty)", 1700).split("\n").map((l) => `> ${l}`).join("\n");
const itemUrl = (id: string) => (id ? `https://www.ebay.com/itm/${id}` : "");

export function threadName(c: McConversation): string {
  return clip(`${c.buyer} · ${c.title || c.item_id || "eBay message"}`, 95);
}

/** Plain-text form used before embeds; kept to find and upgrade old mirrored messages. */
export function messageLine(m: McMessage): string {
  const who = m.role === "buyer" ? "**Buyer**" : "**S-Mart**";
  const when = m.created ? ` · ${m.created.slice(0, 16).replace("T", " ")} UTC` : "";
  return `${who}${when}\n${quote(m.body)}`;
}

export const BUYER_COLOR = 0x3498db;
export const SELLER_COLOR = 0x2ecc71;
const CARD_COLORS: Record<string, number> = { awaiting_approval: 0xf1c40f, pending_devin: 0x95a5a6, resolved: 0x7f8c8d };

export function messagePayload(m: McMessage, buyer: string): Obj {
  const ts = Date.parse(m.created);
  return {
    content: "",
    embeds: [
      {
        author: { name: m.role === "buyer" ? `Buyer · ${buyer}` : "S-Mart (sent on eBay)" },
        description: clip(m.body.trim() || "(empty)", 3900),
        color: m.role === "buyer" ? BUYER_COLOR : SELLER_COLOR,
        ...(Number.isFinite(ts) ? { timestamp: new Date(ts).toISOString() } : {}),
      },
    ],
    allowed_mentions: { parse: [] },
  };
}

const STATUS_TEXT: Record<string, string> = {
  new: "New",
  pending_devin: "Drafting a reply…",
  awaiting_approval: "Waiting for staff",
  auto_replied: "Answered automatically",
  sent_by_staff: "Sent by staff",
  resolved: "Resolved",
};

export function cardContent(c: McConversation, rec: CsRecord | undefined, queuedBy?: string): string {
  const lines = [`**eBay conversation** with **${c.buyer}**${c.item_id ? ` · [item ${c.item_id}](<${itemUrl(c.item_id)}>)` : ""}`];
  const status = queuedBy ? `Queued by ${queuedBy}; sends to eBay within about 10 minutes` : STATUS_TEXT[rec?.status ?? ""] ?? (rec?.status || "No CS record (reply from here if needed)");
  lines.push(`Status: **${status}**${rec?.category ? ` · ${rec.category.replace(/_/g, " ")}` : ""}`);
  if (rec?.reason && rec.status === "awaiting_approval") lines.push(`Why: ${clip(String(rec.reason), 200)}`);
  if (rec?.sent) lines.push(`Sent:\n${quote(rec.sent)}`);
  else if (rec?.draft) lines.push(`Draft reply:\n${quote(rec.draft)}`);
  return clip(lines.join("\n"), 1950);
}

export function cardPayload(c: McConversation, rec: CsRecord | undefined, queuedBy?: string, extra = ""): Obj {
  const color = queuedBy ? 0x5865f2 : CARD_COLORS[rec?.status ?? ""] ?? (["auto_replied", "sent_by_staff"].includes(rec?.status ?? "") ? SELLER_COLOR : 0xe67e22);
  return {
    content: "",
    embeds: [
      {
        author: { name: "Reply controls" },
        description: clip(`${cardContent(c, rec, queuedBy)}${extra}`, 3900),
        color,
        footer: { text: "Reply here: use Discord's Reply on a buyer message, or the Reply button." },
      },
    ],
    components: cardComponents(c.latest_message_id, rec, Boolean(queuedBy)),
    allowed_mentions: { parse: [] },
  };
}

export function cardComponents(mid: string, rec: CsRecord | undefined, queued: boolean): Obj[] {
  const done = ["auto_replied", "sent_by_staff", "resolved"].includes(rec?.status ?? "");
  const btn = (id: string, label: string, style: number, disabled = false): Obj => ({ type: 2, style, custom_id: `msgc:${id}:${mid}`, label, disabled });
  return [
    {
      type: 1,
      components: [
        btn("send", "Send draft", 3, queued || done || !rec?.draft),
        btn("edit", "Reply", 1, queued),
        btn("esc", "Escalate to #approvals", 2),
        btn("done", "Mark resolved", 2, rec?.status === "resolved"),
      ],
    },
  ];
}

/** Threads mirrored before embeds: restyle the old plain-text messages in place and learn their Discord ids. */
async function upgradeThread(deps: McDeps, t: ThreadRec, c: McConversation): Promise<void> {
  const r = await discord(deps, "GET", `/channels/${t.threadId}/messages?limit=100`);
  if (!r.ok) return;
  const list = (Array.isArray(r.data) ? r.data : Object.values(r.data)) as Obj[];
  const byText = new Map(c.messages.map((m) => [clip(messageLine(m), 1950), m]));
  for (const dm of list) {
    const m = byText.get(String(dm.content ?? ""));
    if (!m || !dm.id) continue;
    const id = String(dm.id);
    const u = await discord(deps, "PATCH", `/channels/${t.threadId}/messages/${id}`, messagePayload(m, c.buyer));
    if (u.ok) t.discord![id] = m.id;
  }
}

async function ensureThread(deps: McDeps, st: ThreadState, key: string, c: McConversation): Promise<ThreadRec | null> {
  const existing = st.threads[key];
  if (existing) return existing;
  const ch = customerMessagesChannel(e(deps));
  if (st.channelType === undefined) {
    const info = await discord(deps, "GET", `/channels/${ch}`);
    if (!info.ok) throw new Error(`customer-messages channel ${ch}: HTTP ${info.status}`);
    st.channelType = Number(info.data.type ?? 0);
  }
  const header = `**${c.buyer}** · ${c.title || "eBay message"}${c.item_id ? `\n<${itemUrl(c.item_id)}>` : ""}`;
  let threadId = "";
  if (st.channelType === 15) {
    const r = await discord(deps, "POST", `/channels/${ch}/threads`, { name: threadName(c), auto_archive_duration: 10080, message: { content: header, allowed_mentions: { parse: [] } } });
    if (!r.ok) throw new Error(`create forum post: HTTP ${r.status}`);
    threadId = String(r.data.id ?? "");
  } else {
    const starter = await discord(deps, "POST", `/channels/${ch}/messages`, { content: header, allowed_mentions: { parse: [] } });
    if (!starter.ok) throw new Error(`post starter: HTTP ${starter.status}`);
    const r = await discord(deps, "POST", `/channels/${ch}/messages/${String(starter.data.id)}/threads`, { name: threadName(c), auto_archive_duration: 10080 });
    if (!r.ok) throw new Error(`create thread: HTTP ${r.status}`);
    threadId = String(r.data.id ?? "");
  }
  if (!threadId) return null;
  const rec: ThreadRec = { threadId, posted: [] };
  st.threads[key] = rec;
  return rec;
}

/** One pass: create missing threads, mirror new messages, refresh action cards. Returns counts. */
export async function syncMessageCenter(deps: McDeps): Promise<{ threads: number; posted: number; cards: number; errors: string[] }> {
  const p = paths(deps);
  const convs = loadConversations(deps);
  const cs = loadCs(deps);
  const st = loadThreads(deps);
  const out = { threads: 0, posted: 0, cards: 0, errors: [] as string[] };
  const order = Object.entries(convs).sort((a, b) => (a[1].updated || "").localeCompare(b[1].updated || ""));
  for (const [key, c] of order) {
    try {
      const had = Boolean(st.threads[key]);
      const t = await ensureThread(deps, st, key, c);
      if (!t) continue;
      if (!had) out.threads += 1;
      t.discord ??= {};
      if (!t.embedded) {
        if (had) await upgradeThread(deps, t, c);
        t.embedded = true;
        t.cardSig = undefined;
      }
      let reopened = false;
      for (const m of c.messages) {
        if (t.posted.includes(m.id)) continue;
        const r = await discord(deps, "POST", `/channels/${t.threadId}/messages`, messagePayload(m, c.buyer));
        if (!r.ok) throw new Error(`post message ${m.id}: HTTP ${r.status}`);
        t.posted.push(m.id);
        t.discord[String(r.data.id ?? "")] = m.id;
        out.posted += 1;
        if (m.role === "buyer") reopened = true;
        writeJson(p.threads, st);
      }
      if (reopened && t.resolved) t.resolved = false;
      const mid = c.latest_message_id;
      if (!mid) continue;
      const rec = cs[mid];
      const queued = st.queued?.[mid];
      // Queued job is done once buyer_cs.py records a new sent text or status.
      if (queued && rec && (String(rec.sent ?? "") !== queued.sent || String(rec.status ?? "") !== queued.status)) delete st.queued![mid];
      const q = st.queued?.[mid]?.by;
      const sig = JSON.stringify([mid, rec?.status, rec?.draft, rec?.sent, rec?.category, q ?? ""]);
      if (t.cardSig === sig) continue;
      const payload = cardPayload(c, rec, q);
      if (t.cardId && t.cardFor === mid) {
        const r = await discord(deps, "PATCH", `/channels/${t.threadId}/messages/${t.cardId}`, payload);
        if (!r.ok && r.status !== 404) throw new Error(`update card: HTTP ${r.status}`);
        if (r.ok) {
          t.cardSig = sig;
          out.cards += 1;
          writeJson(p.threads, st);
          continue;
        }
      }
      if (t.cardId && t.cardFor !== mid) {
        // Older card: leave it as history, without buttons.
        await discord(deps, "PATCH", `/channels/${t.threadId}/messages/${t.cardId}`, { components: [] }).catch(() => undefined);
      }
      const r = await discord(deps, "POST", `/channels/${t.threadId}/messages`, payload);
      if (!r.ok) throw new Error(`post card: HTTP ${r.status}`);
      Object.assign(t, { cardId: String(r.data.id ?? ""), cardFor: mid, cardSig: sig });
      out.cards += 1;
      writeJson(p.threads, st);
    } catch (err) {
      out.errors.push(`${key}: ${err instanceof Error ? err.message.slice(0, 160) : String(err)}`);
    }
  }
  writeJson(p.threads, st);
  return out;
}

export function isMessageCenterCustomId(customId: string): boolean {
  return /^msgc:(send|edit|esc|done|editsubmit):\d+$/.test(customId);
}

function findConversation(convs: Record<string, McConversation>, mid: string): [string, McConversation] | null {
  for (const [key, c] of Object.entries(convs)) if (c.messages.some((m) => m.message_id === mid)) return [key, c];
  return null;
}

function queueOutbox(deps: McDeps, job: Obj): void {
  const dir = paths(deps).outbox;
  mkdirSync(dir, { recursive: true });
  const file = `${dir}/${Date.now()}-${randomUUID()}.json`;
  writeFileSync(`${file}.tmp`, JSON.stringify({ ...job, source: "thread" }));
  renameSync(`${file}.tmp`, file);
}

const eph = (content: string): McOutcome => ({ status: 200, json: { type: 4, data: { content, flags: 64 } } });

function userTag(body: Obj): string {
  const member = body.member as { user?: { username?: string; global_name?: string } } | undefined;
  const user = member?.user ?? (body.user as { username?: string; global_name?: string } | undefined);
  return String(user?.global_name || user?.username || "staff").slice(0, 80);
}

function modalValue(body: Obj): string {
  const rows = ((body.data as Obj | undefined)?.components as Obj[] | undefined) ?? [];
  for (const row of rows) for (const comp of (row.components as Obj[] | undefined) ?? []) if (comp.custom_id === "reply") return String(comp.value ?? "");
  return "";
}

export async function handleMessageCenterInteraction(body: Obj, deps: McDeps): Promise<McOutcome> {
  const customId = String((body.data as Obj | undefined)?.custom_id ?? "");
  const m = /^msgc:(send|edit|esc|done|editsubmit):(\d+)$/.exec(customId);
  if (!m) return eph("Unknown message-center action.");
  const [, action, mid] = m;
  const roles = ((body.member as { roles?: string[] } | undefined)?.roles ?? []) as string[];
  const need = deps.staffRoleIds ?? [];
  if (need.length && !roles.some((r) => need.includes(r))) return eph("eBay message actions are staff-only.");
  const convs = loadConversations(deps);
  const found = findConversation(convs, mid);
  if (!found) return eph("This conversation is no longer in the message center data. Try again after the next sync (about 10 minutes).");
  const [key, c] = found;
  const cs = loadCs(deps);
  const rec = cs[mid];
  const st = loadThreads(deps);
  const who = userTag(body);
  const t = st.threads[key];
  const refresh = (q?: string): McOutcome => ({
    status: 200,
    json: { type: 7, data: cardPayload(c, rec, q) },
  });
  const markQueued = () => {
    st.queued![mid] = { by: who, sent: String(rec?.sent ?? ""), status: String(rec?.status ?? "") };
    if (t) t.cardSig = undefined;
    writeJson(paths(deps).threads, st);
  };
  if (action === "send") {
    if (!rec?.draft) return eph("There is no draft for this message. Use **Edit & send** to write the reply.");
    if (["auto_replied", "sent_by_staff"].includes(rec.status ?? "")) return eph("A reply was already sent. Use **Send follow-up** to send another message.");
    queueOutbox(deps, { messageId: mid, approvedBy: who, buyer: c.buyer, itemId: c.item_id });
    markQueued();
    return refresh(who);
  }
  if (action === "edit") {
    return {
      status: 200,
      json: {
        type: 9,
        data: {
          custom_id: `msgc:editsubmit:${mid}`,
          title: clip(`Reply to ${c.buyer}`, 45),
          components: [
            {
              type: 1,
              components: [
                {
                  type: 4,
                  custom_id: "reply",
                  label: "Message to the buyer (sent on eBay)",
                  style: 2,
                  max_length: 2000,
                  required: true,
                  value: clip(String(rec?.sent ? "" : rec?.draft ?? ""), 2000) || undefined,
                },
              ],
            },
          ],
        },
      },
    };
  }
  if (action === "editsubmit") {
    const text = modalValue(body).trim().slice(0, 2000);
    if (!text) return eph("Empty reply; nothing was sent.");
    queueOutbox(deps, { messageId: mid, body: text, approvedBy: who, buyer: c.buyer, itemId: c.item_id });
    markQueued();
    return { status: 200, json: { type: 7, data: cardPayload(c, rec, who, `\nYour reply:\n${quote(text)}`) } };
  }
  if (action === "esc") {
    const link = t ? `<#${t.threadId}>` : "";
    const text = [`**eBay message escalated** by ${who} ${link}`, `Buyer: ${c.buyer} · item ${c.item_id} ${c.title ? `(${clip(c.title, 80)})` : ""}`, quote(c.messages.filter((x) => x.role === "buyer").slice(-1)[0]?.body ?? "")].join("\n");
    return {
      ...eph("Posted to #approvals."),
      after: async () => {
        if (deps.approvalsChannel) await discord(deps, "POST", `/channels/${deps.approvalsChannel}/messages`, { content: clip(text, 1950), allowed_mentions: { parse: [] } });
      },
    };
  }
  // done
  queueOutbox(deps, { action: "resolve", messageId: mid, approvedBy: who, buyer: c.buyer, itemId: c.item_id });
  if (t) {
    t.resolved = true;
    t.cardSig = undefined;
  }
  writeJson(paths(deps).threads, st);
  const resolved: CsRecord = { ...(rec ?? {}), status: "resolved" };
  return {
    status: 200,
    json: { type: 7, data: cardPayload(c, resolved, undefined, `\nResolved by ${who}.`) },
    after: async () => {
      if (t) await discord(deps, "PATCH", `/channels/${t.threadId}`, { archived: true });
    },
  };
}

export function messageCenterEnabled(env: Env = process.env): boolean {
  return String(env.MESSAGE_CENTER_ENABLED ?? "1").trim() !== "0" && existsSync(String(env.MESSAGE_CENTER_STATE || "state/message-center.json"));
}

export type McInboundMessage = {
  id: string;
  content?: string;
  channel_id: string;
  author?: { id: string; username?: string; global_name?: string; bot?: boolean };
  member?: { roles?: string[] };
  mentions?: Array<{ id: string }>;
  message_reference?: { message_id?: string };
};

/**
 * Staff message inside a #customer-messages thread. A Discord Reply to a mirrored message (or the card) is queued
 * as the eBay reply to that buyer; a plain message gets a one-off hint. Returns true when handled.
 */
export async function handleMessageCenterMessage(msg: McInboundMessage, deps: McDeps & { botUserId?: string }): Promise<boolean> {
  if (msg.author?.bot) return false;
  const st = loadThreads(deps);
  const entry = Object.entries(st.threads).find(([, t]) => t.threadId === msg.channel_id);
  if (!entry) return false;
  const [key, t] = entry;
  const mentionedBot = Boolean(deps.botUserId && msg.mentions?.some((m) => m.id === deps.botUserId));
  const ref = msg.message_reference?.message_id ?? "";
  const target = ref ? (ref === t.cardId ? "card" : t.discord?.[ref]) : undefined;
  const c = loadConversations(deps)[key];
  if (!target || !c) {
    if (mentionedBot) return false;
    const now = (deps.now ?? (() => new Date()))().getTime();
    if (!t.hintAt || now - t.hintAt > 3_600_000) {
      t.hintAt = now;
      writeJson(paths(deps).threads, st);
      await discord(deps, "POST", `/channels/${msg.channel_id}/messages`, {
        content: "This was not sent to the buyer. To reply on eBay, use Discord's **Reply** on a buyer message, or press **Reply** on the card.",
        message_reference: { message_id: msg.id },
        allowed_mentions: { parse: [] },
      });
    }
    return true;
  }
  const react = (emoji: string) => discord(deps, "PUT", `/channels/${msg.channel_id}/messages/${msg.id}/reactions/${encodeURIComponent(emoji)}/@me`);
  const need = deps.staffRoleIds ?? [];
  if (need.length && !(msg.member?.roles ?? []).some((r) => need.includes(r))) {
    await react("🚫");
    return true;
  }
  const replied = target === "card" ? undefined : c.messages.find((m) => m.id === target);
  const mid = replied?.role === "buyer" ? replied.message_id : c.latest_message_id;
  const text = String(msg.content ?? "").trim().slice(0, 2000);
  if (!mid || !text) return true;
  const who = String(msg.author?.global_name || msg.author?.username || "staff").slice(0, 80);
  const rec = loadCs(deps)[mid];
  queueOutbox(deps, { messageId: mid, body: text, approvedBy: who, buyer: c.buyer, itemId: c.item_id });
  st.queued![mid] = { by: who, sent: String(rec?.sent ?? ""), status: String(rec?.status ?? "") };
  t.cardSig = undefined;
  writeJson(paths(deps).threads, st);
  await react("📨");
  return true;
}
