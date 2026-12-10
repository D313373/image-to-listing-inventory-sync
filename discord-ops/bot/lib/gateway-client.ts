/** Loopback calls from agent tools to the Discord gateway (same bearer the inbound channel uses). Never logs secrets. */

function gatewayBase(): string {
  const notify = (process.env.DISCORD_GATEWAY_NOTIFY_URL || "").trim();
  if (notify) return notify.replace(/\/v1\/notify\/?$/, "").replace(/\/notify\/?$/, "").replace(/\/$/, "");
  return `http://127.0.0.1:${process.env.GATEWAY_PORT || "8787"}`;
}

export type GatewayResult = { ok: boolean; status: number; data: Record<string, unknown> | null; error?: string };

export async function gatewayCall(method: "GET" | "POST", path: string, body?: Record<string, unknown>): Promise<GatewayResult> {
  const bearer = process.env.DISCORD_CHANNEL_BEARER || "";
  if (!bearer) return { ok: false, status: 0, data: null, error: "DISCORD_CHANNEL_BEARER is not set for the agent service" };
  try {
    const res = await fetch(`${gatewayBase()}${path}`, {
      method,
      headers: { Authorization: `Bearer ${bearer}`, "Content-Type": "application/json", Accept: "application/json" },
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(20_000),
    });
    const text = await res.text().catch(() => "");
    let data: Record<string, unknown> | null = null;
    try {
      data = text ? (JSON.parse(text) as Record<string, unknown>) : null;
    } catch {
      data = null;
    }
    const error = res.ok ? undefined : String((data as { error?: unknown } | null)?.error ?? text.slice(0, 160) ?? `HTTP ${res.status}`);
    return { ok: res.ok, status: res.status, data, error };
  } catch (e) {
    return { ok: false, status: 0, data: null, error: `gateway unreachable: ${e instanceof Error ? e.message.slice(0, 100) : "error"}` };
  }
}
