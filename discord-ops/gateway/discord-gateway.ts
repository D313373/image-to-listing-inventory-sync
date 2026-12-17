#!/usr/bin/env node
/**
 * Thin Discord → Agent SDK bridge.
 *
 * - Interactions HTTP (slash commands + PING) with Ed25519 verify
 * - Optional Gateway WebSocket for guild MESSAGE_CREATE (admin chat)
 * - Forwards to POST {AGENT_BASE_URL}/v1/channels/discord/inbound
 * - Local notify: POST /v1/notify (or /notify) with Bearer DISCORD_CHANNEL_BEARER
 *   → Bot REST create-message (same path slash replies use). Loopback-only.
 *   Mail intake / other VPS jobs use this instead of calling discord.com from Python
 *   (Hostinger egress hits Cloudflare 403/1010 on bot + webhook).
 * - Stock slash (zero-inference, gateway-native):
 *   /stock → defer type 5 → GET public/catalog → PATCH interaction @original
 *   (does NOT wait on agent LLM / message.completed Bot REST)
 * - Listing edit UX (zero-inference, gateway-native):
 *   /listing → Checkout button → field buttons → prefilled modal → inventory PATCH
 *   (+ Sell stub unless EBAY_SELL_PATCH_ENABLED=1). No emoji checkout.
 * - Listing draft thumbs-up gate (zero-inference, gateway-native):
 *   POST /v1/listing-draft → #listings embed + 👍/❌; MESSAGE_REACTION_ADD
 *   resolves → PATCH unit.status on API SoR (LISTING_DRAFT_SOR_PATCH, default on)
 *   → then enqueue publish (EBAY_LIST_ENABLED gate; keep off for UI smoke). Never auto-list.
 *
 * Secrets from env only — never print token/bearer/public key values.
 *
 * Run:
 *   npx --yes tsx gateway/discord-gateway.ts
 *
 * Required: DISCORD_BOT_TOKEN, DISCORD_PUBLIC_KEY, DISCORD_GUILD_ID
 * Forward auth: DISCORD_CHANNEL_BEARER (same secret the agent channel checks)
 * Agent URL: AGENT_BASE_URL
 *   single-mode serve: http://127.0.0.1:3000
 *   multi / hosted alias: https://<alias>/s-mart-discord-ops (or alias root)
 */

import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { Buffer } from "node:buffer";
import nacl from "tweetnacl";
import {
  buildStockRowComponents,
  fetchStockSummary,
  formatStockDiscordMessage,
  parseStockCategoryOption,
} from "./stock-slash";
import { initOpsLogPrefs, logOpsEvent, setLogNotify } from "./ops-log";
import {
  buildModal,
  claimCheckout,
  ephemeral,
  extractModalValue,
  fetchListingSnapshot,
  formatListingCard,
  getCheckout,
  listingComponents,
  modalResponse,
  parseLeCustomId,
  prepareFieldModalResponse,
  prepareReleaseResponse,
  patchListingField,
  postListingCard,
  releaseCheckout,
  updateCheckoutSnapshot,
  updateMessage,
} from "./listing-edit";
import {
  REACTION_APPROVE,
  REACTION_REJECT,
  defaultListingsChannel,
  draftMessageBody,
  draftStatusPayload,
  enqueuePublish,
  evaluateReaction,
  getDraftByMessage,
  getDraftByUnit,
  initDraftPersistence,
  persistDrafts,
  listAllDrafts,
  listPendingDrafts,
  markAwaitingApproval,
  normalizeDraftInput,
  parseDraftButtonId,
  pendingSorStatus,
  patchUnitStatusOnDecision,
  postDraftMessage,
  registerPendingDraft,
  resolveDraft,
  seedDraftReactions,
  sorStatusPatchEnabled,
  staffRoleIds,
  updateDraftMessage,
  type PendingDraft,
} from "./listing-draft-approval";
import {
  ensureRoleSettingsPanel,
  handleRoleSettingsInteraction,
  handleRoleSettingsSlash,
  isRoleSettingsCustomId,
} from "./role-model-ui";
import { AlertHub, OpsMonitor, parseAlertBody } from "./alerts";
import {
  handleMessageCenterInteraction,
  handleMessageCenterMessage,
  isMessageCenterCustomId,
  messageCenterEnabled,
  syncMessageCenter,
} from "./message-center";
import { approvalsChannel, buildChannelMap, channelId as channelIdFor } from "./channels";
import {
  createProposal,
  handleProposalReaction,
  initProposalPersistence,
  listProposals,
  parseProposalBody,
  type ProposalDeps,
} from "./edit-proposals";
import { buildChecks, collectStatus, intakeWorkerUrl, type StatusDeps } from "./ops-status";
import { setUnitsFailureHook, unitResolver } from "./unit-resolver";
import { createIntakeGateway, RestDiscord } from "./intake-runtime";
import { StockBoard } from "./stock-board";
import { ensureWelcomeGuide } from "./welcome-guide";
import { loadUnitRows } from "./units-query";
import type { IntakeGateway } from "./intake-gateway";
import { parseInId } from "./intake-ui";
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

const INTENTS = {
  GUILDS: 1 << 0,
  GUILD_MESSAGES: 1 << 9,
  GUILD_MESSAGE_REACTIONS: 1 << 10,
  MESSAGE_CONTENT: 1 << 15,
};

type ChannelMap = Record<string, string>;

/** Discord #intake (set when DISCORD_CHANNEL_INTAKE + worker bearer are configured). */
let intake: IntakeGateway | undefined;
let stockBoard: StockBoard | undefined;
let welcomeGuideEnabled = false;

function requireEnv(name: string): string {
  const v = process.env[name];
  if (!v) {
    console.error(`[gateway] missing env ${name}`);
    process.exit(1);
  }
  return v;
}

function optionalEnv(name: string, fallback = ""): string {
  return process.env[name] ?? fallback;
}

function channelNameMap(): ChannelMap {
  return buildChannelMap(process.env);
}

const startedAt = Date.now();
/** null = Discord websocket disabled; otherwise whether READY has been seen on the current connection. */
let socketReady: boolean | null = null;
let alertHub: AlertHub | undefined;
let monitor: OpsMonitor | undefined;
let lastAgentDownReply = 0;

/** One short line to #agent-alerts (de-duplicated and rate limited by the hub). Never throws. */
function opsAlert(source: string, text: string, key?: string, level: "error" | "warn" | "info" = "error"): void {
  try {
    void alertHub?.raise({ source, text, key, level }).catch(() => undefined);
  } catch {
    /* alerting must never break the caller */
  }
}

const fsAdapter = {
  read: (path: string): string | undefined => (existsSync(path) ? readFileSync(path, "utf8") : undefined),
  write: (path: string, data: string): void => {
    mkdirSync(dirname(path), { recursive: true });
    const tmp = `${path}.tmp`;
    writeFileSync(tmp, data, "utf8");
    renameSync(tmp, path);
  },
};

function stateDir(): string {
  return optionalEnv("GATEWAY_STATE_DIR", "/opt/s-mart-discord-ops/state");
}

function nameForChannel(channelId: string): string | undefined {
  const map = channelNameMap();
  const name = map[channelId];
  return name || undefined;
}

function normalizeHex(hex: string): string {
  return hex.trim().toLowerCase().replace(/^0x/, "");
}

function isHexOfLength(hex: string, bytes: number): boolean {
  return hex.length === bytes * 2 && /^[0-9a-f]+$/.test(hex);
}

/**
 * Discord Interactions Ed25519 verify (tweetnacl).
 * Message = exact bytes of timestamp || rawBody (never re-serialized JSON).
 * Replaces broken node:crypto SPKI path (prefix had an extra 0x70 → createPublicKey
 * always threw → every Discord POST returned 401 "invalid signature").
 */
function verifyDiscordSignature(
  publicKeyHex: string,
  signatureHex: string,
  timestamp: string,
  rawBody: string
): boolean {
  try {
    const keyHex = normalizeHex(publicKeyHex);
    const sigHex = normalizeHex(signatureHex);
    if (!isHexOfLength(keyHex, 32) || !isHexOfLength(sigHex, 64)) {
      return false;
    }
    return nacl.sign.detached.verify(
      Buffer.from(timestamp + rawBody),
      Buffer.from(sigHex, "hex"),
      Buffer.from(keyHex, "hex")
    );
  } catch {
    return false;
  }
}

async function readRawBody(req: IncomingMessage): Promise<string> {
  const chunks: Buffer[] = [];
  for await (const chunk of req) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
  }
  return Buffer.concat(chunks).toString("utf8");
}

async function forwardInbound(payload: {
  channelId: string;
  threadId?: string;
  guildId?: string;
  channelName?: string;
  authorId?: string;
  authorTag?: string;
  content: string;
  messageId?: string;
  command?: string;
  unitId?: string;
  context?: Record<string, unknown>;
}): Promise<void> {
  const base = optionalEnv("AGENT_BASE_URL", "http://127.0.0.1:3000").replace(
    /\/$/,
    ""
  );
  const bearer = optionalEnv("DISCORD_CHANNEL_BEARER");
  const sessionKey = payload.threadId
    ? `discord:thread:${payload.threadId}`
    : `discord:channel:${payload.channelId}`;

  const headers: Record<string, string> = {
    "content-type": "application/json",
    "X-BDK-Session-Key": sessionKey,
  };
  if (bearer) headers.Authorization = `Bearer ${bearer}`;

  let res: Response;
  try {
    res = await fetch(`${base}/v1/channels/discord/inbound`, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(15_000),
    });
  } catch (err) {
    await agentForwardFailed(payload, `unreachable (${err instanceof Error ? err.message.slice(0, 60) : "error"})`);
    return;
  }

  if (!res.ok && res.status !== 202) {
    const text = await res.text().catch(() => "");
    console.error(
      `[gateway] forward failed status=${res.status} body=${text.slice(0, 200)}`
    );
    await agentForwardFailed(payload, `HTTP ${res.status}`);
  } else {
    console.log(
      `[gateway] forwarded to agent sessionKey=${sessionKey} status=${res.status}`
    );
  }
}

