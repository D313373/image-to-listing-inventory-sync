/**
 * Devin-backed Discord agent. Drop-in replacement for the Agent SDK service:
 * - POST /v1/channels/discord/inbound (127.0.0.1:DEVIN_AGENT_PORT, Bearer DISCORD_CHANNEL_BEARER), same body the gateway sends.
 * - One Devin session per Discord channel/thread; Devin's chat messages are posted back to Discord.
 * - Narrow tool API for those sessions on 127.0.0.1:DEVIN_AGENT_TOOL_PORT (nginx exposes it at /agent-api/),
 *   authenticated with DEVIN_AGENT_TOOL_TOKEN, passed to each session as a session secret.
 * Run under Node: npx --yes tsx gateway/devin-agent.ts
 */
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";
import { execFile, execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { promisify } from "node:util";
import { timingSafeEqual } from "node:crypto";
import { loadUnitRows, searchRows, countRows, findUnit, detailOf, type UnitFilter, type SortKey, type GroupBy } from "./units-query";
import { fetchStockSummary } from "./stock-slash";
import { postDiscordMessage } from "../bot/lib/discord-rest";
import { loadRoleSettings, storedApiKey } from "./role-model-config";

const execFileAsync = promisify(execFile);

type Obj = Record<string, unknown>;
type SessionRec = {
  devinId: string;
  createdAt: number;
  lastUsed: number;
  activeUntil: number;
  replyChannel: string;
  replyTo?: string;
  seen: string[];
};
type ClaudeRec = {
  createdAt: number;
  lastUsed: number;
  replyChannel: string;
  replyTo?: string;
  messages: Array<{ role: "user" | "assistant"; content: string }>;
};
type State = { sessions: Record<string, SessionRec>; claude?: Record<string, ClaudeRec> };
export type InboundBody = {
  channelId: string; threadId?: string; guildId?: string; channelName?: string;
  authorId?: string; authorTag?: string; content: string; messageId?: string; command?: string;
};

const env = (k: string, d = "") => (process.env[k] ?? d).trim();
const num = (k: string, d: number) => {
  const n = Number(env(k));
  return Number.isFinite(n) && n > 0 ? n : d;
};

/** Chat role setting wins over .env; the admin panel writes state/role-models.json. */
function chatRole(): { provider: string; model: string } {
  try {
    const chat = loadRoleSettings().roles.chat;
    return { provider: chat.provider, model: chat.model };
  } catch {
    return { provider: env("CHAT_AGENT_PROVIDER") || "devin", model: env("DEVIN_CHAT_MODE") || "normal" };
  }
}

function chatRoleMode(): string {
  const chat = chatRole();
  if (!["devin", "anthropic", "gemini", "cline", "cline_cli", "ai_gateway"].includes(chat.provider)) {
    console.error(`[devin-agent] role-models chat provider=${chat.provider} is not supported (expected devin, anthropic, gemini, cline, cline_cli or ai_gateway)`);
  }
  return chat.model && chat.model !== "default" ? chat.model : env("DEVIN_CHAT_MODE");
}

function anthropicKey(): string {
  return storedApiKey("anthropic") || env("ANTHROPIC_API_KEY") || env("CLAUDE_API_KEY");
}

function anthropicModel(): string {
  const chat = chatRole();
  return chat.provider === "anthropic" && chat.model && chat.model !== "default"
    ? chat.model
    : env("ANTHROPIC_CHAT_MODEL") || env("ANTHROPIC_MODEL") || "claude-sonnet-4-20250514";
}

function geminiKey(): string {
  return storedApiKey("gemini") || env("GEMINI_API_KEY");
}

function geminiModel(): string {
  const chat = chatRole();
  return chat.provider === "gemini" && chat.model && chat.model !== "default"
    ? chat.model
    : env("GEMINI_CHAT_MODEL") || env("GEMINI_MODEL") || "gemini-2.5-flash";
}

function clineKey(): string {
  return storedApiKey("cline") || env("CLINE_API_KEY");
}

function clineModel(): string {
  const chat = chatRole();
  return chat.provider === "cline" && chat.model && chat.model !== "default"
    ? chat.model
    : env("CLINE_CHAT_MODEL") || env("CLINE_MODEL") || "anthropic/claude-sonnet-4-6";
}

function aiGatewayKey(): string {
  return storedApiKey("ai_gateway") || env("AI_GATEWAY_API_KEY");
}

function aiGatewayModel(): string {
  const chat = chatRole();
  return chat.provider === "ai_gateway" && chat.model && chat.model !== "default"
    ? chat.model
    : env("AI_GATEWAY_CHAT_MODEL") || env("AI_GATEWAY_MODEL") || "nvidia/nemotron-3.5-lightning-free";
}

type OpenAiCompat = { label: string; key: () => string; keyName: string; base: string; model: () => string; headers: Record<string, string> };

const CLINE_COMPAT: OpenAiCompat = {
  label: "Cline",
  key: clineKey,
  keyName: "CLINE_API_KEY",
  base: "CLINE_API_BASE|https://api.cline.bot/api/v1",
  model: clineModel,
  headers: { "X-Response-Format": "openai" },
};

const AI_GATEWAY_COMPAT: OpenAiCompat = {
  label: "AI Gateway",
  key: aiGatewayKey,
  keyName: "AI_GATEWAY_API_KEY",
  base: "AI_GATEWAY_BASE_URL|https://ai-gateway.vercel.sh/v1",
  model: aiGatewayModel,
  headers: {},
};

function clineCliBin(): string {
  return env("CLINE_CLI_BIN") || "cline";
}

function clineCliModel(): string {
  const chat = chatRole();
  const m = chat.provider === "cline_cli" && chat.model && chat.model !== "default" ? chat.model : "";
  return m || env("CLINE_CLI_CHAT_MODEL") || env("CLINE_CLI_MODEL");
}

function clineCliProvider(): string {
  return env("CLINE_CLI_PROVIDER");
}

function clineCliAvailable(): boolean {
  try {
    execFileSync(clineCliBin(), ["--version"], { stdio: "ignore", timeout: 15_000 });
    return true;
  } catch {
    return false;
  }
}

function clineCliChildEnv(): NodeJS.ProcessEnv {
  const child: NodeJS.ProcessEnv = {
    PATH: process.env.PATH ?? "/usr/local/bin:/usr/bin:/bin",
    NO_COLOR: "1",
    CI: "1",
    TERM: "dumb",
    // Cline CLI refuses non-interactive runs in a folder that is not on its trusted list.
    CLINE_TRUST_WORKSPACE: "1",
  };
  for (const k of ["HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR"]) {
    if (process.env[k]) child[k] = process.env[k];
  }
  return child;
}

/** Pull the final assistant text out of `cline --json` NDJSON (run_result preferred). */
export function parseClineCliJson(text: string): string {
  let final = "";
  for (const line of (text ?? "").split("\n")) {
    const l = line.trim();
    if (!l) continue;
    let obj: unknown;
    try {
      obj = JSON.parse(l);
    } catch {
      continue;
    }
    if (!obj || typeof obj !== "object") continue;
    const rec = obj as { type?: string; finishReason?: string; text?: string; event?: { type?: string; text?: string } };
    if (rec.type === "run_result" && typeof rec.text === "string" && rec.text.trim()) {
      final = rec.text.trim();
      if (!["aborted", "error", "stopped"].includes(String(rec.finishReason ?? ""))) break;
      continue;
    }
    if (rec.type === "agent_event" && rec.event?.type === "done" && typeof rec.event.text === "string" && rec.event.text.trim() && !final) {
      final = rec.event.text.trim();
    }
  }
  const answer = final || (text ?? "").trim();
  return answer.replace(/^\s*Submission recorded\s*(?:\([^)]*\))?\s*:?\s*/i, "").trim();
}

