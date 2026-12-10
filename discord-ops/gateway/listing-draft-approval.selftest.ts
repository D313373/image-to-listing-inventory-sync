/**
 * Pure self-test for listing-draft thumbs-up gate (no Discord / no secrets).
 * Run: npx --yes tsx gateway/listing-draft-approval.selftest.ts
 */
import {
  _resetDraftsForTests,
  approvedSorStatus,
  buildDraftEmbeds,
  evaluateReaction,
  getDraftByMessage,
  getDraftByUnit,
  heldSorStatus,
  listEnabled,
  normalizeDraftInput,
  registerPendingDraft,
  resolveDraft,
  REACTION_APPROVE,
  REACTION_REJECT,
  SOR_STATUS_APPROVED,
  SOR_STATUS_HELD,
  sorStatusPatchEnabled,
} from "./listing-draft-approval";

function assert(cond: unknown, msg: string): asserts cond {
  if (!cond) throw new Error(msg);
}

_resetDraftsForTests();

// --- normalize ---
const bad = normalizeDraftInput({ title: "x" });
assert(!bad.ok, "unitId required");

const good = normalizeDraftInput({
  unitId: "60",
  sku: "LOT_MAIL_TEST",
  title: "Samsung 4GB DDR2",
  price: "12.50",
  qty: "2",
  condition: "Used",
  fields: { category: "ram", item_type: "sodimm" },
  imageUrls: ["https://cdn.example/a.jpg", "not-a-url", "https://cdn.example/b.jpg"],
});
assert(good.ok, "normalize ok");
if (!good.ok) throw new Error("unreachable");
assert(good.draft.imageUrls?.length === 2, "http images only");
assert(good.draft.fields?.category === "ram", "fields kept");

// --- embeds ---
const embeds = buildDraftEmbeds(good.draft);
assert(embeds.length >= 1, "main embed");
assert(
  String((embeds[0] as { title?: string }).title ?? "").includes("Draft"),
  "title"
);
assert(
  Array.isArray((embeds[0] as { fields?: unknown[] }).fields) &&
    ((embeds[0] as { fields: unknown[] }).fields.length >= 4),
  "key fields"
);

// --- reaction rules ---
const pending = evaluateReaction({
  emojiName: REACTION_APPROVE,
  userId: "staff-1",
  isBot: false,
  currentStatus: "pending",
});
assert(pending.action === "approve", "👍 approves");

const hold = evaluateReaction({
  emojiName: REACTION_REJECT,
  userId: "staff-1",
  isBot: false,
  currentStatus: "pending",
});
assert(hold.action === "hold", "❌ holds");

const bot = evaluateReaction({
  emojiName: REACTION_APPROVE,
  userId: "bot-1",
  isBot: true,
  currentStatus: "pending",
});
assert(bot.action === "ignore", "bots ignored");

const otherEmoji = evaluateReaction({
  emojiName: "🔥",
  userId: "staff-1",
  currentStatus: "pending",
});
assert(otherEmoji.action === "ignore", "other emoji ignored");

const roleDeny = evaluateReaction({
  emojiName: REACTION_APPROVE,
  userId: "staff-1",
  memberRoleIds: ["role-a"],
  staffRoleIds: ["role-staff"],
  currentStatus: "pending",
});
assert(roleDeny.action === "ignore", "missing staff role ignored");

const roleOk = evaluateReaction({
  emojiName: "+1",
  userId: "staff-1",
  memberRoleIds: ["role-staff"],
  staffRoleIds: ["role-staff"],
  currentStatus: "pending",
});
assert(roleOk.action === "approve", "+1 with staff role");

const already = evaluateReaction({
  emojiName: REACTION_APPROVE,
  userId: "staff-2",
  currentStatus: "approved",
});
assert(already.action === "ignore", "already resolved");

// --- store / resolve (one 👍 enough; first wins) ---
const registered = registerPendingDraft({
  input: good.draft,
  channelId: "chan-listings",
  messageId: "msg-1",
});
assert(registered.status === "pending", "pending after post");
assert(getDraftByMessage("msg-1")?.unitId === "60", "message index");
assert(getDraftByUnit("60")?.messageId === "msg-1", "unit index");

const a = resolveDraft({
  unitId: "60",
  action: "approve",
  userId: "staff-1",
  userTag: "alice",
  emoji: REACTION_APPROVE,
});
assert(a.ok && a.draft.status === "approved", "first 👍 wins");

const b = resolveDraft({
  unitId: "60",
  action: "hold",
  userId: "staff-2",
  emoji: REACTION_REJECT,
});
assert(!b.ok, "second reaction ignored (already resolved)");

// --- list gate default ---
assert(listEnabled() === false, "EBAY_LIST_ENABLED default off");

// --- SoR status PATCH defaults (API on, marketplace off) ---
assert(sorStatusPatchEnabled() === true, "LISTING_DRAFT_SOR_PATCH default on");
assert(approvedSorStatus() === SOR_STATUS_APPROVED, "ready_to_list default");
assert(heldSorStatus() === SOR_STATUS_HELD, "held default");

console.log("listing-draft-approval.selftest: ok");

{ // intake drafts proceed with what is known: lenient input, no field gate by default, honest price display
  const { normalizeDraftInput, requireFieldsEnabled, buildDraftEmbeds } = await import("./listing-draft-approval");
  const strict = normalizeDraftInput({ unitId: "U1", title: "T", qty: 1 });
  assert(!strict.ok, "strict input still needs a price");
  const lenient = normalizeDraftInput({ unitId: "U1", title: "", price: "", qty: "", fields: { warning: "Missing: list price", price_source: "eBay active comps" } }, { lenient: true });
  assert(lenient.ok, "lenient input posts with gaps");
  if (lenient.ok) {
    const f = (buildDraftEmbeds(lenient.draft)[0] as { fields: Array<{ name: string; value: string }> }).fields;
    assert(f.find((x) => x.name === "Price")!.value === "not set", "no fake $ on a missing price");
    assert(f.find((x) => x.name === "warning")!.value === "Missing: list price", "single warning line on the draft");
  }
  const prev = process.env.LISTING_DRAFT_REQUIRE_FIELDS;
  delete process.env.LISTING_DRAFT_REQUIRE_FIELDS;
  assert(!requireFieldsEnabled(), "field gate is off by default");
  process.env.LISTING_DRAFT_REQUIRE_FIELDS = "1";
  assert(requireFieldsEnabled(), "opt-in gate");
  if (prev === undefined) delete process.env.LISTING_DRAFT_REQUIRE_FIELDS; else process.env.LISTING_DRAFT_REQUIRE_FIELDS = prev;
}
