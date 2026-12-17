/**
 * Real adapters for the intake gateway: Discord REST, attachment spool, draft gate.
 * Secrets come from env only and are never logged.
 */
import { mkdir, writeFile } from "node:fs/promises";
import path from "node:path";
import { WorkerClient, type SpooledFile } from "./intake-client";
import {
  IntakeGateway,
  type DiscordApi,
  type DiscordAttachment,
  type DraftGate,
  type FileStore,
  type IntakeConfig,
} from "./intake-gateway";
import { missingLine, type IntakeRow } from "./intake-ui";
import {
  defaultListingsChannel,
  deleteUnitOnReject,
  draftPrerequisiteIssues,
  enqueuePublish,
  getDraftByUnit,
  isApprovedDraft,
  listEnabled,
  markAwaitingApproval,
  normalizeDraftInput,
  patchUnitStatusOnDecision,
  persistDrafts,
  registerPendingDraft,
  resolveDraft,
  REACTION_APPROVE,
  staffRoleIds,
  updateDraftMessage,
} from "./listing-draft-approval";
import { logOpsEvent } from "./ops-log";

const API = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";
const CDN_HOSTS = new Set(["cdn.discordapp.com", "media.discordapp.net"]);
const DEFAULT_SPOOL = "/opt/s-mart-discord-ops/intake/spool";

export class RestDiscord implements DiscordApi {
  constructor(private readonly token: string) {}

