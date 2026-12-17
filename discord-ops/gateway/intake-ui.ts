/**
 * Discord #intake UI builders (pure; no network).
 *
 * Unit card (embed + buttons) in each unit thread, problem posts, the pinned
 * status board embed, `/intake status`, custom_id codec. State and unit data
 * come from the intake worker, which derives them from the units HTTP API.
 */

export type IntakeState =
  | "received"
  | "cropping"
  | "reading"
  | "drafted"
  | "awaiting_thumbs_up"
  | "needs_attention"
  | "approved"
  | "listed"
  | "held"
  | "skipped";

export type IntakeProblem = {
  seq: number;
  code: string;
  text: string;
  detail?: string;
  photo?: number | null;
};

export type IntakeRow = {
  /** Stable key for every worker call: the stored unit_id, else the numeric id (live rows have unit_id NULL). */
  unit_id: string;
  /** unit_id the intake minted on POST; the API may not store it. */
  minted_id?: string | null;
  id?: number | string | null;
  label?: string | null;
  state: IntakeState | string;
  state_at?: string | null;
  title?: string;
  list_price?: string | number | null;
  qty_on_hand?: number | string | null;
  condition_id?: string | null;
  ebay_sku?: string | null;
  category_id?: string | null;
  item_type?: string | null;
  is_lot?: boolean;
  status?: string | null;
  /** Only the fields worth flagging (title, list_price, category_id, item_specifics); never package data. Non-blocking. */
  missing: string[];
  /** Where the suggested list price came from (eBay comps), when intake set it. */
  price_note?: string | null;
  /** How the vision agent counted identical units (drives qty_on_hand), and other distinct parts it saw but did not draft. */
  qty_note?: string | null;
  /** Blocking problems only (no photo, unreadable photo, failed agent, pipeline error). */
  problems: IntakeProblem[];
  problem_seq?: number;
  problem_ack_seq?: number;
  photos: string[];
  overrides: string[];
  thread_id?: string | null;
  card_message_id?: string | null;
  draft_message_id?: string | null;
  channel_id?: string | null;
  upload_message_id?: string | null;
  guild_id?: string | null;
  author_id?: string | null;
  parent_unit?: string | null;
  crop_parent?: string | null;
  split_from?: string | null;
  merged_into?: string | null;
  ebay_item_id?: string | null;
  listing_url?: string | null;
  store_url?: string | null;
  agent?: IntakeAgent | null;
  /** Gateway-local: set when syncing this unit with the worker keeps failing (shown on the card). */
  sync_error?: string | null;
};

/** Progress of the Cursor cloud agent that reads this unit's photos (cursor_agent provider). */
export type IntakeAgent = {
  state?: string;
  attempts?: number;
  error?: string;
  stage?: string;
  next_at?: number;
  url?: string;
};

export function agentSummary(a: IntakeAgent | null | undefined): string {
  if (!a || !a.state) return "";
  const tries = a.attempts && a.attempts > 1 ? ` (try ${a.attempts})` : "";
  if (a.state === "queued") return a.attempts ? `waiting to retry${tries}${a.error ? `: ${a.error.slice(0, 80)}` : ""}` : "queued";
  if (a.state === "running") return `reading photos${tries}`;
  if (a.state === "failed") return `failed after ${a.attempts ?? "?"} tries${a.error ? `: ${a.error.slice(0, 100)}` : ""}`;
  return a.state === "done" ? "done" : a.state;
}

export function listingLinks(row: Pick<IntakeRow, "listing_url" | "store_url" | "ebay_item_id">): string[] {
  const out: string[] = [];
  const ebay = row.listing_url || (row.ebay_item_id ? `https://www.ebay.com/itm/${row.ebay_item_id}` : "");
  if (ebay) out.push(`[eBay listing](${ebay})`);
  if (row.store_url) out.push(`[S-Mart store](${row.store_url})`);
  return out;
}

/** Key for a unit from any worker/API shape: unit_id when present, otherwise the numeric id. */
export function unitKey(r: { unit_id?: string | number | null; id?: string | number | null }): string {
  const u = r.unit_id == null ? "" : String(r.unit_id).trim();
  if (u) return u;
  return r.id == null ? "" : String(r.id).trim();
}

