/**
 * Gateway-native /stock (zero-inference).
 * Fetches live GET /v1/public/catalog and formats a Discord reply.
 * Never invents inventory; blank status stays blank.
 */

import { asObj, coverageMissing, promoteFromEnvelopes, unitAliases, unitRef } from "./envelope-core";
import { unitResolver } from "./unit-resolver";

export type StockUnit = {
  id: string;
  /** unit_id, else sku, else source_item_id, else id. */
  ref?: string;
  sku?: string;
  title?: string;
  category?: string;
  qty_on_hand?: number;
  status?: string;
  list_price?: string;
  category_id?: string;
  /** Promoted/envelope fields still empty on the units row (needs staff attention). */
  missing?: string[];
};

export type StockSummary = {
  ok: boolean;
  message: string;
  categoryFilter: string;
  availableCategories: string[];
  unitCount: number;
  units: StockUnit[];
};

const CATEGORY_ALIAS_GROUPS: Record<string, string[]> = {
  ram: ["ram", "memory", "sodimm"],
  memory: ["ram", "memory", "sodimm"],
  sodimm: ["ram", "memory", "sodimm"],
  laptop: ["laptop", "laptops"],
  laptops: ["laptop", "laptops"],
};

export function normalizeCategoryFilter(
  input?: string | null
): { key: string; matchSet: Set<string> | null } {
  const raw = String(input ?? "all")
    .trim()
    .toLowerCase();
  if (!raw || raw === "all" || raw === "*" || raw === "any") {
    return { key: "all", matchSet: null };
  }
  const group = CATEGORY_ALIAS_GROUPS[raw];
  if (group) {
    const key =
      raw === "memory" || raw === "sodimm"
        ? "ram"
        : raw === "laptop"
          ? "laptops"
          : raw;
    return { key, matchSet: new Set(group) };
  }
  return { key: raw, matchSet: new Set([raw]) };
}

/** eBay category id -> short name (same env the intake/sync use). */
function categoryNameForId(id: string | undefined): string | undefined {
  if (!id) return undefined;
  const map: Record<string, string> = {
    [process.env.EBAY_CATEGORY_LAPTOP || "177"]: "laptop",
    [process.env.EBAY_CATEGORY_RAM || "170083"]: "ram",
    [process.env.EBAY_CATEGORY_SSD || "175128"]: "ssd",
  };
  return map[id];
}

function apiToken(): string | undefined {
  const t = process.env.S_MART_API_TOKEN || process.env.S_MART_MCP_TOKEN;
  return t && t.length > 0 ? t : undefined;
}

/** Authenticated, paged GET /units through the shared resolver (qty_on_hand, category_id, envelopes). Never throws. */
async function fetchUnitsRows(): Promise<Record<string, unknown>[]> {
  const token = apiToken();
  if (!token) return [];
  try {
    return await unitResolver(apiBase(), token).listRows();
  } catch {
    return [];
  }
}

/** Units row -> StockUnit (promoted columns first, eBay envelopes as fallback). */
export function mapUnitRow(row: Record<string, unknown>): StockUnit {
  const env = promoteFromEnvelopes(
    asObj(row.ebay_inventory_item),
    asObj(row.ebay_offer),
    asObj(row.ebay_offer_listing)
  );
  const base = mapCatalogItem(row);
  const categoryId =
    row.category_id != null && String(row.category_id).trim() !== ""
      ? String(row.category_id)
      : env.category_id != null
        ? String(env.category_id)
        : undefined;
  const qty =
    base.qty_on_hand ??
    (typeof env.qty_on_hand === "number" ? env.qty_on_hand : undefined);
  const lp = row.list_price ?? env.list_price;
  return {
    ...base,
    title: base.title ?? (env.title != null ? String(env.title) : undefined),
    category:
      base.category ??
      categoryNameForId(categoryId) ??
      (row.item_type != null ? String(row.item_type) : undefined),
    category_id: categoryId,
    qty_on_hand: qty,
    list_price: lp != null && String(lp).trim() !== "" ? String(lp) : undefined,
    missing: coverageMissing(row),
  };
}

function unitKeys(u: Record<string, unknown>): string[] {
  return unitAliases(u);
}

/** Catalog rows stay authoritative for what is public; units fill qty/category/gaps. */
export function mergeCatalogWithUnits(
  catalog: StockUnit[],
  unitRows: Record<string, unknown>[]
): StockUnit[] {
  const byKey = new Map<string, Record<string, unknown>>();
  for (const r of unitRows) for (const k of unitKeys(r)) byKey.set(k, r);
  const seen = new Set<Record<string, unknown>>();
  const out = catalog.map((c) => {
    const row =
      byKey.get(c.id) ??
      (c.sku ? byKey.get(c.sku) : undefined) ??
      (c.ref ? byKey.get(c.ref) : undefined);
    if (!row) return c;
    seen.add(row);
    const u = mapUnitRow(row);
    return {
      ...u,
      ...Object.fromEntries(Object.entries(c).filter(([, v]) => v !== undefined && v !== "")),
      qty_on_hand: c.qty_on_hand ?? u.qty_on_hand,
      category: c.category ?? u.category,
      ref: u.ref ?? c.ref,
      category_id: u.category_id,
      list_price: u.list_price,
      missing: u.missing,
    } as StockUnit;
  });
  for (const r of unitRows) if (!seen.has(r)) out.push(mapUnitRow(r));
  return out;
}