  private async req(method: string, url: string, body?: unknown, auth = true, attempt = 0): Promise<any> {
    const res = await fetch(url, {
      method,
      headers: {
        ...(auth ? { Authorization: `Bot ${this.token}` } : {}),
        ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (res.status === 429 && attempt < 2) {
      const j = (await res.json().catch(() => ({}))) as { retry_after?: number };
      await new Promise((r) => setTimeout(r, Math.min(5000, Math.ceil((j.retry_after ?? 1) * 1000))));
      return this.req(method, url, body, auth, attempt + 1);
    }
    if (!res.ok) {
      const text = await res.text().catch(() => "");
      throw new Error(`discord ${method} ${url.replace(API, "").replace(/\/webhooks\/\d+\/[^/]+/, "/webhooks/…")} ${res.status} ${text.slice(0, 120)}`);
    }
    if (res.status === 204) return {};
    return res.json().catch(() => ({}));
  }

  postMessage(channelId: string, body: Record<string, unknown>) {
    return this.req("POST", `${API}/channels/${channelId}/messages`, body) as Promise<{ id: string }>;
  }
  async editMessage(channelId: string, messageId: string, body: Record<string, unknown>) {
    await this.req("PATCH", `${API}/channels/${channelId}/messages/${messageId}`, body);
  }
  startThreadFromMessage(channelId: string, messageId: string, name: string) {
    return this.req("POST", `${API}/channels/${channelId}/messages/${messageId}/threads`, {
      name,
      auto_archive_duration: 10080,
    }) as Promise<{ id: string }>;
  }
  createThread(channelId: string, name: string) {
    return this.req("POST", `${API}/channels/${channelId}/threads`, {
      name,
      type: 11,
      auto_archive_duration: 10080,
    }) as Promise<{ id: string }>;
  }
  async archiveThread(threadId: string) {
    await this.req("PATCH", `${API}/channels/${threadId}`, { archived: true });
  }
  async pin(channelId: string, messageId: string) {
    await this.req("PUT", `${API}/channels/${channelId}/pins/${messageId}`);
  }
  async listPins(channelId: string) {
    return ((await this.req("GET", `${API}/channels/${channelId}/pins`)) as Array<{
      id: string;
      author?: { id?: string };
      embeds?: Array<{ footer?: { text?: string } }>;
    }>) ?? [];
  }
  async editOriginal(appId: string, token: string, body: Record<string, unknown>) {
    await this.req("PATCH", `${API}/webhooks/${appId}/${token}/messages/@original`, body, false);
  }
  async followup(appId: string, token: string, body: Record<string, unknown>) {
    await this.req("POST", `${API}/webhooks/${appId}/${token}`, body, false);
  }
}

export class SpoolStore implements FileStore {
  constructor(
    private readonly dir: string,
    private readonly maxBytes = Number(process.env.INTAKE_MAX_ATTACHMENT_BYTES || 25 * 1024 * 1024)
  ) {}

  async save(messageKey: string, index: number, att: DiscordAttachment): Promise<SpooledFile | { error: string }> {
    let host = "";
    try {
      const u = new URL(att.url);
      host = u.protocol === "https:" ? u.hostname : "";
    } catch {
      host = "";
    }
    if (!CDN_HOSTS.has(host)) return { error: "attachment is not hosted on the Discord CDN" };
    if (att.size && att.size > this.maxBytes) return { error: `too large (${Math.round(att.size / 1048576)} MB)` };
    const res = await fetch(att.url);
    if (!res.ok) return { error: `download failed (${res.status})` };
    const buf = Buffer.from(await res.arrayBuffer());
    if (buf.length > this.maxBytes) return { error: "too large" };
    const safe =
      att.filename
        .replace(/[^A-Za-z0-9._-]/g, "_")
        .replace(/\.{2,}/g, ".")
        .replace(/^\.+/, "")
        .slice(0, 80) || "photo.jpg";
    const folder = path.join(this.dir, messageKey.replace(/[^A-Za-z0-9_-]/g, "_"));
    await mkdir(folder, { recursive: true });
    const file = path.join(folder, `${index + 1}-${safe}`);
    await writeFile(file, buf);
    return {
      filename: att.filename,
      content_type: att.content_type || "image/jpeg",
      size: buf.length,
      path: file,
    };
  }
}

export class ListingGate implements DraftGate {
  constructor(private readonly token: string) {}

  isPending(unitId: string): boolean {
    return getDraftByUnit(unitId)?.status === "pending";
  }

  isApproved(unitId: string): boolean {
    return isApprovedDraft(unitId);
  }

  async post(row: IntakeRow) {
    const missing = draftPrerequisiteIssues({ title: row.title, price: row.list_price, imageUrls: row.photos });
    if (missing.length) return { ok: false, error: `draft needs ${missing.join(", ")}` };
    const n = normalizeDraftInput({
      unitId: row.unit_id,
      sku: row.ebay_sku,
      title: row.title,
      price: row.list_price,
      qty: row.qty_on_hand,
      condition: row.condition_id,
      fields: {
        category: row.category_id ?? null,
        item_type: row.is_lot ? "lot" : (row.item_type ?? null),
        source: "discord intake",
        thread: row.thread_id ? `<#${row.thread_id}>` : null,
        ...(missingLine(row.missing) ? { warning: missingLine(row.missing) } : {}),
        ...(row.price_note ? { price_source: row.price_note } : {}),
        ...(row.qty_note ? { count: row.qty_note } : {}),
      },
      imageUrls: row.photos,
    }, { lenient: true });
    if (!n.ok) return { ok: false, error: n.error };
    const channelId = row.thread_id || process.env.DISCORD_CHANNEL_INTAKE?.trim() || defaultListingsChannel() || "";
    registerPendingDraft({ input: n.draft, channelId, messageId: row.card_message_id ?? undefined });
    const mark = await markAwaitingApproval(row.unit_id);
    if (!mark.ok) console.error(`[intake] pending_approval status not written for ${row.unit_id}: ${mark.message}`);
    logOpsEvent({
      actor: "intake",
      action: "drafted (awaiting approval in #intake)",
      target: row.unit_id,
      detail: row.title ?? undefined,
    });
    return { ok: true, messageId: row.card_message_id ?? undefined, channelId };
  }

  async supersede(row: IntakeRow): Promise<void> {
    const d = getDraftByUnit(row.unit_id);
    if (!d?.messageId || d.status !== "pending") return;
    d.status = "held";
    d.sorPatch = { attempted: false, stubbed: true, enabled: false, message: "superseded by an edit in #intake" };
    await updateDraftMessage({ token: this.token, channelId: d.channelId, messageId: d.messageId, draft: d }).catch(() => undefined);
  }
}

export function intakeEnabled(): boolean {
  return Boolean(process.env.DISCORD_CHANNEL_INTAKE?.trim());
}

export function createIntakeGateway(token: string, appId: string, forwardAgent?: IntakeConfig["forwardAgent"]): IntakeGateway | undefined {
  const channel = process.env.DISCORD_CHANNEL_INTAKE?.trim();
  if (!channel) return undefined;
  const bearer = process.env.INTAKE_WORKER_BEARER || process.env.DISCORD_CHANNEL_BEARER || "";
  if (!bearer) {
    console.error("[intake] INTAKE_WORKER_BEARER (or DISCORD_CHANNEL_BEARER) unset; #intake disabled");
    return undefined;
  }
  const worker = new WorkerClient(process.env.INTAKE_WORKER_URL || "http://127.0.0.1:8788", bearer);
  return new IntakeGateway(
    new RestDiscord(token),
    worker,
    new SpoolStore(process.env.INTAKE_SPOOL_DIR || DEFAULT_SPOOL),
    new ListingGate(token),
    {
      intakeChannelId: channel,
      appId,
      staffRoleIds: staffRoleIds(),
      listingsChannelId: defaultListingsChannel() || undefined,
      publishFailure: (unitId) => {
        const d = getDraftByUnit(unitId);
        return d?.status === "publish_failed" ? d.publish?.message || "unknown error" : undefined;
      },
      boardStateFile: process.env.INTAKE_BOARD_STATE || "/opt/s-mart-discord-ops/state/intake-board.json",
      listEnabled,
      forwardAgent,
      onApproveReject: async ({ action, unitId, userId, actorTag }) => {
        if (action === "reject") {
          const del = await deleteUnitOnReject(unitId);
          const existing = getDraftByUnit(unitId);
          if (existing) {
            existing.status = "held";
            existing.resolvedAt = Date.now();
            existing.resolvedBy = { id: userId, tag: actorTag, emoji: "❌" };
            persistDrafts();
          }
          logOpsEvent({
            actor: actorTag,
            action: "rejected & deleted",
            target: unitId,
            detail: del.mode,
          });
          return {
            ok: del.ok,
            state: "rejected",
            message: del.ok
              ? `Rejected and deleted \`${unitId}\` (${del.mode}).`
              : `Reject delete failed for \`${unitId}\`: ${del.message}`,
          };
        }

        const resolved = resolveDraft({ unitId, action: 'approve', userId, userTag: actorTag, emoji: REACTION_APPROVE });
        if (!resolved.ok) {
          const reason = resolved.error === 'unknown draft' ? 'No draft found. Re-post the draft for review.' : resolved.error;
          return { ok: false, state: 'approved', message: `Cannot approve ${unitId}: ${reason}` };
        }
        const { draft } = resolved;
        const sorPatch = await patchUnitStatusOnDecision(draft, 'approve');
        if (sorPatch.blocked) {
          draft.status = 'pending';
          delete draft.resolvedAt;
          delete draft.resolvedBy;
          persistDrafts();
          return { ok: false, state: 'approved', message: sorPatch.message };
        }
        await enqueuePublish(draft);
        persistDrafts();
        logOpsEvent({
          actor: actorTag,
          action: "approved",
          target: unitId,
          detail: draft.publish?.message,
        });
        return {
          ok: true,
          state: "approved",
          message: `Approved \`${unitId}\` (${sorPatch.message}; ${draft.publish?.message ?? "queued"}).`,
        };
      },
    }
  );
}
