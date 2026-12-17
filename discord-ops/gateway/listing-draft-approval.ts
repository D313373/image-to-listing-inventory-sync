/**
 * Discord listing-draft thumbs-up publish gate (gateway-native).
 *
 * Flow (before any marketplace list/publish API call):
 *   1. Prep worker POSTs a ready draft to /v1/listing-draft
 *   2. Gateway posts an embed to #listings (+ seeds 👍 / ❌)
 *   3. Staff 👍 → approve → PATCH unit status on API SoR → enqueue publish
 *      (marketplace stubbed while EBAY_LIST_ENABLED≠1)
 *   4. Staff ❌ → hold/reject → PATCH held on API SoR — never publish
 *
 * Rules:
 *   - One qualifying staff 👍 is enough.
 *   - ❌ holds/rejects (no publish).
 *   - Bots never count. Optional DISCORD_STAFF_ROLE_IDS restrict who counts.
 *   - Listing-edit UX (`le:` custom_ids) is unrelated — do not mix.
 *   - S-Mart API is SoR; never invent draft fields or publish success.
 *   - Inventory writes only via PATCH /v1/units/{id} — never raw Postgres.
 */

import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { channelId as namedChannel } from "./channels";

const approvalsFallback = (): string => namedChannel("listings") || namedChannel("approvals");

const DISCORD_API = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";

const API_BASE =
  process.env.S_MART_API_BASE?.replace(/\/$/, "") ||
  "https://api.example.com/v1";

/** Unicode reactions staff click on the draft card. */
export const REACTION_APPROVE = "👍";
export const REACTION_REJECT = "❌";

/** Draft-card button custom_ids: `ldr:ok|no:<unitId>` (the message id picks the draft; the unit id is a fallback hint). */
export const DRAFT_BTN_PREFIX = "ldr:";
export const DRAFT_BTN_APPROVE_LABEL = "Approve for listing";
export const DRAFT_BTN_REJECT_LABEL = "Reject";
export const DRAFT_BTN_RETRY_LABEL = "Retry publish";

export type DraftStatus =
  | "pending"
  | "approved"
  | "held"
  | "publish_stubbed"
  | "publish_enqueued"
  | "published"
  | "publish_failed";

export type DraftFields = Record<string, string | number | boolean | null>;

export type ListingDraftInput = {
  unitId: string;
  sku?: string;
  title: string;
  price: string;
  qty: string;
  condition?: string;
  /** Extra key fields shown on the embed (category, item_type, etc.). */
  fields?: DraftFields;
  /** Public image URLs for thumbnails (first used as embed thumbnail; up to 4 image embeds). */
  imageUrls?: string[];
  /** Override post channel (default DISCORD_CHANNEL_LISTINGS). */
  channelId?: string;
};

export type PendingDraft = {
  unitId: string;
  sku?: string;
  title: string;
  price: string;
  qty: string;
  condition?: string;
  fields: DraftFields;
  imageUrls: string[];
  channelId: string;
  messageId?: string;
  status: DraftStatus;
  createdAt: number;
  resolvedAt?: number;
  resolvedBy?: { id: string; tag?: string; emoji: string };
  publish?: {
    attempted: boolean;
    stubbed: boolean;
    enabled: boolean;
    status?: number;
    message: string;
    /** Set once eBay + the units API both say live. */
    listingId?: string;
    offerId?: string;
    ebayUrl?: string;
    storeUrl?: string;
  };
  /** Inventory SoR status PATCH result (independent of EBAY_LIST_ENABLED). */
  sorPatch?: {
    attempted: boolean;
    stubbed: boolean;
    enabled: boolean;
    field?: string;
    value?: string;
    httpStatus?: number;
    message: string;
    /** True when 👍 was refused because the unit is missing listing fields. */
    blocked?: boolean;
    missing?: string[];
  };
};

/** Unit.status after staff 👍 — pre-marketplace, inventory SoR only. */
export const SOR_STATUS_APPROVED = "ready_to_list";
/** Unit.status after staff ❌. */
export const SOR_STATUS_HELD = "held";
/** Unit.status while a draft card is waiting for staff (intake + #listings). */
export const SOR_STATUS_PENDING = "pending_approval";

type DraftStore = {
  byUnit: Map<string, PendingDraft>;
  byMessage: Map<string, string>; // messageId → unitId
};

const store: DraftStore = {
  byUnit: new Map(),
  byMessage: new Map(),
};

function now(): number {
  return Date.now();
}

let statePath = "";

/**
 * Keep pending drafts across gateway restarts (a deploy must not orphan the 👍 on cards already in #listings).
 * Called once from the gateway's main(); tests never call it, so they never touch the disk.
 */
