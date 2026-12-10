/** AlertHub dedupe / rate limit / recovery, OpsMonitor transitions, status digest, checks. Run: npx tsx gateway/alerts.selftest.ts */
import { AlertHub, OpsMonitor, formatStatus, oneLine, parseAlertBody } from "./alerts";
import { buildChecks, collectStatus } from "./ops-status";
import { setUnitsFailureHook, UnitResolver } from "./unit-resolver";
import { buildChannelMap, channelId, approvalsChannel } from "./channels";

const assert = (c: unknown, m: string) => {
  if (!c) throw new Error(m);
};

async function main() {
  // --- hub ---
  let t = 1_000_000;
  const lines: string[] = [];
  const hub = new AlertHub({ post: async (l) => (lines.push(l), true), now: () => t, dedupeMs: 60_000, windowMs: 600_000, maxPerWindow: 3 });
  assert((await hub.raise({ source: "intake", key: "a", text: "boom" })).sent, "first sent");
  assert(lines[0] === "[ERR] intake: boom", `format: ${lines[0]}`);
  assert((await hub.raise({ source: "intake", key: "a", text: "boom" })).why === "deduped", "same key deduped");
  t += 61_000;
  assert((await hub.raise({ source: "intake", key: "a", text: "boom" })).sent && lines[1].includes("x2 since last"), "repeat after window reports the count");
  assert((await hub.raise({ source: "ebay", key: "b", text: "518" })).sent, "third distinct");
  assert((await hub.raise({ source: "ebay", key: "c", text: "519" })).why === "rate_limited", "4th in the window is held back");
  assert((await hub.raise({ source: "ebay", key: "d", text: "520" })).why === "rate_limited", "5th too");
  t += 601_000;
  assert((await hub.raise({ source: "ebay", key: "c", text: "519" })).sent && lines[3].includes("+2 other alerts held back"), "held-back count reported on the next line");
  assert(hub.summary().total === 4 && hub.summary().bySource.ebay === 2, "summary counts sent lines only");

  // recovery line only for an open incident
  const rec = new AlertHub({ post: async (l) => (lines.push(l), true), now: () => t });
  assert((await rec.recover("down:x", "x", "x is back up")).why === "not_open", "no recovery for nothing open");
  await rec.raise({ source: "x", key: "down:x", text: "x is down" });
  assert((await rec.recover("down:x", "x", "x is back up")).sent && lines[lines.length - 1] === "[OK] x: x is back up", "recovery posted");
  assert((await rec.recover("down:x", "x", "x is back up")).why === "not_open", "only once");

  // failing post is not counted as sent and can retry immediately
  let up = false;
  const flaky = new AlertHub({ post: async () => up, now: () => t });
  assert((await flaky.raise({ source: "s", key: "k", text: "t" })).why === "post_failed", "post failure reported");
  up = true;
  assert((await flaky.raise({ source: "s", key: "k", text: "t" })).sent, "retried right away");

  // --- redaction / one line ---
  const s = oneLine("PATCH failed\nBearer abcdefghijklmnop token=zzz123 @everyone " + "a".repeat(40));
  assert(!s.includes("\n") && !s.includes("abcdefghijklmnop") && !s.includes("zzz123") && !/a{40}/.test(s) && !s.includes("@everyone"), `redacted: ${s}`);
  assert(oneLine("ab cd ".repeat(100)).length === 240, "capped");
  assert("error" in parseAlertBody({}) && !("error" in parseAlertBody({ text: "t", level: "warn", source: "s" })), "alert body validation");

  // --- monitor ---
  let ok = true;
  const mlines: string[] = [];
  const mhub = new AlertHub({ post: async (l) => (mlines.push(l), true), now: () => t });
  const mon = new OpsMonitor(mhub, [{ name: "worker", run: async () => (ok ? { ok: true } : { ok: false, detail: "HTTP 0" }) }], { now: () => t });
  await mon.tick();
  ok = false;
  await mon.tick();
  assert(mlines.length === 0, "one failure is not an alert");
  await mon.tick();
  assert(mlines.length === 1 && mlines[0] === "[ERR] worker: worker is down: HTTP 0", `down alert: ${mlines[0]}`);
  await mon.tick();
  assert(mlines.length === 1, "still down: no repeat inside the reminder window");
  ok = true;
  await mon.tick();
  assert(mlines.length === 2 && mlines[1] === "[OK] worker: worker is back up", "recovery once");
  assert(mon.states()[0].down === false, "state cleared");

  // --- checks ---
  const hbNow = new Date(t).toISOString();
  const mk = (over: { env?: Record<string, string>; socket?: () => boolean | null; readFile?: (p: string) => string | undefined; respond?: (url: string) => { status: number; body?: unknown } }) =>
    buildChecks({
      fetch: (async (url: string) => {
        const r = (over.respond ?? (() => ({ status: 200, body: {} })))(String(url));
        return new Response(JSON.stringify(r.body ?? {}), { status: r.status });
      }) as typeof fetch,
      env: { S_MART_API_TOKEN: "t", INTAKE_WORKER_URL: "http://w", AGENT_BASE_URL: "http://a", MAIL_INTAKE_HEARTBEAT_FILE: "/hb", ...(over.env ?? {}) },
      now: () => t,
      startedAt: t - 10 * 60_000,
      socket: over.socket ?? (() => true),
      readFile: over.readFile ?? (() => JSON.stringify({ at: hbNow, ok: true })),
    });
  const run = async (checks: ReturnType<typeof mk>, name: string) => checks.find((c) => c.name === name)!.run();
  const good = mk({ respond: (u) => (u.endsWith("/healthz") && u.startsWith("http://w") ? { status: 200, body: { ok: true, config_errors: [], pipeline: { in_flight: 2, waiting: 1 } } } : { status: 200 }) });
  assert((await run(good, "intake-worker")).detail === "in flight 2, waiting 1", "worker detail");
  assert((await run(good, "units-api")).ok && (await run(good, "agent")).ok && (await run(good, "mail-poll")).ok, "healthy checks");
  const bad = mk({ respond: (u) => (u.startsWith("http://w") ? { status: 200, body: { ok: true, config_errors: ["CURSOR_API_KEY missing"] } } : u.startsWith("http://a") ? { status: 503 } : { status: 500 }) });
  assert(!(await run(bad, "intake-worker")).ok && /misconfigured/.test((await run(bad, "intake-worker")).detail ?? ""), "worker misconfig is down");
  assert(!(await run(bad, "agent")).ok && !(await run(bad, "units-api")).ok, "5xx is down");
  assert((await run(mk({ respond: (u) => (u.startsWith("http://a") ? { status: 404 } : { status: 200 }) }), "agent")).ok, "agent answering 404 still means the service is up");
  const stale = mk({ readFile: () => JSON.stringify({ at: new Date(t - 60 * 60_000).toISOString(), ok: true }) });
  assert(/last poll 60m ago/.test((await run(stale, "mail-poll")).detail ?? "") && !(await run(stale, "mail-poll")).ok, "stale mail poll");
  const failedPoll = mk({ readFile: () => JSON.stringify({ at: hbNow, ok: false, error: "mail api 401" }) });
  assert(/last poll failed: mail api 401/.test((await run(failedPoll, "mail-poll")).detail ?? ""), "failed mail poll");
  assert((await run(mk({ readFile: () => undefined }), "mail-poll")).ok, "no heartbeat file yet is not an alert");
  assert(!mk({ socket: () => null }).some((c) => c.name === "discord-socket"), "no socket check when the websocket is disabled");
  assert(!(await run(mk({ socket: () => false }), "discord-socket")).ok, "socket down after the grace period");
  assert(!mk({ env: { INTAKE_WORKER_URL: "", DISCORD_CHANNEL_INTAKE: "" } }).some((c) => c.name === "intake-worker"), "no worker check when #intake is off");

  // --- status digest ---
  const text = await collectStatus({
    fetch,
    env: { EBAY_LIST_ENABLED: "0", EBAY_SELL_PATCH_ENABLED: "0" },
    now: () => t,
    startedAt: t - 2 * 3_600_000,
    socket: () => true,
    readFile: () => undefined,
    monitor: () => [{ name: "agent", ok: false, down: true, fails: 3, detail: "HTTP 503" }],
    hub,
    pendingDrafts: () => 2,
    pendingEdits: () => 1,
    intakeCounts: () => ({ drafted: 3 }),
    listUnits: async () => [{ status: "live" }, { status: "live" }, { status: "" }],
    workerConfig: async () => ({ price_comps: true }),
  });
  for (const want of ["1 down (agent)", "gateway up 2h", "agent: DOWN (HTTP 503)", "units: 3 total | live 2, (blank) 1", "pending listing drafts: 2", "intake: drafted 3", "EBAY_LIST_ENABLED=off", "price_comps=on", "pending_edits=1", "alerts 24h: 4"]) {
    assert(text.includes(want), `status has "${want}":\n${text}`);
  }
  const err = await collectStatus({ fetch, env: {}, now: () => t, startedAt: t, socket: () => null, readFile: () => undefined, monitor: () => [], pendingDrafts: () => 0, pendingEdits: () => 0, intakeCounts: () => null, listUnits: async () => { throw new Error("HTTP 500"); } });
  assert(err.includes("units: unavailable (HTTP 500)") && err.includes("all checks ok"), "units failure shown, not thrown");
  assert(formatStatus({ uptimeSec: 5, socket: null, checks: [], pendingDrafts: 0, flags: {}, alerts: { total: 0, bySource: {}, open: 0 } }).length < 400, "short when idle");

  // --- unit resolver failure hook ---
  const seen: string[] = [];
  setUnitsFailureHook((f) => seen.push(`${f.kind}:${f.status}:${f.path}`));
  const respondWith = (status: number, text: string) => (async () => new Response(text, { status })) as unknown as typeof fetch;
  await new UnitResolver("http://x/v1", "t", respondWith(503, "gone")).request("PATCH", "63", { status: "held" });
  assert(seen.length === 1 && seen[0] === "5xx:503:/units/63", `5xx reported: ${seen}`);
  seen.length = 0;
  await new UnitResolver("http://x/v1", "t", respondWith(404, "{}")).request("GET", "63");
  assert(seen.length === 0, "404 is not a failure");
  const boom = (async () => { throw new Error("ECONNREFUSED"); }) as unknown as typeof fetch;
  await new UnitResolver("http://x/v1", "t", boom).request("GET", "63").catch(() => undefined);
  assert(seen[0]?.startsWith("network:0:"), `network reported: ${seen}`);
  setUnitsFailureHook(() => { throw new Error("hook bug"); });
  const r = await new UnitResolver("http://x/v1", "t", respondWith(500, "x")).request("GET", "63");
  assert(r.status === 500, "a throwing hook never breaks the call");
  setUnitsFailureHook(undefined);

  // --- channel map ---
  const m = buildChannelMap({});
  assert(Object.values(m).sort().join() === "agent-alerts,approvals,inventory,listings,orders-cs", "defaults route the five channels, no #intake");
  assert(buildChannelMap({ DISCORD_CHANNEL_INTAKE: "999" })["999"] === "intake", "#intake joins when configured");
  assert(buildChannelMap({ DISCORD_CHANNEL_LISTINGS: "42" })["42"] === "listings" && !("1000000000000000002" in buildChannelMap({ DISCORD_CHANNEL_LISTINGS: "42" })), "env overrides the default id");
  assert(!("" in buildChannelMap({ DISCORD_CHANNEL_INVENTORY: "  " })), "blank env never produces an empty key");
  assert(channelId("agent-alerts", {}) === "1000000000000000005" && approvalsChannel({ DISCORD_CHANNEL_APPROVALS: "7" }) === "7", "helpers");

  console.log("ok alerts, monitor, checks, status, resolver hook, channel map");
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