export const STATE_LABEL: Record<string, string> = {
  received: "received",
  cropping: "cropping",
  reading: "reading",
  drafted: "drafted",
  awaiting_thumbs_up: "awaiting thumbs-up",
  needs_attention: "needs attention",
  approved: "approved -> #listings",
  listed: "listed",
  held: "held",
  skipped: "skipped",
};

export const ACTIVE_STATES = new Set(["received", "cropping", "reading"]);
/** Past staff approval or rejection: intake can no longer change the item (edit live items from #inventory). */
export const LOCKED_STATES = new Set(["approved", "listed", "rejected"]);
export const isLockedState = (state: unknown): boolean => LOCKED_STATES.has(String(state));
export const LOCKED_REPLY =
  "Already approved/rejected: edit live stock from #inventory (or `/listing id:<id>`), not from #intake.";

export const TERMINAL_STATES = new Set(["listed", "skipped", "held", "approved", "rejected"]);

const STATE_COLOR: Record<string, number> = {
  received: 0x6b7280,
  cropping: 0x2f6fed,
  reading: 0x2f6fed,
  drafted: 0x0e7490,
  awaiting_thumbs_up: 0xb7791f,
  needs_attention: 0xb00020,
  approved: 0x1a7f37,
  listed: 0x1a7f37,
  held: 0x6b7280,
  skipped: 0x6b7280,
  rejected: 0xb00020,
};

export function stateLabel(state: string): string {
  return STATE_LABEL[state] ?? state;
}

// ---- custom ids ------------------------------------------------------------------

export type ButtonAction =
  | "rerun"
  | "override"
  | "remove"
  | "split"
  | "merge"
  | "skip"
  | "restore"
  | "retake"
  | "approve"
  | "reject";

export type ModalAction = "override" | "remove" | "split" | "merge";
export type PhotoMode = "add" | "replace" | "retake";

export type ParsedInId =
  | { kind: "button"; action: ButtonAction; unitId: string }
  | { kind: "photo"; mode: PhotoMode; unitId: string; key: string }
  | { kind: "modal"; action: ModalAction; unitId: string };

const BUTTON_ACTIONS: ButtonAction[] = [
  "rerun",
  "override",
  "remove",
  "split",
  "merge",
  "skip",
  "restore",
  "retake",
  "approve",
  "reject",
];
const MODAL_ACTIONS: ModalAction[] = ["override", "remove", "split", "merge"];
const PHOTO_MODES: PhotoMode[] = ["add", "replace", "retake"];

export function buttonId(action: ButtonAction, unitId: string): string {
  return `in:b:${action}:${unitId}`;
}
export function photoId(mode: PhotoMode, unitId: string, key: string): string {
  return `in:ph:${mode}:${unitId}:${key}`;
}
export function modalId(action: ModalAction, unitId: string): string {
  return `in:m:${action}:${unitId}`;
}

export function parseInId(id: string): ParsedInId | null {
  if (!id.startsWith("in:")) return null;
  const p = id.split(":");
  if (p[1] === "b" && p.length >= 4) {
    const action = p[2] as ButtonAction;
    if (!BUTTON_ACTIONS.includes(action)) return null;
    return { kind: "button", action, unitId: p.slice(3).join(":") };
  }
  if (p[1] === "m" && p.length >= 4) {
    const action = p[2] as ModalAction;
    if (!MODAL_ACTIONS.includes(action)) return null;
    return { kind: "modal", action, unitId: p.slice(3).join(":") };
  }
  if (p[1] === "ph" && p.length >= 5) {
    const mode = p[2] as PhotoMode;
    if (!PHOTO_MODES.includes(mode)) return null;
    const key = p[p.length - 1];
    return { kind: "photo", mode, unitId: p.slice(3, -1).join(":"), key };
  }
  return null;
}

// ---- components ----------------------------------------------------------------------

type Button = {
  type: 2;
  style: number;
  label: string;
  custom_id: string;
  disabled?: boolean;
};

function btn(label: string, id: string, style = 2, disabled = false): Button {
  return { type: 2, style, label, custom_id: id, ...(disabled ? { disabled } : {}) };
}