async function runClineCli(prompt: string, system = "", extraEnv: NodeJS.ProcessEnv = {}): Promise<string> {
  const bin = clineCliBin();
  if (!clineCliAvailable()) throw new Error(`Cline CLI not found: ${bin}`);
  const timeout = num("CLINE_CLI_TIMEOUT_SECONDS", 600);
  const tmp = mkdtempSync(join(tmpdir(), "ms-cline-"));
  const args = ["--json", "--auto-approve", "true", "--retries", "1", "-t", String(timeout)];
  const config = env("CLINE_CLI_CONFIG");
  if (config) args.push("--config", config);
  const provider = clineCliProvider();
  if (provider) args.push("-P", provider);
  const model = clineCliModel();
  if (model && model !== "default") args.push("-m", model);
  args.push("--cwd", tmp);
  if (system) args.push("-s", system);
  args.push(prompt);
  try {
    try {
      const { stdout, stderr } = await execFileAsync(bin, args, {
        cwd: tmp,
        timeout: (timeout + 30) * 1000,
        env: { ...clineCliChildEnv(), ...extraEnv },
        maxBuffer: 20_000_000,
      });
      const answer = parseClineCliJson(String(stdout ?? ""));
      if (answer) return answer;
      const detail = String(stderr ?? stdout ?? "").trim().split("\n").slice(-3).join(" · ");
      throw new Error(detail ? `Cline CLI returned no answer: ${detail.slice(0, 200)}` : "Cline CLI returned no answer");
    } catch (e) {
      if (e instanceof Error) {
        const proc = e as { stderr?: string; stdout?: string };
        const detail = String(proc.stderr ?? proc.stdout ?? e.message).trim().split("\n").slice(-3).join(" · ").slice(0, 200);
        throw new Error(`Cline CLI failed: ${detail}`);
      }
      throw e;
    }
  } finally {
    rmSync(tmp, { recursive: true, force: true });
  }
}

export type Deps = {
  fetch: typeof fetch;
  now: () => number;
  postDiscord: (channelId: string, content: string, replyTo?: string) => Promise<boolean>;
  react: (channelId: string, messageId: string) => Promise<void>;
};

function bearerOk(req: IncomingMessage, expected: string): boolean {
  if (!expected) return false;
  const got = String(req.headers.authorization ?? "").replace(/^Bearer\s+/i, "");
  const a = Buffer.from(got);
  const b = Buffer.from(expected);
  return a.length === b.length && timingSafeEqual(a, b);
}

async function readJson(req: IncomingMessage, limit = 64_000): Promise<Obj | null> {
  let size = 0;
  const chunks: Buffer[] = [];
  for await (const c of req) {
    size += (c as Buffer).length;
    if (size > limit) return null;
    chunks.push(c as Buffer);
  }
  try {
    const v = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}");
    return v && typeof v === "object" && !Array.isArray(v) ? (v as Obj) : null;
  } catch {
    return null;
  }
}

function send(res: ServerResponse, status: number, body: unknown): void {
  res.writeHead(status, { "Content-Type": "application/json" });
  res.end(JSON.stringify(body));
}

export function splitForDiscord(text: string, max = 1900): string[] {
  const out: string[] = [];
  let rest = text.trim();
  while (rest.length > max) {
    let cut = rest.lastIndexOf("\n", max);
    if (cut < max * 0.5) cut = rest.lastIndexOf(" ", max);
    if (cut < max * 0.5) cut = max;
    out.push(rest.slice(0, cut).trimEnd());
    rest = rest.slice(cut).trimStart();
  }
  if (rest) out.push(rest);
  return out;
}

