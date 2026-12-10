/**
 * The ONE way the gateway addresses /v1/units/{key} (TypeScript twin of `UnitResolver` in envelope_core.py).
 *
 * Live rows have a numeric auto-increment `id` and often `unit_id` NULL; the item routes accept only the numeric id.
 * Identifier precedence: unit_id -> sku -> source_item_id -> numeric id (aliases of one row). Lookup: direct GET,
 * filtered list (source_item_id / unit_id / sku), then a paged scan. Resolved keys are cached; a 404 on a write
 * re-resolves once and retries every candidate key (numeric id first). JSON columns are normalized on every write.
 */
import { isJsonCheckError, JSON_COLUMNS, jsonFillFromRow, normalizeJsonColumns, numericIdOf, rawBody, unitAliases, unitRows, type Obj } from "./envelope-core";

export type UnitResponse = { status: number; ok: boolean; data: unknown; text: string };

const rowKey = (row: Obj): string => numericIdOf(row) || unitAliases(row).join("|") || JSON.stringify(row);

export type UnitsFailure = { kind: "5xx" | "4025" | "network"; method: string; path: string; status: number; detail: string };
let failureHook: ((f: UnitsFailure) => void) | undefined;

/** Process-wide hook for real units-API failures (5xx, unrecoverable json_valid 4025, network). Never throws into the caller. */
export function setUnitsFailureHook(fn: ((f: UnitsFailure) => void) | undefined): void {
  failureHook = fn;
}

const reportFailure = (f: UnitsFailure): void => {
  try {
    failureHook?.({ ...f, path: f.path.replace(/\?.*$/, "") });
  } catch {
    /* alerting must never break a write */
  }
};

export class ResolveError extends Error {
  constructor(message: string, public status = 0) {
    super(message);
  }
}

const ident = (v: unknown): string => (v == null || typeof v === "object" || typeof v === "boolean" ? "" : String(v).trim());

export class UnitResolver {
  private cands = new Map<string, string[]>();
  /** One line per write that only landed through the json_valid ladder. */
  degraded: string[] = [];

  constructor(
    private base: string,
    private token: string,
    private fetchImpl?: typeof fetch,
    private opts: { page?: number; maxPages?: number; timeoutMs?: number; log?: (m: string) => void; dropFirst?: string[]; fillExclude?: string[] } = {}
  ) {
    this.base = base.replace(/\/$/, "");
    // ebay_sync_meta is bookkeeping: the live API 4025s on it, and no write is worth failing for it.
    this.opts = { ...opts, dropFirst: opts.dropFirst ?? ["ebay_sync_meta"], fillExclude: opts.fillExclude ?? ["ebay_sync_meta"] };
  }

