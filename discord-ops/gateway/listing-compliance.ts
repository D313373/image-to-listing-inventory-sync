/** Deterministic listing-compliance text rules (no agent inference). */

export const RESALE_DISCLAIMER_TEXT =
  "Any manufacturer, brand, or model names mentioned in the title or description are used strictly for identification and compatibility reference. " +
  "This item is an independent resale and is not affiliated with, endorsed by, sponsored by, or sold on behalf of any named manufacturer or brand owner, " +
  "nor does it include manufacturer warranty or support unless explicitly stated.";

export const RESALE_DISCLAIMER_HTML = `<p><strong>Disclaimer:</strong> ${RESALE_DISCLAIMER_TEXT}</p>`;

export const SHIPPING_NOTICE_TEXT =
  "We ship only to direct delivery addresses in the United States. We do not ship to freight forwarders or pac" +
  "kage forwarding/reshipping services, and orders addressed to one will not be shipped.";

export const SHIPPING_NOTICE_HTML = `<p><strong>Shipping:</strong> ${SHIPPING_NOTICE_TEXT}</p>`;

const DEFAULT_BLOCKED_TITLE_PHRASES = ["Pacific Office Automation", "Pacific Office"];

function escapeRegExp(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export function blockedTitlePhrases(env: Record<string, string | undefined> = process.env): string[] {
  const raw = env.LISTING_TITLE_BLOCKED_PHRASES;
  const extra = (raw ?? '').split(/[|,]/).map(x => x.trim()).filter(x => x && !/^poa(?:\b|[-_])/i.test(x));
  return [...new Set([...DEFAULT_BLOCKED_TITLE_PHRASES, ...extra])].sort((a, b) => b.length - a.length);
}

/** Remove configured full company names; item numbers such as POA-CE410X remain intact. */
export function sanitizeListingTitle(title: unknown, env: Record<string, string | undefined> = process.env): string {
  let s = String(title ?? "").replace(/\s+/g, " ").trim();
  for (const phrase of blockedTitlePhrases(env)) {
    const words = phrase.trim().split(/\s+/).map(escapeRegExp).join("\\s+");
    if (words) s = s.replace(new RegExp(`(?<![\\w])${words}(?![\\w])`, "gi"), " ");
  }
  s = s.replace(/\s+/g, " ").trim();
  s = s.replace(/^[\s\-–—|,.;:]+/, "").replace(/[\s\-–—|,.;:]+$/, "");
  return s;
}

export function reviewListingTitle(
  value: unknown,
  identifiers: unknown[] = [],
  env: Record<string, string | undefined> = process.env,
): { title: string; issue?: string } {
  const original = String(value ?? '').replace(/\s+/g, ' ').trim();
  const title = sanitizeListingTitle(original, env);
  const review = (reason: string) => ({ title: original, issue: `Title needs staff review: ${reason}` });
  if (!title || /^\(no title yet\)(?:\s|$)/i.test(title) || !/[\p{L}\p{N}]/u.test(title)) {
    return review('provide a product name or part number.');
  }
  if (title.length > 80) return review('shorten to 80 characters without cutting an identifier.');
  if (original === title) return { title };
  const normalize = (s: string) => s.replace(/\s+/g, ' ').trim().toLowerCase();
  for (const id of identifiers.flat()) {
    if (typeof id !== 'string' || !id.trim()) continue;
    if (normalize(original).includes(normalize(id)) && !normalize(title).includes(normalize(id))) {
      return review('removal would change a manufacturer or part identifier.');
    }
  }
  const codes = original.match(/\bPOA[-_./]?[A-Z0-9][A-Z0-9_.\/-]*/gi) ?? [];
  if (codes.some(code => !title.includes(code))) return review('preserve the complete POA item number.');
  if (/\b(?:for|fits|compatible with|by|from|replacement for)\s+pacific office\b/i.test(original) ||
      /[\p{L}\p{N}][./_-]Pacific Office\b|\bPacific Office(?: Automation)?[./_-][\p{L}\p{N}]/iu.test(original)) {
    return review('the company name may identify compatibility or form part of a code.');
  }
  if (/\bPacific Office\b/i.test(original) && !/\b(?=[A-Z0-9_-]*[A-Z])(?=[A-Z0-9_-]*\d)[A-Z0-9_-]{3,}\b/i.test(title)) {
    return review('confirm product identification after removing the company name.');
  }
  return { title };
}

function visibleText(html: unknown): string {
  return String(html ?? "")
    .replace(/<!--[\s\S]*?-->|<(script|style)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, "")
    .replace(/<[^>]+>/g, " ")
    .replace(/&(?:nbsp|#160|#xA0);/gi, " ")
    .replace(/\s+/g, " ");
}

export function hasResaleDisclaimer(html: unknown): boolean {
  return visibleText(html).includes(`Disclaimer: ${RESALE_DISCLAIMER_TEXT}`);
}

export function hasShippingNotice(html: unknown): boolean {
  return visibleText(html).includes(`Shipping: ${SHIPPING_NOTICE_TEXT}`);
}

/** Appends the shipping notice and resale disclaimer once; the notice sits right above the disclaimer. */
export function ensureResaleDisclaimer(html: unknown): string {
  const s = String(html ?? "").trimEnd();
  const notice = hasShippingNotice(s);
  const disclaimer = hasResaleDisclaimer(s);
  if (notice && disclaimer) return s;
  if (!notice && !disclaimer) {
    const footer = `${SHIPPING_NOTICE_HTML}\n${RESALE_DISCLAIMER_HTML}`;
    return s ? `${s}\n<hr>\n${footer}` : footer;
  }
  if (disclaimer && s.includes(RESALE_DISCLAIMER_HTML)) {
    return s.replace(RESALE_DISCLAIMER_HTML, `${SHIPPING_NOTICE_HTML}\n${RESALE_DISCLAIMER_HTML}`);
  }
  return `${s}\n${notice ? RESALE_DISCLAIMER_HTML : SHIPPING_NOTICE_HTML}`;
}

export function escapeHtml(s: string): string {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}
