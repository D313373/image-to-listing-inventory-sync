/**
 * Listing change proposals: the agent (or any loopback worker) asks for an edit, staff approve it with a 👍.
 *
 * `POST /v1/listing-edit` (loopback + Bearer) with `{ unit, changes: {title|price|qty|status|description|condition|category|specifics|package: value}, reason?, requestedBy? }`
 * posts a before/after card to #approvals and seeds 👍/❌. One qualifying staff 👍 applies every change through the same
 * code path as the `/listing` modal (`patchListingField`: units HTTP API first, never the raw DB, never `ebay_sync_meta`;
 * the matching eBay Sell revise follows only when EBAY_SELL_PATCH_ENABLED=1). ❌ discards. Bots never count.
 *
 * Status changes to the published states (`live`, `listed`) are refused: only the draft 👍 publish flow may do that.
 */

import { EDITABLE_FIELDS, type EditableField, type ListingSnapshot, type PatchResult } from "./listing-edit";

export type ProposalStatus = "pending" | "applying" | "applied" | "partial" | "failed" | "rejected";

export type Proposal = {
  id: string;
  unit: string;
  title: string;
  changes: Array<{ field: EditableField; value: string; before: string }>;
  reason: string;
  requestedBy: string;
  channelId: string;
  messageId?: string;
  status: ProposalStatus;
  createdAt: number;
  resolvedAt?: number;
  resolvedBy?: string;
  results: string[];
};

export type ProposalDeps = {
  fetchSnapshot: (ref: string) => Promise<{ ok: true; snapshot: ListingSnapshot } | { ok: false; error: string }>;
  patchField: (args: { snapshot: ListingSnapshot; field: EditableField; value: string }) => Promise<PatchResult>;
  post: (channelId: string, content: string) => Promise<{ ok: boolean; messageId?: string; error?: string }>;
  react: (channelId: string, messageId: string) => Promise<void>;
  edit: (channelId: string, messageId: string, content: string) => Promise<void>;
  isStaff: (roles: string[]) => boolean;
  now?: () => number;
  publishedStatuses?: string[];
};

const store = new Map<string, Proposal>();
const byMessage = new Map<string, string>();
let seq = 0;
let statePath = "";
let persistFs: { write: (path: string, data: string) => void; read: (path: string) => string | undefined } | undefined;

export function listProposals(): Proposal[] {
  return [...store.values()];
}

export function getProposalByMessage(messageId: string): Proposal | undefined {
  const id = byMessage.get(messageId);
  return id ? store.get(id) : undefined;
}

export function _resetProposalsForTests(): void {
  store.clear();
  byMessage.clear();
  seq = 0;
  statePath = "";
}

export function initProposalPersistence(path: string, fs: NonNullable<typeof persistFs>): number {
  statePath = path;
  persistFs = fs;
  try {
    const raw = fs.read(path);
    if (!raw) return 0;
    const cutoff = Date.now() - 7 * 86_400_000;
    let n = 0;
    for (const p of (JSON.parse(raw) as { proposals?: Proposal[] }).proposals ?? []) {
      if (!p?.id || (p.resolvedAt ?? p.createdAt) < cutoff) continue;
      store.set(p.id, p);
      if (p.messageId) byMessage.set(p.messageId, p.id);
      seq = Math.max(seq, Number(/(\d+)$/.exec(p.id)?.[1] ?? 0));
      n++;
    }
    return n;
  } catch {
    return 0;
  }
}

function persist(): void {
  if (!statePath || !persistFs) return;
  try {
    persistFs.write(statePath, JSON.stringify({ proposals: [...store.values()] }));
  } catch {
    /* best effort; a restart then forgets pending proposals */
  }
}

const FIELD_SET = new Set<string>(EDITABLE_FIELDS);

export type ProposalInput = { unit: string; changes: Array<{ field: EditableField; value: string }>; reason: string; requestedBy: string };

/** Validate the request body; no API calls. */
export function parseProposalBody(body: Record<string, unknown>, published: string[] = ["live", "listed"]): { ok: true; input: ProposalInput } | { ok: false; error: string } {
  const unit = String(body.unit ?? body.unitId ?? body.id ?? "").trim();
  if (!unit) return { ok: false, error: "unit required (unit_id, sku, eBay item id, or numeric id)" };
  const raw = (body.changes && typeof body.changes === "object" && !Array.isArray(body.changes) ? body.changes : {}) as Record<string, unknown>;
  const changes: ProposalInput["changes"] = [];
  for (const [k, v] of Object.entries(raw)) {
    const field = k === "quantity" ? "qty" : k === "list_price" ? "price" : k;
    if (!FIELD_SET.has(field)) return { ok: false, error: `field "${k}" is not editable (allowed: ${EDITABLE_FIELDS.join(", ")})` };
    const value = typeof v === "object" && v !== null ? Object.entries(v as Record<string, unknown>).map(([n, x]) => `${n}: ${Array.isArray(x) ? x.join(", ") : String(x)}`).join("\n") : String(v ?? "").trim();
    if (!value) return { ok: false, error: `${field}: value required` };
    if (field === "status" && published.includes(value.toLowerCase())) {
      return { ok: false, error: `status "${value}" is set only by the listing draft 👍 publish flow, not by an edit` };
    }
    changes.push({ field: field as EditableField, value });
  }
  if (!changes.length) return { ok: false, error: "changes required (at least one field)" };
  return { ok: true, input: { unit, changes, reason: String(body.reason ?? "").slice(0, 200), requestedBy: String(body.requestedBy ?? body.requested_by ?? "").slice(0, 60) } };
}