export function unitButtons(row: Pick<IntakeRow, "unit_id" | "state">): Array<{
  type: 1;
  components: Button[];
}> {
  const id = row.unit_id;
  if (isLockedState(row.state)) return [];
  const locked = ACTIVE_STATES.has(String(row.state));
  const skipped = row.state === "skipped";
  const dis = locked || skipped;
  return [
    {
      type: 1,
      components: [
        btn("Re-run read", buttonId("rerun", id), 1, dis),
        btn("Override field", buttonId("override", id), 2, dis),
        btn("Remove photo", buttonId("remove", id), 2, dis),
        btn("Split into two items", buttonId("split", id), 2, dis),
        btn("Merge items", buttonId("merge", id), 2, dis),
      ],
    },
    {
      type: 1,
      components: [
        btn("Approve for listing", buttonId("approve", id), 3, dis),
        btn("Reject", buttonId("reject", id), 4, dis),
        btn("Retake photos", buttonId("retake", id), 2, dis),
        skipped
          ? btn("Restore", buttonId("restore", id), 3)
          : btn("Skip", buttonId("skip", id), 4),
      ],
    },
  ];
}

export function problemButtons(unitId: string, opts: { rerun?: boolean } = {}): Array<{ type: 1; components: Button[] }> {
  return [
    {
      type: 1,
      components: [
        ...(opts.rerun ? [btn("Re-run read", buttonId("rerun", unitId), 3)] : []),
        btn("Retake", buttonId("retake", unitId), 1),
        btn("Override field", buttonId("override", unitId), 2),
        btn("Skip", buttonId("skip", unitId), 4),
      ],
    },
  ];
}

export function photoChoiceButtons(unitId: string, key: string): Array<{ type: 1; components: Button[] }> {
  return [
    {
      type: 1,
      components: [
        btn("Add to existing", photoId("add", unitId, key), 1),
        btn("Replace (by position)", photoId("replace", unitId, key), 2),
        btn("Retake all", photoId("retake", unitId, key), 4),
      ],
    },
  ];
}

const MODAL_SPEC: Record<
  ModalAction,
  { title: string; label: string; placeholder: string; paragraph: boolean }
> = {
  override: {
    title: "Override field(s)",
    label: "field:value (one per line)",
    placeholder: "price:$440\nqty:3\ncondition:USED_GOOD",
    paragraph: true,
  },
  remove: {
    title: "Remove photo",
    label: "Photo number(s) shown on the card",
    placeholder: "2 or 2,3",
    paragraph: false,
  },
  split: {
    title: "Split into two items",
    label: "Photo number(s) for the NEW item",
    placeholder: "3,4",
    paragraph: false,
  },
  merge: {
    title: "Merge items",
    label: "Item to fold into this one",
    placeholder: "unit id, item-2, or its thread link",
    paragraph: false,
  },
};

export function buildModal(action: ModalAction, unitId: string): Record<string, unknown> {
  const s = MODAL_SPEC[action];
  return {
    type: 9,
    data: {
      custom_id: modalId(action, unitId),
      title: s.title.slice(0, 45),
      components: [
        {
          type: 1,
          components: [
            {
              type: 4,
              custom_id: "v",
              label: s.label.slice(0, 45),
              style: s.paragraph ? 2 : 1,
              required: true,
              placeholder: s.placeholder.slice(0, 100),
              max_length: s.paragraph ? 1000 : 120,
            },
          ],
        },
      ],
    },
  };
}

export function extractModalText(data: Record<string, unknown>): string {
  const rows = (data.components as Array<{ components?: Array<{ value?: string }> }> | undefined) ?? [];
  for (const r of rows) for (const c of r.components ?? []) if (typeof c.value === "string") return c.value;
  return "";
}

// ---- card / problem / board ----------------------------------------------------------

export function shortLabel(row: Pick<IntakeRow, "unit_id" | "label">): string {
  return (row.label || row.unit_id).slice(0, 40);
}

export function threadName(row: Pick<IntakeRow, "unit_id" | "label" | "title">): string {
  const base = row.title ? `${shortLabel(row)} ${row.title}` : shortLabel(row);
  return base.replace(/[\r\n]+/g, " ").slice(0, 95);
}

