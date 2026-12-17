/**
 * #agent-alerts: one short line per real infrastructure failure, de-duplicated and rate limited.
 *
 * - `AlertHub`: same `key` inside `dedupeMs` is suppressed (counted, and reported on the next line); at most
 *   `maxPerWindow` lines per `windowMs` overall, the overflow is counted and reported once the window frees up.
 * - `OpsMonitor`: periodic health checks; a check must fail `failAfter` times in a row before it alerts, and a
 *   recovery line is posted once when it comes back.
 * - `formatStatus`: the `/status` digest (also posted on a timer).
 *
 * Pure logic: Discord posting and HTTP probes are injected, so everything here is unit-tested offline.
 */

export type AlertLevel = "error" | "warn" | "info";

export type AlertInput = { source: string; text: string; kind?: string; key?: string; level?: AlertLevel; dedupeMs?: number };

export type AlertResult = { sent: boolean; why?: string; line?: string };

export type HubOptions = {
  post: (line: string) => Promise<boolean>;
  now?: () => number;
  dedupeMs?: number;
  windowMs?: number;
  maxPerWindow?: number;
  log?: (m: string) => void;
};

const LABEL: Record<AlertLevel, string> = { error: "ERR", warn: "WARN", info: "OK" };

const SECRET_RES: RegExp[] = [
  /(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}/gi,
  /\b(token|secret|password|api[_-]?key|authorization)\b\s*[=:]\s*\S+/gi,
  /\b[A-Za-z0-9_-]{32,}\b/g,
];

/** One line, no credentials, no pings, capped. */
export function oneLine(text: unknown, limit = 240): string {
  let s = String(text ?? "").replace(/\s+/g, " ").trim();
  for (const rx of SECRET_RES) s = s.replace(rx, (m, g1) => (typeof g1 === "string" && /^(bearer|basic)$/i.test(g1) ? `${g1} [redacted]` : "[redacted]"));
  s = s.replace(/@(everyone|here)/gi, "@\u200b$1").replace(/<@/g, "<\u200b@");
  return s.length <= limit ? s : `${s.slice(0, limit - 1)}…`;
}

type Incident = { lastSent: number; suppressed: number; open: boolean };

export class AlertHub {
  private incidents = new Map<string, Incident>();
  private sentAt: number[] = [];
  private overflow = 0;
  private bySource = new Map<string, number>();
  private history: Array<{ at: number; source: string }> = [];
  private readonly now: () => number;
  private readonly dedupeMs: number;
  private readonly windowMs: number;
  private readonly maxPerWindow: number;

  constructor(private opts: HubOptions) {
    this.now = opts.now ?? Date.now;
    this.dedupeMs = opts.dedupeMs ?? 15 * 60_000;
    this.windowMs = opts.windowMs ?? 10 * 60_000;
    this.maxPerWindow = opts.maxPerWindow ?? 6;
  }

  async raise(input: AlertInput): Promise<AlertResult> {
    const t = this.now();
    const source = oneLine(input.source, 24).toLowerCase() || "app";
    const text = oneLine(input.text);
    if (!text) return { sent: false, why: "empty" };
    const level = input.level ?? "error";
    const key = input.key || `${source}:${input.kind ?? "error"}:${text.slice(0, 60)}`;
    const dedupe = input.dedupeMs ?? this.dedupeMs;
    const inc = this.incidents.get(key) ?? { lastSent: -Infinity, suppressed: 0, open: false };
    this.incidents.set(key, inc);
    if (t - inc.lastSent < dedupe) {
      inc.suppressed++;
      return { sent: false, why: "deduped" };
    }
    this.sentAt = this.sentAt.filter((x) => t - x < this.windowMs);
    if (this.sentAt.length >= this.maxPerWindow) {
      this.overflow++;
      return { sent: false, why: "rate_limited" };
    }
    const extras: string[] = [];
    if (inc.suppressed) extras.push(`x${inc.suppressed + 1} since last`);
    if (this.overflow) extras.push(`+${this.overflow} other alerts held back`);
    const line = `[${LABEL[level]}] ${source}: ${text}${extras.length ? ` (${extras.join(", ")})` : ""}`;
    const ok = await this.opts.post(line).catch((e) => {
      this.opts.log?.(`alert post failed: ${e instanceof Error ? e.message : String(e)}`);
      return false;
    });
    if (!ok) return { sent: false, why: "post_failed", line };
    inc.lastSent = t;
    inc.suppressed = 0;
    inc.open = level !== "info";
    this.overflow = 0;
    this.sentAt.push(t);
    this.bySource.set(source, (this.bySource.get(source) ?? 0) + 1);
    this.history.push({ at: t, source });
    if (this.history.length > 500) this.history.splice(0, this.history.length - 500);
    return { sent: true, line };
  }

  /** Close an open incident with one "OK" line; no-op (nothing posted) when nothing was open. */
  async recover(key: string, source: string, text: string): Promise<AlertResult> {
    const inc = this.incidents.get(key);
    if (!inc?.open) return { sent: false, why: "not_open" };
    inc.open = false;
    inc.suppressed = 0;
    inc.lastSent = -Infinity;
    return this.raise({ source, text, key: `${key}:recovered`, level: "info", dedupeMs: 0 });
  }

  summary(sinceMs = 24 * 3_600_000): { total: number; bySource: Record<string, number>; open: number } {
    const t = this.now();
    const recent = this.history.filter((h) => t - h.at < sinceMs);
    const bySource: Record<string, number> = {};
    for (const h of recent) bySource[h.source] = (bySource[h.source] ?? 0) + 1;
    return { total: recent.length, bySource, open: [...this.incidents.values()].filter((i) => i.open).length };
  }
}

