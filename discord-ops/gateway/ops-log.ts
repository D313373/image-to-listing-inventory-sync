/**
 * Silent ops log for `#listings`: brief one-liners with timestamp + actor name.
 * Uses Discord `flags: 4096` (SUPPRESS_NOTIFICATIONS) + empty `allowed_mentions` by default.
 * Users can opt in/out of notifications via `/log notify on|off`.
 * Rapid events are batched/rate-limited so bulk operations do not spam Discord.
 */

import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { channelId as namedChannel } from "./channels";

const DISCORD_API = process.env.DISCORD_API_BASE?.replace(/\/$/, "") || "https://discord.com/api/v10";

export const SUPPRESS_NOTIFICATIONS_FLAG = 4096;

export type OpsLogEntry = {
  actor: string;
  action: string;
  target?: string;
  detail?: string;
  timestamp?: number;
};

let prefsPath: string | null = null;
const notifyUsers = new Set<string>();
const pendingLines: string[] = [];
let flushTimer: ReturnType<typeof setTimeout> | null = null;

export function initOpsLogPrefs(path: string): { loaded: number; error?: string } {
  prefsPath = path;
  if (!existsSync(path)) return { loaded: 0 };
  try {
    const raw = JSON.parse(readFileSync(path, "utf8"));
    const users = Array.isArray(raw?.notifyUsers) ? raw.notifyUsers : [];
    notifyUsers.clear();
    for (const u of users) {
      if (typeof u === "string" && u.trim()) notifyUsers.add(u.trim());
    }
    return { loaded: notifyUsers.size };
  } catch (err) {
    return { loaded: 0, error: err instanceof Error ? err.message : String(err) };
  }
}

function persistPrefs(): void {
  if (!prefsPath) return;
  try {
    mkdirSync(dirname(prefsPath), { recursive: true });
    const tmp = `${prefsPath}.tmp`;
    writeFileSync(tmp, JSON.stringify({ notifyUsers: Array.from(notifyUsers) }, null, 2));
    renameSync(tmp, prefsPath);
  } catch {
    // Non-fatal: in-memory prefs still work.
  }
}

export function setLogNotify(userId: string, enabled: boolean): boolean {
  const id = userId.trim();
  if (!id) return false;
  if (enabled) notifyUsers.add(id);
  else notifyUsers.delete(id);
  persistPrefs();
  return enabled;
}

export function isLogNotifyEnabled(userId: string): boolean {
  return notifyUsers.has(userId.trim());
}

export function listLogNotifyUsers(): string[] {
  return Array.from(notifyUsers);
}

export function formatOpsLogLine(entry: OpsLogEntry): string {
  const ts = Math.floor((entry.timestamp ?? Date.now()) / 1000);
  const actor = entry.actor.trim() || "system";
  const action = entry.action.trim();
  const target = entry.target?.trim() ? ` \`${entry.target.trim()}\`` : "";
  const detail = entry.detail?.trim() ? ` — ${entry.detail.trim().slice(0, 140)}` : "";
  return `<t:${ts}:t> **${actor}** ${action}${target}${detail}`;
}

export function buildOpsLogPayload(lines: string[], optedInUsers: string[] = listLogNotifyUsers()): Record<string, unknown> {
  const body = lines.join("\n").slice(0, 1950);
  if (optedInUsers.length > 0) {
    const mentions = optedInUsers.map((id) => `<@${id}>`).join(" ");
    const content = `${body}\n-# notify: ${mentions}`.slice(0, 2000);
    return {
      content,
      allowed_mentions: { parse: [], users: optedInUsers, roles: [] },
    };
  }
  return {
    content: body,
    flags: SUPPRESS_NOTIFICATIONS_FLAG,
    allowed_mentions: { parse: [], users: [], roles: [] },
  };
}

export async function flushOpsLog(
  token: string | undefined = process.env.DISCORD_BOT_TOKEN,
  fetchImpl: typeof fetch = fetch,
): Promise<{ sent: boolean; count: number; error?: string }> {
  if (flushTimer) {
    clearTimeout(flushTimer);
    flushTimer = null;
  }
  if (pendingLines.length === 0) return { sent: false, count: 0 };
  const batch = pendingLines.splice(0, 10);
  const ch = namedChannel("listings");
  if (!ch || !token) return { sent: false, count: batch.length, error: "missing channel or token" };

  const payload = buildOpsLogPayload(batch);
  try {
    const res = await fetchImpl(`${DISCORD_API}/channels/${ch}/messages`, {
      method: "POST",
      headers: {
        Authorization: `Bot ${token}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      return { sent: false, count: batch.length, error: `HTTP ${res.status}` };
    }
    return { sent: true, count: batch.length };
  } catch (err) {
    return { sent: false, count: batch.length, error: err instanceof Error ? err.message : String(err) };
  }
}

export function logOpsEvent(
  entry: OpsLogEntry,
  opts: { immediate?: boolean; delayMs?: number; token?: string; fetchImpl?: typeof fetch } = {},
): void {
  pendingLines.push(formatOpsLogLine(entry));
  if (opts.immediate || pendingLines.length >= 10) {
    void flushOpsLog(opts.token, opts.fetchImpl);
    return;
  }
  if (!flushTimer) {
    flushTimer = setTimeout(() => {
      void flushOpsLog(opts.token, opts.fetchImpl);
    }, opts.delayMs ?? 1500);
  }
}

export function _resetOpsLogForTests(): void {
  if (flushTimer) {
    clearTimeout(flushTimer);
    flushTimer = null;
  }
  pendingLines.length = 0;
  notifyUsers.clear();
  prefsPath = null;
}