function money(v: unknown): string {
  if (v == null || v === "") return "—";
  const n = Number(v);
  return Number.isFinite(n) ? `$${n.toFixed(2)}` : String(v);
}

export type UnitCard = {
  content: string;
  embeds: Array<Record<string, unknown>>;
  components: ReturnType<typeof unitButtons>;
};

export type CardOptions = { listingsChannelId?: string; publishFailure?: string };

/** Same custom_id as the draft gate's Retry publish button (listing-draft-approval DRAFT_BTN_PREFIX). */
const retryPublishId = (unitId: string) => `ldr:ok:${unitId}`.slice(0, 100);

export function buildUnitCard(row: IntakeRow, opts: CardOptions = {}): UnitCard {
  const state = String(row.state);
  const fields: Array<{ name: string; value: string; inline: boolean }> = [
    { name: "State", value: `**${stateLabel(state)}**`, inline: true },
    { name: "Price", value: money(row.list_price), inline: true },
    { name: "Qty", value: String(row.qty_on_hand ?? "—"), inline: true },
    { name: "Condition", value: row.condition_id || "—", inline: true },
    { name: "Category", value: row.category_id || "—", inline: true },
    { name: "Type", value: row.is_lot ? "lot" : row.item_type || "—", inline: true },
  ];
  if (row.ebay_sku) fields.push({ name: "SKU", value: `\`${row.ebay_sku}\``, inline: true });
  fields.push({
    name: "Photos",
    value: row.photos.length
      ? row.photos
          .slice(0, 8)
          .map((u, i) => `[${i + 1}](${u})`)
          .join(" · ")
      : "none",
    inline: false,
  });
  const agent = agentSummary(row.agent);
  if (agent && state !== "listed") {
    fields.push({ name: "Vision agent", value: (row.agent?.url ? `[${agent}](${row.agent.url})` : agent).slice(0, 1000), inline: false });
  }
  const links = listingLinks(row);
  if (links.length && (state === "listed" || row.status === "live")) {
    fields.push({ name: "Live", value: links.join(" · "), inline: false });
  }
  const warning = missingLine(row.missing);
  if (warning && state !== "listed") fields.push({ name: "Warning", value: warning.slice(0, 1000), inline: false });
  if (row.price_note) fields.push({ name: "Price source", value: row.price_note.slice(0, 500), inline: false });
  if (row.qty_note && state !== "listed") fields.push({ name: "Count", value: row.qty_note.slice(0, 500), inline: false });
  if (row.overrides.length) {
    fields.push({
      name: "Overrides (replace the agent)",
      value: row.overrides.join(", ").slice(0, 1000),
      inline: false,
    });
  }
  if (row.sync_error) {
    fields.push({ name: "Sync error", value: row.sync_error.slice(0, 500), inline: false });
  }
  if (row.problems.length) {
    fields.push({
      name: "Problems",
      value: row.problems
        .map((p) => `• ${p.text}${p.detail ? ` (${p.detail})` : ""}`)
        .join("\n")
        .slice(0, 1000),
      inline: false,
    });
  }
  const approved = state === "approved";
  const failed = approved && opts.publishFailure ? opts.publishFailure : "";
  const draftLink =
    row.guild_id && opts.listingsChannelId && row.draft_message_id && row.draft_message_id !== row.card_message_id
      ? ` ([draft card](https://discord.com/channels/${row.guild_id}/${opts.listingsChannelId}/${row.draft_message_id}))`
      : "";
  const embed: Record<string, unknown> = {
    title: `${shortLabel(row)} · ${stateLabel(state)}`.slice(0, 256),
    description: [
      row.title ? `**${row.title.slice(0, 200)}**` : "_no title yet_",
      `\`${row.unit_id}\``,
      ...(failed
        ? [`**eBay publish failed:** ${failed.slice(0, 600)}`, "Fix the problem (reply `field: value` here if needed), then press **Retry publish**."]
        : approved
        ? [`Locked here. Edit it in ${opts.listingsChannelId ? `<#${opts.listingsChannelId}>` : "#listings"}${draftLink}.`]
        : []),
    ].join("\n"),
    color: STATE_COLOR[state] ?? 0x6b7280,
    fields,
    footer: { text: "S-Mart intake · units API SoR · reply field:value or send photos here" },
  };
  if (row.photos[0]) embed.thumbnail = { url: row.photos[0] };
  return {
    content: failed
      ? `**PUBLISH FAILED** · \`${row.unit_id}\` · press **Retry publish**`
      : approved ? `**APPROVED -> #listings** · \`${row.unit_id}\`` : `**${stateLabel(state).toUpperCase()}** · \`${row.unit_id}\``,
    embeds: [embed],
    components: failed
      ? [{ type: 1 as const, components: [{ type: 2 as const, style: 1 as const, label: "Retry publish", custom_id: retryPublishId(row.unit_id) }] }]
      : unitButtons(row),
  };
}

/** The ONE warning line for non-blocking gaps, e.g. "Missing: list price, category" (empty string when nothing is worth flagging). */
export function missingLine(missing: string[] | undefined): string {
  const names = (missing ?? []).filter((m) => !/^package_/.test(m)).map((m) => m.replace(/_id$/, "").replace(/_/g, " "));
  return names.length ? `Missing: ${names.join(", ")}` : "";
}

export function buildProblemMessage(
  row: Pick<IntakeRow, "unit_id" | "label">,
  problems: IntakeProblem[]
): { content: string; components: ReturnType<typeof problemButtons> } {
  const lines = problems.map(
    (p) => `• **${p.text}**${p.detail ? `: ${p.detail}` : ""}`
  );
  const agentFailed = problems.some((p) => p.code === "agent_failed");
  return {
    content: [
      agentFailed ? `Vision agent problem on ${shortLabel(row)}:` : `Photo problem on ${shortLabel(row)}:`,
      ...lines,
      agentFailed
        ? "**Re-run read**: try the agent again · **Override field**: set values yourself · **Retake**: drop new images here · **Skip**: drop this item."
        : "**Retake**: drop new images into this thread · **Override field**: set values yourself · **Skip**: drop this item.",
    ].join("\n"),
    components: problemButtons(row.unit_id, { rerun: agentFailed }),
  };
}

export type BoardOptions = { maxLines?: number; now?: string };

export function boardCounts(rows: IntakeRow[]): Record<string, number> {
  const c: Record<string, number> = {};
  for (const r of rows) c[String(r.state)] = (c[String(r.state)] ?? 0) + 1;
  return c;
}

export function formatCounts(counts: Record<string, number>): string {
  const order = [
    "received",
    "cropping",
    "reading",
    "drafted",
    "awaiting_thumbs_up",
    "needs_attention",
    "approved",
    "listed",
    "held",
    "skipped",
  ];
  const parts = order.filter((s) => counts[s]).map((s) => `${stateLabel(s)} ${counts[s]}`);
  return parts.length ? parts.join(" · ") : "nothing in flight";
}

export function boardLine(row: IntakeRow): string {
  const bits = [`\`${shortLabel(row)}\``, `**${stateLabel(String(row.state))}**`];
  if (row.title) bits.push(row.title.slice(0, 48));
  if (row.missing.length && row.state !== "listed") bits.push(missingLine(row.missing).toLowerCase());
  if (row.problems.length) bits.push(row.problems.map((p) => p.code).join("/"));
  const ag = agentSummary(row.agent);
  if (ag && ["queued", "running", "failed"].includes(String(row.agent?.state))) bits.push(`agent: ${ag}`.slice(0, 90));
  if (row.state === "listed") {
    const links = listingLinks(row);
    if (links.length) bits.push(links.join(" "));
  }
  if (row.thread_id) bits.push(`<#${row.thread_id}>`);
  return bits.join(" · ").slice(0, 300);
}

export function buildBoardEmbed(rows: IntakeRow[], opts: BoardOptions = {}): Record<string, unknown> {
  const max = opts.maxLines ?? 14;
  const counts = boardCounts(rows);
  const shown = rows.filter((r) => r.state !== "skipped");
  const lines = shown.slice(0, max).map(boardLine);
  const more = shown.length - lines.length;
  if (more > 0) lines.push(`…and ${more} more — use \`/intake status\``);
  const worst =
    counts.needs_attention ? "needs_attention" : Object.keys(counts).find((s) => ACTIVE_STATES.has(s)) ?? "drafted";
  return {
    title: "S-Mart intake board",
    description: [formatCounts(counts), "", ...(lines.length ? lines : ["_No units yet. Upload photos in this channel._"])].join("\n").slice(0, 4000),
    color: STATE_COLOR[worst] ?? 0x2f6fed,
    footer: { text: `${BOARD_MARKER} · units API SoR · updates automatically` },
    ...(opts.now ? { timestamp: opts.now } : {}),
  };
}

export const BOARD_MARKER = "s-mart-intake-board";

export function isBoardMessage(msg: { embeds?: Array<{ footer?: { text?: string } }> }): boolean {
  return (msg.embeds ?? []).some((e) => (e.footer?.text ?? "").includes(BOARD_MARKER));
}

export function formatStatusReply(rows: IntakeRow[], max = 20): string {
  const counts = boardCounts(rows);
  const lines = rows.filter((r) => r.state !== "skipped").slice(0, max).map(boardLine);
  const more = rows.length - lines.length;
  return [
    `**Intake status** — ${formatCounts(counts)}`,
    ...lines,
    ...(more > 0 ? [`…and ${more} more`] : []),
  ]
    .join("\n")
    .slice(0, 1900);
}

export function fillThreadLinks(text: string, links: Record<string, string>): string {
  return text.replace(/\{\{thread:([^}]+)\}\}/g, (_m, id: string) => (links[id] ? `<#${links[id]}>` : "(thread pending)"));
}