export function initDraftPersistence(path: string): { loaded: number; error?: string } {
  statePath = path;
  try {
    if (!existsSync(path)) return { loaded: 0 };
    const raw = JSON.parse(readFileSync(path, "utf8")) as { drafts?: PendingDraft[] };
    const cutoff = now() - 7 * 86_400_000;
    let loaded = 0;
    for (const d of raw.drafts ?? []) {
      if (!d?.unitId || (d.resolvedAt ?? d.createdAt) < cutoff) continue;
      store.byUnit.set(d.unitId, d);
      if (d.messageId) store.byMessage.set(d.messageId, d.unitId);
      loaded++;
    }
    return { loaded };
  } catch (e) {
    return { loaded: 0, error: e instanceof Error ? e.message.slice(0, 120) : String(e) };
  }
}

/** Best-effort atomic write; returns an error string (for one alert) instead of throwing. */
export function persistDrafts(): string | undefined {
  if (!statePath) return undefined;
  try {
    mkdirSync(dirname(statePath), { recursive: true });
    const tmp = `${statePath}.tmp`;
    writeFileSync(tmp, JSON.stringify({ saved_at: new Date(now()).toISOString(), drafts: [...store.byUnit.values()] }), "utf8");
    renameSync(tmp, statePath);
    return undefined;
  } catch (e) {
    return e instanceof Error ? e.message.slice(0, 120) : String(e);
  }
}

function apiToken(): string | undefined {
  const t =
    process.env.S_MART_API_TOKEN || process.env.S_MART_MCP_TOKEN;
  return t && t.length > 0 ? t : undefined;
}

export function listEnabled(): boolean {
  return process.env.EBAY_LIST_ENABLED === "1";
}

/**
 * When true (default), 👍/❌ PATCHes unit.status on S-Mart API.
 * Set LISTING_DRAFT_SOR_PATCH=0 to skip inventory write (Discord-only gate).
 * Independent of EBAY_LIST_ENABLED — marketplace list stays gated separately.
 */
export function sorStatusPatchEnabled(): boolean {
  return process.env.LISTING_DRAFT_SOR_PATCH !== "0";
}

export function approvedSorStatus(): string {
  const raw = process.env.LISTING_DRAFT_APPROVED_STATUS?.trim();
  return raw && raw.length > 0 && raw.length <= 40
    ? raw
    : SOR_STATUS_APPROVED;
}

export function heldSorStatus(): string {
  const raw = process.env.LISTING_DRAFT_HELD_STATUS?.trim();
  return raw && raw.length > 0 && raw.length <= 40 ? raw : SOR_STATUS_HELD;
}

/** Status written while a draft awaits approval. LISTING_DRAFT_PENDING_STATUS=off|0 disables the write. */
export function pendingSorStatus(): string | null {
  const raw = process.env.LISTING_DRAFT_PENDING_STATUS?.trim();
  if (raw && /^(off|0|none|false)$/i.test(raw)) return null;
  return raw && raw.length > 0 && raw.length <= 40 ? raw : SOR_STATUS_PENDING;
}

