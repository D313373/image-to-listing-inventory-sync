/**
 * Offline self-test for the #intake gateway: fake Discord, worker, spool and draft gate.
 * Run: npx --yes tsx gateway/intake-gateway.selftest.ts
 */
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { WorkerError, type BoardResponse, type EditResponse, type SpooledFile, type UploadRequest, type UploadResponse, type WorkerAction, type WorkerApi } from "./intake-client";
import {
  IntakeGateway,
  type DiscordApi,
  type DiscordAttachment,
  type DiscordMessage,
  type DraftGate,
  type DraftPost,
  type FileStore,
  type IntakeConfig,
} from "./intake-gateway";
import { buttonId, LOCKED_REPLY, modalId, photoId, type IntakeRow } from "./intake-ui";

function assert(cond: unknown, msg: string): asserts cond {
  if (!cond) throw new Error(msg);
}
const len = (a: readonly unknown[]): number => a.length;

type Call = { op: string; args: any[] };

class FakeDiscord implements DiscordApi {
  calls: Call[] = [];
  n = 1000;
  messages = new Map<string, { channel: string; body: Record<string, any>; pinned?: boolean }>();
  failPost = false;
  private rec(op: string, ...args: any[]) {
    this.calls.push({ op, args });
  }
  of(op: string): Call[] {
    return this.calls.filter((c) => c.op === op);
  }
  posts(channel: string): Array<Record<string, any>> {
    return this.of("postMessage")
      .filter((c) => c.args[0] === channel)
      .map((c) => c.args[1]);
  }
  async postMessage(channelId: string, body: Record<string, unknown>) {
    this.rec("postMessage", channelId, body);
    if (this.failPost) throw new Error("discord 500");
    const id = `m${++this.n}`;
    this.messages.set(id, { channel: channelId, body });
    return { id };
  }
  async editMessage(channelId: string, messageId: string, body: Record<string, unknown>) {
    this.rec("editMessage", channelId, messageId, body);
    const m = this.messages.get(messageId);
    if (m) m.body = { ...m.body, ...body };
  }
  async startThreadFromMessage(channelId: string, messageId: string, name: string) {
    this.rec("startThreadFromMessage", channelId, messageId, name);
    return { id: `T${++this.n}` };
  }
  async createThread(channelId: string, name: string) {
    this.rec("createThread", channelId, name);
    return { id: `T${++this.n}` };
  }
  async archiveThread(threadId: string) {
    this.rec("archiveThread", threadId);
  }
  async pin(channelId: string, messageId: string) {
    this.rec("pin", channelId, messageId);
    const m = this.messages.get(messageId);
    if (m) m.pinned = true;
  }
  async listPins(channelId: string) {
    this.rec("listPins", channelId);
    return [...this.messages.entries()]
      .filter(([, m]) => m.pinned && m.channel === channelId)
      .map(([id, m]) => ({ id, author: { id: "BOT" }, embeds: m.body.embeds }));
  }
  async editOriginal(appId: string, token: string, body: Record<string, unknown>) {
    this.rec("editOriginal", appId, token, body);
  }
  async followup(appId: string, token: string, body: Record<string, unknown>) {
    this.rec("followup", appId, token, body);
  }
}

class FakeWorker implements WorkerApi {
  rows: IntakeRow[] = [];
  uploads: UploadRequest[] = [];
  threadMessages: Array<Parameters<WorkerApi["threadMessage"]>[0]> = [];
  actions: WorkerAction[] = [];
  binds: Array<{ unitId: string; update: Record<string, unknown> }> = [];
  uploadResponse: UploadResponse = { ok: true, units: [], understood: "" };
  threadReply: EditResponse = { ok: true, reply: "Set `qty_on_hand`=3\nRe-ran: overrides\nState: **drafted**" };
  actionReply: EditResponse = { ok: true, reply: "Re-ran: read" };
  down = false;
  async upload(req: UploadRequest) {
    if (this.down) throw new WorkerError("intake worker unreachable: ECONNREFUSED", 0);
    this.uploads.push(req);
    return this.uploadResponse;
  }
  async threadMessage(req: Parameters<WorkerApi["threadMessage"]>[0]) {
    if (this.down) throw new WorkerError("intake worker unreachable: ECONNREFUSED", 0);
    this.threadMessages.push(req);
    return this.threadReply;
  }
  async action(req: WorkerAction) {
    this.actions.push(req);
    return this.actionReply;
  }
  bindError = "";
  bindCalls = 0;
  async bind(unitId: string, update: Record<string, unknown>) {
    this.bindCalls++;
    if (this.bindError) throw new WorkerError(this.bindError, 500);
    this.binds.push({ unitId, update });
    const r = this.rows.find((x) => x.unit_id === unitId);
    if (r) Object.assign(r, update);
    return { ok: true };
  }
  async board(): Promise<BoardResponse> {
    if (this.down) throw new WorkerError("down", 0);
    const units = JSON.parse(JSON.stringify(this.rows)) as IntakeRow[];
    return { ok: true, units, counts: {}, total: units.length };
  }
}