export function chunkText(text: string, max = 1900): string[] {
  if (text.length <= max) return [text];
  const out: string[] = [];
  let cur = "";
  const flush = () => {
    if (cur) out.push(cur);
    cur = "";
  };
  for (const raw of text.split("\n")) {
    const pieces: string[] = [];
    for (let i = 0; i < raw.length || i === 0; i += max) pieces.push(raw.slice(i, i + max));
    for (const line of pieces) {
      if (cur && cur.length + 1 + line.length > max) flush();
      cur = cur ? `${cur}\n${line}` : line;
    }
  }
  flush();
  return out;
}

/** Everything that changes what a unit card shows (edit the card only when this changes). */
export function cardSignature(row: IntakeRow): string {
  return JSON.stringify([
    row.state,
    row.draft_message_id ?? null,
    row.title,
    row.list_price,
    row.qty_on_hand,
    row.condition_id,
    row.category_id,
    row.ebay_sku,
    row.missing,
    row.price_note ?? null,
    row.qty_note ?? null,
    row.overrides,
    row.problems.map((p) => p.seq),
    row.photos,
    row.is_lot,
    row.agent ? [row.agent.state, row.agent.attempts, row.agent.error] : null,
    row.listing_url,
    row.store_url,
    row.sync_error ?? null,
  ]);
}