  private async send(method: string, path: string, body?: Obj): Promise<UnitResponse> {
    const f = this.fetchImpl ?? fetch;
    const headers: Record<string, string> = { Authorization: `Bearer ${this.token}`, Accept: "application/json" };
    const init: RequestInit = { method, headers };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(normalizeJsonColumns(body));
    }
    if (this.opts.timeoutMs) init.signal = AbortSignal.timeout(this.opts.timeoutMs);
    let res: Response;
    try {
      res = await f(`${this.base}${path}`, init);
    } catch (e) {
      reportFailure({ kind: "network", method, path, status: 0, detail: e instanceof Error ? e.message : String(e) });
      throw e;
    }
    const text = await res.text().catch(() => "");
    let data: unknown = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = null;
    }
    if (res.status >= 500 && !isJsonCheckError(res.status, text)) reportFailure({ kind: "5xx", method, path, status: res.status, detail: text.slice(0, 120) });
    return { status: res.status, ok: res.ok, data, text };
  }

  /**
   * One write to `/units/{key}` with the json_valid ladder. A 4025 on PATCH/PUT means the server bound a JSON column as ''
   * (omitted columns, or a stored blank). Retry: (no-<drop_first>) the patch without the configured columns; (fill) the patch plus every JSON column of the stored row as explicit valid
   * JSON; (fill+all) the same incl. excluded columns; (string) the patch's own JSON columns as JSON text; (scalar+fill) the same without the patch's own JSON columns; (scalar) scalar columns only, so photos/status still land.
   */
  private async write(method: string, path: string, body?: Obj): Promise<UnitResponse> {
    const first = await this.send(method, path, body);
    if ((method === "PATCH" || method === "PUT") && first.status === 400 && /no_editable_fields/i.test(first.text)) {
      const data = { ok: true, noop: "no_editable_fields" };
      return { status: 200, ok: true, data, text: JSON.stringify(data) };
    }
    if (!body || (method !== "PATCH" && method !== "PUT") || !isJsonCheckError(first.status, first.text)) return first;
    const stored = await this.send("GET", path);
    const row = stored.status === 200 ? unitRows(stored.data)[0] : undefined;
    const fillAll = row ? jsonFillFromRow(row) : {};
    const exclude = this.opts.fillExclude ?? [];
    const fill: Obj = Object.fromEntries(Object.entries(fillAll).filter(([k]) => !exclude.includes(k)));
    const isJson = (k: string) => k in fill || (JSON_COLUMNS as readonly string[]).includes(k);
    const scalar: Obj = Object.fromEntries(Object.entries(body).filter(([k]) => !isJson(k)));
    const mine: Obj = Object.fromEntries(Object.entries(body).filter(([k]) => isJson(k)));
    const asText: Obj = Object.fromEntries(Object.entries(mine).map(([k, v]) => [k, typeof v === "string" ? v : JSON.stringify(v)]));
    const rungs: Array<[string, Obj]> = [];
    const droppedFirst = (this.opts.dropFirst ?? []).filter((c) => c in body);
    if (droppedFirst.length) rungs.push([`no-${droppedFirst.join("+")}`, rawBody(Object.fromEntries(Object.entries(body).filter(([k]) => !droppedFirst.includes(k))))]);
    if (Object.keys(fill).length) rungs.push(["fill", rawBody({ ...fill, ...body })]);
    if (Object.keys(fillAll).length && Object.keys(fill).length !== Object.keys(fillAll).length) rungs.push(["fill+all", rawBody({ ...fillAll, ...body })]);
    if (Object.values(mine).some((v) => typeof v !== "string")) rungs.push(["string", rawBody({ ...Object.fromEntries(Object.entries(fill).map(([k, v]) => [k, typeof v === "string" ? v : JSON.stringify(v)])), ...scalar, ...asText })]);
    if (Object.keys(fill).length && Object.keys(scalar).length) rungs.push(["scalar+fill", rawBody({ ...fill, ...scalar })]);
    if (Object.keys(scalar).length) rungs.push(["scalar", rawBody(scalar)]);
    const seen = new Set<string>();
    for (const [name, b] of rungs) {
      const sig = JSON.stringify(b);
      if (!Object.keys(b).length || seen.has(sig)) continue;
      seen.add(sig);
      const r = await this.send(method, path, b);
      if (!isJsonCheckError(r.status, r.text)) {
        if (r.ok) {
          const dropped = Object.keys(body).filter((k) => !(k in b)).sort();
          const note = `${method} ${path} json_valid 4025: landed via '${name}'${dropped.length ? ` (dropped ${dropped.join(",")})` : ""}`;
          this.degraded.push(note);
          (this.opts.log ?? ((m) => console.warn(`[units-api] ${m}`)))(note);
        }
        return r;
      }
    }
    (this.opts.log ?? ((m) => console.warn(`[units-api] ${m}`)))(`${method} ${path} json_valid 4025 not recoverable: ${first.text.slice(0, 160)}`);
    reportFailure({ kind: "4025", method, path, status: first.status, detail: first.text.slice(0, 120) });
    return first;
  }

  private async get(path: string): Promise<UnitResponse> {
    const r = await this.send("GET", path);
    if (r.status >= 400 && r.status !== 404) throw new ResolveError(`HTTP ${r.status} GET ${path}: ${r.text.slice(0, 200)}`, r.status);
    return r;
  }

  static candidatesOf(row: Obj): string[] {
    const out: string[] = [];
    for (const k of [numericIdOf(row), ident(row.unit_id), ident(row.sku), ident(row.source_item_id)]) {
      if (k && !out.includes(k)) out.push(k);
    }
    return out;
  }

  remember(row: Obj | null | undefined, extra: string[] = []): Obj | null | undefined {
    if (!row) return row;
    const c = UnitResolver.candidatesOf(row);
    if (c.length) for (const a of [...unitAliases(row), ...extra.map(ident).filter(Boolean)]) this.cands.set(a, c);
    return row;
  }

  forget(ref: string): void {
    const c = this.cands.get(ident(ref));
    this.cands.delete(ident(ref));
    if (c) for (const [a, v] of [...this.cands]) if (v === c) this.cands.delete(a);
  }

  adoptCreated(payload: Obj, nid: string): void {
    const aliases = unitAliases(payload);
    for (const a of aliases) this.cands.set(a, [nid, ...aliases.filter((x) => x !== nid)].slice(0, 4));
  }

  async lookup(ref: string, hints: string[] = []): Promise<Obj | null> {
    const key = ident(ref);
    if (!key) return null;
    const wants = [key, ...hints.map(ident).filter((h) => h && h !== key)];
    const hit = (row: Obj) => {
      const have = unitAliases(row);
      return wants.some((w) => have.includes(w));
    };
    const direct = await this.get(`/units/${encodeURIComponent(key)}`);
    if (direct.status === 200) {
      const row = unitRows(direct.data)[0];
      if (row && (numericIdOf(row) || hit(row))) return this.remember(row, [key]) as Obj;
    }
    const seen = new Set<string>();
    for (const w of wants) {
      for (const field of ["source_item_id", "unit_id", "sku"]) {
        const q = new URLSearchParams({ [field]: w, limit: "50", offset: "0" }).toString();
        if (seen.has(q)) continue;
        seen.add(q);
        const r = await this.get(`/units?${q}`);
        const row = r.status === 200 ? unitRows(r.data).find(hit) : undefined;
        if (row) return this.remember(row, [key]) as Obj;
      }
    }
    let offset = 0;
    const seenRows = new Set<string>();
    for (let i = 0; i < (this.opts.maxPages ?? 25); i++) {
      const r = await this.get(`/units?${new URLSearchParams({ limit: String(this.opts.page ?? 200), offset: String(offset) })}`);
      const rows = r.status === 200 ? unitRows(r.data) : [];
      if (!rows.some((x) => !seenRows.has(rowKey(x)))) break;
      for (const x of rows) seenRows.add(rowKey(x));
      const row = rows.find(hit);
      if (row) return this.remember(row, [key]) as Obj;
      offset += rows.length;
      const total = (r.data as Obj | null)?.total;
      if (typeof total === "number" && offset >= total) break;
    }
    return null;
  }

  /** Paged list (follows the server's real page size); remembers every row. */
  async listRows(query: Record<string, string> = {}, limit = 200, maxPages = 10): Promise<Obj[]> {
    const out: Obj[] = [];
    const seen = new Set<string>();
    let offset = 0;
    for (let i = 0; i < maxPages; i++) {
      const r = await this.get(`/units?${new URLSearchParams({ ...query, limit: String(limit), offset: String(offset) })}`);
      const rows = r.status === 200 ? unitRows(r.data) : [];
      const fresh = rows.filter((x) => !seen.has(rowKey(x)));
      if (!fresh.length) break; // empty page, or a server that ignores offset and repeats itself
      for (const x of fresh) seen.add(rowKey(x));
      out.push(...fresh);
      offset += rows.length;
      const total = (r.data as Obj | null)?.total;
      if (typeof total === "number" && offset >= total) break;
    }
    for (const row of out) this.remember(row);
    return out;
  }

  /** Best path key (numeric id when known); the given ref when unresolvable. */
  async key(ref: string, hints: string[] = []): Promise<string> {
    const k = ident(ref);
    if (/^\d+$/.test(k)) return k;
    const c = this.cands.get(k);
    if (c?.length) return c[0];
    const row = await this.lookup(k, hints);
    return (row ? UnitResolver.candidatesOf(row)[0] : "") || k;
  }

  /** `method /units/{key}` with resolution, caching and one re-resolve on 404. Never throws on HTTP statuses. */
  async request(method: string, ref: string, body?: Obj, hints: string[] = []): Promise<UnitResponse> {
    const k = ident(ref);
    if (/^\d+$/.test(k)) return this.write(method, `/units/${k}`, body);
    const tried = new Set<string>();
    let last: UnitResponse = { status: 404, ok: false, data: { error: "not_found" }, text: '{"error":"not_found"}' };
    for (let attempt = 0; attempt < 2; attempt++) {
      let cands = this.cands.get(k);
      if (!cands) {
        const row = await this.lookup(k, hints);
        cands = row ? UnitResolver.candidatesOf(row) : [];
        if (!cands.length && attempt === 0) cands = [k];
      }
      for (const c of cands) {
        if (tried.has(c)) continue;
        tried.add(c);
        const r = await this.write(method, `/units/${encodeURIComponent(c)}`, body);
        if (r.status !== 404) {
          if (r.ok && this.cands.get(k)?.[0] !== c) this.cands.set(k, [c, ...cands.filter((x) => x !== c)]);
          return r;
        }
        last = r;
      }
      this.forget(k);
    }
    return last;
  }
}

const shared = new Map<string, UnitResolver>();

/** Process-wide resolver per API base + token (keeps the resolved-key cache across calls). */
export function unitResolver(base: string, token: string, fetchImpl?: typeof fetch): UnitResolver {
  if (fetchImpl) return new UnitResolver(base, token, fetchImpl);
  const id = `${base}|${token}`;
  let r = shared.get(id);
  if (!r) shared.set(id, (r = new UnitResolver(base, token, undefined, { timeoutMs: 20000 })));
  return r;
}

export function resetUnitResolvers(): void {
  shared.clear();
}