export type CheckResult = { ok: boolean; detail?: string };
export type Check = { name: string; run: () => Promise<CheckResult>; failAfter?: number; remindMs?: number };

export type CheckState = { name: string; ok: boolean; down: boolean; fails: number; detail: string; since?: number; lastRun?: number };

export class OpsMonitor {
  private state = new Map<string, CheckState>();
  private timer: ReturnType<typeof setInterval> | undefined;
  private readonly now: () => number;

  constructor(
    private hub: AlertHub,
    private checks: Check[],
    private opts: { intervalMs?: number; failAfter?: number; now?: () => number; log?: (m: string) => void } = {}
  ) {
    this.now = opts.now ?? Date.now;
    for (const c of checks) this.state.set(c.name, { name: c.name, ok: true, down: false, fails: 0, detail: "" });
  }

  states(): CheckState[] {
    return [...this.state.values()];
  }

  async tick(): Promise<void> {
    await Promise.all(this.checks.map((c) => this.runOne(c)));
  }

  private async runOne(c: Check): Promise<void> {
    const st = this.state.get(c.name)!;
    let r: CheckResult;
    try {
      r = await c.run();
    } catch (e) {
      r = { ok: false, detail: e instanceof Error ? e.message : String(e) };
    }
    st.lastRun = this.now();
    st.ok = r.ok;
    st.detail = r.detail ?? "";
    if (r.ok) {
      st.fails = 0;
      if (st.down) {
        st.down = false;
        st.since = undefined;
        await this.hub.recover(`down:${c.name}`, c.name, `${c.name} is back up`);
      }
      return;
    }
    st.fails++;
    if (st.fails >= (c.failAfter ?? this.opts.failAfter ?? 2)) {
      if (!st.down) st.since = this.now();
      st.down = true;
      await this.hub.raise({ source: c.name, key: `down:${c.name}`, text: `${c.name} is down: ${st.detail || "no response"}`, dedupeMs: c.remindMs ?? 6 * 3_600_000 });
    }
  }

  start(): void {
    if (this.timer) return;
    const every = this.opts.intervalMs ?? 60_000;
    this.timer = setInterval(() => void this.tick().catch((e) => this.opts.log?.(`monitor tick failed: ${e instanceof Error ? e.message : String(e)}`)), every);
    this.timer.unref?.();
  }

  stop(): void {
    if (this.timer) clearInterval(this.timer);
    this.timer = undefined;
  }
}

export type StatusInput = {
  uptimeSec: number;
  socket: boolean | null;
  checks: CheckState[];
  units?: { total: number; byStatus: Record<string, number> } | { error: string };
  pendingDrafts: number;
  intake?: Record<string, number> | null;
  flags: Record<string, boolean | string>;
  alerts: { total: number; bySource: Record<string, number>; open: number };
};

const dur = (s: number): string => (s < 3600 ? `${Math.max(1, Math.round(s / 60))}m` : s < 86400 ? `${Math.round(s / 3600)}h` : `${Math.round(s / 86400)}d`);

/** The `/status` digest: compact, one fact per line, under Discord's 2000 characters. */
export function formatStatus(i: StatusInput): string {
  const lines: string[] = [];
  const bad = i.checks.filter((c) => c.down);
  lines.push(`**S-Mart status**: ${bad.length ? `${bad.length} down (${bad.map((c) => c.name).join(", ")})` : "all checks ok"}`);
  lines.push(`gateway up ${dur(i.uptimeSec)} | discord socket ${i.socket === null ? "n/a" : i.socket ? "connected" : "DISCONNECTED"}`);
  for (const c of i.checks) lines.push(`- ${c.name}: ${c.down ? `DOWN (${c.detail || "no response"})` : c.ok ? "ok" : `failing ${c.fails}x (${c.detail})`}${c.ok && c.detail ? ` - ${c.detail}` : ""}`);
  if (i.units) {
    if ("error" in i.units) lines.push(`units: unavailable (${i.units.error})`);
    else {
      const parts = Object.entries(i.units.byStatus).sort((a, b) => b[1] - a[1]).map(([k, v]) => `${k} ${v}`);
      lines.push(`units: ${i.units.total} total${parts.length ? ` | ${parts.join(", ")}` : ""}`);
    }
  }
  lines.push(`pending listing drafts: ${i.pendingDrafts}`);
  if (i.intake) lines.push(`intake: ${Object.entries(i.intake).map(([k, v]) => `${k} ${v}`).join(", ") || "idle"}`);
  lines.push(`flags: ${Object.entries(i.flags).map(([k, v]) => `${k}=${typeof v === "boolean" ? (v ? "on" : "off") : v}`).join(" ")}`);
  const srcs = Object.entries(i.alerts.bySource).map(([k, v]) => `${k} ${v}`).join(", ");
  lines.push(`alerts 24h: ${i.alerts.total}${srcs ? ` (${srcs})` : ""}${i.alerts.open ? ` | open ${i.alerts.open}` : ""}`);
  const out = lines.join("\n");
  return out.length <= 1900 ? out : `${out.slice(0, 1897)}...`;
}

export type AlertBody = { source: string; text: string; kind?: string; key?: string; level?: AlertLevel };

/** Validate the `/v1/alert` JSON body (workers post `{source, kind, key, level, text}`). */
export function parseAlertBody(body: Record<string, unknown>): AlertBody | { error: string } {
  const text = String(body.text ?? body.message ?? "").trim();
  if (!text) return { error: "text required" };
  const lv = String(body.level ?? "error");
  const level: AlertLevel = lv === "warn" || lv === "info" ? lv : "error";
  return {
    source: String(body.source ?? "app").slice(0, 24),
    text,
    kind: body.kind ? String(body.kind).slice(0, 32) : undefined,
    key: body.key ? String(body.key).slice(0, 120) : undefined,
    level,
  };
}