class FakeFiles implements FileStore {
  saved: string[] = [];
  failFor = new Set<string>();
  async save(key: string, index: number, att: DiscordAttachment): Promise<SpooledFile | { error: string }> {
    if (this.failFor.has(att.filename)) return { error: "download failed (404)" };
    const path = `/spool/${key}/${index + 1}-${att.filename}`;
    this.saved.push(path);
    return { filename: att.filename, content_type: att.content_type ?? "image/jpeg", size: att.size ?? 1, path };
  }
}

class FakeDrafts implements DraftGate {
  posts: string[] = [];
  superseded: string[] = [];
  pending = new Set<string>();
  approved = new Set<string>();
  fail = false;
  async post(row: IntakeRow): Promise<DraftPost> {
    if (this.fail) return { ok: false, error: "listings channel unset" };
    this.posts.push(row.unit_id);
    this.pending.add(row.unit_id);
    return { ok: true, messageId: `D${this.posts.length}`, channelId: "LISTINGS" };
  }
  async supersede(row: IntakeRow) {
    this.superseded.push(row.unit_id);
    this.pending.delete(row.unit_id);
  }
  isPending(unitId: string) {
    return this.pending.has(unitId);
  }
  isApproved(unitId: string) {
    return this.approved.has(unitId);
  }
}

function row(over: Partial<IntakeRow> = {}): IntakeRow {
  return {
    unit_id: "U1",
    label: "item-1",
    state: "drafted",
    title: "Crucial 16GB",
    list_price: "55.00",
    qty_on_hand: 1,
    missing: [],
    problems: [],
    photos: ["https://api.test/1.jpg"],
    overrides: [],
    thread_id: "TH1",
    card_message_id: "CARD1",
    problem_ack_seq: 0,
    ...over,
  };
}

const att = (name: string): DiscordAttachment => ({
  id: name,
  filename: name,
  content_type: "image/jpeg",
  size: 100,
  url: `https://cdn.discordapp.com/${name}`,
});

function msg(over: Partial<DiscordMessage> = {}): DiscordMessage {
  return {
    id: "M1",
    channel_id: "CH",
    guild_id: "G",
    content: "",
    attachments: [],
    author: { id: "U-staff", username: "staff" },
    member: { roles: ["STAFF"] },
    ...over,
  };
}

function setup(opts: { listEnabled?: boolean; boardStateFile?: string; onApproveReject?: IntakeConfig["onApproveReject"] } = {}) {
  const d = new FakeDiscord();
  const w = new FakeWorker();
  const f = new FakeFiles();
  const g = new FakeDrafts();
  const logs: string[] = [];
  const gw = new IntakeGateway(d, w, f, g, {
    intakeChannelId: "CH",
    appId: "APP",
    staffRoleIds: ["STAFF"],
    listEnabled: () => opts.listEnabled ?? false,
    boardStateFile: opts.boardStateFile,
    onApproveReject: opts.onApproveReject,
    log: (m) => logs.push(m),
  });
  gw.botUserId = "BOT";
  return { d, w, f, g, gw, logs };
}

const interaction = (type: number, data: Record<string, unknown>, extra: Record<string, unknown> = {}) => ({
  type,
  data,
  channel_id: "TH1",
  token: "tok",
  member: { roles: ["STAFF"], user: { id: "U-staff" } },
  ...extra,
});