/** Comma-separated role snowflakes. Empty = any non-bot guild member counts. */
export function staffRoleIds(): string[] {
  const raw = process.env.DISCORD_STAFF_ROLE_IDS ?? "";
  return raw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

export function defaultListingsChannel(): string {
  return approvalsFallback();
}

export function getDraftByUnit(unitId: string): PendingDraft | undefined {
  return store.byUnit.get(unitId);
}

export function getDraftByMessage(messageId: string): PendingDraft | undefined {
  const unitId = store.byMessage.get(messageId);
  if (!unitId) return undefined;
  return store.byUnit.get(unitId);
}

export function listPendingDrafts(): PendingDraft[] {
  return [...store.byUnit.values()].filter((d) => d.status === "pending");
}

export function listAllDrafts(): PendingDraft[] {
  return [...store.byUnit.values()];
}

const SOR_LAG_GRACE_MS = 120_000;
const APPROVED_STATUSES: ReadonlySet<DraftStatus> = new Set([
  "approved",
  "publish_stubbed",
  "publish_enqueued",
  "published",
  "publish_failed",
]);

/**
 * True once staff approved this unit's draft: intake must treat the unit as locked (edit via #listings).
 * The Discord-side decision is authoritative immediately; after the grace window a successful inventory
 * PATCH hands authority to the unit status itself, so an operator who resets the status can re-intake it.
 */
export function isApprovedDraft(unitId: string, at: number = now()): boolean {
  const d = store.byUnit.get(unitId);
  if (!d || !APPROVED_STATUSES.has(d.status)) return false;
  const sorOk =
    d.sorPatch?.attempted === true &&
    typeof d.sorPatch.httpStatus === "number" &&
    d.sorPatch.httpStatus >= 200 &&
    d.sorPatch.httpStatus < 300;
  if (!sorOk) return true;
  return at - (d.resolvedAt ?? 0) < SOR_LAG_GRACE_MS;
}

/** Test helper. */
export function _resetDraftsForTests(): void {
  store.byUnit.clear();
  store.byMessage.clear();
}

/**
 * A listing draft needs a name, a real price and at least one photo. Package weight/dimensions
 * are deliberately not required here: they stay optional until eBay's publish checks demand them.
 */
export function draftPrerequisiteIssues(input: {
  title?: unknown;
  price?: unknown;
  imageUrls?: unknown;
}): string[] {
  const issues: string[] = [];
  const title = sanitizeListingTitle(input.title);
  if (!title || /^\(no title yet\)(?:\s|$)/i.test(title)) issues.push("name");
  const rawPrice = String(input.price ?? "").replace(/[$,\s]/g, "");
  const price = Number(rawPrice);
  if (!rawPrice || !Number.isFinite(price) || price <= 0) issues.push("price");
  const images = Array.isArray(input.imageUrls) ? input.imageUrls : [];
  if (!images.some((u) => /^https?:\/\/\S+$/i.test(String(u ?? "").trim()))) issues.push("photo");
  return issues;
}

export function normalizeDraftInput(
  body: Record<string, unknown>,
  opts: { lenient?: boolean } = {}
): { ok: true; draft: ListingDraftInput } | { ok: false; error: string } {
  const unitId = String(
    body.unitId ?? body.unit_id ?? body.id ?? ""
  ).trim();
  let title = String(body.title ?? "").trim();
  let price = String(body.price ?? body.list_price ?? "").trim();
  let qty = String(body.qty ?? body.quantity ?? body.qty_on_hand ?? "").trim();
  if (!unitId) return { ok: false, error: "unitId required" };
  if (opts.lenient) {
    title = title || `(no title yet) ${unitId}`;
    price = price || "not set";
    qty = qty || "1";
  }
  if (!title) return { ok: false, error: "title required" };
  if (!price) return { ok: false, error: "price required" };
  if (!qty) return { ok: false, error: "qty required" };

  const skuRaw = body.sku ?? body.unit_sku;
  const conditionRaw = body.condition;
  const channelRaw = body.channelId ?? body.channel_id ?? body.channel;

  let fields: DraftFields = {};
  if (body.fields && typeof body.fields === "object" && !Array.isArray(body.fields)) {
    for (const [k, v] of Object.entries(body.fields as Record<string, unknown>)) {
      if (
        typeof v === "string" ||
        typeof v === "number" ||
        typeof v === "boolean" ||
        v === null
      ) {
        fields[k] = v;
      } else if (v != null) {
        fields[k] = String(v);
      }
    }
  }

  const imageUrls: string[] = [];
  const rawImages = body.imageUrls ?? body.image_urls ?? body.images;
  if (Array.isArray(rawImages)) {
    for (const u of rawImages) {
      const s = String(u ?? "").trim();
      if (s.startsWith("http://") || s.startsWith("https://")) {
        imageUrls.push(s);
      }
    }
  }

  if (!opts.lenient) {
    const missing = draftPrerequisiteIssues({ title, price, imageUrls });
    if (missing.length) return { ok: false, error: `draft needs ${missing.join(", ")}` };
  }

  return {
    ok: true,
    draft: {
      unitId,
      sku: skuRaw != null && String(skuRaw).trim() !== "" ? String(skuRaw) : undefined,
      title,
      price,
      qty,
      condition:
        conditionRaw != null && String(conditionRaw).trim() !== ""
          ? String(conditionRaw)
          : undefined,
      fields,
      imageUrls,
      channelId:
        channelRaw != null && String(channelRaw).trim() !== ""
          ? String(channelRaw).trim()
          : undefined,
    },
  };
}

/**
 * Reaction decision rules (pure).
 * Returns null if the reaction should be ignored.
 */
export function evaluateReaction(args: {
  emojiName: string | null | undefined;
  userId: string;
  isBot?: boolean;
  memberRoleIds?: string[];
  staffRoleIds?: string[];
  currentStatus: DraftStatus;
}):
  | { action: "approve" | "hold"; emoji: string }
  | { action: "ignore"; reason: string } {
  if (args.currentStatus !== "pending" && args.currentStatus !== "publish_failed") {
    return { action: "ignore", reason: "already resolved" };
  }
  if (args.isBot) {
    return { action: "ignore", reason: "bot" };
  }
  if (!args.userId) {
    return { action: "ignore", reason: "missing user" };
  }

  const roles = args.staffRoleIds ?? staffRoleIds();
  if (roles.length > 0) {
    const memberRoles = args.memberRoleIds ?? [];
    const ok = roles.some((r) => memberRoles.includes(r));
    if (!ok) {
      return { action: "ignore", reason: "not staff role" };
    }
  }

  const name = String(args.emojiName ?? "");
  const retrying = args.currentStatus === "publish_failed";
  // Discord may send unicode name or short names for standard emoji.
  if (
    name === REACTION_APPROVE ||
    name === "👍" ||
    name === "+1" ||
    name === "thumbsup"
  ) {
    return { action: "approve", emoji: REACTION_APPROVE };
  }
  if (retrying) {
    return { action: "ignore", reason: "only 👍 retries a failed publish" };
  }
  if (
    name === REACTION_REJECT ||
    name === "❌" ||
    name === "x" ||
    name === "X" ||
    name === "no_entry"
  ) {
    return { action: "hold", emoji: REACTION_REJECT };
  }
  return { action: "ignore", reason: "irrelevant emoji" };
}

export function buildDraftEmbeds(draft: ListingDraftInput | PendingDraft): Array<
  Record<string, unknown>
> {
  const fieldLines: Array<{ name: string; value: string; inline: boolean }> = [
    { name: "Price", value: /^\d+(\.\d+)?$/.test(String(draft.price)) ? `$${draft.price}` : String(draft.price), inline: true },
    { name: "Qty", value: String(draft.qty), inline: true },
    {
      name: "Condition",
      value: draft.condition?.trim() ? draft.condition : "—",
      inline: true,
    },
    { name: "Unit", value: `\`${draft.unitId}\``, inline: true },
  ];
  if (draft.sku) {
    fieldLines.push({ name: "SKU", value: `\`${draft.sku}\``, inline: true });
  }

  const extra = draft.fields ?? {};
  for (const [k, v] of Object.entries(extra)) {
    if (fieldLines.length >= 20) break;
    fieldLines.push({
      name: k.slice(0, 256),
      value: String(v ?? "—").slice(0, 1024) || "—",
      inline: true,
    });
  }

  const images = draft.imageUrls ?? [];
  const main: Record<string, unknown> = {
    title: `Draft ready — review before list`.slice(0, 256),
    description: [
      `**${draft.title.slice(0, 200)}**`,
      "",
      `Press **${DRAFT_BTN_APPROVE_LABEL}** (or react **👍**) to approve · **${DRAFT_BTN_REJECT_LABEL}** (or **❌**) to hold.`,
      "_No marketplace list until staff approve._",
    ].join("\n"),
    color: 0x2f6fed,
    fields: fieldLines,
    footer: { text: "S-Mart · listing draft gate · API SoR" },
    timestamp: new Date().toISOString(),
  };
  if (images[0]) {
    main.thumbnail = { url: images[0] };
  }

  const embeds: Array<Record<string, unknown>> = [main];
  // Extra image planes (thumbs) — Discord allows up to 10 embeds; keep ≤4 extras.
  for (const url of images.slice(0, 4)) {
    if (embeds.length >= 5) break;
    embeds.push({ url: images[0], image: { url } });
  }
  return embeds;
}

export function formatDraftContent(
  draft: PendingDraft,
  note?: string
): string {
  const statusLine =
    draft.status === "pending"
      ? "**PENDING** staff review"
      : draft.status === "published"
        ? `**LIVE** (approved by <@${draft.resolvedBy?.id}> ${draft.resolvedBy?.emoji ?? "👍"})`
        : draft.status === "approved" ||
          draft.status === "publish_stubbed" ||
          draft.status === "publish_enqueued"
        ? `**APPROVED** by <@${draft.resolvedBy?.id}> ${draft.resolvedBy?.emoji ?? "👍"}`
        : draft.status === "held"
          ? `**HELD** by <@${draft.resolvedBy?.id}> ${draft.resolvedBy?.emoji ?? "❌"}`
          : `**PUBLISH FAILED** (approved by <@${draft.resolvedBy?.id}>) · press **Retry publish** (or react 👍)`;

  const lines = [
    statusLine,
    `\`${draft.unitId}\`${draft.sku ? ` · \`${draft.sku}\`` : ""} · $${draft.price} · qty ${draft.qty}`,
  ];
  if (draft.sorPatch?.message) lines.push(draft.sorPatch.message);
  if (draft.publish?.message) lines.push(draft.publish.message);
  if (draft.status === "published") {
    const links = [
      draft.publish?.ebayUrl ? `[eBay listing](${draft.publish.ebayUrl})` : "",
      draft.publish?.storeUrl ? `[S-Mart store](${draft.publish.storeUrl})` : "",
    ].filter(Boolean);
    if (links.length) lines.push(links.join(" · "));
  }
  if (note) lines.push(note);
  return lines.join("\n");
}

export type DraftComponents = Array<Record<string, unknown>>;

export function draftButtonId(action: "ok" | "no", unitId: string): string {
  return `${DRAFT_BTN_PREFIX}${action}:${unitId}`.slice(0, 100);
}

export function parseDraftButtonId(
  customId: string
): { action: "approve" | "hold"; unitId: string } | null {
  if (!customId.startsWith(DRAFT_BTN_PREFIX)) return null;
  const m = /^(ok|no):(.*)$/.exec(customId.slice(DRAFT_BTN_PREFIX.length));
  if (!m) return null;
  return { action: m[1] === "ok" ? "approve" : "hold", unitId: m[2] };
}

/** Buttons for the #listings draft card: Approve/Reject while pending, Retry after a failed publish, none once resolved. */
export function draftComponents(draft: Pick<PendingDraft, "status" | "unitId">): DraftComponents {
  if (draft.status === "pending") {
    return [
      {
        type: 1,
        components: [
          { type: 2, style: 3, label: DRAFT_BTN_APPROVE_LABEL, custom_id: draftButtonId("ok", draft.unitId) },
          { type: 2, style: 4, label: DRAFT_BTN_REJECT_LABEL, custom_id: draftButtonId("no", draft.unitId) },
        ],
      },
    ];
  }
  if (draft.status === "publish_failed") {
    return [
      {
        type: 1,
        components: [{ type: 2, style: 1, label: DRAFT_BTN_RETRY_LABEL, custom_id: draftButtonId("ok", draft.unitId) }],
      },
    ];
  }
  return [];
}

/** Full message body (content + tinted embeds + buttons) for a draft in its current status. */
export function draftMessageBody(
  draft: PendingDraft,
  note?: string
): { content: string; embeds: Array<Record<string, unknown>>; components: DraftComponents } {
  const embeds = buildDraftEmbeds(draft);
  if (embeds[0]) {
    if (draft.status === "held" || draft.status === "publish_failed") embeds[0].color = 0xb00020;
    else if (draft.status !== "pending") embeds[0].color = 0x1a7f37;
  }
  return { content: formatDraftContent(draft, note), embeds, components: draftComponents(draft) };
}

export function registerPendingDraft(args: {
  input: ListingDraftInput;
  channelId: string;
  messageId?: string;
}): PendingDraft {
  // Replace any prior pending for same unit (re-post).
  const prior = store.byUnit.get(args.input.unitId);
  if (prior?.messageId) store.byMessage.delete(prior.messageId);

  const rec: PendingDraft = {
    unitId: args.input.unitId,
    sku: args.input.sku,
    title: args.input.title,
    price: args.input.price,
    qty: args.input.qty,
    condition: args.input.condition,
    fields: args.input.fields ?? {},
    imageUrls: args.input.imageUrls ?? [],
    channelId: args.channelId,
    messageId: args.messageId,
    status: "pending",
    createdAt: now(),
  };
  store.byUnit.set(rec.unitId, rec);
  if (args.messageId) store.byMessage.set(args.messageId, rec.unitId);
  persistDrafts();
  return rec;
}

export function resolveDraft(args: {
  unitId: string;
  action: "approve" | "hold";
  userId: string;
  userTag?: string;
  emoji: string;
}): { ok: true; draft: PendingDraft } | { ok: false; error: string } {
  const rec = store.byUnit.get(args.unitId);
  if (!rec) return { ok: false, error: "unknown draft" };
  const retry = rec.status === "publish_failed" && args.action === "approve";
  if (rec.status !== "pending" && !retry) {
    return { ok: false, error: `already ${rec.status}` };
  }
  if (args.action === 'approve') {
    const review = reviewListingTitle(rec.title, [rec.fields?.mpn, rec.fields?.MPN, rec.fields?.Model, rec.fields?.['Manufacturer Part Number']]);
    if (review.issue) return { ok: false, error: review.issue };
    const missing = draftPrerequisiteIssues({ title: review.title, price: rec.price, imageUrls: rec.imageUrls });
    if (missing.length) return { ok: false, error: `Draft needs ${missing.join(', ')} before approval.` };
    rec.title = review.title;
  }
  rec.status = args.action === "approve" ? "approved" : "held";
  rec.resolvedAt = now();
  rec.resolvedBy = {
    id: args.userId,
    tag: args.userTag,
    emoji: args.emoji,
  };
  persistDrafts();
  return { ok: true, draft: rec };
}

/**
 * Off by default: the staff thumbs-up is the review gate and intake drafts proceed with what is known. Set
 * LISTING_DRAFT_REQUIRE_FIELDS=1 to refuse a 👍 on incomplete units. The real eBay publish step keeps its own requirements.
 */
export function requireFieldsEnabled(): boolean {
  return process.env.LISTING_DRAFT_REQUIRE_FIELDS === "1";
}

export { unitMissingForReady } from "./envelope-core";
import { unitMissingForReady } from "./envelope-core";
import { reviewListingTitle, sanitizeListingTitle } from "./listing-compliance";
import { unitResolver } from "./unit-resolver";
import { publishApprovedUnit, type PublishUnits } from "./ebay-sell-publish";
import type { SellReviseDeps } from "./ebay-sell-revise";

/**
 * Path key for /v1/units/{key}. Callers may pass a unit_id, sku, source_item_id or numeric id;
 * live rows often have unit_id NULL, so the shared resolver maps it to the numeric id (falls back to the input).
 */
export async function resolveUnitPathKey(unitId: string, token: string): Promise<string> {
  try {
    return await unitResolver(API_BASE, token).key(unitId);
  } catch {
    return unitId.trim();
  }
}

async function fetchUnitRow(
  unitId: string,
  token: string
): Promise<Record<string, unknown> | null> {
  try {
    return await unitResolver(API_BASE, token).lookup(unitId);
  } catch {
    return null;
  }
}

/**
 * After 👍 or ❌: write unit.status to S-Mart inventory API (SoR).
 * Uses the same PATCH /v1/units/{id} path as listing-edit. No eBay/Sell call.
 * Default-on when LISTING_DRAFT_SOR_PATCH≠0 and S_MART_API_TOKEN is set.
 */
export async function patchUnitStatusOnDecision(
  draft: PendingDraft,
  action: "approve" | "hold"
): Promise<NonNullable<PendingDraft["sorPatch"]>> {
  const enabled = sorStatusPatchEnabled();
  const value =
    action === "approve" ? approvedSorStatus() : heldSorStatus();

  if (!enabled) {
    const sorPatch = {
      attempted: false,
      stubbed: true,
      enabled: false,
      field: "status",
      value,
      message:
        "LISTING_DRAFT_SOR_PATCH=0 — Discord gate only; inventory status not patched.",
    };
    draft.sorPatch = sorPatch;
    return sorPatch;
  }

  const token = apiToken();
  if (!token) {
    const sorPatch = {
      attempted: false,
      stubbed: true,
      enabled: true,
      field: "status",
      value,
      message:
        "S_MART_API_TOKEN unset — inventory status PATCH stubbed. Bind token on VPS to write SoR.",
    };
    draft.sorPatch = sorPatch;
    return sorPatch;
  }

  if (action === "approve" && requireFieldsEnabled()) {
    const row = await fetchUnitRow(draft.unitId, token);
    const missing = row ? unitMissingForReady(row) : ["unit GET failed"];
    if (missing.length > 0) {
      const sorPatch = {
        attempted: false,
        stubbed: false,
        enabled: true,
        field: "status",
        value: "draft",
        blocked: true,
        missing,
        message: `Not ready_to_list: missing ${missing.join(", ")}. Status left unchanged; fill these on the unit and re-post the draft.`,
      };
      draft.sorPatch = sorPatch;
      return sorPatch;
    }
  }

  try {
    const res = await unitResolver(API_BASE, token).request("PATCH", draft.unitId, { status: value });
    const text = res.text;
    if (res.ok) {
      const sorPatch = {
        attempted: true,
        stubbed: false,
        enabled: true,
        field: "status",
        value,
        httpStatus: res.status,
        message: `Inventory PATCH status=${value} ok (${res.status}).`,
      };
      draft.sorPatch = sorPatch;
      return sorPatch;
    }
    const sorPatch = {
      attempted: true,
      stubbed: false,
      enabled: true,
      field: "status",
      value,
      httpStatus: res.status,
      message: `Inventory PATCH status=${value} failed (${res.status}): ${text.slice(0, 160)}`,
    };
    draft.sorPatch = sorPatch;
    return sorPatch;
  } catch (err) {
    const sorPatch = {
      attempted: true,
      stubbed: false,
      enabled: true,
      field: "status",
      value,
      message: `Inventory PATCH error: ${
        err instanceof Error ? err.message : String(err)
      }`,
    };
    draft.sorPatch = sorPatch;
    return sorPatch;
  }
}

const NO_REGRESS_STATUSES = new Set(["ready_to_list", "listed", "live", "sold"]);

/**
 * When a draft card is posted, mirror "awaiting staff" onto the unit (status pending_approval) so /units,
 * /status and the API show it. Never regresses a unit that is already approved/live/sold. Best-effort:
 * a failure is returned (and logged by the caller), never thrown, and never blocks the card.
 */
export async function markAwaitingApproval(unitId: string): Promise<{ ok: boolean; skipped?: boolean; message: string }> {
  const value = pendingSorStatus();
  if (!value) return { ok: true, skipped: true, message: "LISTING_DRAFT_PENDING_STATUS=off" };
  if (!sorStatusPatchEnabled()) return { ok: true, skipped: true, message: "LISTING_DRAFT_SOR_PATCH=0" };
  const token = apiToken();
  if (!token) return { ok: true, skipped: true, message: "S_MART_API_TOKEN unset" };
  try {
    const row = await fetchUnitRow(unitId, token);
    const cur = String((row as Record<string, unknown> | null)?.status ?? "").toLowerCase();
    if (NO_REGRESS_STATUSES.has(cur) || cur === value.toLowerCase()) {
      return { ok: true, skipped: true, message: `status already ${cur}` };
    }
    const res = await unitResolver(API_BASE, token).request("PATCH", unitId, { status: value });
    return res.ok
      ? { ok: true, message: `status=${value} (${res.status})` }
      : { ok: false, message: `status=${value} PATCH failed (${res.status}): ${res.text.slice(0, 120)}` };
  } catch (e) {
    return { ok: false, message: `status=${value} PATCH error: ${e instanceof Error ? e.message.slice(0, 120) : String(e)}` };
  }
}

/**
 * Delete a unit on Reject via S-Mart HTTP API.
 * Prefers hard DELETE /v1/units/{id}; falls back to soft-delete PATCH status=held
 * only if DELETE returns 404/405/501 (not supported by the API).
 */
export async function deleteUnitOnReject(
  unitId: string,
  fetchImpl: typeof fetch = fetch,
): Promise<{ ok: boolean; mode: "hard_delete" | "soft_delete" | "stubbed" | "error"; status?: number; message: string }> {
  const token = apiToken();
  if (!token) {
    return { ok: false, mode: "stubbed", message: "S_MART_API_TOKEN unset — delete stubbed." };
  }
  const pathKey = await resolveUnitPathKey(unitId, token);
  try {
    const res = await fetchImpl(`${API_BASE}/units/${encodeURIComponent(pathKey)}`, {
      method: "DELETE",
      headers: { Authorization: `Bearer ${token}` },
    });
    if (res.ok || res.status === 204) {
      return { ok: true, mode: "hard_delete", status: res.status, message: `Unit ${pathKey} deleted (HTTP ${res.status}).` };
    }
    if (res.status === 404 || res.status === 405 || res.status === 501) {
      const patchRes = await fetchImpl(`${API_BASE}/units/${encodeURIComponent(pathKey)}`, {
        method: "PATCH",
        headers: {
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ status: heldSorStatus() }),
      });
      if (patchRes.ok) {
        return {
          ok: true,
          mode: "soft_delete",
          status: patchRes.status,
          message: `DELETE returned ${res.status}; soft-deleted via PATCH status=${heldSorStatus()}.`,
        };
      }
      return {
        ok: false,
        mode: "error",
        status: patchRes.status,
        message: `DELETE HTTP ${res.status}; fallback PATCH HTTP ${patchRes.status}.`,
      };
    }
    return { ok: false, mode: "error", status: res.status, message: `DELETE HTTP ${res.status}` };
  } catch (err) {
    return { ok: false, mode: "error", message: err instanceof Error ? err.message : String(err) };
  }
}

/**
 * After 👍: enqueue marketplace publish — never auto-list without this call path.
 * Stubbed unless EBAY_LIST_ENABLED=1. Prefer LISTING_PUBLISH_CALLBACK_URL when set;
 * else publish natively (ebay-sell-publish.ts: inventory item + offer + publish, then unit status live).
 * Retry after a failure = another 👍 on the same card; the publisher is idempotent.
 * Inventory SoR status is handled separately by patchUnitStatusOnDecision.
 */
export async function enqueuePublish(
  draft: PendingDraft,
  deps: PublishDeps = {}
): Promise<PendingDraft["publish"]> {
  try {
    return await enqueuePublishInner(draft, deps);
  } finally {
    persistDrafts();
  }
}

async function enqueuePublishInner(
  draft: PendingDraft,
  deps: PublishDeps
): Promise<PendingDraft["publish"]> {
  const enabled = listEnabled();
  if (draft.status !== 'approved' || !draft.resolvedBy?.id?.trim() || draft.sorPatch?.blocked) {
    const denied = {
      attempted: false, stubbed: false, enabled,
      message: draft.sorPatch?.blocked ? draft.sorPatch.message : 'No staff approval for this draft.',
    };
    if (draft.status === 'pending') {
      draft.status = 'publish_failed';
      draft.publish = denied;
    }
    return denied;
  }
  const review = reviewListingTitle(draft.title, [draft.fields?.mpn, draft.fields?.MPN, draft.fields?.Model, draft.fields?.['Manufacturer Part Number']]);
  if (review.issue) {
    draft.status = 'publish_failed';
    draft.publish = { attempted: false, stubbed: false, enabled, message: review.issue };
    return draft.publish;
  }
  draft.title = review.title;
  if (!enabled) {
    const publish = {
      attempted: false,
      stubbed: true,
      enabled: false,
      message:
        "EBAY_LIST_ENABLED=0 — approved in Discord; marketplace list stubbed (no Sell/Trading list call).",
    };
    draft.status = "publish_stubbed";
    draft.publish = publish;
    return publish;
  }

  const callback = process.env.LISTING_PUBLISH_CALLBACK_URL?.trim();
  if (callback) {
    try {
      const res = await fetch(callback, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          ...(apiToken()
            ? { Authorization: `Bearer ${apiToken()}` }
            : {}),
        },
        body: JSON.stringify({
          unitId: draft.unitId,
          sku: draft.sku,
          title: draft.title,
          price: draft.price,
          qty: draft.qty,
          condition: draft.condition,
          fields: draft.fields,
          approvedBy: draft.resolvedBy,
          messageId: draft.messageId,
          channelId: draft.channelId,
        }),
      });
      const text = await res.text().catch(() => "");
      if (res.ok) {
        const publish = {
          attempted: true,
          stubbed: false,
          enabled: true,
          status: res.status,
          message: `Publish callback ok (${res.status}).`,
        };
        draft.status = "publish_enqueued";
        draft.publish = publish;
        return publish;
      }
      const publish = {
        attempted: true,
        stubbed: false,
        enabled: true,
        status: res.status,
        message: `Publish callback failed (${res.status}): ${text.slice(0, 160)}`,
      };
      draft.status = "publish_failed";
      draft.publish = publish;
      return publish;
    } catch (err) {
      const publish = {
        attempted: true,
        stubbed: false,
        enabled: true,
        message: `Publish callback error: ${
          err instanceof Error ? err.message : String(err)
        }`,
      };
      draft.status = "publish_failed";
      draft.publish = publish;
      return publish;
    }
  }

  const token = apiToken();
  if (!token && !deps.units) {
    const publish = {
      attempted: false,
      stubbed: true,
      enabled: true,
      message: "EBAY_LIST_ENABLED=1 but S_MART_API_TOKEN unset: cannot read or update the unit, so nothing was published.",
    };
    draft.status = "publish_failed";
    draft.publish = publish;
    return publish;
  }

  const units = deps.units ?? unitsClientFor(draft.unitId, token ?? "", deps.fetch);
  const out = await publishApprovedUnit({ approvedBy: draft.resolvedBy ?? null, units, deps: deps.sell });
  if (out.ok) {
    const publish = {
      attempted: true,
      stubbed: false,
      enabled: true,
      message: out.message,
      listingId: out.listingId,
      offerId: out.offerId,
      ebayUrl: out.listingUrl,
      storeUrl: out.storeUrl || undefined,
    };
    draft.status = "published";
    draft.publish = publish;
    return publish;
  }
  const publish = {
    attempted: !out.stubbed,
    stubbed: out.stubbed,
    enabled: true,
    message: out.message,
    listingId: out.listingId,
    offerId: out.offerId,
    ebayUrl: out.listingUrl,
  };
  draft.status = "publish_failed";
  draft.publish = publish;
  return publish;
}

export type PublishDeps = {
  units?: PublishUnits;
  sell?: SellReviseDeps;
  fetch?: typeof fetch;
};

export function unitsClientFor(unitId: string, token: string, fetchImpl?: typeof fetch): PublishUnits {
  const resolver = unitResolver(API_BASE, token, fetchImpl);
  return {
    async get() {
      try {
        return await resolver.lookup(unitId);
      } catch {
        return null;
      }
    },
    async patch(body) {
      try {
        const res = await resolver.request("PATCH", unitId, body);
        return { ok: res.ok, status: res.status, text: res.ok ? "" : res.text };
      } catch (e) {
        return { ok: false, status: 0, text: e instanceof Error ? e.message : String(e) };
      }
    },
  };
}

export async function postDraftMessage(args: {
  token: string;
  channelId: string;
  draft: ListingDraftInput;
}): Promise<{ ok: boolean; status: number; messageId?: string; error?: string }> {
  const embeds = buildDraftEmbeds(args.draft);
  const content = [
    `**PENDING** staff review`,
    `\`${args.draft.unitId}\`${args.draft.sku ? ` · \`${args.draft.sku}\`` : ""} · $${args.draft.price} · qty ${args.draft.qty}`,
  ].join("\n");

  const res = await fetch(`${DISCORD_API}/channels/${args.channelId}/messages`, {
    method: "POST",
    headers: {
      Authorization: `Bot ${args.token}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ content, embeds, components: draftComponents({ status: "pending", unitId: args.draft.unitId }) }),
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    return {
      ok: false,
      status: res.status,
      error: text.slice(0, 200) || res.statusText,
    };
  }
  const json = (await res.json()) as { id?: string };
  return { ok: true, status: res.status, messageId: json.id };
}

