/** Draft-card buttons, approved-lock and pending_approval status. Run: npx --yes tsx gateway/draft-buttons.selftest.ts */
process.env.S_MART_API_TOKEN = "t";
process.env.DISCORD_STAFF_ROLE_IDS = "STAFF";
delete process.env.LISTING_DRAFT_PENDING_STATUS;
import {
  _resetDraftsForTests,
  buildDraftEmbeds,
  draftComponents,
  draftMessageBody,
  evaluateReaction,
  isApprovedDraft,
  markAwaitingApproval,
  parseDraftButtonId,
  pendingSorStatus,
  registerPendingDraft,
  resolveDraft,
  getDraftByUnit,
  type PendingDraft,
} from "./listing-draft-approval";
import { resetUnitResolvers } from "./unit-resolver";

function assert(c: unknown, m: string): asserts c {
  if (!c) throw new Error(m);
}
const input = { unitId: "60", title: "SK hynix 16GB", price: "20.00", qty: "2", imageUrls: ["https://img.test/60.jpg"] };
const mk = (): PendingDraft => registerPendingDraft({ input, channelId: "LST", messageId: "D1" });

_resetDraftsForTests();
let d = mk();

// buttons per status
const pend = draftComponents(d);
const row0 = (pend[0] as { components: Array<{ label: string; custom_id: string; style: number }> }).components;
assert(row0.length === 2 && row0[0].label === "Approve for listing" && row0[1].label === "Reject", "pending card: Approve for listing + Reject");
assert(parseDraftButtonId(row0[0].custom_id)?.action === "approve" && parseDraftButtonId(row0[1].custom_id)?.action === "hold", "custom ids parse");
assert(parseDraftButtonId(row0[0].custom_id)?.unitId === "60", "unit id carried");
assert(parseDraftButtonId("le:co:1") === null && parseDraftButtonId("in:b:rerun:1") === null && parseDraftButtonId("ldr:zz:1") === null, "other custom ids are not draft buttons");
assert(draftComponents({ status: "approved", unitId: "60" }).length === 0 && draftComponents({ status: "held", unitId: "60" }).length === 0, "resolved card: no buttons");
const retry = draftComponents({ status: "publish_failed", unitId: "60" });
assert((retry[0] as { components: Array<{ label: string }> }).components.map((c) => c.label).join() === "Retry publish", "failed publish: Retry publish only");
assert(JSON.stringify(buildDraftEmbeds(d)).includes("Approve for listing"), "card text names the button");

// button decision == 👍 decision (same staff gate, same statuses)
assert(evaluateReaction({ emojiName: "👍", userId: "u", memberRoleIds: ["OTHER"], currentStatus: "pending" }).action === "ignore", "non-staff refused");
assert(evaluateReaction({ emojiName: "👍", userId: "u", memberRoleIds: ["STAFF"], currentStatus: "pending" }).action === "approve", "staff approve");
assert(evaluateReaction({ emojiName: "❌", userId: "u", memberRoleIds: ["STAFF"], currentStatus: "pending" }).action === "hold", "staff reject");
assert(!isApprovedDraft("60"), "pending is not approved");
const r = resolveDraft({ unitId: "60", action: "approve", userId: "u", emoji: "👍" });
assert(r.ok && isApprovedDraft("60"), "approved locks immediately");
const body = draftMessageBody(getDraftByUnit("60")!, "_Applying approval…_");
assert(body.components.length === 0 && body.content.includes("APPROVED") && body.content.includes("Applying"), "approved message body: no buttons, status line");
assert(!resolveDraft({ unitId: "60", action: "approve", userId: "u2", emoji: "👍" }).ok, "double click cannot approve twice");

// SoR success hands authority to the unit status after the grace window; a failed/absent PATCH keeps the lock
const dd = getDraftByUnit("60")!;
dd.sorPatch = { attempted: true, stubbed: false, enabled: true, httpStatus: 200, message: "ok" };
dd.resolvedAt = Date.now() - 10 * 60_000;
assert(!isApprovedDraft("60"), "after the grace window the unit status is authoritative (status reset re-opens intake)");
dd.sorPatch = { attempted: true, stubbed: false, enabled: true, httpStatus: 500, message: "failed" };
assert(isApprovedDraft("60"), "failed status PATCH: draft decision stays authoritative");
dd.sorPatch = undefined;
assert(isApprovedDraft("60"), "no status PATCH (stubbed): draft decision stays authoritative");

// held is not approved
_resetDraftsForTests();
mk();
resolveDraft({ unitId: "60", action: "hold", userId: "u", emoji: "❌" });
assert(!isApprovedDraft("60"), "held is editable");

// pending_approval status write
assert(pendingSorStatus() === "pending_approval", "default pending status");
const calls: Array<{ method: string; url: string; body?: string }> = [];
let current = "draft";
(globalThis as any).fetch = async (url: string, init: RequestInit = {}) => {
  calls.push({ method: String(init.method), url, body: init.body as string | undefined });
  if (init.method === "PATCH") return new Response("{}", { status: 200 });
  if (url.includes("/units/60")) return new Response(JSON.stringify({ id: 60, unit_id: null, status: current, title: "x" }), { status: 200 });
  return new Response("{}", { status: 404 });
};
resetUnitResolvers();
let m = await markAwaitingApproval("60");
assert(m.ok && !m.skipped, `marks pending_approval: ${m.message}`);
const patch = calls.find((c) => c.method === "PATCH");
assert(patch && JSON.parse(patch.body!).status === "pending_approval", "PATCH status=pending_approval via the resolver");
for (const st of ["ready_to_list", "live", "listed", "sold", "pending_approval"]) {
  current = st;
  calls.length = 0;
  m = await markAwaitingApproval("60");
  assert(m.ok && m.skipped && !calls.some((c) => c.method === "PATCH"), `never regresses status ${st}`);
}
current = "held";
calls.length = 0;
m = await markAwaitingApproval("60");
assert(!m.skipped && calls.some((c) => c.method === "PATCH"), "a re-posted draft re-enters pending_approval from held");
(globalThis as any).fetch = async (_u: string, init: RequestInit = {}) => (init.method === "PATCH" ? new Response("boom", { status: 500 }) : new Response(JSON.stringify({ id: 60, status: "draft" })));
resetUnitResolvers();
m = await markAwaitingApproval("60");
assert(!m.ok && m.message.includes("500"), "PATCH failure is reported, not thrown");
process.env.LISTING_DRAFT_PENDING_STATUS = "off";
assert(pendingSorStatus() === null && (await markAwaitingApproval("60")).skipped, "off switch");
delete process.env.LISTING_DRAFT_PENDING_STATUS;

console.log("draft-buttons.selftest ok");
