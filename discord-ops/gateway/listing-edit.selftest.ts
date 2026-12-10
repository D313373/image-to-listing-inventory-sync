/**
 * Pure self-test for listing-edit: SoR qty, exclusive checkout, Release ACK,
 * Sell gate default-off + SoR-first skip.
 * Run: npx --yes tsx gateway/listing-edit.selftest.ts
 */
import {
  _resetCheckoutsForTests,
  buildModal,
  claimCheckout,
  cidCheckout,
  cidField,
  cidModal,
  cidRelease,
  getCheckout,
  getStaffCheckout,
  parseLeCustomId,
  patchListingField,
  prepareReleaseResponse,
  releaseCheckout,
  sellPatchEnabled,
  snapFromRow,
  stockQtyFromRow,
  type ListingSnapshot,
} from "./listing-edit";

function assert(cond: unknown, msg: string): asserts cond {
  if (!cond) throw new Error(msg);
}

const snap: ListingSnapshot = {
  id: "17",
  sku: "RAMTEST",
  title: "Samsung 4GB",
  price: "1.00",
  priceMinor: 100,
  qty: "2",
  status: "",
  source: "stub",
};

_resetCheckoutsForTests();

assert(parseLeCustomId(cidCheckout("17"))?.kind === "checkout", "co parse");
assert(parseLeCustomId(cidRelease("17"))?.kind === "release", "rel parse");
assert(
  parseLeCustomId(cidField("17", "price"))?.kind === "field",
  "field parse"
);
assert(parseLeCustomId(cidModal("17", "title"))?.kind === "modal", "modal parse");
assert(parseLeCustomId("other:x") === null, "non-le null");

// Exact stock-compatible qty keys
assert(stockQtyFromRow({ qty_on_hand: 1 }) === 1, "qty_on_hand number");
assert(stockQtyFromRow({ quantity: 3 }) === 3, "quantity number");
assert(stockQtyFromRow({ qty: 4 }) === 4, "qty number");
assert(stockQtyFromRow({ qty_on_hand: "1" }) === 1, "qty_on_hand digit string");
assert(stockQtyFromRow({ title: "x" }) === undefined, "no invent");

const fromUnits = snapFromRow(
  {
    id: 17,
    unit_id: "17",
    sku: "RAMTEST",
    title: "Samsung 4GB",
    list_price: "1.00",
    qty_on_hand: 1,
    status: "listed",
    ebay_sku: "RAMTEST",
    ebay_offer_id: "OFFER9",
    ebay_item_id: "110011",
  },
  "units"
);
assert(fromUnits.qty === "1", "qty_on_hand → qty string");
assert(fromUnits.price === "1.00", "list_price → price");
assert(fromUnits.status === "listed", "status from units");
assert(fromUnits.ebaySku === "RAMTEST", "ebay_sku");
assert(fromUnits.ebayOfferId === "OFFER9", "ebay_offer_id");
assert(fromUnits.ebayItemId === "110011", "ebay_item_id");

const fromPublic = snapFromRow({
  id: 17,
  title: "Samsung 4GB",
  price_minor: 100,
  status: "",
});
assert(fromPublic.qty === "", "public catalog blank qty — not 0");
assert(fromPublic.price === "1.00", "price_minor → price");
assert(fromPublic.status === "", "blank status stays blank");

const a = claimCheckout({
  listingId: "17",
  staffId: "staff-a",
  staffTag: "alice",
  channelId: "chan",
  snapshot: snap,
});
assert(a.ok, "alice checkout");

const b = claimCheckout({
  listingId: "17",
  staffId: "staff-b",
  staffTag: "bob",
  channelId: "chan",
  snapshot: snap,
});
assert(!b.ok, "bob blocked on same listing — one staff per listing");

const a2 = claimCheckout({
  listingId: "24",
  staffId: "staff-a",
  staffTag: "alice",
  channelId: "chan",
  snapshot: { ...snap, id: "24" },
});
assert(!a2.ok, "alice blocked on second listing — one checkout per staff");
assert(getCheckout("17")?.staffId === "staff-a", "17 still alice");
assert(getCheckout("24") === undefined, "24 not checked out");

const modal = buildModal("17", "price", snap);
assert(modal.custom_id === cidModal("17", "price"), "modal id");
const input = (
  modal.components as Array<{
    components: Array<{ value?: string; min_length?: number }>;
  }>
)[0].components[0];
assert(input.value === "1.00", "prefilled price");

const qtyModal = buildModal("17", "qty", fromUnits);
const qtyInput = (
  qtyModal.components as Array<{
    components: Array<{ value?: string; min_length?: number }>;
  }>
)[0].components[0];
assert(qtyInput.value === "1", "SoR qty prefills modal with 1 not 0");

