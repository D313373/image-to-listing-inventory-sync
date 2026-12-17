/**
 * Discord #intake orchestration (gateway-native; no LLM, no eBay).
 *
 * - uploads in #intake -> spool images -> worker (grammar + pipeline) -> thread + cards
 * - per-unit thread: reply photos / `field:value`, buttons, modals
 * - tick(): reconcile the units API (via worker board) into threads, cards,
 *   problem posts, draft-gate hand-off, and the pinned status board
 *
 * Discord, the worker, the file spool and the draft gate are injected so the
 * selftest runs fully offline.
 */
import { existsSync, mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import type { SpooledFile, WorkerApi } from "./intake-client";
import { WorkerError } from "./intake-client";
import {
  BOARD_MARKER,
  boardCounts,
  buildBoardEmbed,
  buildModal,
  buildProblemMessage,
  listingLinks,
  buildUnitCard,
  cardSignature,
  chunkText,
  extractModalText,
  fillThreadLinks,
  formatStatusReply,
  isBoardMessage,
  isLockedState,
  LOCKED_REPLY,
  parseInId,
  parsePositions,
  photoChoiceButtons,
  resolveUnitRef,
  threadName,
  type IntakeRow,
  type PhotoMode,
} from "./intake-ui";

export type DiscordAttachment = {
  id: string;
  filename: string;
  content_type?: string;
  size?: number;
  url: string;
};

export type DiscordMessage = {
  id: string;
  channel_id: string;
  guild_id?: string;
  content?: string;
  attachments?: DiscordAttachment[];
  author?: { id: string; username?: string; bot?: boolean };
  member?: { roles?: string[] };
  mentions?: Array<{ id: string }>;
  mention_roles?: string[];
};

export type Interaction = Record<string, any>;

export interface DiscordApi {
  postMessage(channelId: string, body: Record<string, unknown>): Promise<{ id: string }>;
  editMessage(channelId: string, messageId: string, body: Record<string, unknown>): Promise<void>;
  startThreadFromMessage(channelId: string, messageId: string, name: string): Promise<{ id: string }>;
  createThread(channelId: string, name: string): Promise<{ id: string }>;
  archiveThread(threadId: string): Promise<void>;
  pin(channelId: string, messageId: string): Promise<void>;
  listPins(channelId: string): Promise<Array<{ id: string; author?: { id?: string }; embeds?: Array<{ footer?: { text?: string } }> }>>;
  editOriginal(appId: string, token: string, body: Record<string, unknown>): Promise<void>;
  followup(appId: string, token: string, body: Record<string, unknown>): Promise<void>;
}

export interface FileStore {
  save(messageKey: string, index: number, att: DiscordAttachment): Promise<SpooledFile | { error: string }>;
}

export type DraftPost = { ok: boolean; messageId?: string; channelId?: string; error?: string };

export interface DraftGate {
  post(row: IntakeRow): Promise<DraftPost>;
  supersede(row: IntakeRow): Promise<void>;
  isPending(unitId: string): boolean;
  /** Staff approved this unit's draft (authoritative the instant they click, before the unit status lands). */
  isApproved(unitId: string): boolean;
}

export type IntakeConfig = {
  intakeChannelId: string;
  appId: string;
  staffRoleIds: string[];
  /** Where approved drafts live; the locked intake card points there. */
  listingsChannelId?: string;
  /** Last publish error for an approved unit whose eBay publish failed (shows Retry publish on its card). */
  publishFailure?: (unitId: string) => string | undefined;
  listEnabled: () => boolean;
  now?: () => number;
  log?: (msg: string) => void;
  maxCardEditsPerTick?: number;
  retakeTtlMs?: number;
  /** Per-unit retry backoff when syncing a unit with the worker fails (default 15s doubling to 10min). */
  syncBackoffBaseMs?: number;
  syncBackoffMaxMs?: number;
  /** Failures before the card is marked needs_attention with the error (default 5). */
  syncMaxFailures?: number;
  /** Persists the status-board message id across gateway restarts so restarts edit instead of reposting. */
  boardStateFile?: string;
  /** Handle Approve / Reject directly on the #intake card. */
  onApproveReject?: (args: {
    action: "approve" | "reject";
    unitId: string;
    userId: string;
    actorTag: string;
    threadId: string;
  }) => Promise<{ ok: boolean; state: "approved" | "rejected"; message: string }>;
  /** Free-form thread text: forward to the ops agent with the unit/draft context. */
  forwardAgent?: (args: {
    unitId: string;
    row: IntakeRow;
    content: string;
    messageId: string;
    channelId: string;
    guildId?: string;
    authorId?: string;
    authorTag?: string;
  }) => Promise<void>;
};

type PendingPhotos = {
  unitId: string;
  userId: string;
  content: string;
  files: SpooledFile[];
  threadId: string;
};

export type InteractionOutcome = {
  status: number;
  json: Record<string, unknown>;
  after?: () => Promise<void>;
};

const isImageAtt = (a: DiscordAttachment): boolean =>
  (a.content_type ?? "").toLowerCase().startsWith("image/") ||
  /\.(jpe?g|png|gif|webp|heic|tiff?)$/i.test(a.filename);

export class IntakeGateway {
  rows: IntakeRow[] = [];
  private threadIndex = new Map<string, string>();
  private uploadThreads = new Map<string, string[]>();
  private cardSig = new Map<string, string>();
  private lastState = new Map<string, string>();
  private pending = new Map<string, PendingPhotos>();
  private retake = new Map<string, { unitId: string; until: number }>();
  private draftBackoff = new Map<string, number>();
  private syncFail = new Map<string, { n: number; next: number; msg: string; marked: boolean; logged: string }>();
  private unitThread = new Map<string, { thread: string; card?: string }>();
  private problemAck = new Map<string, number>();
  private draftSigPosted = new Map<string, string>();
  private boardMessageId: string | undefined;
  private boardSig = "";
  private uploadsInFlight = 0;
  private ticking = false;
  private lastRefresh = 0;
  private kickTimer: ReturnType<typeof setTimeout> | undefined;
  private timer: ReturnType<typeof setInterval> | undefined;
  botUserId: string | undefined;

  constructor(
    private readonly discord: DiscordApi,
    private readonly worker: WorkerApi,
    private readonly files: FileStore,
    private readonly drafts: DraftGate,
    private readonly cfg: IntakeConfig
  ) {}

  private now(): number {
    return (this.cfg.now ?? Date.now)();
  }
  private log(msg: string): void {
    (this.cfg.log ?? ((m) => console.log(`[intake] ${m}`)))(msg);
  }

  private card(row: IntakeRow): ReturnType<typeof buildUnitCard> {
    return buildUnitCard(row, { listingsChannelId: this.cfg.listingsChannelId, publishFailure: this.cfg.publishFailure?.(row.unit_id) });
  }

  private sig(row: IntakeRow): string {
    return cardSignature(row) + (this.cfg.publishFailure?.(row.unit_id) ?? "");
  }

  /** Past staff approval (by the draft gate or the unit status): intake must not change it. */
  isLocked(unitId: string): boolean {
    if (this.drafts.isApproved(unitId)) return true;
    const row = this.rows.find((r) => r.unit_id === unitId);
    return Boolean(row && isLockedState(row.state));
  }

  private overlayApproved(row: IntakeRow): void {
    if (this.drafts.isApproved(row.unit_id) && (row.state === "drafted" || row.state === "awaiting_thumbs_up")) {
      row.state = "approved";
    }
  }

  /** Called the moment staff approve: strip the intake card's buttons now instead of waiting for the next tick. */
  async lockUnit(unitId: string): Promise<void> {
    const row = this.rows.find((r) => r.unit_id === unitId);
    if (!row) {
      this.kick(300);
      return;
    }
    this.overlayApproved(row);
    const known = this.unitThread.get(unitId);
    const thread = row.thread_id || known?.thread;
    const card = row.card_message_id || known?.card;
    if (thread && card) {
      try {
        await this.discord.editMessage(thread, card, { ...this.card(row), allowed_mentions: { parse: [] } });
        this.cardSig.set(unitId, this.sig(row));
      } catch (e) {
        this.log(`lock card ${unitId}: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
      }
    }
    this.kick(500);
  }

  isStaff(roles: string[] | undefined): boolean {
    if (this.cfg.staffRoleIds.length === 0) return true;
    return (roles ?? []).some((r) => this.cfg.staffRoleIds.includes(r));
  }

  start(intervalMs = 15_000): void {
    void this.tick();
    this.timer = setInterval(() => void this.tick(), intervalMs);
  }
  stop(): void {
    if (this.timer) clearInterval(this.timer);
    if (this.kickTimer) clearTimeout(this.kickTimer);
  }
  kick(delayMs = 1500): void {
    if (this.kickTimer) clearTimeout(this.kickTimer);
    this.kickTimer = setTimeout(() => void this.tick(), delayMs);
  }

  private async say(channelId: string, content: string, extra: Record<string, unknown> = {}): Promise<string | undefined> {
    let last: string | undefined;
    for (const part of chunkText(content)) {
      try {
        const m = await this.discord.postMessage(channelId, { content: part, allowed_mentions: { parse: [] }, ...extra });
        last = m.id;
      } catch (e) {
        this.log(`post failed in ${channelId}: ${e instanceof Error ? e.message.slice(0, 120) : e}`);
      }
      extra = {};
    }
    return last;
  }

  private reply(msg: { id: string; channel_id: string }, content: string, extra: Record<string, unknown> = {}) {
    return this.say(msg.channel_id, content, {
      message_reference: { message_id: msg.id, fail_if_not_exists: false },
      ...extra,
    });
  }

  // ---- messages ----------------------------------------------------------------------

  /** Returns true when the message belongs to #intake (and must NOT be forwarded to the agent). */
  async onMessage(msg: DiscordMessage): Promise<boolean> {
    const inIntake = msg.channel_id === this.cfg.intakeChannelId;
    const unit = inIntake ? undefined : await this.unitForThread(msg.channel_id);
    const isUploadThread = !inIntake && !unit && this.uploadThreads.has(msg.channel_id);
    if (!inIntake && !unit && !isUploadThread) return false;
    if (msg.author?.bot || (this.botUserId && msg.author?.id === this.botUserId)) return true;
    if (!this.isStaff(msg.member?.roles)) {
      await this.reply(msg, "Intake is staff-only.");
      return true;
    }
    if (inIntake) await this.handleUpload(msg);
    else if (unit) await this.handleThreadMessage(msg, unit);
    else {
      const ids = this.uploadThreads.get(msg.channel_id) ?? [];
      await this.reply(
        msg,
        `Corrections go in each item's own thread: ${ids
          .map((id) => this.rows.find((r) => r.unit_id === id)?.thread_id)
          .filter(Boolean)
          .map((t) => `<#${t}>`)
          .join(" ")}`
      );
    }
    return true;
  }

  private async spool(msgKey: string, atts: DiscordAttachment[]): Promise<{ files: SpooledFile[]; errors: string[] }> {
    const files: SpooledFile[] = [];
    const errors: string[] = [];
    for (let i = 0; i < atts.length; i++) {
      const a = atts[i];
      if (!isImageAtt(a)) {
        errors.push(`${a.filename}: not an image, ignored`);
        continue;
      }
      const r = await this.files.save(msgKey, i, a);
      if ("error" in r) errors.push(`${a.filename}: ${r.error}`);
      else files.push({ ...r, id: a.id });
    }
    return { files, errors };
  }

  async handleUpload(msg: DiscordMessage): Promise<void> {
    const atts = msg.attachments ?? [];
    const content = msg.content ?? "";
    if (atts.length === 0 && !content.trim()) return;
    this.uploadsInFlight++;
    try {
      const { files, errors } = await this.spool(msg.id, atts);
      let res;
      try {
        res = await this.worker.upload({
          message_id: msg.id,
          channel_id: msg.channel_id,
          guild_id: msg.guild_id,
          author: { id: msg.author?.id ?? "", username: msg.author?.username },
          content,
          attachments: files,
        });
      } catch (e) {
        await this.reply(msg, `Intake worker is unavailable (${e instanceof WorkerError ? e.message : "error"}). Nothing was created; please retry.`);
        return;
      }
      const units = res.units ?? [];
      const links: Record<string, string> = {};
      const single = units.length === 1;
      let uploadThread: string | undefined;
      try {
        const t = await this.discord.startThreadFromMessage(
          msg.channel_id,
          msg.id,
          `intake ${msg.author?.username ?? "upload"} ${units.length} item${units.length === 1 ? "" : "s"}`.slice(0, 95)
        );
        uploadThread = t.id;
      } catch (e) {
        this.log(`upload thread failed: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
      }
      for (const u of units) {
        if (u.error) continue;
        const row = this.stubRow(u.unit_id, u.label, msg);
        if (single && uploadThread) {
          await this.attachThread(row, uploadThread);
          links[u.unit_id] = uploadThread;
        } else {
          const t = await this.discordCreateUnitThread(row);
          if (t) links[u.unit_id] = t;
        }
      }
      if (uploadThread) this.uploadThreads.set(uploadThread, units.map((u) => u.unit_id));
      const lines = [fillThreadLinks(res.understood, links)];
      for (const u of units) if (u.error) lines.push(`Item ${u.label}: ${u.error}`);
      if (errors.length) lines.push(`Attachments skipped: ${errors.join("; ")}`);
      const target = uploadThread ?? msg.channel_id;
      if (uploadThread) await this.say(target, lines.join("\n"));
      else await this.reply(msg, lines.join("\n"));
    } finally {
      this.uploadsInFlight--;
      this.kick(500);
    }
  }

  private stubRow(unitId: string, label: string, msg: DiscordMessage): IntakeRow {
    return {
      unit_id: unitId,
      label,
      state: "received",
      missing: [],
      problems: [],
      photos: [],
      overrides: [],
      upload_message_id: msg.id,
      channel_id: msg.channel_id,
    };
  }

  private async discordCreateUnitThread(row: IntakeRow): Promise<string | undefined> {
    try {
      const t = await this.discord.createThread(this.cfg.intakeChannelId, threadName(row));
      await this.attachThread(row, t.id);
      return t.id;
    } catch (e) {
      this.log(`unit thread failed ${row.unit_id}: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
      return undefined;
    }
  }

  private async attachThread(row: IntakeRow, threadId: string): Promise<void> {
    const card = this.card(row);
    let cardId: string | undefined;
    try {
      const m = await this.discord.postMessage(threadId, { ...card, allowed_mentions: { parse: [] } });
      cardId = m.id;
    } catch (e) {
      this.log(`card failed ${row.unit_id}: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
    }
    row.thread_id = threadId;
    row.card_message_id = cardId;
    this.threadIndex.set(threadId, row.unit_id);
    this.unitThread.set(row.unit_id, { thread: threadId, card: cardId });
    this.cardSig.set(row.unit_id, this.sig(row));
    try {
      await this.worker.bind(row.unit_id, { thread_id: threadId, ...(cardId ? { card_message_id: cardId } : {}) });
    } catch (e) {
      this.log(`bind failed ${row.unit_id}: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
    }
    this.rows = [...this.rows.filter((r) => r.unit_id !== row.unit_id), row];
  }

  private async unitForThread(threadId: string): Promise<IntakeRow | undefined> {
    let id = this.threadIndex.get(threadId);
    if (!id && this.now() - this.lastRefresh > 3000) {
      await this.refreshRows();
      id = this.threadIndex.get(threadId);
    }
    return id ? this.rows.find((r) => r.unit_id === id) : undefined;
  }

  private async refreshRows(): Promise<void> {
    try {
      const b = await this.worker.board();
      this.rows = b.units;
      for (const r of this.rows) {
        this.overlayApproved(r);
        this.overlaySyncError(r);
      }
      this.lastRefresh = this.now();
      for (const r of this.rows) if (r.thread_id) this.threadIndex.set(r.thread_id, r.unit_id);
    } catch (e) {
      this.log(`board fetch failed: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
    }
  }

  async handleThreadMessage(msg: DiscordMessage, row: IntakeRow): Promise<void> {
    if (this.isLocked(row.unit_id)) {
      await this.reply(msg, LOCKED_REPLY);
      return;
    }
    const atts = (msg.attachments ?? []).filter(isImageAtt);
    const { files, errors } = await this.spool(`t${msg.id}`, atts);
    const content = msg.content ?? "";
    const rt = this.retake.get(msg.channel_id);
    const retakeMode = rt && rt.until > this.now() && rt.unitId === row.unit_id ? "retake" : undefined;
    let res;
    try {
      res = await this.worker.threadMessage({
        unit_id: row.unit_id,
        content,
        attachments: files,
        by: msg.author?.id ?? "",
        mode: retakeMode,
        mentions: (msg.mentions ?? []).map((m) => m.id),
        mention_roles: msg.mention_roles ?? [],
        bot_id: this.botUserId ?? "",
      });
    } catch (e) {
      await this.reply(msg, `Intake worker is unavailable (${e instanceof WorkerError ? e.message : "error"}). Nothing changed.`);
      return;
    }
    if (retakeMode && files.length) this.retake.delete(msg.channel_id);
    if (res.needs === "mentions_other") return;
    if (res.needs === "agent") {
      if (!this.cfg.forwardAgent) {
        await this.reply(msg, "Agent routing is not configured, so I did not change anything.");
        return;
      }
      try {
        await this.cfg.forwardAgent({
          unitId: row.unit_id,
          row,
          content,
          messageId: msg.id,
          channelId: msg.channel_id,
          guildId: msg.guild_id,
          authorId: msg.author?.id,
          authorTag: msg.author?.username,
        });
      } catch (e) {
        await this.reply(msg, `Could not reach the agent (${e instanceof Error ? e.message.slice(0, 100) : "error"}). Nothing changed.`);
      }
      return;
    }
    if (res.needs === "choice") {
      const key = msg.id;
      this.pending.set(key, { unitId: row.unit_id, userId: msg.author?.id ?? "", content, files, threadId: msg.channel_id });
      await this.reply(
        msg,
        `${res.reply ?? "Add, replace, or retake?"}\n_Tip: say \`add\`, \`replace 2\` or \`retake\` in the message to skip this question._`,
        { components: photoChoiceButtons(row.unit_id, key) }
      );
      return;
    }
    const lines = [res.reply || (res.ok ? "Done." : res.error || "Could not apply.")];
    if (errors.length) lines.push(`Skipped: ${errors.join("; ")}`);
    await this.reply(msg, lines.join("\n"));
    this.kick(500);
  }

  // ---- interactions -------------------------------------------------------------------

  async handleInteraction(body: Interaction): Promise<InteractionOutcome> {
    const type = body.type as number;
    const roles: string[] | undefined = body.member?.roles;
    const eph = (content: string): InteractionOutcome => ({
      status: 200,
      json: { type: 4, data: { content, flags: 64 } },
    });
    if (type === 2) {
      const sub = (body.data?.options ?? [])[0]?.name;
      if (!this.isStaff(roles)) return eph("Intake is staff-only.");
      if (sub !== "status") return eph("Unknown /intake subcommand. Try `/intake status`.");
      const token = String(body.token ?? "");
      return {
        status: 200,
        json: { type: 5, data: { flags: 64 } },
        after: async () => {
          await this.refreshRows();
          await this.discord.editOriginal(this.cfg.appId, token, {
            content: formatStatusReply(this.rows),
            allowed_mentions: { parse: [] },
          });
        },
      };
    }
    const customId = String(body.data?.custom_id ?? "");
    const parsed = parseInId(customId);
    if (!parsed) return eph("Unknown intake component.");
    if (!this.isStaff(roles)) return eph("Intake is staff-only.");
    const userId = String(body.member?.user?.id ?? body.user?.id ?? "");
    const threadId = String(body.channel_id ?? "");
    const token = String(body.token ?? "");

    if ((type === 3 || type === 5) && this.isLocked(parsed.unitId)) return eph(LOCKED_REPLY);

    if (type === 3 && parsed.kind === "button") {
      const a = parsed.action;
      if (a === "override" || a === "remove" || a === "split" || a === "merge") {
        return { status: 200, json: buildModal(a, parsed.unitId) };
      }
      if (a === "approve" || a === "reject") {
        if (!this.cfg.onApproveReject) {
          return eph("Approve/Reject on intake cards is not wired in this environment.");
        }
        const actorTag = String(
          body.member?.user?.global_name ??
            body.member?.user?.username ??
            body.user?.username ??
            userId,
        );
        return {
          status: 200,
          json: { type: 5, data: { flags: 64 } },
          after: async () => {
            const out = await this.cfg.onApproveReject!({
              action: a,
              unitId: parsed.unitId,
              userId,
              actorTag,
              threadId,
            });
            if (out.ok) {
              const row = this.rows.find((r) => r.unit_id === parsed.unitId);
              if (row) {
                await this.syncUnit({ ...row, state: out.state }, { force: true });
              }
              if (out.state === "rejected" && threadId) {
                try {
                  await this.discord.archiveThread(threadId);
                } catch (e) {
                  this.log(`reject ${parsed.unitId}: thread archive failed: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
                }
              }
            }
            await this.discord.editOriginal(this.cfg.appId, token, { content: out.message });
          },
        };
      }
      if (a === "retake") {
        this.retake.set(threadId, { unitId: parsed.unitId, until: this.now() + (this.cfg.retakeTtlMs ?? 15 * 60_000) });
        return eph(
          "Drop new images into this thread. They replace ALL current photos and the item is re-cropped and re-read. (Say `add` or `replace 2` with the photos to keep the others.)"
        );
      }
      const action = a === "rerun" ? "rerun_read" : a;
      return {
        status: 200,
        json: { type: 6 },
        after: async () => {
          await this.runAction(threadId, { unit_id: parsed.unitId, action, by: userId });
        },
      };
    }
    if (type === 3 && parsed.kind === "photo") {
      const p = this.pending.get(parsed.key);
      const msgId = String(body.message?.id ?? "");
      return {
        status: 200,
        json: { type: 6 },
        after: async () => {
          if (!p || p.unitId !== parsed.unitId) {
            await this.discord.followup(this.cfg.appId, token, { content: "That photo choice expired. Send the photos again.", flags: 64 });
            return;
          }
          if (p.userId && p.userId !== userId) {
            await this.discord.followup(this.cfg.appId, token, { content: "Only the person who sent the photos can choose.", flags: 64 });
            return;
          }
          this.pending.delete(parsed.key);
          if (msgId) await this.discord.editMessage(threadId, msgId, { content: `Applying: ${parsed.mode}…`, components: [] }).catch(() => undefined);
          await this.applyPhotos(p, parsed.mode, userId);
        },
      };
    }
    if (type === 5 && parsed.kind === "modal") {
      const text = extractModalText(body.data ?? {});
      return {
        status: 200,
        json: { type: 5, data: { flags: 64 } },
        after: async () => {
          const msg = await this.runModal(threadId, parsed.action, parsed.unitId, text, userId);
          await this.discord.editOriginal(this.cfg.appId, token, { content: msg });
        },
      };
    }
    return eph("Unsupported intake interaction.");
  }

  private async applyPhotos(p: PendingPhotos, mode: PhotoMode, userId: string): Promise<void> {
    if (this.isLocked(p.unitId)) {
      await this.say(p.threadId, LOCKED_REPLY);
      return;
    }
    try {
      const r = await this.worker.threadMessage({
        unit_id: p.unitId,
        content: p.content,
        attachments: p.files,
        by: userId,
        mode,
      });
      await this.say(p.threadId, r.reply || (r.ok ? "Done." : r.error || "Could not apply."));
    } catch (e) {
      await this.say(p.threadId, `Intake worker is unavailable (${e instanceof WorkerError ? e.message : "error"}). Nothing changed.`);
    }
    this.kick(500);
  }

  private async runAction(threadId: string, req: Parameters<WorkerApi["action"]>[0]): Promise<string> {
    let text: string;
    try {
      const r = await this.worker.action(req);
      text = r.reply || (r.ok ? "Done." : r.error || "Could not apply.");
    } catch (e) {
      text = `Intake worker is unavailable (${e instanceof WorkerError ? e.message : "error"}). Nothing changed.`;
    }
    await this.say(threadId, text);
    this.kick(500);
    return text;
  }

  private async runModal(threadId: string, action: "override" | "remove" | "split" | "merge", unitId: string, text: string, by: string): Promise<string> {
    if (action === "override") {
      const out = await this.runAction(threadId, { unit_id: unitId, action: "override", text, by });
      return out.split("\n")[0].slice(0, 300);
    }
    if (action === "remove" || action === "split") {
      const pos = parsePositions(text);
      if (!pos.length) return "No photo numbers found. Use the numbers shown on the card (e.g. 2 or 2,3).";
      const out = await this.runAction(threadId, {
        unit_id: unitId,
        action: action === "remove" ? "remove_photos" : "split",
        positions: pos.join(","),
        by,
      });
      return out.split("\n")[0].slice(0, 300);
    }
    await this.refreshRows();
    const me = this.rows.find((r) => r.unit_id === unitId);
    const other = resolveUnitRef(text, this.rows, me ?? { unit_id: unitId, upload_message_id: undefined });
    if (!other) return "Could not find that item. Use its unit id, label (e.g. item-2), or thread link.";
    if (other.unit_id === unitId) return "Pick a different item to merge.";
    const out = await this.runAction(threadId, { unit_id: unitId, action: "merge", other: other.unit_id, by });
    return out.split("\n")[0].slice(0, 300);
  }

  // ---- reconcile ------------------------------------------------------------------------

  async tick(): Promise<void> {
    if (this.ticking) return;
    this.ticking = true;
    try {
      await this.refreshRows();
      let budget = this.cfg.maxCardEditsPerTick ?? 10;
      for (const row of [...this.rows]) {
        const failed = this.syncFail.get(row.unit_id);
        if (failed && failed.next > this.now()) continue;
        try {
          budget = await this.reconcile(row, budget);
          if (failed) {
            this.syncFail.delete(row.unit_id);
            if (failed.n > 0) this.log(`sync ${row.unit_id}: recovered after ${failed.n} failures`);
          }
        } catch (e) {
          budget = await this.recordSyncFailure(row, e, budget);
        }
      }
      await this.refreshBoard();
    } finally {
      this.ticking = false;
    }
  }

  private overlaySyncError(row: IntakeRow): void {
    const f = this.syncFail.get(row.unit_id);
    if (f?.marked) {
      row.sync_error = f.msg;
      row.state = "needs_attention";
    }
  }

  /** Capped exponential backoff per unit, one clear log line per distinct error, and a needs_attention card after N failures. */
  private async recordSyncFailure(row: IntakeRow, e: unknown, budget: number): Promise<number> {
    const base = this.cfg.syncBackoffBaseMs ?? 15_000;
    const max = this.cfg.syncBackoffMaxMs ?? 600_000;
    const limit = this.cfg.syncMaxFailures ?? 5;
    const msg = (e instanceof Error ? e.message : String(e)).replace(/\s+/g, " ").trim().slice(0, 160);
    const f = this.syncFail.get(row.unit_id) ?? { n: 0, next: 0, msg: "", marked: false, logged: "" };
    f.n += 1;
    f.msg = msg;
    const wait = Math.min(max, base * 2 ** (f.n - 1));
    f.next = this.now() + wait;
    this.syncFail.set(row.unit_id, f);
    if (f.logged !== msg || f.n <= limit) {
      f.logged = msg;
      this.log(`sync ${row.unit_id} failed (${f.n}/${limit}): ${msg}; retry in ${Math.round(wait / 1000)}s`);
    }
    if (f.n >= limit && !f.marked) {
      f.marked = true;
      this.overlaySyncError(row);
      this.log(`sync ${row.unit_id}: giving up after ${limit} failures; card marked needs_attention`);
      const known = this.unitThread.get(row.unit_id);
      const thread = row.thread_id || known?.thread;
      const card = row.card_message_id || known?.card;
      if (thread) {
        try {
          if (card) {
            await this.discord.editMessage(thread, card, { ...this.card(row), allowed_mentions: { parse: [] } });
            this.cardSig.set(row.unit_id, this.sig(row));
          }
          await this.say(thread, `Could not sync this item with the intake worker after ${limit} tries: ${msg}. Still retrying every ${Math.round(max / 60000)} min; fix the cause and it will recover on its own.`);
        } catch (err) {
          this.log(`sync ${row.unit_id}: could not mark the card: ${err instanceof Error ? err.message.slice(0, 100) : err}`);
        }
      }
    }
    return budget;
  }

  /** Reconcile one row immediately (used after staff approve/reject instead of waiting for the next tick). */
  private async syncUnit(row: IntakeRow, opts: { force?: boolean } = {}): Promise<void> {
    this.rows = [...this.rows.filter((r) => r.unit_id !== row.unit_id), row];
    if (opts.force) this.syncFail.delete(row.unit_id);
    await this.reconcile(row, 1);
  }

  private async reconcile(row: IntakeRow, budget: number): Promise<number> {
    if (row.thread_id) {
      const prev = this.unitThread.get(row.unit_id);
      this.unitThread.set(row.unit_id, { thread: row.thread_id, card: row.card_message_id ?? prev?.card });
    }
    const known = this.unitThread.get(row.unit_id);
    if (!row.thread_id && known) {
      row.thread_id = known.thread;
      row.card_message_id = row.card_message_id || known.card;
      await this.worker.bind(row.unit_id, {
        thread_id: known.thread,
        ...(row.card_message_id ? { card_message_id: row.card_message_id } : {}),
      });
    }
    if (!row.thread_id) {
      if (this.uploadsInFlight > 0 || row.state === "skipped") return budget;
      const t = await this.discordCreateUnitThread(row);
      if (t) {
        const parent = row.crop_parent || row.split_from || row.parent_unit;
        const pr = parent ? this.rows.find((r) => r.unit_id === parent) : undefined;
        if (pr?.thread_id) await this.say(pr.thread_id, `New item from this photo set: <#${t}> (${row.label ?? row.unit_id})`);
      }
      return budget;
    }
    const sig = this.sig(row);
    if (!row.card_message_id) {
      const m = await this.discord.postMessage(row.thread_id, { ...this.card(row), allowed_mentions: { parse: [] } });
      row.card_message_id = m.id;
      this.unitThread.set(row.unit_id, { thread: row.thread_id, card: m.id });
      this.cardSig.set(row.unit_id, sig);
      await this.worker.bind(row.unit_id, { card_message_id: m.id });
    } else if (this.cardSig.get(row.unit_id) !== sig && budget > 0) {
      await this.discord.editMessage(row.thread_id, row.card_message_id, { ...this.card(row), allowed_mentions: { parse: [] } });
      this.cardSig.set(row.unit_id, sig);
      budget--;
    }

    const ack = Math.max(row.problem_ack_seq ?? 0, this.problemAck.get(row.unit_id) ?? 0);
    const fresh = row.problems.filter((p) => p.seq > ack);
    if (fresh.length) {
      const pm = buildProblemMessage(row, fresh);
      await this.say(row.thread_id, pm.content, { components: pm.components });
      const top = Math.max(...fresh.map((p) => p.seq));
      row.problem_ack_seq = top;
      this.problemAck.set(row.unit_id, top);
      await this.worker.bind(row.unit_id, { problem_ack_seq: top });
    }

    await this.reconcileDraft(row);
    await this.notifyTransition(row);
    return budget;
  }

  private async reconcileDraft(row: IntakeRow): Promise<void> {
    if (!row.thread_id) return;
    if (this.drafts.isApproved(row.unit_id)) return;
    const sig = JSON.stringify([row.title, row.list_price, row.qty_on_hand, row.condition_id, row.category_id, row.ebay_sku, row.photos]);
    const pending = this.drafts.isPending(row.unit_id);
    if (row.state === "drafted" && pending && this.draftSigPosted.get(row.unit_id) === sig) {
      row.state = "awaiting_thumbs_up";
      await this.worker.bind(row.unit_id, { state: "awaiting_thumbs_up" });
      return;
    }
    const needsPost = row.state === "drafted" || (row.state === "awaiting_thumbs_up" && !pending);
    if (!needsPost) return;
    const wait = this.draftBackoff.get(row.unit_id) ?? 0;
    if (wait > this.now()) return;
    if (row.draft_message_id) await this.drafts.supersede(row);
    const r = await this.drafts.post(row);
    if (!r.ok) {
      this.draftBackoff.set(row.unit_id, this.now() + 60_000);
      this.log(`draft post failed ${row.unit_id}: ${(r.error ?? "").slice(0, 100)}`);
      await this.say(row.thread_id, `Could not post the draft for thumbs-up (${(r.error ?? "error").slice(0, 120)}). Will retry.`);
      return;
    }
    row.state = "awaiting_thumbs_up";
    this.draftSigPosted.set(row.unit_id, sig);
    row.draft_message_id = r.messageId;
    await this.worker.bind(row.unit_id, {
      state: "awaiting_thumbs_up",
      draft_message_id: r.messageId ?? "",
    });
    await this.say(
      row.thread_id,
      `Draft posted for staff thumbs-up${r.channelId ? ` in <#${r.channelId}>` : ""}. Nothing is listed until a thumbs-up, and listing stays gated.`
    );
  }

  private async notifyTransition(row: IntakeRow): Promise<void> {
    const prev = this.lastState.get(row.unit_id);
    this.lastState.set(row.unit_id, String(row.state));
    if (!prev || prev === row.state || !row.thread_id) return;
    if (row.state === "approved") {
      await this.say(
        row.thread_id,
        this.cfg.listEnabled()
          ? "Approved by staff. Listing is enabled; the publish queue decides next."
          : "Approved by staff. Listing is gated (EBAY_LIST_ENABLED=0): nothing was listed."
      );
    } else if (row.state === "held") {
      await this.say(row.thread_id, "Held by staff (not approved). Edit fields or photos here to send it back for review.");
    } else if (row.state === "listed") {
      const links = listingLinks(row);
      await this.say(
        row.thread_id,
        `Live${row.ebay_item_id ? ` (eBay item ${row.ebay_item_id})` : ""}.${links.length ? ` ${links.join(" · ")}` : ""}`
      );
    } else if (row.state === "needs_attention") {
      const why = row.problems.length ? row.problems.map((p) => p.text).join("; ") : "see the card";
      await this.say(row.thread_id, `Needs attention: ${why}. Reply \`field:value\` or send photos.`);
    }
  }

  private loadBoardState(): void {
    const file = this.cfg.boardStateFile;
    if (!file || this.boardMessageId) return;
    try {
      if (!existsSync(file)) return;
      const parsed = JSON.parse(readFileSync(file, "utf8")) as { messageId?: unknown; channelId?: unknown };
      if (parsed.channelId === this.cfg.intakeChannelId && typeof parsed.messageId === "string" && parsed.messageId) {
        this.boardMessageId = parsed.messageId;
      }
    } catch {
      // Corrupt state is non-fatal: the next refresh posts one replacement board.
    }
  }

  private saveBoardState(): void {
    const file = this.cfg.boardStateFile;
    if (!file || !this.boardMessageId) return;
    try {
      mkdirSync(dirname(file), { recursive: true });
      const tmp = `${file}.tmp`;
      writeFileSync(tmp, `${JSON.stringify({ channelId: this.cfg.intakeChannelId, messageId: this.boardMessageId })}\n`, "utf8");
      renameSync(tmp, file);
    } catch (e) {
      this.log(`board state save failed: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
    }
  }

  async refreshBoard(): Promise<void> {
    const ch = this.cfg.intakeChannelId;
    const embed = buildBoardEmbed(this.rows);
    this.loadBoardState();
    const sig = JSON.stringify((embed as { description?: string }).description);
    if (!this.boardMessageId) {
      try {
        const pins = await this.discord.listPins(ch);
        const mine = pins.find(
          (p) => isBoardMessage(p) && (!this.botUserId || !p.author?.id || p.author.id === this.botUserId)
        );
        if (mine) this.boardMessageId = mine.id;
      } catch (e) {
        this.log(`pins lookup failed: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
      }
    }
    if (!this.boardMessageId && !this.rows.some((r) => r.state !== "skipped")) return;
    try {
      if (!this.boardMessageId) {
        const m = await this.discord.postMessage(ch, { embeds: [embed], allowed_mentions: { parse: [] } });
        this.boardMessageId = m.id;
        this.boardSig = sig;
        this.saveBoardState();
        await this.discord.pin(ch, m.id).catch(() => undefined);
      } else if (sig !== this.boardSig) {
        await this.discord.editMessage(ch, this.boardMessageId, { embeds: [embed] });
        this.boardSig = sig;
      }
    } catch (e) {
      this.boardMessageId = undefined;
      this.boardSig = "";
      const msg = e instanceof Error ? e.message : String(e);
      if (/\b404\b|Unknown Message/.test(msg) && this.cfg.boardStateFile) {
        try {
          unlinkSync(this.cfg.boardStateFile);
        } catch {
          // already gone
        }
      }
      this.log(`board update failed (${BOARD_MARKER}): ${msg.slice(0, 100)}`);
    }
  }

  counts(): Record<string, number> {
    return boardCounts(this.rows);
  }
}