/** The agent service is down or rejecting: alert once, and tell the person who asked (at most once a minute). */
async function agentForwardFailed(payload: { channelId: string; threadId?: string; channelName?: string }, why: string): Promise<void> {
  const where = payload.channelName ? `#${payload.channelName}` : payload.channelId;
  console.error(`[gateway] agent forward failed: ${why} (${where})`);
  opsAlert("agent", `agent service ${why} - message in ${where} not answered`, "agent:forward");
  const token = optionalEnv("DISCORD_BOT_TOKEN");
  if (!token || Date.now() - lastAgentDownReply < 60_000) return;
  lastAgentDownReply = Date.now();
  await postChannelMessage(
    token,
    payload.threadId || payload.channelId,
    "The S-Mart agent is not responding right now; staff were alerted in #agent-alerts. `/stock`, `/listing`, `/approve` and `/status` still work without it."
  ).catch(() => undefined);
}

async function registerSlashCommands(appId: string, guildId: string, token: string) {
  const commands = [
    {
      name: "stock",
      description: "Inventory / stock summary from S-Mart",
      type: 1,
      options: [
        {
          name: "category",
          description: "Filter: all (default), ram, or laptops",
          type: 3,
          required: false,
          choices: [
            { name: "All", value: "all" },
            { name: "RAM", value: "ram" },
            { name: "Laptops", value: "laptops" },
          ],
        },
      ],
    },
    {
      name: "escalate",
      description: "Open a CS escalation in #orders-cs",
      type: 1,
      options: [
        {
          name: "summary",
          description: "What happened",
          type: 3,
          required: true,
        },
        {
          name: "buyer",
          description: "Buyer handle if known",
          type: 3,
          required: false,
        },
      ],
    },
    {
      name: "approve",
      description: "List pending listing drafts and edit proposals (👍/❌ on the card decides)",
      type: 1,
    },
    {
      name: "status",
      description: "System status: services, units by status, pending drafts, alerts",
      type: 1,
    },
    {
      name: "models",
      description: "Admin: set provider/model for VL intake, CS agent, and Discord helper",
      type: 1,
      dm_permission: false,
    },
    {
      name: "log",
      description: "Configure #listings ops log notifications for yourself",
      type: 1,
      options: [
        {
          name: "notify",
          description: "Receive notifications for #listings ops log events",
          type: 3,
          required: true,
          choices: [
            { name: "on", value: "on" },
            { name: "off", value: "off" },
          ],
        },
      ],
    },
    ...["listing", "edit", "modify"].map((name) => ({
      name,
      description:
        "Open a listing thread (Checkout → fields → modal → API patch)",
      type: 1,
      options: [
        {
          name: "id",
          description: "Unit id, sku, or eBay ItemID from S-Mart API",
          type: 3,
          required: true,
        },
      ],
    })),
    {
      name: "intake",
      description: "Photo intake board (staff)",
      type: 1,
      options: [
        {
          name: "status",
          description: "Show every unit in intake with state, missing fields and thread",
          type: 1,
        },
      ],
    },
  ];

  const url = `https://discord.com/api/v10/applications/${appId}/guilds/${guildId}/commands`;
  const res = await fetch(url, {
    method: "PUT",
    headers: {
      Authorization: `Bot ${token}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(commands),
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    console.error(`[gateway] command register failed ${res.status}: ${text.slice(0, 200)}`);
  } else {
    console.log(
      "[gateway] guild slash commands upserted: /stock /escalate /approve /status /models /listing /edit /modify /intake"
    );
  }
}

function interactionContent(interaction: Record<string, unknown>): {
  content: string;
  command?: string;
} {
  const data = interaction.data as
    | { name?: string; options?: Array<{ name: string; value: unknown }> }
    | undefined;
  const command = data?.name;
  if (!command) return { content: "(empty interaction)" };

  if (command === "stock") {
    // Handled in gateway (zero-inference) — not forwarded to the agent.
    return { content: "", command };
  }
  if (command === "approve") {
    return {
      content: "Run /approve — list pending approvals; do not invent any.",
      command,
    };
  }
  if (command === "escalate") {
    const opts = Object.fromEntries(
      (data?.options ?? []).map((o) => [o.name, o.value])
    );
    const summary = String(opts.summary ?? "No summary provided");
    const buyer = opts.buyer != null ? String(opts.buyer) : undefined;
    return {
      content: [
        "Run /escalate for this CS issue.",
        `Summary: ${summary}`,
        buyer ? `Buyer: ${buyer}` : null,
      ]
        .filter(Boolean)
        .join("\n"),
      command,
    };
  }
  if (command === "listing") {
    // Handled in gateway (zero-inference) — not forwarded to the agent.
    return { content: "", command };
  }
  return { content: `Unhandled command /${command}`, command };
}

function interactionUser(body: Record<string, unknown>): {
  id: string;
  username?: string;
} | null {
  const member = body.member as
    | { user?: { id?: string; username?: string } }
    | undefined;
  const user =
    (body.user as { id?: string; username?: string } | undefined) ??
    member?.user;
  if (!user?.id) return null;
  return { id: user.id, username: user.username };
}

async function editOriginalInteraction(args: {
  appId: string;
  interactionToken: string;
  content: string;
  components?: unknown[];
  label?: string;
}): Promise<void> {
  const base = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";
  const url = `${base}/webhooks/${args.appId}/${args.interactionToken}/messages/@original`;
  const payload: Record<string, unknown> = { content: args.content };
  if (args.components) payload.components = args.components;
  const res = await fetch(url, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    console.error(
      `[gateway] ${args.label ?? "slash"} follow-up failed ${res.status}: ${text.slice(0, 160)}`
    );
  } else {
    console.log(`[gateway] ${args.label ?? "slash"} follow-up ok`);
  }
}

async function handleStockSlash(
  applicationId: string,
  body: Record<string, unknown>,
  res: ServerResponse
): Promise<void> {
  const appId =
    applicationId ||
    String(
      (body.application_id as string | undefined) ??
        optionalEnv("DISCORD_APPLICATION_ID")
    );
  const interactionToken = String(body.token ?? "");
  const category = parseStockCategoryOption(body);

  // Defer so catalog fetch stays under Discord's 3s ack window.
  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ type: 5 }));

  if (!appId || !interactionToken) {
    console.error("[gateway] /stock missing application_id or token for follow-up");
    return;
  }

  console.log(`[gateway] /stock deferred category=${category}`);
  const summary = await fetchStockSummary(category);
  const content = formatStockDiscordMessage(summary, 0);
  const components = summary.units.length ? buildStockRowComponents(summary.units, summary.categoryFilter, 0) : [];
  await editOriginalInteraction({
    appId,
    interactionToken,
    content,
    components,
    label: "stock",
  });
}

function statusDeps(): StatusDeps {
  const env = process.env;
  const token = env.S_MART_API_TOKEN || env.S_MART_MCP_TOKEN || "";
  const base = (env.S_MART_API_BASE ?? "https://api.example.com/v1").replace(/\/$/, "");
  const worker = intakeWorkerUrl(env);
  return {
    fetch,
    env,
    now: Date.now,
    startedAt,
    socket: () => socketReady,
    readFile: (path) => fsAdapter.read(path),
    monitor: () => monitor?.states() ?? [],
    hub: alertHub,
    pendingDrafts: () => listPendingDrafts().length,
    pendingEdits: () => listProposals().filter((p) => p.status === "pending").length,
    intakeCounts: () => {
      if (!intake) return null;
      const out: Record<string, number> = {};
      for (const r of intake.rows) out[String(r.state)] = (out[String(r.state)] ?? 0) + 1;
      return out;
    },
    listUnits: async () => {
      if (!token) throw new Error("S_MART_API_TOKEN unset");
      return unitResolver(base, token).listRows({}, 200, 10);
    },
    workerConfig: async () => {
      if (!worker) return null;
      const r = await fetch(`${worker}/healthz`, { signal: AbortSignal.timeout(4000) });
      const j = (await r.json()) as { config?: Record<string, unknown> };
      return j.config ?? null;
    },
  };
}

async function handleStatusSlash(applicationId: string, body: Record<string, unknown>, res: ServerResponse): Promise<void> {
  const appId = applicationId || String((body.application_id as string | undefined) ?? optionalEnv("DISCORD_APPLICATION_ID"));
  const interactionToken = String(body.token ?? "");
  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ type: 5 }));
  if (!appId || !interactionToken) return;
  await monitor?.tick().catch(() => undefined);
  const content = await collectStatus(statusDeps()).catch((e) => `Status failed: ${e instanceof Error ? e.message.slice(0, 120) : String(e)}`);
  await editOriginalInteraction({ appId, interactionToken, content, label: "status" });
}

/**
 * What /approve shows. `orphanUnits` = units whose API status says "pending_approval" but that have no live draft
 * card in the gateway (e.g. the card was lost); intake re-posts them on its next pass.
 */
export function pendingApprovalsText(
  guildId: string,
  orphanUnits: Array<{ id: string; title: string }> = []
): string {
  const drafts = listPendingDrafts();
  const failed = listAllDrafts().filter((d) => d.status === "publish_failed");
  const edits = listProposals().filter((p) => p.status === "pending");
  const known = new Set(drafts.map((d) => d.unitId));
  const orphans = orphanUnits.filter((u) => !known.has(u.id));
  if (!drafts.length && !failed.length && !edits.length && !orphans.length) return "Nothing is waiting for approval.";
  const link = (channel: string, message?: string) => (message ? `https://discord.com/channels/${guildId}/${channel}/${message}` : "");
  const lines: string[] = [];
  if (drafts.length) {
    lines.push(`**Listing drafts awaiting approval (${drafts.length})**: press Approve for listing / Reject on the card`);
    for (const d of drafts.slice(0, 10)) lines.push(`- ${d.title.slice(0, 60)} (\`${d.unitId}\`) $${d.price} ${link(d.channelId, d.messageId)}`);
  }
  if (failed.length) {
    lines.push(`**Approved, publish failed (${failed.length})**: press Retry publish on the card`);
    for (const d of failed.slice(0, 5)) lines.push(`- ${d.title.slice(0, 60)} (\`${d.unitId}\`) ${link(d.channelId, d.messageId)}`);
  }
  if (orphans.length) {
    lines.push(`**Marked ${pendingSorStatus() ?? "pending_approval"} but no live card (${orphans.length})**: intake re-posts these within a minute`);
    for (const u of orphans.slice(0, 5)) lines.push(`- ${u.title.slice(0, 60)} (\`${u.id}\`)`);
  }
  if (edits.length) {
    lines.push(`**Edit proposals awaiting 👍/❌ (${edits.length})**`);
    for (const p of edits.slice(0, 10)) lines.push(`- ${p.title.slice(0, 50)} (\`${p.unit}\`): ${p.changes.map((c) => c.field).join(", ")} ${link(p.channelId, p.messageId)}`);
  }
  return lines.join("\n").slice(0, 1900);
}

async function handleApproveSlash(applicationId: string, body: Record<string, unknown>, res: ServerResponse): Promise<void> {
  const appId = applicationId || String((body.application_id as string | undefined) ?? optionalEnv("DISCORD_APPLICATION_ID"));
  const interactionToken = String(body.token ?? "");
  const guildId = String(body.guild_id ?? optionalEnv("DISCORD_GUILD_ID"));
  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ type: 5, data: { flags: 64 } }));
  if (!appId || !interactionToken) return;
  let orphans: Array<{ id: string; title: string }> = [];
  const wanted = pendingSorStatus();
  const apiToken = process.env.S_MART_API_TOKEN || process.env.S_MART_MCP_TOKEN;
  if (wanted && apiToken) {
    try {
      const { rows } = await loadUnitRows({ token: apiToken });
      orphans = rows
        .filter((r) => String(r.status ?? "").toLowerCase() === wanted.toLowerCase())
        .filter((r) => ![r.unit_id, r.id].some((k) => k != null && getDraftByUnit(String(k))?.status === "pending"))
        .map((r) => ({ id: String(r.unit_id ?? "") || String(r.id ?? ""), title: String(r.title ?? "") }));
    } catch {
      /* /approve still lists the live cards */
    }
  }
  await editOriginalInteraction({ appId, interactionToken, content: pendingApprovalsText(guildId, orphans), label: "approve" });
}