async function main() {
  // ---- upload: one item -> upload thread is the unit thread -------------------------
  {
    const { d, w, f, gw } = setup();
    w.uploadResponse = {
      ok: true,
      units: [{ unit_id: "ITEM_DISC_A_1", label: "item-1", state: "received" }],
      understood: "**Understood: 1 item from 1 photo** (one item)\n1. **item** → {{thread:ITEM_DISC_A_1}}",
    };
    const consumed = await gw.onMessage(msg({ content: "Crucial qty:3", attachments: [att("a.jpg")] }));
    assert(consumed, "intake message consumed (not forwarded to the agent)");
    assert(w.uploads.length === 1 && w.uploads[0].message_id === "M1", "worker got the upload");
    assert(w.uploads[0].content === "Crucial qty:3", "content passed verbatim");
    assert(w.uploads[0].attachments[0].path === "/spool/M1/1-a.jpg", "attachment spooled and path sent");
    assert(w.uploads[0].author.id === "U-staff", "author passed");
    assert(f.saved.length === 1, "one file saved");
    assert(d.of("startThreadFromMessage").length === 1, "one upload thread");
    assert(d.of("createThread").length === 0, "no separate unit thread for a single item");
    const thread = d.of("startThreadFromMessage")[0].args;
    const tid = `T${1001}`;
    assert(thread[0] === "CH" && thread[1] === "M1", "thread started from the upload message");
    const posts = d.posts(tid);
    assert(posts.length === 2, `card + understood in the thread (got ${posts.length})`);
    assert(Array.isArray(posts[0].components) && posts[0].components.length === 2, "card has buttons");
    assert(String(posts[1].content).includes(`<#${tid}>`), "understood links the unit thread");
    assert(w.binds.some((b) => b.unitId === "ITEM_DISC_A_1" && b.update.thread_id === tid && b.update.card_message_id), "thread + card bound in the units API");
  }

  // ---- upload: three items -> separate threads, links in the upload thread -----------
  {
    const { d, w, gw } = setup();
    w.uploadResponse = {
      ok: true,
      units: [
        { unit_id: "A", label: "item-1", state: "received" },
        { unit_id: "B", label: "lot-2", state: "received" },
        { unit_id: "C", label: "item-3", state: "received", error: "could not create unit: boom" },
      ],
      understood: "**Understood**\n{{thread:A}}\n{{thread:B}}",
    };
    await gw.onMessage(msg({ attachments: [att("a.jpg"), att("b.jpg")] }));
    assert(d.of("createThread").length === 2, "unit threads for A and B only");
    const upThread = `T${1001}`;
    const text = String(d.posts(upThread)[0].content);
    assert(/<#T\d+>/.test(text), "links filled");
    assert(text.includes("Item item-3: could not create unit: boom"), "per-unit errors are shown");
    // a message in the upload thread points people to the unit threads
    const consumed = await gw.onMessage(msg({ id: "M2", channel_id: upThread, content: "qty:3" }));
    assert(consumed, "upload thread messages are consumed");
    const hint = d.posts(upThread).at(-1)!;
    assert(String(hint.content).includes("own thread"), "upload thread hint");
  }

  // ---- gatekeeping -----------------------------------------------------------------------
  {
    const { d, w, gw } = setup();
    assert(!(await gw.onMessage(msg({ channel_id: "OTHER", content: "hi" }))), "other channels are not consumed");
    assert(await gw.onMessage(msg({ author: { id: "BOT", bot: true }, content: "x" })), "bot messages in #intake are consumed and ignored");
    assert(w.uploads.length === 0, "bots never trigger intake");
    await gw.onMessage(msg({ member: { roles: ["RANDOM"] }, attachments: [att("a.jpg")] }));
    assert(w.uploads.length === 0, "non-staff cannot upload");
    assert(String(d.posts("CH")[0].content).includes("staff-only"), "non-staff told why");
    await gw.onMessage(msg({ content: "", attachments: [] }));
    assert(w.uploads.length === 0, "empty message ignored");
  }

  // ---- worker down -----------------------------------------------------------------------
  {
    const { d, w, gw } = setup();
    w.down = true;
    await gw.onMessage(msg({ attachments: [att("a.jpg")] }));
    assert(d.of("createThread").length + d.of("startThreadFromMessage").length === 0, "nothing created when the worker is down");
    assert(String(d.posts("CH")[0].content).includes("unavailable"), "user is told");
  }

  // ---- attachment problems are visible ------------------------------------------------------
  {
    const { d, w, f, gw } = setup();
    f.failFor.add("bad.jpg");
    w.uploadResponse = { ok: true, units: [{ unit_id: "A", label: "item-1", state: "received" }], understood: "ok {{thread:A}}" };
    await gw.onMessage(msg({ attachments: [att("a.jpg"), att("bad.jpg"), { ...att("doc.pdf"), content_type: "application/pdf" }] }));
    const text = d.posts("T1001").map((p) => String(p.content)).join("\n");
    assert(text.includes("bad.jpg: download failed"), "failed download reported");
    assert(text.includes("doc.pdf: not an image"), "non-image reported");
    assert(w.uploads[0].attachments.length === 1, "only good images forwarded");
  }

  // ---- thread replies --------------------------------------------------------------------------
  {
    const { d, w, gw } = setup();
    w.rows = [row()];
    await gw.tick();
    d.calls.length = 0;
    const consumed = await gw.onMessage(msg({ id: "M5", channel_id: "TH1", content: "qty:3" }));
    assert(consumed, "unit thread messages are consumed");
    assert(w.threadMessages[0].unit_id === "U1" && w.threadMessages[0].content === "qty:3", "field edit goes to the worker");
    assert(w.threadMessages[0].by === "U-staff", "editor recorded");
    const reply = d.posts("TH1")[0];
    assert(String(reply.content).includes("Re-ran: overrides"), "reply says what re-ran");
    assert(reply.message_reference?.message_id === "M5", "reply threads to the message");

    // photos without a mode -> choice prompt, nothing applied yet
    w.threadReply = { ok: true, needs: "choice", files: 1, reply: "Got 1 photo(s). Add them, replace existing ones, or retake all?" };
    await gw.onMessage(msg({ id: "M6", channel_id: "TH1", content: "qty:9", attachments: [att("n.jpg")] }));
    const prompt = d.posts("TH1").at(-1)!;
    const labels = prompt.components[0].components.map((b: any) => b.label);
    assert(labels.join() === "Add to existing,Replace (by position),Retake all", "choice buttons");
    assert(prompt.components[0].components[1].custom_id === photoId("replace", "U1", "M6"), "choice id carries the message key");

    // another user cannot answer
    w.threadReply = { ok: true, reply: "Re-ran: media, images\nState: **drafted**" };
    const wrong = await gw.handleInteraction(interaction(3, { custom_id: photoId("replace", "U1", "M6") }, { member: { roles: ["STAFF"], user: { id: "SOMEONE-ELSE" } } }));
    await wrong.after?.();
    assert(len(w.threadMessages) === 2, "other users cannot choose for someone else's photos");
    assert(d.of("followup").length === 1, "told so");

    // original author chooses replace
    const ok = await gw.handleInteraction(
      interaction(3, { custom_id: photoId("replace", "U1", "M6") }, { message: { id: "PROMPT1" } })
    );
    assert((ok.json as any).type === 6, "deferred update");
    await ok.after?.();
    const last = w.threadMessages.at(-1)!;
    assert(last.mode === "replace" && last.content === "qty:9" && last.attachments.length === 1, "choice applied with the original text and files");
    assert(d.of("editMessage").some((c) => c.args[1] === "PROMPT1" && c.args[2].components.length === 0), "prompt buttons removed");
    // choosing twice does nothing
    const again = await gw.handleInteraction(interaction(3, { custom_id: photoId("add", "U1", "M6") }));
    await again.after?.();
    assert(len(w.threadMessages) === 3, "a choice can only be used once");
    assert(len(d.of("followup")) === 2, "expired choice reported");
  }

  // ---- buttons + modals ------------------------------------------------------------------------
  {
    const { d, w, gw } = setup();
    w.rows = [row(), row({ unit_id: "U2", label: "item-2", thread_id: "TH2", card_message_id: "CARD2", upload_message_id: "m9" })];
    w.rows[0].upload_message_id = "m9";
    await gw.tick();
    d.calls.length = 0;

    const rerun = await gw.handleInteraction(interaction(3, { custom_id: buttonId("rerun", "U1") }));
    assert((rerun.json as any).type === 6, "rerun defers");
    await rerun.after?.();
    assert(w.actions.at(-1)!.action === "rerun_read" && w.actions.at(-1)!.unit_id === "U1" && w.actions.at(-1)!.by === "U-staff", "rerun action");
    assert(d.posts("TH1").some((p) => String(p.content).includes("Re-ran: read")), "result posted in the thread");

    for (const a of ["skip", "restore"] as const) {
      const r = await gw.handleInteraction(interaction(3, { custom_id: buttonId(a, "U1") }));
      await r.after?.();
      assert(w.actions.at(-1)!.action === a, `${a} action`);
    }

    for (const a of ["override", "remove", "split", "merge"] as const) {
      const r = await gw.handleInteraction(interaction(3, { custom_id: buttonId(a, "U1") }));
      assert((r.json as any).type === 9 && (r.json as any).data.custom_id === modalId(a, "U1"), `${a} opens a modal`);
    }

    const modal = (action: "override" | "remove" | "split" | "merge", value: string) =>
      gw.handleInteraction(interaction(5, { custom_id: modalId(action, "U1"), components: [{ components: [{ custom_id: "v", value }] }] }));

    let r = await modal("override", "price:$440\nqty:3");
    assert((r.json as any).type === 5 && (r.json as any).data.flags === 64, "modal submit defers ephemeral");
    await r.after?.();
    const ov = w.actions.at(-1)!;
    assert(ov.action === "override" && ov.text === "price:$440\nqty:3", "override text goes through the same grammar worker-side");
    assert(d.of("editOriginal").length === 1, "ephemeral ack edited");

    r = await modal("remove", "2");
    await r.after?.();
    assert(w.actions.at(-1)!.action === "remove_photos" && w.actions.at(-1)!.positions === "2", "remove photo");
    r = await modal("remove", "no idea");
    await r.after?.();
    assert(String(d.of("editOriginal").at(-1)!.args[2].content).includes("No photo numbers"), "bad positions rejected");
    const nActions = w.actions.length;
    r = await modal("split", "3, 4");
    await r.after?.();
    assert(len(w.actions) === nActions + 1 && w.actions.at(-1)!.action === "split" && w.actions.at(-1)!.positions === "3,4", "split");

    r = await modal("merge", "<#TH2>");
    await r.after?.();
    const mg = w.actions.at(-1)!;
    assert(mg.action === "merge" && mg.other === "U2" && mg.unit_id === "U1", "merge resolves a thread link");
    r = await modal("merge", "item-2");
    await r.after?.();
    assert(w.actions.at(-1)!.other === "U2", "merge resolves a label");
    const before = w.actions.length;
    r = await modal("merge", "nonsense");
    await r.after?.();
    assert(len(w.actions) === before, "unknown merge target does nothing");
    assert(String(d.of("editOriginal").at(-1)!.args[2].content).includes("Could not find"), "and says so");
    r = await modal("merge", "U1");
    await r.after?.();
    assert(len(w.actions) === before, "cannot merge into itself");

    // retake: next images in the thread become a retake
    const rt = await gw.handleInteraction(interaction(3, { custom_id: buttonId("retake", "U1") }));
    assert((rt.json as any).type === 4 && (rt.json as any).data.flags === 64, "retake instructions are ephemeral");
    assert(String((rt.json as any).data.content).includes("Drop new images"), "retake instructions");
    w.threadReply = { ok: true, reply: "Re-ran: crop, media" };
    await gw.onMessage(msg({ id: "M7", channel_id: "TH1", attachments: [att("again.jpg")] }));
    assert(w.threadMessages.at(-1)!.mode === "retake", "retake mode applied to the next photos");
    await gw.onMessage(msg({ id: "M8", channel_id: "TH1", attachments: [att("again2.jpg")] }));
    assert(w.threadMessages.at(-1)!.mode === undefined, "retake mode is one-shot");
  }

  // ---- reject closes the unit thread ---------------------------------------------------------------
  {
    const calls: Array<Record<string, unknown>> = [];
    const { d, w, gw } = setup({
      onApproveReject: async (args) => {
        calls.push(args as unknown as Record<string, unknown>);
        return { ok: true, state: "rejected", message: "Rejected and deleted `U1`." };
      },
    });
    w.rows = [row()];
    await gw.tick();
    const out = await gw.handleInteraction(interaction(3, { custom_id: buttonId("reject", "U1") }));
    assert((out.json as any).type === 5, "reject defers while the decision applies");
    await out.after?.();
    assert(calls.length === 1 && calls[0].threadId === "TH1", "reject callback received the thread id");
    assert(d.of("archiveThread").length === 1 && d.of("archiveThread")[0].args[0] === "TH1", "rejected draft thread is archived");
  }

  // ---- permissions on interactions ---------------------------------------------------------------
  {
    const { w, gw } = setup();
    w.rows = [row()];
    const r = await gw.handleInteraction(interaction(3, { custom_id: buttonId("skip", "U1") }, { member: { roles: ["X"], user: { id: "u" } } }));
    assert((r.json as any).type === 4 && String((r.json as any).data.content).includes("staff-only"), "non-staff buttons refused");
    assert(r.after === undefined && w.actions.length === 0, "nothing ran");
    const s = await gw.handleInteraction(interaction(2, { name: "intake", options: [{ name: "status" }] }, { member: { roles: ["X"], user: { id: "u" } } }));
    assert(String((s.json as any).data.content).includes("staff-only"), "non-staff /intake status refused");
    const u = await gw.handleInteraction(interaction(3, { custom_id: "bogus" }));
    assert(String((u.json as any).data.content).includes("Unknown"), "unknown component");
  }

  // ---- /intake status ------------------------------------------------------------------------------
  {
    const { d, w, gw } = setup();
    w.rows = [row({ state: "needs_attention", missing: ["list_price"] }), row({ unit_id: "U2", label: "item-2", thread_id: "TH2", state: "reading" })];
    const r = await gw.handleInteraction(interaction(2, { name: "intake", options: [{ name: "status", type: 1 }] }));
    assert((r.json as any).type === 5 && (r.json as any).data.flags === 64, "status is deferred + ephemeral");
    await r.after?.();
    const text = String(d.of("editOriginal")[0].args[2].content);
    assert(text.startsWith("**Intake status**"), "status header");
    assert(text.includes("needs attention 1") && text.includes("reading 1"), "counts");
    assert(text.includes("missing: list price") && text.includes("<#TH1>"), "missing fields and thread links");
  }

  // ---- tick: cards, drafts, problems, transitions, board ----------------------------------------------
  {
    const { d, w, g, gw } = setup();
    w.rows = [row()];
    await gw.tick();
    assert(g.posts.join() === "U1", "drafted unit goes to the thumbs-up gate");
    assert(w.rows[0].state === "awaiting_thumbs_up" && w.rows[0].draft_message_id === "D1", "state + draft message bound in the units API");
    assert(d.posts("TH1").some((p) => String(p.content).includes("Nothing is listed until a thumbs-up")), "thread told");
    await gw.tick();
    assert(g.posts.length === 1, "no re-post while awaiting");

    // staff edits the unit: back to drafted with a new price -> old draft superseded, new one posted
    w.rows[0].state = "drafted";
    w.rows[0].list_price = "60.00";
    await gw.tick();
    assert(g.superseded.join() === "U1" && len(g.posts) === 2, "edit supersedes the pending draft and re-posts");

    // drafted but identical to what is already pending (state bind was lost to a race): no duplicate draft
    w.rows[0].state = "drafted";
    await gw.tick();
    assert(len(g.posts) === 2, "no duplicate draft for an unchanged unit");
    assert(w.rows[0].state === "awaiting_thumbs_up", "state re-bound");

    // restart: gate memory lost while the row says awaiting -> re-post
    g.pending.clear();
    await gw.tick();
    assert(len(g.posts) === 3, "awaiting unit with no pending draft is re-posted after a restart");

    // approved: thread told, listing gated
    w.rows[0].state = "approved";
    await gw.tick();
    assert(d.posts("TH1").some((p) => String(p.content).includes("Listing is gated")), "approved message says nothing was listed");
    w.rows[0].state = "listed";
    w.rows[0].ebay_item_id = "123";
    await gw.tick();
    assert(d.posts("TH1").some((p) => String(p.content).includes("eBay item 123")), "listed message");
  }
  {
    const { d, w, g, gw } = setup({ listEnabled: true });
    w.rows = [row({ state: "awaiting_thumbs_up" })];
    g.pending.add("U1");
    await gw.tick();
    w.rows[0].state = "approved";
    await gw.tick();
    assert(d.posts("TH1").some((p) => String(p.content).includes("Listing is enabled")), "message follows the list gate");
  }
  {
    const { d, w, g, gw } = setup();
    w.rows = [row({ state: "approved" })];
    await gw.tick();
    assert(!d.posts("TH1").some((p) => String(p.content).includes("Approved by staff")), "no transition spam on first sight (restart)");
    assert(g.posts.length === 0, "approved units are never re-posted to the gate");
  }
  {
    const { d, w, g, gw } = setup();
    g.fail = true;
    w.rows = [row()];
    await gw.tick();
    assert(d.posts("TH1").some((p) => String(p.content).includes("Could not post the draft")), "draft failure is visible");
    const n = d.posts("TH1").length;
    await gw.tick();
    assert(d.posts("TH1").length === n, "draft retries are backed off");
  }
  {
    const { d, w, gw } = setup();
    w.rows = [row({ state: "needs_attention", problems: [{ seq: 1, code: "blurry", text: "photo looks blurry", detail: "photo 1" }] })];
    await gw.tick();
    const p = d.posts("TH1").find((x) => String(x.content).includes("Photo problem"))!;
    assert(p && p.components[0].components.map((b: any) => b.label).join() === "Retake,Override field,Skip", "problem posted with Retake / Override field / Skip");
    assert(w.binds.some((b) => b.update.problem_ack_seq === 1), "problem seq acked in the units API");
    const n = d.posts("TH1").length;
    await gw.tick();
    assert(d.posts("TH1").length === n, "each problem is posted once");
    // a new problem (same unit, higher seq) is posted
    w.rows[0].problems.push({ seq: 2, code: "no_item", text: "no item found in the photo" });
    await gw.tick();
    assert(d.posts("TH1").some((x) => String(x.content).includes("no item found")), "new problem posted");
  }
  {
    // a lost bind (pipeline overwrote it) must not cause a duplicate thread or duplicate problem
    const { d, w, gw } = setup();
    w.rows = [row({ state: "needs_attention", problems: [{ seq: 1, code: "blurry", text: "photo looks blurry" }] })];
    await gw.tick();
    delete w.rows[0].thread_id;
    delete w.rows[0].card_message_id;
    w.rows[0].problem_ack_seq = 0;
    const threads = d.of("createThread").length;
    const probs = d.posts("TH1").filter((x) => String(x.content).includes("Photo problem")).length;
    await gw.tick();
    assert(d.of("createThread").length === threads, "no duplicate thread after a lost bind");
    assert(d.posts("TH1").filter((x) => String(x.content).includes("Photo problem")).length === probs, "no duplicate problem post");
    assert(w.rows[0].thread_id === "TH1", "thread re-bound");
  }
  {
    // crop/split children get their own thread and the parent thread is told
    const { d, w, gw } = setup();
    w.rows = [row(), row({ unit_id: "U1c2", label: "item-1-crop-2", thread_id: undefined, card_message_id: undefined, crop_parent: "U1", state: "needs_attention", missing: ["list_price"] })];
    await gw.tick();
    assert(d.of("createThread").length === 1, "child thread created");
    const child = w.rows[1];
    assert(child.thread_id && child.card_message_id, "child thread + card bound");
    assert(d.posts("TH1").some((p) => String(p.content).includes(`<#${child.thread_id}>`)), "parent thread links the new item");
    await gw.tick();
    assert(d.of("createThread").length === 1, "child thread created once");
  }
  {
    // card edits only when something changed
    const { d, w, gw } = setup();
    w.rows = [row({ state: "needs_attention", missing: ["list_price"] })];
    await gw.tick();
    const edits = () => d.of("editMessage").filter((c) => c.args[1] === "CARD1").length;
    const first = edits();
    await gw.tick();
    assert(edits() === first, "unchanged card is not edited");
    w.rows[0].missing = [];
    w.rows[0].list_price = "70.00";
    await gw.tick();
    assert(edits() === first + 1, "changed card is edited");
  }
  {
    // status board: posted once, pinned, edited only on change, rediscovered after restart
    const { d, w, gw } = setup();
    w.rows = [row({ state: "reading" })];
    await gw.tick();
    const boardPosts = d.posts("CH").filter((p) => p.embeds?.[0]?.title === "S-Mart intake board");
    assert(boardPosts.length === 1, "board posted once");
    assert(d.of("pin").length === 1, "board pinned");
    const boardId = d.of("pin")[0].args[1];
    await gw.tick();
    assert(d.of("editMessage").filter((c) => c.args[1] === boardId).length === 0, "no board edit when nothing changed");
    w.rows[0].state = "needs_attention";
    w.rows[0].missing = ["list_price"];
    await gw.tick();
    const boardEdits = d.of("editMessage").filter((c) => c.args[1] === boardId);
    assert(boardEdits.length === 1, "board edited on change");
    assert(String(boardEdits[0].args[2].embeds[0].description).includes("missing: list price"), "board shows missing fields");
    assert(String(boardEdits[0].args[2].embeds[0].description).includes("<#TH1>"), "board links the unit thread");

    const gw2 = new IntakeGateway(d, w, new FakeFiles(), new FakeDrafts(), {
      intakeChannelId: "CH",
      appId: "APP",
      staffRoleIds: ["STAFF"],
      listEnabled: () => false,
      log: () => undefined,
    });
    gw2.botUserId = "BOT";
    const postsBefore = d.of("postMessage").length;
    await gw2.tick();
    const newBoards = d.of("postMessage").slice(postsBefore).filter((c) => c.args[1].embeds?.[0]?.title === "S-Mart intake board");
    assert(newBoards.length === 0, "restart finds the pinned board instead of posting a second one");
  }
  {
    // state file preserves the board when pins are unavailable (the live bot cannot pin)
    const dir = mkdtempSync(join(tmpdir(), "intake-board-state-"));
    try {
      const file = join(dir, "board.json");
      const { d, w, gw } = setup({ boardStateFile: file });
      w.rows = [row({ state: "reading" })];
      await gw.tick();
      assert(d.of("postMessage").length === 1, "first board posts");
      const state = JSON.parse(readFileSync(file, "utf8")) as { messageId?: string };
      assert(state.messageId, "board message id persisted");

      for (const m of d.messages.values()) m.pinned = false;
      const gw2 = new IntakeGateway(d, w, new FakeFiles(), new FakeDrafts(), {
        intakeChannelId: "CH",
        appId: "APP",
        staffRoleIds: ["STAFF"],
        listEnabled: () => false,
        boardStateFile: file,
        log: () => undefined,
      });
      const before = d.of("postMessage").length;
      await gw2.tick();
      const newBoards = d.of("postMessage").slice(before).filter((c) => c.args[1].embeds?.[0]?.title === "S-Mart intake board");
      assert(newBoards.length === 0, "restart reuses state-file board without reposting");
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  }
  {
    // empty inventory is quiet: no passive placeholder board appears until the first intake unit exists
    const { d, w, gw } = setup();
    w.rows = [];
    await gw.tick();
    assert(d.of("postMessage").filter((c) => c.args[1].embeds?.[0]?.title === "S-Mart intake board").length === 0, "empty board is not posted");
  }
  {
    // Discord failures never throw out of tick/onMessage
    const { d, w, gw, logs } = setup();
    d.failPost = true;
    w.rows = [row({ card_message_id: undefined })];
    await gw.tick();
    assert(logs.length > 0, "failures are logged");
    w.uploadResponse = { ok: true, units: [{ unit_id: "A", label: "item-1", state: "received" }], understood: "x" };
    await gw.onMessage(msg({ attachments: [att("a.jpg")] }));
  }

  // ---- live rows have unit_id NULL: the numeric id is the key for binds, edits and actions ------------
  {
    const { d, w, gw } = setup();
    w.uploadResponse = {
      ok: true,
      units: [{ unit_id: "60", minted_id: "ITEM_DISC_A_1", label: "item-1", state: "received" }],
      understood: "**Understood: 1 item from 1 photo**\n1. **item** -> {{thread:60}}",
    };
    await gw.onMessage(msg({ content: "Crucial qty:3", attachments: [att("a.jpg")] }));
    assert(w.binds.length > 0 && w.binds.every((b) => b.unitId === "60"), "binds use the numeric id, never the minted unit_id");
    const tid = d.of("startThreadFromMessage").length ? "T1001" : "";
    assert(String(d.posts(tid).at(-1)?.content).includes(`<#${tid}>`), "understood links the thread for the numeric id");

    w.rows = [row({ unit_id: "60", id: 60, minted_id: "ITEM_DISC_A_1", thread_id: tid, card_message_id: "C60" })];
    await gw.tick();
    await gw.onMessage(msg({ id: "M60", channel_id: tid, content: "price:$44" }));
    assert(w.threadMessages.at(-1)?.unit_id === "60", "thread edits are sent with the numeric id");
    const out = await gw.handleInteraction(interaction(3, { custom_id: buttonId("rerun", "60") }, { channel_id: tid }));
    await out.after?.();
    assert(w.actions.at(-1)?.unit_id === "60" && w.actions.at(-1)?.action === "rerun_read", "buttons carry the numeric id");
  }

  // ---- bind keeps failing (worker PATCH 500s): capped backoff, one clear line, card marked, recovers --------------
  {
    const d = new FakeDiscord();
    const w = new FakeWorker();
    const logs: string[] = [];
    let t = 1_000_000;
    const gw = new IntakeGateway(d, w, new FakeFiles(), new FakeDrafts(), {
      intakeChannelId: "CH", appId: "APP", staffRoleIds: ["STAFF"], listEnabled: () => false, log: (m) => logs.push(m), now: () => t,
    });
    gw.botUserId = "BOT";
    w.rows = [row({ unit_id: "63", id: 63, thread_id: "TH63", card_message_id: undefined })];
    w.bindError = "HTTP 500 PATCH /v1/units/63: SQLSTATE[23000]: Integrity constraint violation: 4025\nCONSTRAINT `json_valid` failed";
    const calls = () => w.bindCalls as number;
    await gw.tick();
    assert(calls() === 1 && logs.length === 1, `first failure logged once: ${logs.join("|")}`);
    assert(/^sync 63 failed \(1\/5\): HTTP 500/.test(logs[0]) && !logs[0].includes("\n") && logs[0].includes("retry in 15s"), `one clean line: ${logs[0]}`);
    t += 1000;
    await gw.tick();
    assert(calls() === 1, "inside the backoff window the unit is not retried");
    const waits = [15, 30, 60, 120];
    for (const sec of waits) {
      t += sec * 1000 + 1;
      await gw.tick();
    }
    assert(calls() === 5, `5 attempts so far, got ${calls()}`);
    assert(logs.some((l) => l.includes("giving up after 5 failures")), "marked after N failures");
    const edits = d.of("editMessage");
    const cardEdit = JSON.stringify(edits.find((e) => JSON.stringify(e.args[2]).includes("Sync error"))?.args[2] ?? {});
    assert(cardEdit.includes("4025") && cardEdit.includes("needs attention"), "card shows the sync error and needs_attention");
    assert(d.posts("TH63").some((p) => String(p.content).includes("Could not sync this item")), "thread told once");
    const lines = logs.length;
    t += 600_000;
    await gw.tick();
    t += 600_000;
    await gw.tick();
    assert(calls() === 7, "capped retry keeps going slowly");
    assert(logs.length === lines, `identical errors are not re-logged: ${logs.slice(lines).join("|")}`);
    w.bindError = "";
    t += 600_000;
    await gw.tick();
    assert(logs.some((l) => l.includes("recovered after")), "recovery logged");
    const posts = d.posts("TH63").filter((p) => String(p.content).includes("Could not sync")).length;
    assert(posts === 1, "no repeat spam in the thread");
  }

  // ---- approved items are locked: no buttons, every intake action refused, no repost -------------------------
  {
    const { d, w, f, g, gw } = setup();
    w.rows = [row({ state: "approved", status: "ready_to_list", draft_message_id: "D9", guild_id: "G" })];
    await gw.tick();
    const cardEdit = d.of("editMessage").find((c) => c.args[1] === "CARD1")?.args[2] as Record<string, any>;
    assert(cardEdit && Array.isArray(cardEdit.components) && cardEdit.components.length === 0, "approved card has no buttons");
    assert(String(cardEdit.content).includes("APPROVED -> #listings"), `approved card says APPROVED -> #listings: ${cardEdit.content}`);

    const eph = (o: { json: any }) => String(o.json?.data?.content ?? "");
    for (const a of ["rerun", "override", "remove", "split", "merge", "retake", "skip", "restore"] as const) {
      const out = await gw.handleInteraction(interaction(3, { custom_id: buttonId(a, "U1") }));
      assert(out.json.type === 4 && eph(out) === LOCKED_REPLY && !out.after, `${a} button refused on an approved unit`);
    }
    for (const a of ["override", "remove", "split", "merge"] as const) {
      const out = await gw.handleInteraction(interaction(5, { custom_id: modalId(a, "U1"), components: [] }));
      assert(out.json.type === 4 && eph(out) === LOCKED_REPLY && !out.after, `${a} modal refused on an approved unit`);
    }
    const ph = await gw.handleInteraction(interaction(3, { custom_id: photoId("add", "U1", "K") }));
    assert(eph(ph) === LOCKED_REPLY, "photo choice refused");
    assert(w.actions.length === 0 && w.threadMessages.length === 0, "nothing reached the worker");

    await gw.onMessage(msg({ id: "M70", channel_id: "TH1", content: "qty:5", attachments: [att("x.jpg")] }));
    assert(w.threadMessages.length === 0 && f.saved.length === 0, "thread reply/photos never spooled or forwarded");
    assert(d.posts("TH1").some((p) => p.content === LOCKED_REPLY), "thread told: already approved, edit via #listings");
    assert(g.posts.length === 0, "approved unit never re-posts a draft");
  }

  // ---- the gate says approved before the units status lands: card locks now, no repost ---------------------------
  {
    const { d, w, g, gw } = setup();
    w.rows = [row({ state: "awaiting_thumbs_up", draft_message_id: "D1" })];
    g.pending.add("U1");
    await gw.tick();
    const before = d.of("editMessage").length;
    g.pending.delete("U1");
    g.approved.add("U1");
    await gw.lockUnit("U1");
    const locked = d.of("editMessage").slice(before).find((c) => c.args[1] === "CARD1")?.args[2] as Record<string, any>;
    assert(locked && locked.components.length === 0 && String(locked.content).includes("APPROVED -> #listings"), "card locked immediately");
    const out = await gw.handleInteraction(interaction(3, { custom_id: buttonId("split", "U1") }));
    assert(String(out.json.data && (out.json as any).data.content) === LOCKED_REPLY, "split refused right after approval");
    await gw.tick();
    assert(g.posts.length === 0, "state still awaiting in the API, but the approved draft is not re-posted");
    w.rows[0].state = "drafted";
    await gw.tick();
    assert(g.posts.length === 0, "even a stale drafted state does not re-post an approved draft");
    g.approved.delete("U1");
    w.rows[0].state = "awaiting_thumbs_up";
    g.pending.add("U1");
    await gw.tick();
    const open = await gw.handleInteraction(interaction(3, { custom_id: buttonId("override", "U1") }));
    assert(open.json.type === 9, "unapproved item still opens the override modal");
  }

  // ---- worker-side refusal (status approved elsewhere) is shown, not swallowed -----------------------------------
  {
    const { d, w, gw } = setup();
    w.rows = [row({ state: "awaiting_thumbs_up" })];
    await gw.tick();
    w.actionReply = { ok: false, error: "already approved, edit via #listings", reply: "Could not re-run: already approved, edit via #listings" };
    const out = await gw.handleInteraction(interaction(3, { custom_id: buttonId("rerun", "U1") }));
    await out.after?.();
    assert(d.posts("TH1").some((p) => String(p.content).includes("already approved, edit via #listings")), "worker refusal surfaced to staff");
  }

  console.log("intake-gateway.selftest ok");
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