export function sessionPrompt(body: InboundBody, toolBase: string): string {
  const excluded = env("SHIPPING_EXCLUDED_COUNTRIES", "Turkey, Kazakhstan, Kyrgyzstan, Uzbekistan");
  const where = body.channelName ? `#${body.channelName}` : body.threadId ? `thread ${body.threadId}` : `channel ${body.channelId}`;
  return `You are the S-Mart Discord operations assistant for a small eBay reseller. Staff talk to you in the S-Mart Discord server. Every chat message you send is posted verbatim into the Discord ${where} conversation, so reply exactly once per staff message, in short Discord-friendly text (no headings, under 1500 characters). Never ask about tooling, never open PRs, never clone repos, never browse the web except the S-Mart agent API below. Do not message anyone outside this conversation.

Source of truth: the S-Mart units database, reached only through the agent API. Never invent inventory, prices, SKUs, order status or approvals. If an API call fails, say so instead of guessing.

Agent API (base ${toolBase}, header "Authorization: Bearer $S_MART_AGENT_TOKEN"; the token is in your environment as a secret):
- GET /units/search?q=&category=&status=&availableOnly=true&liveOnly=true&sort=qty_desc|price_asc|price_desc|title&limit=1-50 - find units.
- GET /units/count?groupBy=status|category|item_type|available (&same filters) - counts.
- GET /units/lookup?ref=<id|sku|eBay item id> - one unit with missing listing fields.
- GET /stock?category=all|ram|laptops - stock summary (what /stock shows).
- GET /approvals - listing drafts and edit proposals waiting for staff.
- GET /status - system health.
- POST /listing-edit JSON {"unit":"<ref>","changes":{"title"|"price"|"qty"|"status"|"description"|"condition"|"category"|"specifics"|"package": "..."},"reason":"...","requestedBy":"<discord user>"} - posts a before/after card to #approvals; staff must react 👍 to apply it. Say it is waiting; never say it was applied. Status live/listed is refused (publishing happens through the draft approval flow). Look the unit up first.
- To "add"/"fix" a draft field (e.g. category): first GET /units/lookup on that unit, infer an unambiguous value from its title/item_type (RAM→170083, SSD→175669, laptop→177), then POST /listing-edit for that ONE unit. Handle one unit per turn; if the value is not derivable, say what is needed instead of guessing or looping.
- GET /cs/pending - eBay buyer messages waiting for a staff decision (returns, refunds, cancellations...), with a draft reply.
- GET /cs/state - ALL eBay buyer messages and their outcome (status, category, price decision, draft/sent). Use this to see what the CS agent already decided about an offer before saying "I can't".
- POST /cs/send JSON {"messageId":"<eBay message id>","body":"<optional staff wording; omit to send the draft>","approvedBy":"<discord user>"} - only when a staff member explicitly says to send it. Queues the reply; it goes out within about 10 minutes.
- POST /escalate JSON {"summary":"...","buyer":"...","itemId":"...","urgency":"low|normal|high"} - posts a customer-service escalation to #orders-cs.
Example: curl -s -H "Authorization: Bearer $S_MART_AGENT_TOKEN" "${toolBase}/units/search?q=ddr4&availableOnly=true"

Channels: #intake (photo intake; the worker drafts listings), #listings (draft cards: Approve publishes, Reject holds; /listing id:<ID> opens a listing thread), #inventory (live stock board), #approvals (edit proposals and money/public decisions), #orders-cs (buyer issues and shipping), #agent-alerts (infrastructure alerts). Slash commands /stock, /listing, /edit, /modify, /approve, /status are handled by the bot itself.
Rules: eBay listings ship to the United States only. We do not ship to: ${excluded}. We never ship to freight forwarders or package reshippers (forwarder company names, customer/suite codes like A-4373 or VE-1234567, or buyers registered abroad shipping to a US warehouse); new orders like that are held in #approvals with a HOLD - do not ship notice, and staff should ask for a direct US address or cancel. Buyer offers and price haggling are answered automatically by the CS agent using the Best Offer price rules (accept near list, counter at 90% then 85%, decline below floor) — never tell staff a normal offer needs manual approval. Only refunds, returns, cancellations, damage/missing/wrong items, or anything else unclear need a human decision in #approvals. Keep facts from the API separate from recommendations.

Other S-Mart agents — delegate by using the matching tool above, and only point staff at another channel when there is no API for it: the CS agent auto-answers eBay buyer messages and Best Offers (see /cs/pending, /cs/state, /cs/send); the intake worker turns photos posted in #intake (or emailed) into draft listings; the gateway bot owns the slash commands /stock /listing /edit /approve. You are the general fixer — prefer an API call over telling staff to do a thing manually.

First staff message (from ${body.authorTag || body.authorId || "staff"}${body.command ? `, slash /${body.command}` : ""}):
${body.content}`;
}

export function claudePrompt(body: InboundBody, stock: unknown): string {
  const where = body.channelName ? `#${body.channelName}` : body.threadId ? `thread ${body.threadId}` : `channel ${body.channelId}`;
  const excluded = env("SHIPPING_EXCLUDED_COUNTRIES", "Turkey, Kazakhstan, Kyrgyzstan, Uzbekistan");
  const snapshot = JSON.stringify(stock).slice(0, 5000);
  return `You are the S-Mart Discord employee helper for a small eBay reseller. Reply to staff in the Discord ${where} conversation exactly once, in short Discord-friendly text (no headings, under 1500 characters).\n\nYou have a live read-only stock snapshot below. Use only it for inventory facts; never invent units, prices, SKUs, orders or approvals. If the snapshot is truncated or the answer is not there, say you do not have that detail.\nYou cannot edit listings, approve drafts, publish, send buyer messages, or change money/returns. Tell staff to use /listing, /approve, /status, the #orders-cs workflow, or ask for a Devin session for tool actions. Never claim an action was applied.\nRules: eBay listings ship to the United States only. We do not ship to: ${excluded}. We never ship to freight forwarders or package reshippers. Money, refunds, returns and public buyer replies need a human decision in #approvals. Keep facts from the snapshot separate from recommendations.\n\nLive stock snapshot (JSON):\n${snapshot}\n\nStaff message (from ${body.authorTag || body.authorId || "staff"}${body.command ? `, slash /${body.command}` : ""}):\n${body.content}`;
}
export class DevinAgent {
  state: State = { sessions: {} };
  private queue = Promise.resolve();
  constructor(
    private deps: Deps,
    private cfg = {
      apiBase: env("DEVIN_API_BASE", "https://api.devin.ai").replace(/\/$/, ""),
      apiKey: env("DEVIN_API_KEY"),
      orgId: env("DEVIN_ORG_ID"),
      toolBase: env("DEVIN_AGENT_PUBLIC_BASE", "https://ops.example.com/agent-api").replace(/\/$/, ""),
      toolToken: env("DEVIN_AGENT_TOOL_TOKEN"),
      stateFile: env("DEVIN_AGENT_STATE_FILE", "state/devin-agent.json"),
      mode: chatRoleMode(),
      maxAcu: num("DEVIN_CHAT_MAX_ACU", 0),
      sessionTtlMs: num("DEVIN_CHAT_SESSION_HOURS", 24) * 3_600_000,
      activeMs: num("DEVIN_CHAT_ACTIVE_MINUTES", 10) * 60_000,
    },
  ) {
    try {
      const raw = JSON.parse(readFileSync(this.cfg.stateFile, "utf8")) as State;
      if (raw && typeof raw.sessions === "object") this.state = raw;
    } catch {
      /* fresh state */
    }
  }

  private save(): void {
    if (!this.cfg.stateFile) return;
    mkdirSync(dirname(this.cfg.stateFile), { recursive: true });
    const tmp = `${this.cfg.stateFile}.tmp`;
    writeFileSync(tmp, JSON.stringify(this.state));
    renameSync(tmp, this.cfg.stateFile);
  }