export async function seedDraftReactions(args: {
  token: string;
  channelId: string;
  messageId: string;
}): Promise<void> {
  for (const emoji of [REACTION_APPROVE, REACTION_REJECT]) {
    const enc = encodeURIComponent(emoji);
    const url = `${DISCORD_API}/channels/${args.channelId}/messages/${args.messageId}/reactions/${enc}/@me`;
    const res = await fetch(url, {
      method: "PUT",
      headers: { Authorization: `Bot ${args.token}` },
    });
    if (!res.ok) {
      const text = await res.text().catch(() => "");
      console.error(
        `[draft-gate] seed reaction ${emoji} failed ${res.status}: ${text.slice(0, 120)}`
      );
    }
  }
}

export async function updateDraftMessage(args: {
  token: string;
  channelId: string;
  messageId: string;
  draft: PendingDraft;
}): Promise<void> {
  const res = await fetch(
    `${DISCORD_API}/channels/${args.channelId}/messages/${args.messageId}`,
    {
      method: "PATCH",
      headers: {
        Authorization: `Bot ${args.token}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(draftMessageBody(args.draft)),
    }
  );
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    console.error(
      `[draft-gate] update message failed ${res.status}: ${text.slice(0, 120)}`
    );
  }
}

/** Public snapshot for GET status (no secrets). */
export function draftStatusPayload(draft: PendingDraft): Record<string, unknown> {
  return {
    ok: true,
    unitId: draft.unitId,
    sku: draft.sku ?? null,
    title: draft.title,
    price: draft.price,
    qty: draft.qty,
    status: draft.status,
    messageId: draft.messageId ?? null,
    channelId: draft.channelId,
    createdAt: draft.createdAt,
    resolvedAt: draft.resolvedAt ?? null,
    resolvedBy: draft.resolvedBy ?? null,
    sorPatch: draft.sorPatch ?? null,
    publish: draft.publish ?? null,
  };
}