/** "2", "2,3", "2 3" -> [2,3]. */
export function parsePositions(text: string): number[] {
  return [...new Set((text.match(/\d+/g) ?? []).map(Number).filter((n) => n >= 1 && n <= 50))];
}

/** Resolve a merge target: unit id, label ("item-2"), or a thread mention / id. */
export function resolveUnitRef(
  input: string,
  rows: IntakeRow[],
  from: Pick<IntakeRow, "unit_id" | "upload_message_id">
): IntakeRow | null {
  const raw = input.trim();
  if (!raw) return null;
  const mention = /<#([A-Za-z0-9]+)>/.exec(raw)?.[1] ?? (/^\d{15,}$/.test(raw) ? raw : undefined);
  if (mention) return rows.find((r) => r.thread_id === mention) ?? null;
  const low = raw.toLowerCase().replace(/^#/, "");
  const byId = rows.find(
    (r) =>
      r.unit_id.toLowerCase() === low ||
      (r.id != null && String(r.id) === low) ||
      (r.minted_id ? r.minted_id.toLowerCase() === low : false)
  );
  if (byId) return byId;
  const sameUpload = rows.filter((r) => r.upload_message_id && r.upload_message_id === from.upload_message_id);
  return sameUpload.find((r) => (r.label ?? "").toLowerCase() === low) ?? null;
}