async function handleListingSlash(
  token: string,
  appId: string,
  body: Record<string, unknown>,
  res: ServerResponse
): Promise<void> {
  const data = body.data as
    | { options?: Array<{ name: string; value: unknown }> }
    | undefined;
  const opts = Object.fromEntries(
    (data?.options ?? []).map((o) => [o.name, o.value])
  );
  const id = String(opts.id ?? "").trim();
  const channelId = String(body.channel_id ?? "");
  const interactionToken = String(body.token ?? "");

  if (!id || !channelId) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify(
        ephemeral("Usage: `/listing id:<unit id|sku|ebay item id>`")
      )
    );
    return;
  }

  // Defer ephemeral so catalog/POST stays under Discord's 3s ack window.
  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ type: 5, data: { flags: 64 } }));

  if (!appId || !interactionToken) {
    console.error("[gateway] /listing missing application_id or token for follow-up");
    return;
  }

  const fetched = await fetchListingSnapshot(id);
  if (!fetched.ok) {
    await editOriginalInteraction({
      appId,
      interactionToken,
      content: fetched.error,
    });
    return;
  }

  const invCh = channelIdFor("inventory") || channelId;
  const discordBase = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";
  const threadName = `listing-${(fetched.snapshot.sku || fetched.snapshot.title || id).slice(0, 70)}`;
  let targetChannel = invCh;
  let openedThreadId: string | undefined;
  try {
    const tRes = await fetch(`${discordBase}/channels/${invCh}/threads`, {
      method: "POST",
      headers: { Authorization: `Bot ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ name: threadName, type: 11, auto_archive_duration: 60 }),
    });
    if (tRes.ok) {
      const t = (await tRes.json()) as { id: string };
      targetChannel = t.id;
      openedThreadId = t.id;
    }
  } catch {
    // Fallback to posting in invCh if thread creation fails.
  }

  const posted = await postListingCard({
    token,
    channelId: targetChannel,
    snapshot: fetched.snapshot,
  });
  if (!posted.ok) {
    await editOriginalInteraction({
      appId,
      interactionToken,
      content: `Could not post listing card (${posted.status}): ${(posted.error ?? "").slice(0, 120)}`,
    });
    return;
  }
  await editOriginalInteraction({
    appId,
    interactionToken,
    content: openedThreadId
      ? `Opened <#${openedThreadId}> for \`${id}\` — click **Checkout** to edit.`
      : `Posted listing card for \`${id}\` in <#${targetChannel}>.`,
    label: "listing",
  });
}

async function handleListingComponent(
  body: Record<string, unknown>,
  res: ServerResponse
): Promise<void> {
  const data = body.data as { custom_id?: string } | undefined;
  const parsed = parseLeCustomId(String(data?.custom_id ?? ""));
  if (!parsed) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(ephemeral("Unknown listing-edit control.")));
    return;
  }

  const user = interactionUser(body);
  if (!user) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(ephemeral("Missing user on interaction.")));
    return;
  }

  const channelId = String(body.channel_id ?? "");
  const message = body.message as { id?: string } | undefined;
  const messageId = message?.id;

  if (parsed.kind === "checkout") {
    const existing = getCheckout(parsed.listingId);
    if (existing && existing.staffId === user.id) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify(
          updateMessage({
            content: formatListingCard(existing.snapshot, existing),
            components: listingComponents(parsed.listingId, true),
          })
        )
      );
      return;
    }

    const fetched = await fetchListingSnapshot(parsed.listingId);
    if (!fetched.ok) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(ephemeral(fetched.error)));
      return;
    }

    const claimed = claimCheckout({
      listingId: parsed.listingId,
      staffId: user.id,
      staffTag: user.username,
      channelId,
      messageId,
      snapshot: fetched.snapshot,
    });
    if (!claimed.ok || !claimed.record) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify(ephemeral(claimed.error ?? "Checkout failed.")));
      return;
    }

    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify(
        updateMessage({
          content: formatListingCard(claimed.record.snapshot, claimed.record),
          components: listingComponents(parsed.listingId, true),
        })
      )
    );
    return;
  }

  if (parsed.kind === "release") {
    // Always ACK within 3s — sync helper; idempotent clear if store empty (stale UI).
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify(
        prepareReleaseResponse({
          listingId: parsed.listingId,
          staffId: user.id,
        })
      )
    );
    const chType = (body.channel as { type?: number } | undefined)?.type;
    if (channelId && (chType === 11 || chType === 12)) {
      const botTok = optionalEnv("DISCORD_BOT_TOKEN");
      if (botTok) {
        const discordBase = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";
        void fetch(`${discordBase}/channels/${channelId}`, {
          method: "PATCH",
          headers: { Authorization: `Bot ${botTok}`, "Content-Type": "application/json" },
          body: JSON.stringify({ archived: true }),
        }).catch(() => undefined);
      }
    }
    return;
  }

  if (parsed.kind === "field") {
    const checkout = getCheckout(parsed.listingId);
    if (!checkout) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify(
          ephemeral("Not checked out. Press **Checkout** first (buttons only).")
        )
      );
      return;
    }
    if (checkout.staffId !== user.id) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify(
          ephemeral(
            `Checked out by <@${checkout.staffId}>. One staff per listing.`
          )
        )
      );
      return;
    }
    // Qty: refresh units SoR (qty_on_hand) — never invent blank→0.
    const fieldBody = await prepareFieldModalResponse({
      listingId: parsed.listingId,
      field: parsed.field,
      checkout,
    });
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(fieldBody));
    return;
  }

  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify(ephemeral("Unhandled listing-edit component.")));
}