function mapCatalogItem(row: unknown): StockUnit {
  const u = row as Record<string, unknown>;
  const statusRaw = u.status;
  const status = statusRaw == null ? undefined : String(statusRaw);
  const qty =
    typeof u.qty_on_hand === "number"
      ? u.qty_on_hand
      : typeof u.quantity === "number"
        ? u.quantity
        : typeof u.qty === "number"
          ? u.qty
          : undefined;
  return {
    id: String(u.id ?? u.unit_id ?? u.sku ?? u.source_item_id ?? "unknown"),
    ref: unitRef(u) || undefined,
    sku: u.sku != null ? String(u.sku) : undefined,
    title: u.title != null ? String(u.title) : undefined,
    category: u.category != null ? String(u.category) : undefined,
    qty_on_hand: qty,
    status,
  };
}

function distinctCategories(units: StockUnit[]): string[] {
  const set = new Set<string>();
  for (const u of units) {
    if (u.category != null && String(u.category).trim() !== "") {
      set.add(String(u.category));
    }
  }
  return [...set].sort((a, b) => a.localeCompare(b));
}

function apiBase(): string {
  return (
    process.env.S_MART_API_BASE?.replace(/\/$/, "") ||
    "https://api.example.com/v1"
  );
}

const SOLD_NEEDS_SHIPPING_STATUSES = new Set([
  "sold_unshipped",
  "awaiting_shipment",
  "to_ship",
  "paid",
  "unshipped",
]);

const UNSHIPPED_FULFILLMENT = new Set([
  "unshipped",
  "awaiting_shipment",
  "not_started",
  "pending",
  "in_progress",
]);

const HIDDEN_STOCK_STATUSES = new Set([
  "draft",
  "pending_approval",
  "held",
  "rejected",
  "skipped",
  "archived",
  "inactive",
  "deleted",
  "retired",
  "returned",
]);

function statusIs(status: string, prefix: string): boolean {
  return status === prefix || status.startsWith(`${prefix}:`);
}

export function needsShipping(u: StockUnit & { fulfillment_status?: string; shipping_status?: string; needs_shipping?: boolean }): boolean {
  const st = String(u.status ?? "").trim().toLowerCase();
  if (SOLD_NEEDS_SHIPPING_STATUSES.has(st)) return true;
  if (statusIs(st, "sold")) {
    if (u.needs_shipping === true) return true;
    const embedded = st.includes(":") ? st.split(":").slice(1).join(":") : "";
    const ff = String(u.fulfillment_status ?? u.shipping_status ?? embedded).trim().toLowerCase();
    if (ff && UNSHIPPED_FULFILLMENT.has(ff)) return true;
  }
  return false;
}

export function isStockVisible(u: StockUnit & { fulfillment_status?: string; shipping_status?: string; needs_shipping?: boolean }): boolean {
  const st = String(u.status ?? "").trim().toLowerCase();
  if (statusIs(st, "sold")) return needsShipping(u);
  if ([...HIDDEN_STOCK_STATUSES].some((prefix) => statusIs(st, prefix))) return false;
  // Quantity-zero rows are not browsable stock. Unknown qty stays visible so staff notice the data gap.
  if (typeof u.qty_on_hand === "number" && u.qty_on_hand <= 0) return false;
  return true;
}

export const STOCK_PAGE_SIZE = 15;

function pad(val: string, width: number): string {
  const s = val.replace(/\s+/g, " ").trim();
  if (s.length > width) return `${s.slice(0, Math.max(1, width - 1))}…`;
  return s.padEnd(width, " ");
}

export function buildStockRowComponents(
  units: StockUnit[],
  cat: string,
  curPage = 0,
  pageSize = STOCK_PAGE_SIZE,
  idPrefix = "inv",
): Array<{ type: 1; components: Array<Record<string, unknown>> }> {
  const totalPages = Math.max(1, Math.ceil(units.length / pageSize));
  if (totalPages <= 1) return [];
  const encCat = encodeURIComponent(cat);
  return [
    {
      type: 1,
      components: [
        {
          type: 2,
          style: 2,
          label: "◀ Prev",
          custom_id: `${idPrefix}:page:${encCat}:${Math.max(0, curPage - 1)}`,
          disabled: curPage === 0,
        },
        {
          type: 2,
          style: 2,
          label: `Page ${curPage + 1}/${totalPages}`,
          custom_id: `${idPrefix}:noop:${encCat}:${curPage}`,
          disabled: true,
        },
        {
          type: 2,
          style: 2,
          label: "Next ▶",
          custom_id: `${idPrefix}:page:${encCat}:${Math.min(totalPages - 1, curPage + 1)}`,
          disabled: curPage >= totalPages - 1,
        },
      ],
    },
  ];
}


