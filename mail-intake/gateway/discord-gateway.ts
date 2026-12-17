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
import { createPublicKey, verify } from "node:crypto";
import { Buffer } from "node:buffer";

const INTENTS = {
  GUILDS: 1 << 0,
  GUILD_MESSAGES: 1 << 9,
  MESSAGE_CONTENT: 1 << 15,
};

type ChannelMap = Record<string, string>;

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
  return {
    [optionalEnv("DISCORD_CHANNEL_INVENTORY")]: "inventory",
    [optionalEnv("DISCORD_CHANNEL_LISTINGS")]: "listings",
    [optionalEnv("DISCORD_CHANNEL_ORDERS_CS")]: "orders-cs",
    [optionalEnv("DISCORD_CHANNEL_AGENT_ALERTS")]: "agent-alerts",
    [optionalEnv("DISCORD_CHANNEL_APPROVALS")]: "approvals",
  };
}

function nameForChannel(channelId: string): string | undefined {
  const map = channelNameMap();
  const name = map[channelId];
  return name || undefined;
}

function hexToBuffer(hex: string): Buffer {
  return Buffer.from(hex, "hex");
}

function verifyDiscordSignature(
  publicKeyHex: string,
  signatureHex: string,
  timestamp: string,
  rawBody: string
): boolean {
  try {
    const key = createPublicKey({
      key: Buffer.concat([
        // Ed25519 SPKI prefix
        Buffer.from("302a300506032b657070032100", "hex"),
        hexToBuffer(publicKeyHex),
      ]),
      format: "der",
      type: "spki",
    });
    return verify(
      null,
      Buffer.from(timestamp + rawBody),
      key,
      hexToBuffer(signatureHex)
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

  const res = await fetch(`${base}/v1/channels/discord/inbound`, {
    method: "POST",
    headers,
    body: JSON.stringify(payload),
  });

  if (!res.ok && res.status !== 202) {
    const text = await res.text().catch(() => "");
    console.error(
      `[gateway] forward failed status=${res.status} body=${text.slice(0, 200)}`
    );
  } else {
    console.log(
      `[gateway] forwarded to agent sessionKey=${sessionKey} status=${res.status}`
    );
  }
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
      description: "List pending approvals in #approvals",
      type: 1,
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
    console.log("[gateway] guild slash commands upserted: /stock /escalate /approve");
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
    const opts = Object.fromEntries(
      (data?.options ?? []).map((o) => [o.name, o.value])
    );
    const category =
      opts.category != null && String(opts.category).trim() !== ""
        ? String(opts.category).trim()
        : "all";
    if (category === "all") {
      return {
        content:
          "Run /stock — summarize live inventory for all categories. Call stock_summary (category optional/all). Report only returned rows; blank status OK.",
        command,
      };
    }
    return {
      content: `Run /stock category:${category} — summarize live inventory filtered to that category. Call stock_summary with category="${category}". Report only returned rows; blank status OK.`,
      command,
    };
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
  return { content: `Unhandled command /${command}`, command };
}

async function handleInteraction(
  publicKey: string,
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

  if (body.type === 2) {
    // APPLICATION_COMMAND — ack immediately, then forward.
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        type: 4,
        data: { content: "Working on it…" },
      })
    );

    const channelId = String(body.channel_id ?? "");
    const guildId = body.guild_id != null ? String(body.guild_id) : undefined;
    const member = body.member as { user?: { id?: string; username?: string } } | undefined;
    const user = (body.user as { id?: string; username?: string } | undefined) ?? member?.user;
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

const DISCORD_API = "https://discord.com/api/v10";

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
  content: string
): Promise<{ ok: boolean; status: number; messageId?: string; error?: string }> {
  const trimmed =
    content.length > 1900 ? `${content.slice(0, 1900)}\n…(truncated)` : content;
  const res = await fetch(`${DISCORD_API}/channels/${channelId}/messages`, {
    method: "POST",
    headers: {
      Authorization: `Bot ${token}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({ content: trimmed }),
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
    INTENTS.GUILDS | INTENTS.GUILD_MESSAGES | INTENTS.MESSAGE_CONTENT;

  let heartbeatTimer: ReturnType<typeof setInterval> | undefined;
  let seq: number | null = null;

  const connect = async () => {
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

      if (packet.op === 0 && packet.t === "MESSAGE_CREATE") {
        const msg = packet.d as {
          id: string;
          content?: string;
          channel_id: string;
          guild_id?: string;
          author?: { id: string; username?: string; bot?: boolean };
          member?: unknown;
        };
        if (msg.author?.bot) return;
        if (msg.guild_id && msg.guild_id !== guildId) return;
        if (!msg.content || msg.content.trim() === "") return;

        const channelName = nameForChannel(msg.channel_id);
        // Only forward mapped admin channels unless DISCORD_FORWARD_ALL=1
        if (!channelName && optionalEnv("DISCORD_FORWARD_ALL") !== "1") return;

        void forwardInbound({
          channelId: msg.channel_id,
          guildId: msg.guild_id,
          channelName,
          authorId: msg.author?.id,
          authorTag: msg.author?.username,
          content: msg.content,
          messageId: msg.id,
        });
      }
    });

    ws.addEventListener("close", () => {
      console.error("[gateway] socket closed; reconnecting in 5s");
      if (heartbeatTimer) clearInterval(heartbeatTimer);
      setTimeout(() => void connect(), 5000);
    });

    ws.addEventListener("error", () => {
      console.error("[gateway] socket error");
      ws.close();
    });
  };

  await connect();
}

async function main() {
  const token = requireEnv("DISCORD_BOT_TOKEN");
  const publicKey = requireEnv("DISCORD_PUBLIC_KEY");
  const guildId = requireEnv("DISCORD_GUILD_ID");
  const appId = optionalEnv("DISCORD_APPLICATION_ID");
  const port = Number(optionalEnv("GATEWAY_PORT", "8787"));

  if (appId) {
    await registerSlashCommands(appId, guildId, token);
  } else {
    console.log(
      "[gateway] DISCORD_APPLICATION_ID unset — skip slash command upsert (still serve interactions)"
    );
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
      void handleInteraction(publicKey, req, res);
      return;
    }
    if (req.method === "POST" && (path === "/v1/notify" || path === "/notify")) {
      void handleNotify(token, channelBearer, req, res);
      return;
    }
    if (req.method === "GET" && path === "/healthz") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          notify: Boolean(channelBearer),
        })
      );
      return;
    }
    res.writeHead(404);
    res.end("not found");
  });

  server.listen(port, "0.0.0.0", () => {
    console.log(
      `[gateway] interactions :${port}/interactions · notify :${port}/v1/notify (loopback+Bearer)`
    );
  });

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