async function handleListingModal(
  body: Record<string, unknown>,
  res: ServerResponse
): Promise<void> {
  const data = body.data as
    | { custom_id?: string; components?: unknown[] }
    | undefined;
  const parsed = parseLeCustomId(String(data?.custom_id ?? ""));
  if (!parsed || parsed.kind !== "modal") {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(ephemeral("Unknown listing-edit modal.")));
    return;
  }

  const user = interactionUser(body);
  if (!user) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(ephemeral("Missing user on interaction.")));
    return;
  }

  const checkout = getCheckout(parsed.listingId);
  if (!checkout || checkout.staffId !== user.id) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify(
        ephemeral(
          "Checkout required (and must be yours) before saving. One staff / listing."
        )
      )
    );
    return;
  }

  const value = extractModalValue(data as Record<string, unknown>);
  const appId = String(
    (body.application_id as string | undefined) ?? optionalEnv("DISCORD_APPLICATION_ID")
  );
  const interactionToken = String((body.token as string | undefined) ?? "");

  // Modal saves now include Sell API calls. ACK immediately as a deferred update;
  // Discord's initial-response window is ~3s and OAuth + inventory/offer writes can exceed it.
  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ type: 6 }));

  void (async () => {
    const result = await patchListingField({
      snapshot: checkout.snapshot,
      field: parsed.field,
      value,
    });

    if (!result.ok || !result.snapshot) {
      const failure = result.inventory.message || "Patch failed — listing unchanged.";
      await editOriginalInteraction({
        appId,
        interactionToken,
        content:
          formatListingCard(checkout.snapshot, checkout) +
          `\n\n_${failure.replace(/\n/g, " · ")}_`,
        components: listingComponents(parsed.listingId, true),
        label: "listing-edit",
      });
      return;
    }

    updateCheckoutSnapshot(parsed.listingId, result.snapshot);
    const refreshed = getCheckout(parsed.listingId);
    const cardSnapshot = refreshed?.snapshot ?? result.snapshot;
    const cardCheckout = refreshed ?? checkout;

    const summary = [
      `Saved **${parsed.field}** on \`${parsed.listingId}\`.`,
      result.inventory.message,
      result.sell.message,
    ].join("\n");

    await editOriginalInteraction({
      appId,
      interactionToken,
      content:
        formatListingCard(cardSnapshot, cardCheckout) +
        `\n\n_${summary.replace(/\n/g, " · ")}_`,
      components: listingComponents(parsed.listingId, true),
      label: "listing-edit",
    });

    logOpsEvent({
      actor: user.username ?? user.id,
      action: `edited ${parsed.field}`,
      target: parsed.listingId,
      detail: result.sell.message,
    });
    void stockBoard?.refresh().catch(() => undefined);

  })().catch((err) => {
    console.error(
      `[gateway] listing-edit async failed: ${err instanceof Error ? err.message : String(err)}`
    );
    void editOriginalInteraction({
      appId,
      interactionToken,
      content:
        formatListingCard(checkout.snapshot, checkout) +
        `\n\n_Listing save error: ${(err instanceof Error ? err.message : String(err)).slice(0, 160)}_`,
      components: listingComponents(parsed.listingId, true),
      label: "listing-edit",
    }).catch(() => undefined);
  });
}

async function handleInteraction(
  publicKey: string,
  botToken: string,
  applicationId: string,
  req: IncomingMessage,
  res: ServerResponse
) {
  const rawBody = await readRawBody(req);
  const signature = req.headers["x-signature-ed25519"];
  const timestamp = req.headers["x-signature-timestamp"];
  if (typeof signature !== "string" || typeof timestamp !== "string") {
    res.writeHead(401);
    res.end("bad signature headers");
    return;
  }
  if (!verifyDiscordSignature(publicKey, signature, timestamp, rawBody)) {
    res.writeHead(401);
    res.end("invalid signature");
    return;
  }

  const body = JSON.parse(rawBody) as Record<string, unknown>;
  if (body.type === 1) {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ type: 1 }));
    return;
  }

  const intakeCustomId = String(
    (body.data as { custom_id?: string } | undefined)?.custom_id ?? ""
  );
  const isRoleSettings =
    (body.type === 3 || body.type === 5) && isRoleSettingsCustomId(intakeCustomId);
  if (isRoleSettings) {
    const outcome = await handleRoleSettingsInteraction(body, {
      botToken,
      env: process.env,
    });
    res.writeHead(outcome.status, { "Content-Type": "application/json" });
    res.end(JSON.stringify(outcome.json));
    if (outcome.after) {
      void outcome.after().catch((err) =>
        console.error("[role-models] follow-up failed", err instanceof Error ? err.message.slice(0, 160) : err)
      );
    }
    return;
  }

  if ((body.type === 3 || body.type === 5) && isMessageCenterCustomId(intakeCustomId)) {
    const outcome = await handleMessageCenterInteraction(body, {
      botToken,
      env: process.env,
      approvalsChannel: approvalsChannel(process.env),
      staffRoleIds: staffRoleIds(),
    });
    res.writeHead(outcome.status, { "Content-Type": "application/json" });
    res.end(JSON.stringify(outcome.json));
    if (outcome.after) {
      void outcome.after().catch((err) =>
        console.error("[message-center] follow-up failed", err instanceof Error ? err.message.slice(0, 160) : err)
      );
    }
    return;
  }

  const isIntakeCommand =
    body.type === 2 && (body.data as { name?: string } | undefined)?.name === "intake";
  if (isIntakeCommand || ((body.type === 3 || body.type === 5) && parseInId(intakeCustomId))) {
    if (!intake) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify(ephemeral("#intake is not configured (DISCORD_CHANNEL_INTAKE / INTAKE_WORKER_BEARER)."))
      );
      return;
    }
    const outcome = await intake.handleInteraction(body);
    res.writeHead(outcome.status, { "Content-Type": "application/json" });
    res.end(JSON.stringify(outcome.json));
    if (outcome.after) {
      void outcome.after().catch((err) =>
        console.error("[intake] follow-up failed", err instanceof Error ? err.message.slice(0, 160) : err)
      );
    }
    return;
  }

  // MESSAGE_COMPONENT — listing-edit buttons (zero-inference; gateway only).
  if (body.type === 3) {
    const data = body.data as { custom_id?: string } | undefined;
    const customId = String(data?.custom_id ?? "");
    const draftBtn = parseDraftButtonId(customId);
    if (draftBtn) {
      await handleDraftButton(botToken, body, draftBtn, res);
      return;
    }
    if (customId.startsWith("stockboard:page:")) {
      const rest = customId.slice("stockboard:page:".length);
      const sep = rest.lastIndexOf(":");
      const page = sep >= 0 ? Math.max(0, Number.parseInt(rest.slice(sep + 1), 10) || 0) : 0;
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ type: 6 }));
      void stockBoard?.setPage(page).catch((e) => {
        console.error(`[stock-board] page refresh failed: ${e instanceof Error ? e.message : e}`);
      });
      return;
    }
    if (customId.startsWith("inv:page:")) {
      const rest = customId.slice(9);
      const sep = rest.lastIndexOf(":");
      const cat = sep >= 0 ? decodeURIComponent(rest.slice(0, sep)) : "all";
      const page = sep >= 0 ? Math.max(0, Number.parseInt(rest.slice(sep + 1), 10) || 0) : 0;
      const appId =
        applicationId ||
        String((body.application_id as string | undefined) ?? optionalEnv("DISCORD_APPLICATION_ID"));
      const interactionToken = String((body.token as string | undefined) ?? "");
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ type: 6 }));
      void (async () => {
        const summary = await fetchStockSummary(cat);
        const content = formatStockDiscordMessage(summary, page);
        const components =
          summary.units.length > 0 ? buildStockRowComponents(summary.units, summary.categoryFilter, page) : [];
        await editOriginalInteraction({
          appId,
          interactionToken,
          content,
          components,
          label: "stock-page",
        });
      })();
      return;
    }
    if (customId.startsWith("inv:view:") || customId.startsWith("inv:edit:")) {
      const isEdit = customId.startsWith("inv:edit:");
      const unitId = decodeURIComponent(customId.slice(9));
      const appId =
        applicationId ||
        String((body.application_id as string | undefined) ?? optionalEnv("DISCORD_APPLICATION_ID"));
      const interactionToken = String((body.token as string | undefined) ?? "");
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ type: 5, data: { flags: 64 } }));
      void (async () => {
        const snap = await fetchListingSnapshot(unitId);
        if (!snap.ok) {
          await editOriginalInteraction({
            appId,
            interactionToken,
            content: `Could not load unit \`${unitId}\`: ${snap.error}`,
            label: "inv",
          });
          return;
        }
        const u = snap.snapshot;
        const invCh = channelIdFor("inventory") || String((body.channel_id as string | undefined) ?? "");
        const base = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";
        if (!isEdit) {
          const detailLines = [
            `**${u.title || u.sku || unitId}**`,
            `• **ID:** \`${u.id}\` | **SKU:** \`${u.sku || "—"}\` | **Status:** \`${u.status || "—"}\``,
            `• **Price:** ${u.price ? `$${u.price}` : "—"} | **Qty:** ${u.qty || "—"} | **Condition:** ${u.conditionId ?? "—"}`,
            ...(u.categoryId ? [`• **Category ID:** \`${u.categoryId}\``] : []),
            ...(u.ebayItemId ? [`• **eBay ItemID:** \`${u.ebayItemId}\``] : []),
            ...(u.ebayOfferId ? [`• **eBay OfferID:** \`${u.ebayOfferId}\``] : []),
            "",
            `Use **Edit** on the stock board or \`/listing id:${u.id}\` to check this listing out.`,
          ];
          await editOriginalInteraction({
            appId,
            interactionToken,
            content: detailLines.join("\n"),
            label: "inv-view",
          });
          return;
        }
        const threadRes = await fetch(`${base}/channels/${invCh}/threads`, {
          method: "POST",
          headers: { Authorization: `Bot ${botToken}`, "Content-Type": "application/json" },
          body: JSON.stringify({
            name: `edit-${(u.sku || u.title || unitId).slice(0, 70)}`,
            type: 11,
            auto_archive_duration: 60,
          }),
        });
        if (!threadRes.ok) {
          await editOriginalInteraction({
            appId,
            interactionToken,
            content: `Failed to create edit thread (${threadRes.status}). Use \`/listing id:${unitId}\` instead.`,
            label: "inv-edit",
          });
          return;
        }
        const thread = (await threadRes.json()) as { id: string };
        const userId = String((body.member as { user?: { id?: string } })?.user?.id ?? (body.user as { id?: string })?.id ?? "");
        const userTag = String((body.member as { user?: { username?: string } })?.user?.username ?? userId);
        claimCheckout({
          listingId: u.id,
          staffId: userId,
          staffTag: userTag,
          channelId: thread.id,
          snapshot: u,
        });
        await fetch(`${base}/channels/${thread.id}/messages`, {
          method: "POST",
          headers: { Authorization: `Bot ${botToken}`, "Content-Type": "application/json" },
          body: JSON.stringify({
            content: formatListingCard(u, getCheckout(u.id)),
            components: listingComponents(u.id, true),
          }),
        });
        logOpsEvent({ actor: userTag, action: "opened edit thread", target: unitId });
        await editOriginalInteraction({
          appId,
          interactionToken,
          content: `Opened edit thread <#${thread.id}> for \`${unitId}\`.`,
          label: "inv-edit",
        });
      })();
      return;
    }
    if (parseLeCustomId(customId)) {
      await handleListingComponent(body, res);
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(ephemeral("Unknown component.")));
    return;
  }

  // MODAL_SUBMIT — listing-edit field save.
  if (body.type === 5) {
    const data = body.data as { custom_id?: string } | undefined;
    const customId = String(data?.custom_id ?? "");
    if (parseLeCustomId(customId)) {
      await handleListingModal(body, res);
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(ephemeral("Unknown modal.")));
    return;
  }

  if (body.type === 2) {
    const data = body.data as { name?: string } | undefined;
    const commandName = data?.name;

    if (commandName === "models") {
      const outcome = handleRoleSettingsSlash(body, { botToken, env: process.env });
      res.writeHead(outcome.status, { "Content-Type": "application/json" });
      res.end(JSON.stringify(outcome.json));
      return;
    }

    // /stock is gateway-native (catalog fetch + interaction follow-up; no agent).
    if (commandName === "stock") {
      const appId =
        applicationId ||
        String(
          (body.application_id as string | undefined) ??
            optionalEnv("DISCORD_APPLICATION_ID")
        );
      await handleStockSlash(appId, body, res);
      return;
    }

    if (commandName === "log") {
      const opts = (data as { options?: Array<{ name?: string; value?: unknown }> })?.options ?? [];
      const notifyOpt = String(opts.find((o) => o.name === "notify")?.value ?? "off").toLowerCase();
      const userId = String((body.member as { user?: { id?: string } })?.user?.id ?? (body.user as { id?: string })?.id ?? "");
      const enabled = setLogNotify(userId, notifyOpt === "on");
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify(
          ephemeral(
            enabled
              ? "`#listings` ops log notifications **ON** for you."
              : "`#listings` ops log notifications **OFF** for you (silent mode).",
          ),
        ),
      );
      return;
    }

    if (commandName === "status") {
      const appId =
        applicationId ||
        String((body.application_id as string | undefined) ?? optionalEnv("DISCORD_APPLICATION_ID"));
      await handleStatusSlash(appId, body, res);
      return;
    }

    if (commandName === "approve") {
      const appId =
        applicationId ||
        String((body.application_id as string | undefined) ?? optionalEnv("DISCORD_APPLICATION_ID"));
      await handleApproveSlash(appId, body, res);
      return;
    }

    // /listing and aliases are gateway-native (no agent / no LLM inference).
    if (commandName === "listing" || commandName === "edit" || commandName === "modify") {
      const appId =
        applicationId ||
        String(
          (body.application_id as string | undefined) ??
            optionalEnv("DISCORD_APPLICATION_ID")
        );
      await handleListingSlash(botToken, appId, body, res);
      return;
    }

    // Other APPLICATION_COMMANDs — ack immediately, then forward to agent.
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        type: 4,
        data: { content: "Working on it…" },
      })
    );

    const channelId = String(body.channel_id ?? "");
    const guildId = body.guild_id != null ? String(body.guild_id) : undefined;
    const user = interactionUser(body);
    const { content, command } = interactionContent(body);

    void forwardInbound({
      channelId,
      guildId,
      channelName: nameForChannel(channelId),
      authorId: user?.id,
      authorTag: user?.username,
      content,
      command,
    });
    return;
  }

  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(JSON.stringify({ type: 1 }));
}

