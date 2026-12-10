/** Listing change proposals: validation, card, staff 👍/❌, partial failure, persistence. Run: npx tsx gateway/edit-proposals.selftest.ts */
import { _resetProposalsForTests, createProposal, handleProposalReaction, initProposalPersistence, listProposals, parseProposalBody, type ProposalDeps } from "./edit-proposals";
import type { ListingSnapshot, PatchResult } from "./listing-edit";

const assert = (c: unknown, m: string) => {
  if (!c) throw new Error(m);
};

const snap = { id: "63", unitId: "ITEM_A_1", ref: "ITEM_A_1", title: "Corsair 16GB", price: "39.99", qty: "2", status: "draft" } as unknown as ListingSnapshot;
const patchOk = (): PatchResult => ({ ok: true, inventory: { attempted: true, stubbed: false, status: 200, message: "ok" }, sell: { attempted: false, stubbed: true, enabled: false, message: "gated" } });

function deps(over: Partial<ProposalDeps> = {}) {
  const log = { posts: [] as string[], edits: [] as string[], patches: [] as string[], reacts: 0 };
  const d: ProposalDeps = {
    fetchSnapshot: async (ref) => (ref === "nope" ? { ok: false, error: "No unit matching `nope`." } : { ok: true, snapshot: snap }),
    patchField: async ({ field, value }) => (log.patches.push(`${field}=${value}`), patchOk()),
    post: async (_c, content) => (log.posts.push(content), { ok: true, messageId: `m${log.posts.length}` }),
    react: async () => void log.reacts++,
    edit: async (_c, _m, content) => void log.edits.push(content),
    isStaff: (roles) => roles.includes("staff"),
    now: () => 5,
    ...over,
  };
  return { d, log };
}

async function main() {
  // validation
  assert(!parseProposalBody({ unit: "63", changes: { colour: "red" } }).ok, "unknown field refused");
  assert(!parseProposalBody({ unit: "63", changes: { status: "live" } }).ok, "status live refused");
  assert(!parseProposalBody({ unit: "63", changes: { status: "Listed" } }).ok, "status listed refused (case-insensitive)");
  assert(!parseProposalBody({ unit: "63", changes: {} }).ok && !parseProposalBody({ changes: { qty: 1 } }).ok, "empty changes / no unit refused");
  const ok = parseProposalBody({ unit: "63", changes: { quantity: 3, list_price: "44.5", status: "held", specifics: { Brand: ["Corsair"] } }, reason: "restock", requestedBy: "alice" });
  assert(ok.ok && ok.input.changes.map((c) => c.field).join() === "qty,price,status,specifics" && ok.input.changes[3].value === "Brand: Corsair", "aliases + specifics text");

  // create -> card, seeds reaction, nothing applied yet
  _resetProposalsForTests();
  const a = deps();
  const made = await createProposal((ok as { ok: true; input: Parameters<typeof createProposal>[0] }).input, "chan", a.d);
  assert(made.ok && a.log.posts.length === 1 && a.log.reacts === 1 && a.log.patches.length === 0, "card posted, 👍/❌ seeded, nothing applied");
  assert(/Qty: 2 -> \*\*3\*\*/.test(a.log.posts[0]) && /Price: \$39.99 -> \*\*44.5\*\*/.test(a.log.posts[0]), `before/after: ${a.log.posts[0]}`);
  const missing = await createProposal({ unit: "nope", changes: [{ field: "qty", value: "1" }], reason: "", requestedBy: "" }, "chan", a.d);
  assert(!missing.ok && missing.status === 404, "unknown unit is a 404, no card");

  const react = (over: Partial<Parameters<typeof handleProposalReaction>[0]> = {}) => ({ messageId: "m1", emoji: "👍", userId: "u1", roles: ["staff"], ...over });
  assert((await handleProposalReaction(react({ isBot: true }), a.d)) === null, "bot ignored");
  assert((await handleProposalReaction(react({ roles: [] }), a.d)) === null, "non-staff ignored");
  assert((await handleProposalReaction(react({ emoji: "😀" }), a.d)) === null, "other emoji ignored");
  assert((await handleProposalReaction(react({ messageId: "other" }), a.d)) === null, "unknown message ignored");
  assert(a.log.patches.length === 0, "nothing applied by ignored reactions");

  const [first, second] = await Promise.all([handleProposalReaction(react(), a.d), handleProposalReaction(react({ userId: "u2" }), a.d)]);
  assert(!!first && second === null, "two quick 👍 apply once");
  assert(a.log.patches.join("|") === "qty=3|price=44.5|status=held|specifics=Brand: Corsair", `applied in order: ${a.log.patches}`);
  assert(first!.status === "applied" && /applied/.test(a.log.edits[0]), "card edited to applied");
  assert((await handleProposalReaction(react(), a.d)) === null, "a resolved proposal is final");

  // reject
  const b = deps();
  await createProposal({ unit: "63", changes: [{ field: "qty", value: "9" }], reason: "", requestedBy: "" }, "chan", b.d);
  const rej = await handleProposalReaction(react({ emoji: "❌" }), b.d);
  assert(rej?.status === "rejected" && b.log.patches.length === 0, "❌ discards without writing");

  // partial / failed
  const c = deps({
    patchField: async ({ field }) => (field === "price" ? { ...patchOk(), ok: false, inventory: { attempted: true, stubbed: false, status: 500, message: "HTTP 500" } } : patchOk()),
  });
  await createProposal({ unit: "63", changes: [{ field: "qty", value: "3" }, { field: "price", value: "10" }], reason: "", requestedBy: "" }, "chan", c.d);
  const part = await handleProposalReaction(react(), c.d);
  assert(part?.status === "partial" && part.results.some((r) => /FAILED/.test(r)), "partial reported with the failing field");
  const e = deps({ fetchSnapshot: async () => ({ ok: false, error: "units API down" }) });
  e.d.fetchSnapshot = (async (ref: string) => (e.log.posts.length ? { ok: false, error: "units API down" } : { ok: true, snapshot: snap })) as never;
  await createProposal({ unit: "63", changes: [{ field: "qty", value: "3" }], reason: "", requestedBy: "" }, "chan", e.d);
  const failed = await handleProposalReaction(react(), e.d);
  assert(failed?.status === "failed" && /Not applied/.test(failed.results[0]), "re-read failure means nothing applied");

  // persistence round-trip
  const files = new Map<string, string>();
  const fs = { write: (p: string, d: string) => void files.set(p, d), read: (p: string) => files.get(p) };
  _resetProposalsForTests();
  initProposalPersistence("/s/edits.json", fs);
  const p = deps({ now: () => Date.now() });
  await createProposal({ unit: "63", changes: [{ field: "qty", value: "7" }], reason: "r", requestedBy: "bob" }, "chan", p.d);
  assert(files.has("/s/edits.json"), "state written");
  _resetProposalsForTests();
  assert(initProposalPersistence("/s/edits.json", fs) === 1 && listProposals()[0].messageId === "m1", "restored after restart");
  const after = await handleProposalReaction(react(), p.d);
  assert(after?.status === "applied", "a restored proposal can still be approved");

  console.log("ok edit-proposals (validation, staff gate, apply once, reject, partial, persistence)");
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
