/**
 * Channel routing in one place: env var -> channel id -> name the agent sees (`#inventory`, ...).
 * Unset env falls back to the guild's documented ids (`.env.example`), so a missing line never silently un-routes a channel.
 * `#intake` has no default (it stays disabled until DISCORD_CHANNEL_INTAKE is set).
 */

export type ChannelName = "inventory" | "listings" | "orders-cs" | "agent-alerts" | "approvals" | "intake";

export const CHANNEL_ENV: Record<ChannelName, string> = {
  inventory: "DISCORD_CHANNEL_INVENTORY",
  listings: "DISCORD_CHANNEL_LISTINGS",
  "orders-cs": "DISCORD_CHANNEL_ORDERS_CS",
  "agent-alerts": "DISCORD_CHANNEL_AGENT_ALERTS",
  approvals: "DISCORD_CHANNEL_APPROVALS",
  intake: "DISCORD_CHANNEL_INTAKE",
};

export const DEFAULT_CHANNEL_IDS: Partial<Record<ChannelName, string>> = {
  inventory: "1000000000000000003",
  listings: "1000000000000000002",
  "orders-cs": "1000000000000000004",
  "agent-alerts": "1000000000000000005",
  approvals: "1000000000000000006",
};

export function channelId(name: ChannelName, env: Record<string, string | undefined> = process.env): string {
  return (env[CHANNEL_ENV[name]] ?? "").trim() || DEFAULT_CHANNEL_IDS[name] || "";
}

/** channel id -> name. Never contains an empty key. */
export function buildChannelMap(env: Record<string, string | undefined> = process.env): Record<string, string> {
  const out: Record<string, string> = {};
  for (const name of Object.keys(CHANNEL_ENV) as ChannelName[]) {
    const id = channelId(name, env);
    if (id) out[id] = name;
  }
  return out;
}

/** Where proposals and approvals go: #approvals, else #listings. */
export function approvalsChannel(env: Record<string, string | undefined> = process.env): string {
  return channelId("approvals", env) || channelId("listings", env);
}