const DISCORD_API = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";

function isLoopback(req: IncomingMessage): boolean {
  const raw = req.socket.remoteAddress || "";
  return (
    raw === "127.0.0.1" ||
    raw === "::1" ||
    raw === "::ffff:127.0.0.1"
  );
}

function bearerAuthorized(req: IncomingMessage, expected: string): boolean {
  if (!expected) return false;
  const header = req.headers.authorization;
  if (typeof header !== "string") return false;
  const m = /^Bearer\s+(.+)$/i.exec(header.trim());
  if (!m) return false;
  const got = m[1].trim();
  if (got.length !== expected.length) return false;
  // Constant-time-ish compare (avoid early exit on first mismatch for short secrets).
  let diff = 0;
  for (let i = 0; i < got.length; i++) {
    diff |= got.charCodeAt(i) ^ expected.charCodeAt(i);
  }
  return diff === 0;
}

async function postChannelMessage(
  token: string,
  channelId: string,
  content: string,
  opts: { noPing?: boolean } = {}
): Promise<{ ok: boolean; status: number; messageId?: string; error?: string }> {
  const trimmed =
    content.length > 1900 ? `${content.slice(0, 1900)}\n…(truncated)` : content;
  const res = await fetch(`${DISCORD_API}/channels/${channelId}/messages`, {
    method: "POST",
    headers: {
      Authorization: `Bot ${token}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(opts.noPing ? { content: trimmed, allowed_mentions: { parse: [] } } : { content: trimmed }),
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

async function editChannelMessage(token: string, channelId: string, messageId: string, content: string): Promise<void> {
  const res = await fetch(`${DISCORD_API}/channels/${channelId}/messages/${messageId}`, {
    method: "PATCH",
    headers: { Authorization: `Bot ${token}`, "Content-Type": "application/json" },
    body: JSON.stringify({ content: content.slice(0, 1900), allowed_mentions: { parse: [] } }),
  });
  if (!res.ok) console.error(`[gateway] edit message failed ${res.status}`);
}

/** Loopback + Bearer guard for the worker-facing routes; writes the error response and returns false when refused. */
function guardLocal(req: IncomingMessage, res: ServerResponse, bearer: string): boolean {
  if (!isLoopback(req)) {
    res.writeHead(403, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: "loopback only" }));
    return false;
  }
  if (!bearerAuthorized(req, bearer)) {
    res.writeHead(401, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: "unauthorized" }));
    return false;
  }
  return true;
}

function sendJson(res: ServerResponse, status: number, obj: unknown): void {
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(JSON.stringify(obj));
}

async function readJsonBody(req: IncomingMessage, res: ServerResponse): Promise<Record<string, unknown> | null> {
  try {
    return JSON.parse((await readRawBody(req)) || "{}") as Record<string, unknown>;
  } catch {
    sendJson(res, 400, { ok: false, error: "invalid json" });
    return null;
  }
}

/** POST /v1/alert: workers (intake, mail poller, eBay jobs) report a failure; the hub dedupes and rate-limits. */
async function handleAlertRoute(bearer: string, req: IncomingMessage, res: ServerResponse): Promise<void> {
  if (!guardLocal(req, res, bearer)) return;
  const body = await readJsonBody(req, res);
  if (!body) return;
  const parsed = parseAlertBody(body);
  if ("error" in parsed) return sendJson(res, 400, { ok: false, error: parsed.error });
  if (!alertHub) return sendJson(res, 503, { ok: false, error: "alert hub not ready" });
  const out = await alertHub.raise(parsed);
  sendJson(res, 200, { ok: true, sent: out.sent, why: out.why });
}

/** GET /v1/status: the same digest as /status, for the agent's status tool. */
async function handleStatusRoute(bearer: string, req: IncomingMessage, res: ServerResponse): Promise<void> {
  if (!guardLocal(req, res, bearer)) return;
  await monitor?.tick().catch(() => undefined);
  const text = await collectStatus(statusDeps());
  sendJson(res, 200, { ok: true, text, checks: monitor?.states() ?? [], pending_drafts: listPendingDrafts().length });
}

function proposalDeps(token: string): ProposalDeps {
  return {
    fetchSnapshot: fetchListingSnapshot,
    patchField: patchListingField,
    post: async (channelId, content) => {
      const r = await postChannelMessage(token, channelId, content, { noPing: true });
      return { ok: r.ok, messageId: r.messageId, error: r.error };
    },
    react: (channelId, messageId) => seedDraftReactions({ token, channelId, messageId }),
    edit: (channelId, messageId, content) => editChannelMessage(token, channelId, messageId, content),
    isStaff: (roles) => {
      const need = staffRoleIds();
      return need.length === 0 || need.some((r) => roles.includes(r));
    },
    publishedStatuses: [optionalEnv("LISTING_PUBLISHED_STATUS", "live"), "live", "listed"],
  };
}

/** POST /v1/listing-edit: propose a change (staff 👍 applies it). GET lists proposals. */
async function handleEditProposalRoute(token: string, bearer: string, req: IncomingMessage, res: ServerResponse): Promise<void> {
  if (!guardLocal(req, res, bearer)) return;
  if (req.method === "GET") {
    return sendJson(res, 200, { ok: true, proposals: listProposals().map((p) => ({ id: p.id, unit: p.unit, status: p.status, fields: p.changes.map((c) => c.field), messageId: p.messageId })) });
  }
  const body = await readJsonBody(req, res);
  if (!body) return;
  const deps = proposalDeps(token);
  const parsed = parseProposalBody(body, deps.publishedStatuses);
  if (!parsed.ok) return sendJson(res, 400, { ok: false, error: parsed.error });
  const out = await createProposal(parsed.input, approvalsChannel(), deps);
  if (!out.ok) return sendJson(res, out.status, { ok: false, error: out.error });
  sendJson(res, 200, { ok: true, id: out.proposal.id, unit: out.proposal.unit, messageId: out.proposal.messageId, channelId: out.proposal.channelId, status: out.proposal.status });
}

/**
 * Authenticated localhost draft gate for prep/publish workers.
 * POST /v1/listing-draft | /listing-draft
 * Authorization: Bearer DISCORD_CHANNEL_BEARER · loopback only
 * Body: { unitId, title, price, qty, condition?, sku?, fields?, imageUrls?, channelId? }
 * → posts embed to #listings (or channelId / #approvals fallback), seeds 👍/❌.
 *
 * GET /v1/listing-draft?unitId=… | /v1/listing-draft/:unitId
 * → pending/approved/held/publish_* status (no secrets).
 */
async function handleListingDraft(
  token: string,
  bearer: string,
  req: IncomingMessage,
  res: ServerResponse,
  path: string
) {
  if (!isLoopback(req)) {
    res.writeHead(403, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: "loopback only" }));
    return;
  }
  if (!bearerAuthorized(req, bearer)) {
    res.writeHead(401, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: "unauthorized" }));
    return;
  }

  if (req.method === "GET") {
    const url = new URL(req.url || path, "http://127.0.0.1");
    let unitId = url.searchParams.get("unitId") || url.searchParams.get("unit_id") || "";
    const pathParts = path.split("/").filter(Boolean);
    // /v1/listing-draft/:unitId or /listing-draft/:unitId
    if (!unitId && pathParts.length >= 2) {
      const idx = pathParts.indexOf("listing-draft");
      if (idx >= 0 && pathParts[idx + 1]) unitId = pathParts[idx + 1];
    }
    if (!unitId) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          pending: listPendingDrafts().map((d) => draftStatusPayload(d)),
        })
      );
      return;
    }
    const draft = getDraftByUnit(unitId);
    if (!draft) {
      res.writeHead(404, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: false, error: "unknown unitId" }));
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(draftStatusPayload(draft)));
    return;
  }

  if (req.method !== "POST") {
    res.writeHead(405, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: "method not allowed" }));
    return;
  }

  let body: Record<string, unknown>;
  try {
    const raw = await readRawBody(req);
    body = JSON.parse(raw || "{}") as Record<string, unknown>;
  } catch {
    res.writeHead(400, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: "invalid json" }));
    return;
  }

  const normalized = normalizeDraftInput(body);
  if (!normalized.ok) {
    res.writeHead(400, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: normalized.error }));
    return;
  }

  const channelId =
    normalized.draft.channelId ||
    defaultListingsChannel();
  if (!channelId) {
    res.writeHead(500, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        ok: false,
        error:
          "DISCORD_CHANNEL_LISTINGS (or APPROVALS) unset and no channelId in body",
      })
    );
    return;
  }

  const posted = await postDraftMessage({
    token,
    channelId,
    draft: normalized.draft,
  });
  if (!posted.ok || !posted.messageId) {
    res.writeHead(posted.status || 502, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        ok: false,
        status: posted.status,
        error: posted.error ?? "post failed",
      })
    );
    return;
  }

  const pending = registerPendingDraft({
    input: normalized.draft,
    channelId,
    messageId: posted.messageId,
  });
  const mark = await markAwaitingApproval(pending.unitId);
  if (!mark.ok) console.error(`[gateway] pending_approval status not written for ${pending.unitId}: ${mark.message}`);
  void seedDraftReactions({
    token,
    channelId,
    messageId: posted.messageId,
  });

  console.log(
    `[gateway] listing-draft pending unit=${pending.unitId} messageId=${posted.messageId} channel=${channelId}`
  );
  res.writeHead(200, { "Content-Type": "application/json" });
  res.end(
    JSON.stringify({
      ...draftStatusPayload(pending),
      seededReactions: ["👍", "❌"],
    })
  );
}

async function handleDraftReaction(
  token: string,
  packet: {
    user_id?: string;
    message_id?: string;
    channel_id?: string;
    guild_id?: string;
    emoji?: { name?: string | null; id?: string | null };
    member?: {
      roles?: string[];
      user?: { id?: string; username?: string; bot?: boolean };
    };
  }
): Promise<void> {
  const messageId = String(packet.message_id ?? "");
  const proposal = await handleProposalReaction(
    {
      messageId,
      emoji: packet.emoji?.name,
      userId: String(packet.user_id ?? packet.member?.user?.id ?? ""),
      isBot: Boolean(packet.member?.user?.bot),
      roles: packet.member?.roles ?? [],
    },
    proposalDeps(token)
  );
  if (proposal) {
    console.log(`[gateway] listing-edit ${proposal.id} ${proposal.status} unit=${proposal.unit} by=${proposal.resolvedBy ?? "?"}`);
    return;
  }
  const draft = getDraftByMessage(messageId);
  if (!draft) return; // not a tracked draft card

  const userId = String(packet.user_id ?? packet.member?.user?.id ?? "");
  const begun = beginDraftDecision(draft, {
    emojiName: packet.emoji?.name,
    userId,
    userTag: packet.member?.user?.username,
    roles: packet.member?.roles ?? [],
    isBot: Boolean(packet.member?.user?.bot),
  });
  if (!begun.ok) return;
  await finishDraftDecision(token, begun.draft, begun.action, userId);
}

type DraftDecisionArgs = {
  emojiName: string | null | undefined;
  userId: string;
  userTag?: string;
  roles: string[];
  isBot: boolean;
};

/**
 * Synchronous half of a staff decision, shared by the 👍/❌ reaction and the Approve/Reject buttons: staff gate,
 * resolve the draft (so a double click cannot double-publish), and lock the intake card at once on approve.
 */
function beginDraftDecision(
  draft: PendingDraft,
  args: DraftDecisionArgs
): { ok: true; draft: PendingDraft; action: "approve" | "hold" } | { ok: false; reason: string } {
  const decision = evaluateReaction({
    emojiName: args.emojiName,
    userId: args.userId,
    isBot: args.isBot,
    memberRoleIds: args.roles,
    currentStatus: draft.status,
  });
  if (decision.action === "ignore") return { ok: false, reason: decision.reason };
  const resolved = resolveDraft({
    unitId: draft.unitId,
    action: decision.action,
    userId: args.userId,
    userTag: args.userTag,
    emoji: decision.emoji,
  });
  if (!resolved.ok) return { ok: false, reason: resolved.error };
  if (decision.action === "approve") void intake?.lockUnit(draft.unitId).catch(() => undefined);
  return { ok: true, draft: resolved.draft, action: decision.action };
}

/** Async half: inventory status PATCH, publish gate, alerts, card refresh. */
async function finishDraftDecision(
  token: string,
  draft: PendingDraft,
  action: "approve" | "hold",
  userId: string
): Promise<void> {
  // Inventory SoR first (API status) — independent of marketplace list gate.
  await patchUnitStatusOnDecision(draft, action);

  if (action === "approve" && !draft.sorPatch?.blocked) {
    await enqueuePublish(draft);
  }
  if (draft.status === "publish_failed") {
    opsAlert("publish", `publish failed for unit ${draft.unitId}: ${draft.publish?.message ?? "unknown"}`, `publish:${draft.unitId}`);
  }
  if (draft.sorPatch && draft.sorPatch.attempted && !draft.sorPatch.stubbed && (draft.sorPatch.httpStatus ?? 0) >= 300) {
    opsAlert("units-api", `status PATCH after ${action === "approve" ? "approve" : "reject"} failed for unit ${draft.unitId}: ${draft.sorPatch.message}`, `sor:${draft.unitId}`);
  }
  persistDrafts();

  if (draft.messageId) {
    await updateDraftMessage({ token, channelId: draft.channelId, messageId: draft.messageId, draft });
  }
  // Close the originating #intake thread once the item is actually listed.
  if (draft.status === "published" && draft.fields?.source === "discord intake" && draft.channelId) {
    const api = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";
    await fetch(`${api}/channels/${draft.channelId}`, {
      method: "PATCH",
      headers: { Authorization: `Bot ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ archived: true }),
    }).catch(() => undefined);
  }
  intake?.kick(500);

  console.log(
    `[gateway] listing-draft ${draft.status} unit=${draft.unitId} by=${userId} sor=${draft.sorPatch?.message ?? "n/a"}`
  );
}

