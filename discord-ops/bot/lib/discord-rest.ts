/** Minimal Discord REST helpers. Token from env; never log it. */

const API = "https://discord.com/api/v10";

export type DiscordPostResult = {
  ok: boolean;
  status: number;
  messageId?: string;
  error?: string;
  via?: "bot-rest" | "gateway-notify";
};

function botToken(): string | undefined {
  const token = process.env.DISCORD_BOT_TOKEN;
  return token && token.length > 0 ? token : undefined;
}

function notifyUrl(): string | undefined {
  const raw =
    process.env.DISCORD_GATEWAY_NOTIFY_URL ||
    process.env.DISCORD_NOTIFY_URL ||
    "";
  const trimmed = raw.trim().replace(/\/$/, "");
  return trimmed.length > 0 ? trimmed : undefined;
}

function channelBearer(): string | undefined {
  const b = process.env.DISCORD_CHANNEL_BEARER;
  return b && b.length > 0 ? b : undefined;
}

async function postViaGatewayNotify(args: {
  channelId: string;
  content: string;
}): Promise<DiscordPostResult> {
  const url = notifyUrl();
  const bearer = channelBearer();
  if (!url || !bearer) {
    return {
      ok: false,
      status: 0,
      error: "gateway notify unset (DISCORD_GATEWAY_NOTIFY_URL + DISCORD_CHANNEL_BEARER)",
      via: "gateway-notify",
    };
  }

  const content =
    args.content.length > 1900
      ? `${args.content.slice(0, 1900)}\n…(truncated)`
      : args.content;

  try {
    const res = await fetch(url, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${bearer}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ channelId: args.channelId, content }),
    });
    const text = await res.text().catch(() => "");
    if (!res.ok) {
      return {
        ok: false,
        status: res.status,
        error: text.slice(0, 200) || res.statusText,
        via: "gateway-notify",
      };
    }
    let messageId: string | undefined;
    try {
      const json = JSON.parse(text) as { messageId?: string };
      messageId = json.messageId;
    } catch {
      /* ignore */
    }
    return { ok: true, status: res.status, messageId, via: "gateway-notify" };
  } catch (err) {
    return {
      ok: false,
      status: 0,
      error: err instanceof Error ? err.message : String(err),
      via: "gateway-notify",
    };
  }
}

export async function postDiscordMessage(args: {
  channelId: string;
  content: string;
  replyToMessageId?: string;
}): Promise<DiscordPostResult> {
  const token = botToken();
  const content =
    args.content.length > 1900
      ? `${args.content.slice(0, 1900)}\n…(truncated)`
      : args.content;

  // Prefer Bot REST when token present; fall back to localhost gateway notify
  // (same Cloudflare-safe path mail intake uses) when REST fails or token missing.
  if (token) {
    const body: Record<string, unknown> = { content };
    if (args.replyToMessageId) {
      body.message_reference = {
        message_id: args.replyToMessageId,
        fail_if_not_exists: false,
      };
    }

    try {
      const res = await fetch(`${API}/channels/${args.channelId}/messages`, {
        method: "POST",
        headers: {
          Authorization: `Bot ${token}`,
          "Content-Type": "application/json",
        },
        body: JSON.stringify(body),
      });

      if (res.ok) {
        const json = (await res.json()) as { id?: string };
        return {
          ok: true,
          status: res.status,
          messageId: json.id,
          via: "bot-rest",
        };
      }

      const text = await res.text().catch(() => "");
      const restFail: DiscordPostResult = {
        ok: false,
        status: res.status,
        error: text.slice(0, 200) || res.statusText,
        via: "bot-rest",
      };

      // Retry via gateway notify when Bot REST is blocked (e.g. CF 403/1010).
      if (notifyUrl() && channelBearer()) {
        const viaNotify = await postViaGatewayNotify({
          channelId: args.channelId,
          content,
        });
        if (viaNotify.ok) return viaNotify;
        return {
          ...viaNotify,
          error: `bot-rest ${restFail.status}: ${restFail.error}; notify: ${viaNotify.error}`,
        };
      }
      return restFail;
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (notifyUrl() && channelBearer()) {
        const viaNotify = await postViaGatewayNotify({
          channelId: args.channelId,
          content,
        });
        if (viaNotify.ok) return viaNotify;
        return {
          ...viaNotify,
          error: `bot-rest throw: ${msg}; notify: ${viaNotify.error}`,
        };
      }
      return { ok: false, status: 0, error: msg, via: "bot-rest" };
    }
  }

  return postViaGatewayNotify({ channelId: args.channelId, content });
}