export async function fetchStockSummary(
  category?: string | null
): Promise<StockSummary> {
  const { key: categoryFilter, matchSet } = normalizeCategoryFilter(category);
  try {
    const [catalogRes, unitRows] = await Promise.all([
      fetch(`${apiBase()}/public/catalog`, { headers: { Accept: "application/json" } }),
      fetchUnitsRows(),
    ]);
    if (!catalogRes.ok && unitRows.length === 0) {
      return {
        ok: false,
        message: `GET /public/catalog failed (${catalogRes.status}). Do not invent inventory.`,
        categoryFilter,
        availableCategories: [],
        unitCount: 0,
        units: [],
      };
    }

    let raw: unknown[] = [];
    if (catalogRes.ok) {
      const payload = (await catalogRes.json()) as
        | unknown[]
        | { items?: unknown[]; units?: unknown[]; data?: unknown[] };
      raw = Array.isArray(payload)
        ? payload
        : payload.items ?? payload.units ?? payload.data ?? [];
    }

    const mergedUnits = unitRows.length
      ? mergeCatalogWithUnits(raw.map(mapCatalogItem), unitRows)
      : raw.map(mapCatalogItem);
    const allUnits = mergedUnits.filter((u) => isStockVisible(u));
    const availableCategories = distinctCategories(allUnits);
    const filtered = matchSet
      ? allUnits.filter((u) =>
          matchSet.has(String(u.category ?? "").trim().toLowerCase())
        )
      : allUnits;

    const filterLabel =
      categoryFilter === "all" ? "all categories" : `category=${categoryFilter}`;

    return {
      ok: true,
      message:
        filtered.length === 0
          ? `No catalog rows for ${filterLabel}. Available: ${
              availableCategories.length
                ? availableCategories.join(", ")
                : "(none)"
            }.`
          : `Live catalog (${filterLabel}): ${filtered.length} item(s).`,
      categoryFilter,
      availableCategories,
      unitCount: filtered.length,
      units: filtered.slice(0, 100),
    };
  } catch (err) {
    return {
      ok: false,
      message: `Catalog unreachable: ${
        err instanceof Error ? err.message : String(err)
      }. Do not invent inventory.`,
      categoryFilter,
      availableCategories: [],
      unitCount: 0,
      units: [],
    };
  }
}

function priceText(u: StockUnit): string {
  const raw = String(u.list_price ?? "").trim();
  if (!raw) return "—";
  return raw.startsWith("$") ? raw : `$${raw}`;
}

export function formatStockDiscordMessage(
  summary: StockSummary,
  page = 0,
  pageSize = STOCK_PAGE_SIZE,
  maxChars = 1900,
): string {
  const lines: string[] = [];
  const totalPages = Math.max(1, Math.ceil(summary.units.length / pageSize));
  const curPage = Math.max(0, Math.min(page, totalPages - 1));
  const pageUnits = summary.units.slice(curPage * pageSize, (curPage + 1) * pageSize);
  const pageSuffix = summary.units.length ? ` · page ${curPage + 1}/${totalPages}` : "";
  lines.push(`**Stock** — ${summary.message}${pageSuffix}`);

  if (pageUnits.length > 0) {
    lines.push("```ansi");
    lines.push(`\u001b[1;37;40m${pad("ID", 5)} | ${pad("Qty", 3)} | ${pad("Price", 7)} | ${pad("Name", 22)}\u001b[0m`);
    for (let idx = 0; idx < pageUnits.length; idx++) {
      const u = pageUnits[idx];
      const id = String(u.id);
      const prefix = needsShipping(u) ? "SHIP! " : "";
      const title = `${prefix}${u.title || u.sku || u.id}`;
      const qty = u.qty_on_hand == null ? "?" : String(u.qty_on_hand);
      const bg = idx % 2 === 0 ? "40" : "44";
      const fg = needsShipping(u) ? "33" : "37";
      const rowText = `${pad(id, 5)} | ${pad(qty, 3)} | ${pad(priceText(u), 7)} | ${pad(title, 22)}`;
      lines.push(`\u001b[0;${fg};${bg}m${rowText}\u001b[0m`);
    }
    lines.push("```");
    lines.push("_Use `/listing`, `/edit`, or `/modify` with `id:<ID>` to view/check out._");
  } else if (summary.availableCategories.length > 0) {
    lines.push(`Available categories: ${summary.availableCategories.join(", ")}`);
  }

  const text = lines.join("\n");
  return text.length > maxChars ? `${text.slice(0, maxChars)}\n…(truncated)` : text;
}

export function parseStockCategoryOption(
  body: Record<string, unknown>
): string {
  const data = body.data as
    | { options?: Array<{ name: string; value: unknown }> }
    | undefined;
  const opts = Object.fromEntries(
    (data?.options ?? []).map((o) => [o.name, o.value])
  );
  if (opts.category != null && String(opts.category).trim() !== "") {
    return String(opts.category).trim();
  }
  return "all";
}