const FIELD_LABEL: Record<string, string> = { title: "Title", price: "Price", qty: "Qty", status: "Status", description: "Description", condition: "Condition", category: "Category", specifics: "Specifics", package: "Package" };

const clip = (s: string, n = 90): string => (s.replace(/\s+/g, " ").length > n ? `${s.replace(/\s+/g, " ").slice(0, n - 1)}…` : s.replace(/\s+/g, " "));

export function beforeOf(snap: ListingSnapshot, field: EditableField): string {
  switch (field) {
    case "title": return snap.title ?? "";
    case "price": return snap.price ? `$${snap.price}` : "";
    case "qty": return snap.qty ?? "";
    case "status": return snap.status ?? "";
    case "description": return snap.description ?? "";
    case "condition": return snap.conditionId ?? "";
    case "category": return snap.categoryId ?? snap.category ?? "";
    case "specifics": return Object.entries(snap.specifics ?? {}).map(([k, v]) => `${k}: ${v.join(", ")}`).join("; ");
    case "package": return snap.packageText ?? "";
  }
}

export function formatProposal(p: Proposal): string {
  const head = p.status === "pending" ? "**Listing change proposed**" : `**Listing change ${p.status}**`;
  const lines = [`${head} - ${clip(p.title, 70)} (\`${p.unit}\`)`];
  for (const c of p.changes) lines.push(`- ${FIELD_LABEL[c.field]}: ${clip(c.before || "(empty)", 50)} -> **${clip(c.value, 60)}**`);
  if (p.reason) lines.push(`Why: ${clip(p.reason, 120)}`);
  if (p.requestedBy) lines.push(`Requested by: ${p.requestedBy}`);
  if (p.status === "pending") lines.push("React 👍 to apply (units API first; eBay revise follows when EBAY_SELL_PATCH_ENABLED=1) or ❌ to discard.");
  else if (p.resolvedBy) lines.push(`Resolved by <@${p.resolvedBy}>`);
  for (const r of p.results) lines.push(r);
  return lines.join("\n").slice(0, 1900);
}

export async function createProposal(input: ProposalInput, channelId: string, deps: ProposalDeps): Promise<{ ok: true; proposal: Proposal } | { ok: false; error: string; status: number }> {
  if (!channelId) return { ok: false, error: "no #approvals / #listings channel configured", status: 500 };
  const snap = await deps.fetchSnapshot(input.unit);
  if (!snap.ok) return { ok: false, error: snap.error, status: /No unit matching|required/i.test(snap.error) ? 404 : 502 };
  const p: Proposal = {
    id: `edit-${++seq}`,
    unit: snap.snapshot.ref || snap.snapshot.unitId || snap.snapshot.sku || snap.snapshot.id,
    title: snap.snapshot.title || input.unit,
    changes: input.changes.map((c) => ({ ...c, before: beforeOf(snap.snapshot, c.field) })),
    reason: input.reason,
    requestedBy: input.requestedBy,
    channelId,
    status: "pending",
    createdAt: (deps.now ?? Date.now)(),
    results: [],
  };
  const posted = await deps.post(channelId, formatProposal(p));
  if (!posted.ok || !posted.messageId) return { ok: false, error: `Discord post failed: ${posted.error ?? "unknown"}`, status: 502 };
  p.messageId = posted.messageId;
  store.set(p.id, p);
  byMessage.set(p.messageId, p.id);
  persist();
  await deps.react(channelId, p.messageId).catch(() => undefined);
  return { ok: true, proposal: p };
}

const UP = new Set(["👍", "+1", "thumbsup"]);

/** A reaction on a proposal card. Returns the resolved proposal, or null when it is not ours / not actionable. */
export async function handleProposalReaction(
  r: { messageId: string; emoji?: string | null; userId: string; isBot?: boolean; roles?: string[] },
  deps: ProposalDeps
): Promise<Proposal | null> {
  const p = getProposalByMessage(r.messageId);
  if (!p || p.status !== "pending" || r.isBot || !r.userId) return null;
  if (!deps.isStaff(r.roles ?? [])) return null;
  const emoji = String(r.emoji ?? "");
  const approve = UP.has(emoji);
  if (!approve && emoji !== "❌") return null;
  p.resolvedAt = (deps.now ?? Date.now)();
  p.resolvedBy = r.userId;
  if (!approve) {
    p.status = "rejected";
  } else {
    p.status = "applying";
    const fresh = await deps.fetchSnapshot(p.unit);
    if (!fresh.ok) {
      p.status = "failed";
      p.results.push(`Not applied: ${fresh.error}`);
    } else {
      let snap = fresh.snapshot;
      let ok = 0;
      for (const c of p.changes) {
        const res = await deps.patchField({ snapshot: snap, field: c.field, value: c.value });
        if (res.ok) {
          ok++;
          if (res.snapshot) snap = res.snapshot;
          p.results.push(`${FIELD_LABEL[c.field]}: applied${res.sell.attempted ? " (eBay revise attempted)" : ""}`);
        } else {
          p.results.push(`${FIELD_LABEL[c.field]}: FAILED ${res.inventory.message.slice(0, 120)}`);
        }
      }
      p.status = ok === p.changes.length ? "applied" : ok === 0 ? "failed" : "partial";
    }
  }
  persist();
  if (p.messageId) await deps.edit(p.channelId, p.messageId, formatProposal(p)).catch(() => undefined);
  return p;
}