const DRAFT_IGNORE_TEXT: Record<string, string> = {
  "not staff role": "Only staff can approve or reject listings.",
  bot: "Bots cannot approve listings.",
  "missing user": "Could not tell who clicked.",
};

/** After a deploy: put the buttons on cards posted by the previous version and mark their units pending_approval. */
async function backfillPendingDrafts(token: string): Promise<void> {
  for (const d of listPendingDrafts()) {
    try {
      if (d.messageId) await updateDraftMessage({ token, channelId: d.channelId, messageId: d.messageId, draft: d });
      const mark = await markAwaitingApproval(d.unitId);
      if (!mark.ok) console.error(`[gateway] pending_approval backfill ${d.unitId}: ${mark.message}`);
    } catch (e) {
      console.error(`[gateway] draft backfill ${d.unitId} failed: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
    }
  }
}

/** Approve for listing / Reject / Retry publish buttons on the #listings draft card (instant, staff-gated). */
async function handleDraftButton(
  botToken: string,
  body: Record<string, unknown>,
  parsed: { action: "approve" | "hold"; unitId: string },
  res: ServerResponse
): Promise<void> {
  const reply = (json: Record<string, unknown>) => {
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(json));
  };
  const member = body.member as { roles?: string[]; user?: { id?: string; username?: string; bot?: boolean } } | undefined;
  const user = (member?.user ?? body.user) as { id?: string; username?: string; bot?: boolean } | undefined;
  const messageId = String((body.message as { id?: string } | undefined)?.id ?? "");
  const byUnit = getDraftByUnit(parsed.unitId);
  const draft = (messageId ? getDraftByMessage(messageId) : undefined) ?? (byUnit?.status === "publish_failed" ? byUnit : undefined);
  if (!draft) {
    reply(ephemeral("This draft card is no longer active (superseded by a newer draft, or already cleared). Use the latest draft for the item, or `/approve`."));
    return;
  }
  const begun = beginDraftDecision(draft, {
    emojiName: parsed.action === "approve" ? REACTION_APPROVE : REACTION_REJECT,
    userId: String(user?.id ?? ""),
    userTag: user?.username,
    roles: member?.roles ?? [],
    isBot: Boolean(user?.bot),
  });
  if (!begun.ok) {
    const done = draft.status === "held" ? "rejected (held)" : "approved";
    const already = begun.reason === "already resolved" || /^already /.test(begun.reason);
    reply(ephemeral(DRAFT_IGNORE_TEXT[begun.reason] ?? (already ? `Already ${done}: nothing more to do.` : begun.reason)));
    return;
  }
  const note = begun.action === "approve" ? "_Applying approval…_" : "_Applying hold…_";
  reply({ type: 7, data: { ...draftMessageBody(begun.draft, note), allowed_mentions: { parse: [] } } });
  void finishDraftDecision(botToken, begun.draft, begun.action, String(user?.id ?? "")).catch((err) =>
    console.error("[draft-gate] decision follow-up failed", err instanceof Error ? err.message.slice(0, 160) : err)
  );
}

/**
 * Authenticated localhost notify for VPS jobs (mail intake, etc.).
 * POST /v1/notify | /notify
 * Authorization: Bearer DISCORD_CHANNEL_BEARER
 * Body: { "channelId": "<snowflake>", "content": "..." }
 * Optional aliases: channel_id, channel.
 */
async function handleNotify(
  token: string,
  bearer: string,
  req: IncomingMessage,
  res: ServerResponse
) {
  if (!isLoopback(req)) {
    res.writeHead(403, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: "loopback only" }));
    return;
  }
  if (!bearerAuthorized(req, bearer)) {
    res.writeHead(401, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: "unauthorized" }));
    return;
  }

  let body: Record<string, unknown>;
  try {
    const raw = await readRawBody(req);
    body = JSON.parse(raw || "{}") as Record<string, unknown>;
  } catch {
    res.writeHead(400, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ ok: false, error: "invalid json" }));
    return;
  }

  const channelId = String(
    body.channelId ?? body.channel_id ?? body.channel ?? ""
  ).trim();
  const content = String(body.content ?? "").trim();
  if (!channelId || !content) {
    res.writeHead(400, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        ok: false,
        error: "channelId and content required",
      })
    );
    return;
  }

  const result = await postChannelMessage(token, channelId, content);
  const status = result.ok ? 200 : result.status || 502;
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(JSON.stringify(result));
  if (result.ok) {
    console.log(
      `[gateway] notify ok channel=${channelId} messageId=${result.messageId ?? "?"}`
    );
  } else {
    console.error(
      `[gateway] notify failed channel=${channelId} status=${result.status} err=${(result.error ?? "").slice(0, 120)}`
    );
  }
}

async function startGatewaySocket(token: string, guildId: string) {
  const intents =
    INTENTS.GUILDS |
    INTENTS.GUILD_MESSAGES |
    INTENTS.GUILD_MESSAGE_REACTIONS |
    INTENTS.MESSAGE_CONTENT;

  let heartbeatTimer: ReturnType<typeof setInterval> | undefined;
  let seq: number | null = null;
  /** Set from READY — used so seed 👍/❌ from the bot never count as staff. */
  let botUserId: string | undefined;

  const connectOnce = async () => {
    const gatewayInfo = (await fetch("https://discord.com/api/v10/gateway").then(
      (r) => r.json()
    )) as { url: string };
    const url = `${gatewayInfo.url}/?v=10&encoding=json`;
    const ws = new WebSocket(url);

    ws.addEventListener("open", () => {
      console.log("[gateway] discord gateway socket open");
    });

    ws.addEventListener("message", (event) => {
      const packet = JSON.parse(String(event.data)) as {
        op: number;
        d: Record<string, unknown>;
        s: number | null;
        t: string | null;
      };
      if (packet.s != null) seq = packet.s;

      if (packet.op === 10) {
        const interval = Number(packet.d.heartbeat_interval);
        heartbeatTimer = setInterval(() => {
          ws.send(JSON.stringify({ op: 1, d: seq }));
        }, interval);
        ws.send(
          JSON.stringify({
            op: 2,
            d: {
              token,
              intents,
              properties: { os: "linux", browser: "s-mart-gateway", device: "s-mart-gateway" },
            },
          })
        );
        return;
      }

      if (packet.op === 0 && packet.t === "READY") {
        const ready = packet.d as { user?: { id?: string } };
        if (ready.user?.id) {
          botUserId = ready.user.id;
          socketReady = true;
          void alertHub?.recover("down:discord-socket", "discord-socket", "discord-socket is back up");
          if (intake) intake.botUserId = botUserId;
          console.log("[gateway] READY botUserId captured (value not logged)");
        }
        return;
      }

      if (packet.op === 0 && packet.t === "MESSAGE_REACTION_ADD") {
        const reaction = packet.d as {
          user_id?: string;
          message_id?: string;
          channel_id?: string;
          guild_id?: string;
          emoji?: { name?: string | null; id?: string | null };
          member?: {
            roles?: string[];
            user?: { id?: string; username?: string; bot?: boolean };
          };
        };
        if (reaction.guild_id && reaction.guild_id !== guildId) return;
        const uid = String(reaction.user_id ?? reaction.member?.user?.id ?? "");
        if (botUserId && uid === botUserId) return;
        void handleDraftReaction(token, reaction);
        return;
      }

      if (packet.op === 0 && packet.t === "MESSAGE_CREATE") {
        const msg = packet.d as {
          id: string;
          content?: string;
          channel_id: string;
          guild_id?: string;
          author?: { id: string; username?: string; bot?: boolean };
          member?: { roles?: string[] };
          mentions?: Array<{ id: string }>;
          mention_roles?: string[];
          message_reference?: { message_id?: string };
          attachments?: Array<{
            id: string;
            filename: string;
            content_type?: string;
            size?: number;
            url: string;
          }>;
        };
        if (msg.guild_id && msg.guild_id !== guildId) return;
        void handleMessageCenterMessage(msg, { botToken: token, env: process.env, staffRoleIds: staffRoleIds(), botUserId: botUserId || undefined })
          .catch((err) => {
            console.error("[message-center] reply failed", err instanceof Error ? err.message.slice(0, 160) : err);
            return false;
          })
          .then((handled) => {
            if (!handled) routeMessage(msg);
          });
      }

      function routeMessage(msg: Parameters<IntakeGateway["onMessage"]>[0] & Parameters<typeof forwardAdminMessage>[0]) {
        if (intake) {
          const intakeHandler = intake;
          void intakeHandler
            .onMessage(msg)
            .then((consumed) => {
              if (!consumed) forwardAdminMessage(msg);
            })
            .catch((err) =>
              console.error("[intake] message failed", err instanceof Error ? err.message.slice(0, 160) : err)
            );
          return;
        }
        forwardAdminMessage(msg);
      }

      function forwardAdminMessage(msg: {
        id: string;
        content?: string;
        channel_id: string;
        guild_id?: string;
        author?: { id: string; username?: string; bot?: boolean };
        mentions?: Array<{ id: string }>;
      }) {
        if (msg.author?.bot) return;
        if (!msg.content || msg.content.trim() === "") return;

        const channelName = nameForChannel(msg.channel_id);
        const mentioned = Boolean(botUserId && msg.mentions?.some((m) => m.id === botUserId));
        // Mapped admin channels always; anywhere else only when @S-Mart is mentioned (or DISCORD_FORWARD_ALL=1)
        if (!channelName && !mentioned && optionalEnv("DISCORD_FORWARD_ALL") !== "1") return;
        const content = botUserId ? msg.content.replace(new RegExp(`<@!?${botUserId}>`, "g"), "@S-Mart").trim() : msg.content;

        void forwardInbound({
          channelId: msg.channel_id,
          guildId: msg.guild_id,
          channelName,
          authorId: msg.author?.id,
          authorTag: msg.author?.username,
          content: content || msg.content,
          messageId: msg.id,
        });
      }
    });

    ws.addEventListener("close", () => {
      console.error("[gateway] socket closed; reconnecting in 5s");
      socketReady = false;
      if (heartbeatTimer) clearInterval(heartbeatTimer);
      setTimeout(() => void connect(), 5000);
    });

    ws.addEventListener("error", () => {
      console.error("[gateway] socket error");
      ws.close();
    });
  };

  const connect = async (): Promise<void> => {
    try {
      await connectOnce();
    } catch (err) {
      socketReady = false;
      console.error(`[gateway] socket connect failed (${err instanceof Error ? err.message.slice(0, 80) : "error"}); retrying in 10s`);
      setTimeout(() => void connect(), 10_000);
    }
  };

  socketReady = false;
  await connect();
}

async function main() {
  const token = requireEnv("DISCORD_BOT_TOKEN");
  const publicKey = requireEnv("DISCORD_PUBLIC_KEY");
  const guildId = requireEnv("DISCORD_GUILD_ID");
  const appId = optionalEnv("DISCORD_APPLICATION_ID");
  const port = Number(optionalEnv("GATEWAY_PORT", "8787"));

  const alertsChannel = channelIdFor("agent-alerts");
  alertHub = new AlertHub({
    post: async (line) => (alertsChannel ? (await postChannelMessage(token, alertsChannel, line, { noPing: true })).ok : false),
    log: (m) => console.error(`[alerts] ${m}`),
    dedupeMs: (Number(optionalEnv("ALERT_DEDUPE_MIN", "15")) || 15) * 60_000,
    maxPerWindow: Number(optionalEnv("ALERT_MAX_PER_10MIN", "6")) || 6,
  });
  setUnitsFailureHook((f) => {
    const path = f.path.replace(/\/units\/[^/]+/, "/units/{id}");
    const what = f.kind === "network" ? "unreachable" : f.kind === "4025" ? `json_valid 4025 not recoverable (HTTP ${f.status})` : `HTTP ${f.status}`;
    opsAlert("units-api", `${f.method} ${path} ${what}: ${f.detail}`, `units:${f.kind}:${f.status}:${f.method}`);
  });
  process.on("unhandledRejection", (reason) => {
    const msg = reason instanceof Error ? reason.message : String(reason);
    console.error(`[gateway] unhandled rejection: ${msg.slice(0, 200)}`);
    opsAlert("gateway", `unhandled error: ${msg.slice(0, 120)}`, "gateway:unhandled");
  });
  process.on("uncaughtException", (err) => {
    console.error(`[gateway] uncaught exception: ${err.message.slice(0, 200)}`);
    opsAlert("gateway", `crashed (restarting): ${err.message.slice(0, 120)}`, "gateway:crash");
    setTimeout(() => process.exit(1), 1500).unref();
  });

  const dir = stateDir();
  const loadedDrafts = initDraftPersistence(`${dir}/drafts.json`);
  initOpsLogPrefs(`${dir}/ops-log-prefs.json`);
  if (loadedDrafts.error) opsAlert("gateway", `could not read ${dir}/drafts.json: ${loadedDrafts.error}`, "gateway:drafts-load");
  const loadedEdits = initProposalPersistence(`${dir}/edits.json`, fsAdapter);
  console.log(`[gateway] restored ${loadedDrafts.loaded} listing drafts and ${loadedEdits} edit proposals from ${dir}`);
  const stateErr = persistDrafts();
  if (stateErr) opsAlert("gateway", `state dir ${dir} is not writable (${stateErr}); pending 👍 cards will not survive a restart`, "gateway:state-dir");

  void backfillPendingDrafts(token);

  if (appId) {
    await registerSlashCommands(appId, guildId, token);
  } else {
    console.log(
      "[gateway] DISCORD_APPLICATION_ID unset — skip slash command upsert (still serve interactions)"
    );
  }

  if (optionalEnv("ROLE_SETTINGS_PANEL", "1") !== "0") {
    void ensureRoleSettingsPanel({ botToken: token })
      .then((r) => {
        if (r.ok) console.log(`[gateway] role settings panel ready in ${optionalEnv("DISCORD_CHANNEL_ADMIN", "1000000000000000107")}`);
        else console.error(`[gateway] role settings panel failed status=${r.status} ${r.error ?? ""}`);
      })
      .catch((e) => console.error(`[gateway] role settings panel failed: ${e instanceof Error ? e.message.slice(0, 160) : e}`));
  }

  if (optionalEnv("MESSAGE_CENTER_ENABLED", "1") !== "0") {
    let mcBusy = false;
    let mcLastErr = "";
    const mcTick = () => {
      if (mcBusy || !messageCenterEnabled(process.env)) return;
      mcBusy = true;
      void syncMessageCenter({ botToken: token, env: process.env })
        .then((r) => {
          if (r.threads || r.posted) console.log(`[message-center] threads+${r.threads} messages+${r.posted} cards~${r.cards}`);
          const err = r.errors.join("; ").slice(0, 300);
          if (err && err !== mcLastErr) console.error(`[message-center] ${err}`);
          mcLastErr = err;
        })
        .catch((e) => console.error(`[message-center] sync failed: ${e instanceof Error ? e.message.slice(0, 160) : e}`))
        .finally(() => {
          mcBusy = false;
        });
    };
    mcTick();
    setInterval(mcTick, (Number(optionalEnv("MESSAGE_CENTER_SYNC_SEC", "60")) || 60) * 1000).unref();
  }

  intake = createIntakeGateway(token, appId, async (args) => {
    const context = {
      unitId: args.unitId,
      state: args.row.state,
      title: args.row.title,
      list_price: args.row.list_price,
      qty_on_hand: args.row.qty_on_hand,
      condition_id: args.row.condition_id,
      category_id: args.row.category_id,
      missing: args.row.missing,
      photos: args.row.photos?.length ?? 0,
    };
    const prefix = `[intake thread unit=${args.unitId} state=${args.row.state}` +
      `${args.row.missing?.length ? ` missing=${args.row.missing.join(",")}` : ""}]\n`;
    await forwardInbound({
      channelId: args.channelId,
      threadId: args.channelId,
      guildId: args.guildId,
      channelName: args.row.channel_id ? nameForChannel(args.row.channel_id) : undefined,
      authorId: args.authorId,
      authorTag: args.authorTag,
      content: prefix + args.content,
      messageId: args.messageId,
      unitId: args.unitId,
      context,
    });
  });
  if (intake) {
    intake.start(Number(optionalEnv("INTAKE_BOARD_INTERVAL_MS", "15000")));
    console.log("[gateway] #intake enabled (board, threads, /intake status)");
  } else {
    console.log("[gateway] #intake disabled (DISCORD_CHANNEL_INTAKE unset)");
  }

  const inventoryChannel = channelIdFor("inventory");
  if (inventoryChannel) {
    stockBoard = new StockBoard(new RestDiscord(token), inventoryChannel, undefined, `${stateDir()}/stock-board.json`);
    stockBoard.start(Number(optionalEnv("STOCK_BOARD_INTERVAL_MS", "60000")) || 60_000);
    console.log("[gateway] #inventory stock board enabled");
  } else {
    console.log("[gateway] #inventory stock board disabled (DISCORD_CHANNEL_INVENTORY unset)");
  }

  const welcomeChannel = optionalEnv("DISCORD_CHANNEL_WELCOME");
  if (welcomeChannel) {
    welcomeGuideEnabled = true;
    void ensureWelcomeGuide(
      new RestDiscord(token),
      welcomeChannel,
      guildId,
      `${stateDir()}/welcome-guide.json`,
    ).catch((e) => console.error(`[welcome-guide] setup failed: ${e instanceof Error ? e.message : e}`));
    console.log("[gateway] #welcome guide enabled");
  }

  const channelBearer = optionalEnv("DISCORD_CHANNEL_BEARER");
  if (!channelBearer) {
    console.log(
      "[gateway] DISCORD_CHANNEL_BEARER unset — /v1/notify will 401 until set"
    );
  }

  const server = createServer((req, res) => {
    const path = (req.url || "").split("?")[0];
    if (req.method === "POST" && (path === "/interactions" || path === "/")) {
      void handleInteraction(publicKey, token, appId, req, res);
      return;
    }
    if (req.method === "POST" && (path === "/v1/notify" || path === "/notify")) {
      void handleNotify(token, channelBearer, req, res);
      return;
    }
    if (
      (req.method === "POST" || req.method === "GET") &&
      (path === "/v1/listing-draft" ||
        path === "/listing-draft" ||
        path.startsWith("/v1/listing-draft/") ||
        path.startsWith("/listing-draft/"))
    ) {
      void handleListingDraft(token, channelBearer, req, res, path);
      return;
    }
    if (req.method === "POST" && path === "/v1/alert") {
      void handleAlertRoute(channelBearer, req, res);
      return;
    }
    if (req.method === "GET" && path === "/v1/status") {
      void handleStatusRoute(channelBearer, req, res);
      return;
    }
    if ((req.method === "POST" || req.method === "GET") && path === "/v1/listing-edit") {
      void handleEditProposalRoute(token, channelBearer, req, res);
      return;
    }
    if (req.method === "GET" && path === "/healthz") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          alerts: Boolean(alertsChannel) && Boolean(channelBearer),
          alerts_24h: alertHub?.summary().total ?? 0,
          socket: socketReady,
          channels: Object.values(channelNameMap()).sort(),
          pending_edits: listProposals().filter((p) => p.status === "pending").length,
          checks: monitor?.states().map((c) => ({ name: c.name, ok: !c.down })) ?? [],
          notify: Boolean(channelBearer),
          listing_edit: true,
          listing_draft_gate: true,
          listing_draft_sor_patch: sorStatusPatchEnabled(),
          ebay_sell_patch: process.env.EBAY_SELL_PATCH_ENABLED === "1",
          ebay_list: process.env.EBAY_LIST_ENABLED === "1",
          pending_drafts: listPendingDrafts().length,
          intake: Boolean(intake),
          intake_units: intake ? intake.rows.length : 0,
          stock_board: Boolean(stockBoard),
          welcome_guide: welcomeGuideEnabled,
        })
      );
      return;
    }
    res.writeHead(404);
    res.end("not found");
  });

  server.listen(port, "0.0.0.0", () => {
    console.log(
      `[gateway] interactions :${port}/interactions · notify :${port}/v1/notify · listing-draft :${port}/v1/listing-draft (loopback+Bearer)`
    );
  });

  monitor = new OpsMonitor(
    alertHub,
    buildChecks({
      fetch,
      env: process.env,
      now: Date.now,
      startedAt,
      socket: () => socketReady,
      readFile: (path) => fsAdapter.read(path),
    }),
    { intervalMs: (Number(optionalEnv("OPS_CHECK_INTERVAL_SEC", "60")) || 60) * 1000, log: (m) => console.error(`[monitor] ${m}`) }
  );
  monitor.start();
  opsAlert("gateway", "gateway started", "gateway:start", "info");
  const digestHours = Number(optionalEnv("STATUS_DIGEST_HOURS", "24"));
  if (digestHours > 0 && alertsChannel) {
    setInterval(() => {
      void collectStatus(statusDeps())
        .then((text) => postChannelMessage(token, alertsChannel, text, { noPing: true }))
        .catch((e) => console.error(`[gateway] status digest failed: ${e instanceof Error ? e.message.slice(0, 80) : e}`));
    }, digestHours * 3_600_000).unref();
  }

  if (optionalEnv("DISCORD_GATEWAY_ENABLED", "1") === "1") {
    await startGatewaySocket(token, guildId);
  } else {
    console.log("[gateway] DISCORD_GATEWAY_ENABLED=0 — interactions only");
  }
}

main().catch((err) => {
  console.error("[gateway] fatal", err instanceof Error ? err.message : err);
  process.exit(1);
});
