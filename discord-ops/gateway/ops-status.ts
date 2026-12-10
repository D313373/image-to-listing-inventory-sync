/**
 * Health checks behind #agent-alerts (worker down, agent down, units API down, mail poller stale, Discord socket) and the
 * `/status` digest. Everything that touches the network or the disk is injected, so the selftest runs offline.
 */
import { formatStatus, type AlertHub, type Check, type CheckState } from "./alerts";
import type { Obj } from "./envelope-core";

export type OpsEnv = Record<string, string | undefined>;

export type OpsDeps = {
  fetch: typeof fetch;
  env: OpsEnv;
  now: () => number;
  startedAt: number;
  socket: () => boolean | null;
  readFile: (path: string) => string | undefined;
  timeoutMs?: number;
};

const DEFAULT_HEARTBEAT = "/opt/s-mart-discord-ops/mail-intake/state/heartbeat.json";

function apiBase(env: OpsEnv): string {
  return (env.S_MART_API_BASE ?? "https://api.example.com/v1").replace(/\/$/, "");
}

export const apiToken = (env: OpsEnv): string => env.S_MART_API_TOKEN || env.S_MART_MCP_TOKEN || "";

async function probe(d: OpsDeps, url: string, headers: Record<string, string> = {}): Promise<{ status: number; body: unknown; error?: string }> {
  try {
    const res = await d.fetch(url, { headers, signal: AbortSignal.timeout(d.timeoutMs ?? 5000) });
    const text = await res.text().catch(() => "");
    let body: unknown = null;
    try {
      body = text ? JSON.parse(text) : null;
    } catch {
      body = null;
    }
    return { status: res.status, body };
  } catch (e) {
    return { status: 0, body: null, error: e instanceof Error ? e.message.slice(0, 80) : String(e) };
  }
}

export function intakeWorkerUrl(env: OpsEnv): string {
  return (env.INTAKE_WORKER_URL ?? (env.DISCORD_CHANNEL_INTAKE ? "http://127.0.0.1:8788" : "")).replace(/\/$/, "");
}

export function buildChecks(d: OpsDeps): Check[] {
  const env = d.env;
  const checks: Check[] = [];

  checks.push({
    name: "units-api",
    run: async () => {
      const token = apiToken(env);
      const r = await probe(d, token ? `${apiBase(env)}/units?limit=1` : `${apiBase(env)}/public/catalog`, token ? { Authorization: `Bearer ${token}`, Accept: "application/json" } : {});
      return r.status >= 200 && r.status < 300 ? { ok: true } : { ok: false, detail: r.error ?? `HTTP ${r.status}` };
    },
  });

  checks.push({
    name: "agent",
    run: async () => {
      const base = (env.AGENT_BASE_URL ?? "http://127.0.0.1:3000").replace(/\/$/, "");
      const r = await probe(d, `${base}/healthz`);
      return r.status > 0 && r.status < 500 ? { ok: true } : { ok: false, detail: r.error ?? `HTTP ${r.status}` };
    },
  });

  const worker = intakeWorkerUrl(env);
  if (worker) {
    checks.push({
      name: "intake-worker",
      run: async () => {
        const r = await probe(d, `${worker}/healthz`);
        if (r.status !== 200) return { ok: false, detail: r.error ?? `HTTP ${r.status}` };
        const b = (r.body ?? {}) as Obj;
        const errs = Array.isArray(b.config_errors) ? (b.config_errors as unknown[]) : [];
        if (errs.length) return { ok: false, detail: `misconfigured: ${String(errs[0]).slice(0, 80)}` };
        const p = (b.pipeline ?? {}) as Obj;
        return { ok: true, detail: `in flight ${Number(p.in_flight ?? 0)}, waiting ${Number(p.waiting ?? 0)}` };
      },
    });
  }

  if (d.socket() !== null) {
    checks.push({
      name: "discord-socket",
      failAfter: 3,
      run: async () => (d.socket() || d.now() - d.startedAt < 90_000 ? { ok: true } : { ok: false, detail: "gateway websocket not connected" }),
    });
  }

  const hbPath = env.MAIL_INTAKE_HEARTBEAT_FILE || DEFAULT_HEARTBEAT;
  checks.push({
    name: "mail-poll",
    run: async () => {
      const raw = d.readFile(hbPath);
      if (!raw) return { ok: true, detail: "no heartbeat file (poller not reporting yet)" };
      let hb: Obj;
      try {
        hb = JSON.parse(raw) as Obj;
      } catch {
        return { ok: false, detail: "heartbeat file unreadable" };
      }
      const at = Date.parse(String(hb.at ?? ""));
      const staleMin = Number(env.MAIL_POLL_STALE_MIN ?? 20) || 20;
      if (!Number.isFinite(at)) return { ok: false, detail: "heartbeat has no timestamp" };
      const ageMin = Math.round((d.now() - at) / 60_000);
      if (ageMin > staleMin) return { ok: false, detail: `last poll ${ageMin}m ago` };
      if (hb.ok === false) return { ok: false, detail: `last poll failed: ${String(hb.error ?? "").slice(0, 80)}` };
      return { ok: true, detail: `last poll ${ageMin}m ago` };
    },
  });
  return checks;
}

export type StatusDeps = OpsDeps & {
  monitor: () => CheckState[];
  hub?: AlertHub;
  pendingDrafts: () => number;
  pendingEdits: () => number;
  intakeCounts: () => Record<string, number> | null;
  listUnits: () => Promise<Obj[]>;
  workerConfig?: () => Promise<Obj | null>;
};

export async function collectStatus(d: StatusDeps): Promise<string> {
  let units: { total: number; byStatus: Record<string, number> } | { error: string };
  try {
    const rows = await d.listUnits();
    const byStatus: Record<string, number> = {};
    for (const r of rows) {
      const k = String(r.status ?? "").trim() || "(blank)";
      byStatus[k] = (byStatus[k] ?? 0) + 1;
    }
    units = { total: rows.length, byStatus };
  } catch (e) {
    units = { error: e instanceof Error ? e.message.slice(0, 80) : String(e) };
  }
  const wc = d.workerConfig ? await d.workerConfig().catch(() => null) : null;
  const flags: Record<string, boolean | string> = {
    EBAY_LIST_ENABLED: d.env.EBAY_LIST_ENABLED === "1",
    EBAY_SELL_PATCH_ENABLED: d.env.EBAY_SELL_PATCH_ENABLED === "1",
    SOLD_SYNC_APPLY: d.env.EBAY_SOLD_SYNC_APPLY === "1",
  };
  if (wc && typeof wc.price_comps === "boolean") flags.price_comps = wc.price_comps;
  const pendingEdits = d.pendingEdits();
  return formatStatus({
    uptimeSec: Math.round((d.now() - d.startedAt) / 1000),
    socket: d.socket(),
    checks: d.monitor(),
    units,
    pendingDrafts: d.pendingDrafts(),
    intake: d.intakeCounts(),
    flags: pendingEdits ? { ...flags, pending_edits: String(pendingEdits) } : flags,
    alerts: d.hub?.summary() ?? { total: 0, bySource: {}, open: 0 },
  });
}