const blankQtyModal = buildModal("17", "qty", { ...snap, qty: "" });
const blankQtyInput = (
  blankQtyModal.components as Array<{
    components: Array<{ value?: string; min_length?: number }>;
  }>
)[0].components[0];
assert(blankQtyInput.value === undefined, "blank qty omits value — never 0");
assert(blankQtyInput.min_length === 1, "qty still required");

const statusModal = buildModal("17", "status", fromPublic);
const statusInput = (
  statusModal.components as Array<{
    components: Array<{ value?: string; min_length?: number }>;
  }>
)[0].components[0];
assert(statusInput.min_length === 0, "status min_length 0");

assert(getCheckout("17")?.staffId === "staff-a", "get checkout");
assert(getStaffCheckout("staff-a")?.listingId === "17", "staff map");

const relDeny = releaseCheckout("17", "staff-b");
assert(!relDeny.ok, "only owner releases");

// Release ACK helper — success path type 7
const relAck = prepareReleaseResponse({ listingId: "17", staffId: "staff-a" });
assert(relAck.type === 7, "release success → type 7 UPDATE_MESSAGE");
assert(getCheckout("17") === undefined, "cleared after release");

// Idempotent release on stale UI — still type 7 (never hang / never silent)
const relIdem = prepareReleaseResponse({ listingId: "17", staffId: "staff-a" });
assert(relIdem.type === 7, "stale release still ACKs with type 7");

// Wrong-staff ephemeral after re-claim
const c = claimCheckout({
  listingId: "17",
  staffId: "staff-a",
  channelId: "chan",
  snapshot: snap,
});
assert(c.ok, "reclaim");
const relWrong = prepareReleaseResponse({ listingId: "17", staffId: "staff-b" });
assert(relWrong.type === 4, "wrong staff → ephemeral");
assert(getCheckout("17")?.staffId === "staff-a", "still alice after denied release");
releaseCheckout("17", "staff-a");

async function sellGateTests(): Promise<void> {
  const prevSell = process.env.EBAY_SELL_PATCH_ENABLED;
  const prevTok = process.env.S_MART_API_TOKEN;
  const prevMcp = process.env.S_MART_MCP_TOKEN;
  delete process.env.EBAY_SELL_PATCH_ENABLED;
  delete process.env.S_MART_API_TOKEN;
  delete process.env.S_MART_MCP_TOKEN;
  assert(sellPatchEnabled() === false, "Sell gate default off");

  {
    const patched = await patchListingField({
      snapshot: fromUnits,
      field: "price",
      value: "2.50",
    });
    assert(patched.ok === true, "inventory-stub path still ok");
    assert(patched.inventory.stubbed === true, "no API token → inventory stub");
    assert(patched.sell.enabled === false, "sell disabled");
    assert(patched.sell.stubbed === true, "sell stubbed when gate 0");
    assert(/EBAY_SELL_PATCH_ENABLED=0/i.test(patched.sell.message), "gate0 msg");
    assert(patched.snapshot?.price === "2.50", "local price applied");
  }

  process.env.EBAY_SELL_PATCH_ENABLED = "1";
  assert(sellPatchEnabled() === true, "Sell gate on");
  {
    // Still no S_MART token → inventory stubbed → must NOT call eBay
    const patched = await patchListingField({
      snapshot: fromUnits,
      field: "qty",
      value: "2",
    });
    assert(patched.ok === true, "ui ok with inventory stub");
    assert(patched.sell.enabled === true, "sell enabled flag");
    assert(patched.sell.attempted === false, "no eBay without SoR PATCH");
    assert(
      /units PATCH did not succeed/i.test(patched.sell.message),
      "sor-first"
    );
  }
  {
    const patched = await patchListingField({
      snapshot: fromUnits,
      field: "status",
      value: "listed",
    });
    assert(
      patched.sell.attempted === false,
      "status: no sell without SoR write"
    );
  }

  if (prevSell === undefined) delete process.env.EBAY_SELL_PATCH_ENABLED;
  else process.env.EBAY_SELL_PATCH_ENABLED = prevSell;
  if (prevTok === undefined) delete process.env.S_MART_API_TOKEN;
  else process.env.S_MART_API_TOKEN = prevTok;
  if (prevMcp === undefined) delete process.env.S_MART_MCP_TOKEN;
  else process.env.S_MART_MCP_TOKEN = prevMcp;
}

sellGateTests()
  .then(() => {
    console.log("listing-edit.selftest: ok");
  })
  .catch((err) => {
    console.error(err);
    process.exit(1);
  });