  private async api(method: string, path: string, body?: unknown): Promise<{ status: number; data: Obj }> {
    const res = await this.deps.fetch(`${this.cfg.apiBase}/v3/organizations/${this.cfg.orgId}${path}`, {
      method,
      headers: { Authorization: `Bearer ${this.cfg.apiKey}`, "Content-Type": "application/json", Accept: "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: AbortSignal.timeout(30_000),
    });
    const text = await res.text();
    let data: Obj = {};
    try {
      data = text ? (JSON.parse(text) as Obj) : {};
    } catch {
      data = { raw: text.slice(0, 200) };
    }
    return { status: res.status, data };
  }

  configured(): string[] {
    const missing: string[] = [];
    const provider = chatRole().provider;
    if (provider === "anthropic") {
      if (!anthropicKey()) missing.push("ANTHROPIC_API_KEY");
      return missing;
    }
    if (provider === "gemini") {
      if (!geminiKey()) missing.push("GEMINI_API_KEY");
      return missing;
    }
    if (provider === "cline") {
      if (!clineKey()) missing.push("CLINE_API_KEY");
      return missing;
    }
    if (provider === "ai_gateway") {
      if (!aiGatewayKey()) missing.push("AI_GATEWAY_API_KEY");
      return missing;
    }
    if (provider === "cline_cli") {
      if (!clineCliAvailable()) missing.push("CLINE_CLI_BIN (cline executable)");
      return missing;
    }
    if (!this.cfg.apiKey) missing.push("DEVIN_API_KEY");
    if (!this.cfg.orgId) missing.push("DEVIN_ORG_ID");
    if (!this.cfg.toolToken) missing.push("DEVIN_AGENT_TOOL_TOKEN");
    return missing;
  }

  /** Admin /models changed state/role-models.json; update the next session without a restart. */
  reloadChatSettings(): { ok: boolean; provider: string; model: string; error?: string } {
    const chat = chatRole();
    if (!["devin", "anthropic", "gemini", "cline", "cline_cli", "ai_gateway"].includes(chat.provider)) {
      return { ok: false, provider: chat.provider, model: chat.model, error: "expected devin, anthropic, gemini, cline, cline_cli or ai_gateway" };
    }
    this.cfg.mode = chat.model && chat.model !== "default" ? chat.model : env("DEVIN_CHAT_MODE");
    const model =
      chat.provider === "anthropic"
        ? anthropicModel()
        : chat.provider === "gemini"
          ? geminiModel()
          : chat.provider === "cline"
            ? clineModel()
            : chat.provider === "ai_gateway"
              ? aiGatewayModel()
              : chat.provider === "cline_cli"
                ? clineCliModel() || "default"
              : this.cfg.mode || "normal";
    return { ok: true, provider: chat.provider, model };
  }

  /** Serialized so two quick messages in one thread never open two sessions. */
  inbound(body: InboundBody): Promise<void> {
    const run = this.queue.then(() => this.handle(body));
    this.queue = run.catch(() => undefined);
    return run;
  }

  private async createSession(key: string, body: InboundBody): Promise<string> {
    const req: Obj = {
      prompt: sessionPrompt(body, this.cfg.toolBase),
      title: `Discord ${body.channelName ? `#${body.channelName}` : key}`,
      tags: ["s-mart-discord"],
      session_secrets: [{ key: "S_MART_AGENT_TOKEN", value: this.cfg.toolToken, sensitive: true }],
      secret_ids: [],
      knowledge_ids: [],
      repos: [],
      memory_enabled: false,
    };
    if (this.cfg.mode) req.devin_mode = this.cfg.mode;
    if (this.cfg.maxAcu) req.max_acu_limit = this.cfg.maxAcu;
    const r = await this.api("POST", "/sessions", req);
    const id = String(r.data.session_id ?? r.data.devin_id ?? "");
    if (r.status >= 300 || !id) throw new Error(`create session HTTP ${r.status}`);
    return id;
  }

  private async handle(body: InboundBody): Promise<void> {
    if (chatRole().provider === "anthropic") {
      await this.handleClaude(body);
      return;
    }
    if (chatRole().provider === "gemini") {
      await this.handleGemini(body);
      return;
    }
    if (chatRole().provider === "cline") {
      await this.handleCline(body);
      return;
    }
    if (chatRole().provider === "ai_gateway") {
      await this.handleCline(body, AI_GATEWAY_COMPAT);
      return;
    }
    if (chatRole().provider === "cline_cli") {
      await this.handleClineCli(body);
      return;
    }
    const key = body.threadId ? `discord:thread:${body.threadId}` : `discord:channel:${body.channelId}`;
    const now = this.deps.now();
    const replyChannel = body.threadId || body.channelId;
    if (body.messageId) void this.deps.react(replyChannel, body.messageId).catch(() => undefined);
    let rec: SessionRec | undefined = this.state.sessions[key];
    if (rec && now - rec.createdAt > this.cfg.sessionTtlMs) rec = undefined;
    let sent = false;
    if (rec) {
      const who = body.authorTag || body.authorId || "staff";
      const r = await this.api("POST", `/sessions/${rec.devinId}/messages`, {
        message: `${who}${body.command ? ` (/${body.command})` : ""}: ${body.content}`,
      }).catch(() => ({ status: 0, data: {} }));
      sent = r.status >= 200 && r.status < 300;
    }
    if (!sent) {
      const devinId = await this.createSession(key, body);
      rec = { devinId, createdAt: now, lastUsed: now, activeUntil: 0, replyChannel, seen: [] };
    }
    rec = rec as SessionRec;
    rec.lastUsed = now;
    rec.activeUntil = now + this.cfg.activeMs;
    rec.replyChannel = replyChannel;
    rec.replyTo = body.messageId;
    this.state.sessions[key] = rec;
    this.save();
  }

  /** Claude path: read-only stock context plus a normal conversation. */
  private async handleClaude(body: InboundBody): Promise<void> {
    const key = body.threadId ? `discord:thread:${body.threadId}` : `discord:channel:${body.channelId}`;
    const now = this.deps.now();
    const replyChannel = body.threadId || body.channelId;
    if (body.messageId) void this.deps.react(replyChannel, body.messageId).catch(() => undefined);
    this.state.claude = this.state.claude ?? {};
    let rec = this.state.claude[key];
    if (!rec || now - rec.createdAt > this.cfg.sessionTtlMs) {
      rec = { createdAt: now, lastUsed: now, replyChannel, messages: [] };
    }
    const who = body.authorTag || body.authorId || "staff";
    rec.messages.push({ role: "user", content: `${who}${body.command ? ` (/${body.command})` : ""}: ${body.content}`.slice(0, 6000) });
    rec.messages = rec.messages.slice(-16);
    rec.replyChannel = replyChannel;
    rec.replyTo = body.messageId;
    rec.lastUsed = now;
    try {
      const stock = await fetchStockSummary("all").catch(() => ({ unavailable: true }));
      const answer = await this.anthropicReply(claudePrompt(body, stock), rec.messages);
      rec.messages.push({ role: "assistant", content: answer });
      rec.messages = rec.messages.slice(-16);
      for (const chunk of splitForDiscord(answer)) {
        const ok = await this.deps.postDiscord(replyChannel, chunk, body.messageId);
        if (!ok) console.error(`[devin-agent] claude discord post failed key=${key}`);
      }
    } catch (e) {
      console.error(`[devin-agent] claude failed: ${e instanceof Error ? e.message.slice(0, 200) : e}`);
      await this.deps.postDiscord(replyChannel, "Claude could not answer that; staff were not changed. Try again in a minute.", body.messageId).catch(() => false);
    }
    this.state.claude[key] = rec;
    this.save();
  }

  private async anthropicReply(system: string, messages: Array<{ role: "user" | "assistant"; content: string }>): Promise<string> {
    const key = anthropicKey();
    if (!key) throw new Error("ANTHROPIC_API_KEY unset");
    const base = env("ANTHROPIC_API_BASE", "https://api.anthropic.com").replace(/\/$/, "");
    const res = await this.deps.fetch(`${base}/v1/messages`, {
      method: "POST",
      headers: {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
        Accept: "application/json",
      },
      body: JSON.stringify({
        model: anthropicModel(),
        max_tokens: num("ANTHROPIC_CHAT_MAX_TOKENS", 1500),
        system,
        messages,
      }),
      signal: AbortSignal.timeout(90_000),
    });
    const text = await res.text();
    let data: Obj = {};
    try {
      data = text ? (JSON.parse(text) as Obj) : {};
    } catch {
      data = { raw: text.slice(0, 300) };
    }
    if (res.status < 200 || res.status >= 300) throw new Error(`Anthropic HTTP ${res.status}: ${JSON.stringify(data).slice(0, 200)}`);
    const parts = Array.isArray(data.content)
      ? (data.content as Obj[]).filter((b) => b.type === "text").map((b) => String(b.text ?? ""))
      : [];
    const answer = parts.join("\n").trim();
    if (!answer) throw new Error("Anthropic returned no text");
    return answer;
  }

  private async handleGemini(body: InboundBody): Promise<void> {
    const key = body.threadId ? `discord:thread:${body.threadId}` : `discord:channel:${body.channelId}`;
    const now = this.deps.now();
    const replyChannel = body.threadId || body.channelId;
    if (body.messageId) void this.deps.react(replyChannel, body.messageId).catch(() => undefined);
    this.state.claude = this.state.claude ?? {};
    let rec = this.state.claude[key];
    if (!rec || now - rec.createdAt > this.cfg.sessionTtlMs) {
      rec = { createdAt: now, lastUsed: now, replyChannel, messages: [] };
    }
    const who = body.authorTag || body.authorId || "staff";
    rec.messages.push({ role: "user", content: `${who}${body.command ? ` (/${body.command})` : ""}: ${body.content}`.slice(0, 6000) });
    rec.messages = rec.messages.slice(-16);
    rec.replyChannel = replyChannel;
    rec.replyTo = body.messageId;
    rec.lastUsed = now;
    try {
      const stock = await fetchStockSummary("all").catch(() => ({ unavailable: true }));
      const answer = await this.geminiReply(claudePrompt(body, stock), rec.messages);
      rec.messages.push({ role: "assistant", content: answer });
      rec.messages = rec.messages.slice(-16);
      for (const chunk of splitForDiscord(answer)) {
        const ok = await this.deps.postDiscord(replyChannel, chunk, body.messageId);
        if (!ok) console.error(`[devin-agent] gemini discord post failed key=${key}`);
      }
    } catch (e) {
      console.error(`[devin-agent] gemini failed: ${e instanceof Error ? e.message.slice(0, 200) : e}`);
      await this.deps.postDiscord(replyChannel, "Gemini could not answer that; staff were not changed. Try again in a minute.", body.messageId).catch(() => false);
    }
    this.state.claude[key] = rec;
    this.save();
  }

  private async geminiReply(system: string, messages: Array<{ role: "user" | "assistant"; content: string }>): Promise<string> {
    const key = geminiKey();
    if (!key) throw new Error("GEMINI_API_KEY unset");
    const model = geminiModel();
    const base = env("GEMINI_API_BASE", "https://generativelanguage.googleapis.com").replace(/\/$/, "");
    const contents = messages.map((m) => ({
      role: m.role === "user" ? "user" : "model",
      parts: [{ text: (m.role === "user" && m === messages[0] ? `${system}\n\n${m.content}` : m.content).slice(0, 15000) }],
    }));
    const res = await this.deps.fetch(`${base}/v1beta/models/${encodeURIComponent(model)}:generateContent`, {
      method: "POST",
      headers: { "x-goog-api-key": key, "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ contents, generationConfig: { responseMimeType: "text/plain" } }),
      signal: AbortSignal.timeout(90_000),
    });
    const text = await res.text();
    let data: Obj = {};
    try {
      data = text ? (JSON.parse(text) as Obj) : {};
    } catch {
      data = { raw: text.slice(0, 300) };
    }
    if (res.status < 200 || res.status >= 300) throw new Error(`Gemini HTTP ${res.status}: ${JSON.stringify(data).slice(0, 200)}`);
    const candidates = Array.isArray(data.candidates) ? (data.candidates as Obj[]) : [];
    const first = candidates[0] as { content?: { parts?: Obj[] } } | undefined;
    const parts = Array.isArray(first?.content?.parts) ? (first.content.parts as Obj[]) : [];
    const answer = parts.map((p) => String(p.text ?? "")).join("\n").trim();
    if (!answer) throw new Error("Gemini returned no text");
    return answer;
  }

  private async handleCline(body: InboundBody, api: OpenAiCompat = CLINE_COMPAT): Promise<void> {
    const key = body.threadId ? `discord:thread:${body.threadId}` : `discord:channel:${body.channelId}`;
    const now = this.deps.now();
    const replyChannel = body.threadId || body.channelId;
    if (body.messageId) void this.deps.react(replyChannel, body.messageId).catch(() => undefined);
    this.state.claude = this.state.claude ?? {};
    let rec = this.state.claude[key];
    if (!rec || now - rec.createdAt > this.cfg.sessionTtlMs) {
      rec = { createdAt: now, lastUsed: now, replyChannel, messages: [] };
    }
    const who = body.authorTag || body.authorId || "staff";
    rec.messages.push({ role: "user", content: `${who}${body.command ? ` (/${body.command})` : ""}: ${body.content}`.slice(0, 6000) });
    rec.messages = rec.messages.slice(-16);
    rec.replyChannel = replyChannel;
    rec.replyTo = body.messageId;
    rec.lastUsed = now;
    try {
      const stock = await fetchStockSummary("all").catch(() => ({ unavailable: true }));
      const answer = await this.clineReply(claudePrompt(body, stock), rec.messages, api);
      rec.messages.push({ role: "assistant", content: answer });
      rec.messages = rec.messages.slice(-16);
      for (const chunk of splitForDiscord(answer)) {
        const ok = await this.deps.postDiscord(replyChannel, chunk, body.messageId);
        if (!ok) console.error(`[devin-agent] ${api.label} discord post failed key=${key}`);
      }
    } catch (e) {
      console.error(`[devin-agent] ${api.label} failed: ${e instanceof Error ? e.message.slice(0, 200) : e}`);
      await this.deps.postDiscord(replyChannel, `${api.label} could not answer that; staff were not changed. Try again in a minute.`, body.messageId).catch(() => false);
    }
    this.state.claude[key] = rec;
    this.save();
  }

  private async clineReply(
    system: string,
    messages: Array<{ role: "user" | "assistant"; content: string }>,
    api: OpenAiCompat = CLINE_COMPAT,
  ): Promise<string> {
    const key = api.key();
    if (!key) throw new Error(`${api.keyName} unset`);
    const [baseVar, baseDefault] = api.base.split("|");
    const base = env(baseVar, baseDefault).replace(/\/$/, "");
    const res = await this.deps.fetch(`${base}/chat/completions`, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${key}`,
        "Content-Type": "application/json",
        Accept: "application/json",
        ...api.headers,
      },
      body: JSON.stringify({
        model: api.model(),
        temperature: 0,
        stream: false,
        messages: [{ role: "system", content: system }, ...messages],
      }),
      signal: AbortSignal.timeout(120_000),
    });
    const text = await res.text();
    let data: Obj = {};
    try {
      data = text ? (JSON.parse(text) as Obj) : {};
    } catch {
      data = { raw: text.slice(0, 300) };
    }
    if (res.status < 200 || res.status >= 300) throw new Error(`${api.label} HTTP ${res.status}: ${JSON.stringify(data).slice(0, 200)}`);
    const choices = Array.isArray(data.choices) ? (data.choices as Obj[]) : [];
    const answer = String((choices[0]?.message as Obj | undefined)?.content ?? "").trim();
    if (!answer) throw new Error(`${api.label} returned no text`);
    return answer;
  }

  /** Cline CLI path: full agent tool API, answered by the local `cline` binary. */
  private async handleClineCli(body: InboundBody): Promise<void> {
    const key = body.threadId ? `discord:thread:${body.threadId}` : `discord:channel:${body.channelId}`;
    const now = this.deps.now();
    const replyChannel = body.threadId || body.channelId;
    if (body.messageId) void this.deps.react(replyChannel, body.messageId).catch(() => undefined);
    this.state.claude = this.state.claude ?? {};
    let rec = this.state.claude[key];
    if (!rec || now - rec.createdAt > this.cfg.sessionTtlMs) {
      rec = { createdAt: now, lastUsed: now, replyChannel, messages: [] };
    }
    const who = body.authorTag || body.authorId || "staff";
    rec.messages.push({ role: "user", content: `${who}${body.command ? ` (/${body.command})` : ""}: ${body.content}`.slice(0, 6000) });
    rec.messages = rec.messages.slice(-16);
    rec.replyChannel = replyChannel;
    rec.replyTo = body.messageId;
    rec.lastUsed = now;
    try {
      const toolBase = `http://127.0.0.1:${num("DEVIN_AGENT_TOOL_PORT", 8790)}`;
      const answer = await this.clineCliReply(sessionPrompt(body, toolBase), rec.messages, {
        S_MART_AGENT_TOKEN: this.cfg.toolToken,
      });
      rec.messages.push({ role: "assistant", content: answer });
      rec.messages = rec.messages.slice(-16);
      for (const chunk of splitForDiscord(answer)) {
        const ok = await this.deps.postDiscord(replyChannel, chunk, body.messageId);
        if (!ok) console.error(`[devin-agent] cline_cli discord post failed key=${key}`);
      }
    } catch (e) {
      console.error(`[devin-agent] cline_cli failed: ${e instanceof Error ? e.message.slice(0, 200) : e}`);
      await this.deps.postDiscord(replyChannel, "Cline CLI could not answer that; staff were not changed. Try again in a minute.", body.messageId).catch(() => false);
    }
    this.state.claude[key] = rec;
    this.save();
  }

  private async clineCliReply(
    system: string,
    messages: Array<{ role: "user" | "assistant"; content: string }>,
    extraEnv: NodeJS.ProcessEnv = {},
  ): Promise<string> {
    const prompt =
      messages.map((m) => `${m.role === "assistant" ? "Assistant" : "Staff"}: ${m.content}`).join("\n\n").slice(-12000) +
      "\n\nAssistant:";
    return runClineCli(prompt, system, extraEnv);
  }

  /** Post new Devin messages for every session that is still expecting a reply. */
  async poll(): Promise<number> {
    let posted = 0;
    const now = this.deps.now();
    for (const [key, rec] of Object.entries(this.state.sessions)) {
      if (rec.activeUntil < now) continue;
      const items: Obj[] = [];
      let after: string | undefined;
      for (let page = 0; page < 10; page++) {
        const q = after ? `?first=100&after=${encodeURIComponent(after)}` : "?first=100";
        const r = await this.api("GET", `/sessions/${rec.devinId}/messages${q}`).catch(() => null);
        if (!r || r.status !== 200) break;
        items.push(...((r.data.items as Obj[] | undefined) ?? []));
        if (!r.data.has_next_page || !r.data.end_cursor) break;
        after = String(r.data.end_cursor);
      }
      const seen = new Set(rec.seen);
      let changed = false;
      for (const m of items) {
        const id = String(m.event_id ?? "");
        if (!id || seen.has(id)) continue;
        seen.add(id);
        changed = true;
        if (m.source !== "devin") continue;
        const text = String(m.message ?? "").trim();
        if (!text) continue;
        for (const chunk of splitForDiscord(text)) {
          const ok = await this.deps.postDiscord(rec.replyChannel, chunk, rec.replyTo);
          if (ok) posted++;
          else console.error(`[devin-agent] discord post failed key=${key}`);
        }
        rec.activeUntil = Math.max(rec.activeUntil, this.deps.now() + 120_000);
      }
      if (changed) {
        rec.seen = [...seen].slice(-500);
        this.save();
      }
    }
    return posted;
  }
}

type ToolDeps = {
  csState: string;
  csOutbox: string;
  gateway: (method: "GET" | "POST", path: string, body?: Obj) => Promise<{ ok: boolean; status: number; data: Obj | null }>;
  escalate: (text: string) => Promise<boolean>;
};

function readCsMessages(path: string): Record<string, Obj> {
  try {
    const data = JSON.parse(readFileSync(path, "utf8")) as { messages?: Record<string, Obj> };
    return data.messages ?? {};
  } catch {
    return {};
  }
}

const boolQ = (v: string | null) => (v == null ? undefined : /^(1|true|yes)$/i.test(v));

export async function handleTool(req: IncomingMessage, res: ServerResponse, token: string, deps: ToolDeps): Promise<void> {
  if (!bearerOk(req, token)) return send(res, 401, { ok: false, error: "unauthorized" });
  const url = new URL(req.url || "/", "http://x");
  const path = url.pathname.replace(/^\/agent-api/, "").replace(/\/$/, "");
  const q = url.searchParams;
  const filter: UnitFilter = {
    q: q.get("q") ?? undefined,
    category: q.get("category") ?? undefined,
    status: q.get("status") ?? undefined,
    availableOnly: boolQ(q.get("availableOnly")),
    liveOnly: boolQ(q.get("liveOnly")),
  } as UnitFilter;
  try {
    if (req.method === "GET" && path === "/units/search") {
      const { rows, truncated } = await loadUnitRows();
      const limit = Math.min(50, Math.max(1, Number(q.get("limit") ?? 20) || 20));
      const r = searchRows(rows, filter, { limit, sort: (q.get("sort") as SortKey) || undefined });
      return send(res, 200, {
        ok: true, totalMatches: r.total, totalQtyOnHand: r.qty, unitsScanned: rows.length, truncated,
        units: r.units.map((u) => ({
          id: u.id, title: u.title ?? null, sku: u.sku ?? null, category: u.category ?? null, status: u.status ?? "",
          qty: u.qty_on_hand ?? null, price: u.price ?? null, available: u.available, live: u.live,
          ebayItemId: u.ebay_item_id ?? null, missingFields: u.missing?.length ?? 0,
        })),
      });
    }
    if (req.method === "GET" && path === "/units/count") {
      const groupBy = (q.get("groupBy") || "status") as GroupBy;
      if (!["status", "category", "item_type", "available"].includes(groupBy)) return send(res, 400, { ok: false, error: "bad groupBy" });
      const { rows, truncated } = await loadUnitRows();
      const r = countRows(rows, groupBy, filter);
      return send(res, 200, { ok: true, groupBy, totalUnits: r.total, totalQtyOnHand: r.qty, groups: r.groups, unitsScanned: rows.length, truncated });
    }
    if (req.method === "GET" && path === "/units/lookup") {
      const ref = (q.get("ref") || "").trim();
      if (!ref) return send(res, 400, { ok: false, error: "ref required" });
      const row = await findUnit(ref);
      return send(res, 200, row ? { ok: true, found: true, unit: detailOf(row) } : { ok: true, found: false });
    }
    if (req.method === "GET" && path === "/stock") return send(res, 200, await fetchStockSummary(q.get("category")));
    if (req.method === "GET" && path === "/approvals") {
      const [drafts, edits] = await Promise.all([deps.gateway("GET", "/v1/listing-draft"), deps.gateway("GET", "/v1/listing-edit")]);
      if (!drafts.ok || !edits.ok) return send(res, 502, { ok: false, error: "gateway query failed; do not guess the queue" });
      const proposals = ((edits.data?.proposals as Obj[] | undefined) ?? []).filter((p) => p.status === "pending");
      return send(res, 200, { ok: true, drafts: drafts.data?.pending ?? [], editProposals: proposals });
    }
    if (req.method === "GET" && path === "/status") {
      const r = await deps.gateway("GET", "/v1/status");
      return send(res, r.ok ? 200 : 502, r.data ?? { ok: false });
    }
    if (req.method === "POST" && path === "/listing-edit") {
      const body = await readJson(req);
      if (!body || typeof body.unit !== "string" || !body.changes || typeof body.changes !== "object") {
        return send(res, 400, { ok: false, error: "unit and changes required" });
      }
      const r = await deps.gateway("POST", "/v1/listing-edit", {
        unit: body.unit, changes: body.changes,
        reason: typeof body.reason === "string" ? body.reason.slice(0, 300) : undefined,
        requestedBy: typeof body.requestedBy === "string" ? body.requestedBy.slice(0, 80) : "Devin",
      });
      return send(res, r.status || 502, r.data ?? { ok: false });
    }
    if (req.method === "GET" && path === "/cs/pending") {
      const pending = Object.entries(readCsMessages(deps.csState))
        .filter(([, r]) => r.status === "awaiting_approval")
        .map(([messageId, r]) => ({ messageId, buyer: r.buyer, itemId: r.item_id, title: r.title, category: r.category, buyerMessage: r.body, draft: r.draft }));
      return send(res, 200, { ok: true, pending });
    }
    if (req.method === "GET" && path === "/cs/state") {
      const messages = Object.entries(readCsMessages(deps.csState)).map(([messageId, r]) => ({
        messageId, buyer: r.buyer, itemId: r.item_id, title: r.title, status: r.status,
        category: r.category, reason: r.reason, decision: r.decision ?? null,
        buyerMessage: String(r.body ?? "").slice(0, 300),
        draft: String(r.draft ?? "").slice(0, 240), sent: String(r.sent ?? "").slice(0, 240),
        seenAt: r.seen_at, sentAt: r.sent_at,
      }));
      return send(res, 200, { ok: true, count: messages.length, messages });
    }
    if (req.method === "POST" && path === "/cs/send") {
      const body = await readJson(req);
      const messageId = typeof body?.messageId === "string" ? body.messageId.trim() : "";
      const rec = readCsMessages(deps.csState)[messageId];
      if (!rec || rec.status !== "awaiting_approval") return send(res, 404, { ok: false, error: "no buyer message with that id is waiting for approval" });
      const text = typeof body?.body === "string" ? body.body.trim().slice(0, 2000) : "";
      if (!text && !String(rec.draft ?? "").trim()) return send(res, 400, { ok: false, error: "no draft; give the reply wording" });
      mkdirSync(deps.csOutbox, { recursive: true });
      const file = `${deps.csOutbox}/${Date.now()}-${randomUUID()}.json`;
      writeFileSync(`${file}.tmp`, JSON.stringify({ messageId, body: text || undefined, approvedBy: typeof body?.approvedBy === "string" ? body.approvedBy.slice(0, 80) : "staff" }));
      renameSync(`${file}.tmp`, file);
      return send(res, 200, { ok: true, queued: true, message: "Queued; the reply is sent to the buyer within about 10 minutes." });
    }
    if (req.method === "POST" && path === "/escalate") {
      const body = await readJson(req);
      const summary = typeof body?.summary === "string" ? body.summary.trim().slice(0, 1200) : "";
      if (!summary) return send(res, 400, { ok: false, error: "summary required" });
      const urgency = ["low", "normal", "high"].includes(String(body?.urgency)) ? String(body?.urgency) : "normal";
      const lines = [`**CS escalation** (${urgency})`, summary];
      if (body?.buyer) lines.push(`Buyer: ${String(body.buyer).slice(0, 80)}`);
      if (body?.itemId) lines.push(`Item: ${String(body.itemId).slice(0, 40)}`);
      const ok = await deps.escalate(lines.join("\n"));
      return send(res, ok ? 200 : 502, { ok });
    }
    return send(res, 404, { ok: false, error: "unknown route" });
  } catch (e) {
    return send(res, 502, { ok: false, error: e instanceof Error ? e.message.slice(0, 200) : "error" });
  }
}

async function gatewayCall(method: "GET" | "POST", path: string, body?: Obj) {
  const base = `http://127.0.0.1:${env("GATEWAY_PORT", "8787")}`;
  try {
    const r = await fetch(`${base}${path}`, {
      method,
      headers: { Authorization: `Bearer ${env("DISCORD_CHANNEL_BEARER")}`, "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(20_000),
    });
    const text = await r.text();
    let data: Obj | null = null;
    try { data = text ? (JSON.parse(text) as Obj) : null; } catch { data = null; }
    return { ok: r.ok, status: r.status, data };
  } catch {
    return { ok: false, status: 0, data: null };
  }
}

async function main(): Promise<void> {
  const deps: Deps = {
    fetch,
    now: Date.now,
    postDiscord: async (channelId, content, replyTo) =>
      (await postDiscordMessage({ channelId, content, replyToMessageId: replyTo })).ok,
    react: async (channelId, messageId) => {
      const token = env("DISCORD_BOT_TOKEN");
      if (!token) return;
      await fetch(`https://discord.com/api/v10/channels/${channelId}/messages/${messageId}/reactions/%F0%9F%91%80/@me`, {
        method: "PUT", headers: { Authorization: `Bot ${token}` }, signal: AbortSignal.timeout(10_000),
      });
    },
  };
  const agent = new DevinAgent(deps);
  const missing = agent.configured();
  if (missing.length) console.error(`[devin-agent] missing ${missing.join(", ")}`);
  const inboundBearer = env("DISCORD_CHANNEL_BEARER");
  const toolToken = env("DEVIN_AGENT_TOOL_TOKEN");

  createServer((req, res) => {
    const path = (req.url || "").split("?")[0];
    if (req.method === "GET" && path === "/healthz") return send(res, 200, { ok: missing.length === 0, missing });
    if (req.method === "POST" && path === "/v1/settings/reload") {
      if (!bearerOk(req, inboundBearer)) return send(res, 401, { ok: false, error: "unauthorized" });
      const applied = agent.reloadChatSettings();
      return send(res, applied.ok ? 200 : 409, applied);
    }
    if (req.method !== "POST" || path !== "/v1/channels/discord/inbound") return send(res, 404, { ok: false });
    if (!bearerOk(req, inboundBearer)) return send(res, 401, { ok: false, error: "unauthorized" });
    void readJson(req).then((body) => {
      if (!body || typeof body.channelId !== "string" || typeof body.content !== "string" || !body.content.trim()) {
        return send(res, 400, { ok: false, error: "channelId and content required" });
      }
      send(res, 202, { ok: true });
      agent.inbound(body as unknown as InboundBody).catch(async (e) => {
        console.error(`[devin-agent] inbound failed: ${e instanceof Error ? e.message : e}`);
        await deps.postDiscord(String(body.threadId || body.channelId), "The agent could not answer that message; staff were alerted. Try again in a minute.").catch(() => false);
      });
    });
  }).listen(num("DEVIN_AGENT_PORT", 3000), "127.0.0.1");

  const ordersCs = env("DISCORD_CHANNEL_ORDERS_CS");
  createServer((req, res) => {
    void handleTool(req, res, toolToken, {
      csState: env("BUYER_CS_STATE", "state/buyer-cs.json"),
      csOutbox: env("BUYER_CS_OUTBOX", "state/buyer-cs-outbox"),
      gateway: gatewayCall,
      escalate: async (text) => (ordersCs ? (await postDiscordMessage({ channelId: ordersCs, content: text })).ok : false),
    });
  }).listen(num("DEVIN_AGENT_TOOL_PORT", 8790), "127.0.0.1");

  const tick = async () => {
    try {
      await agent.poll();
    } catch (e) {
      console.error(`[devin-agent] poll failed: ${e instanceof Error ? e.message : e}`);
    }
    setTimeout(tick, num("DEVIN_CHAT_POLL_MS", 4000));
  };
  void tick();
  console.log(`[devin-agent] inbound 127.0.0.1:${num("DEVIN_AGENT_PORT", 3000)} tools 127.0.0.1:${num("DEVIN_AGENT_TOOL_PORT", 8790)}`);
}

if (process.argv[1] && /devin-agent\.ts$/.test(process.argv[1])) void main();
