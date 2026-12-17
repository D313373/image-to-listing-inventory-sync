/**
 * Pure self-test for intake-ui: custom ids, cards, buttons, modals, board, helpers.
 * Run: npx --yes tsx gateway/intake-ui.selftest.ts
 */
import {
  missingLine,
  BOARD_MARKER,
  boardLine,
  buildBoardEmbed,
  buildModal,
  buildProblemMessage,
  buildUnitCard,
  buttonId,
  cardSignature,
  chunkText,
  extractModalText,
  fillThreadLinks,
  formatCounts,
  formatStatusReply,
  isBoardMessage,
  modalId,
  parseInId,
  parsePositions,
  photoChoiceButtons,
  photoId,
  resolveUnitRef,
  threadName,
  unitButtons,
  isLockedState,
  unitKey,
  type IntakeRow,
} from "./intake-ui";

function assert(cond: unknown, msg: string): asserts cond {
  if (!cond) throw new Error(msg);
}
function eq(a: unknown, b: unknown, msg: string): void {
  assert(JSON.stringify(a) === JSON.stringify(b), `${msg}: ${JSON.stringify(a)} !== ${JSON.stringify(b)}`);
}

function row(over: Partial<IntakeRow> = {}): IntakeRow {
  return {
    unit_id: "ITEM_DISC_ABC123_1",
    label: "item-1",
    state: "drafted",
    title: "Crucial 16GB DDR4",
    list_price: "55.00",
    qty_on_hand: 3,
    condition_id: "USED_GOOD",
    category_id: "170083",
    ebay_sku: "SKU1",
    item_type: "ram",
    missing: [],
    problems: [],
    photos: ["https://api.test/u/1.jpg", "https://api.test/u/2.jpg"],
    overrides: ["list_price"],
    thread_id: "111",
    ...over,
  };
}

// custom ids
for (const a of ["rerun", "override", "remove", "split", "merge", "skip", "restore", "retake"] as const) {
  const p = parseInId(buttonId(a, "ITEM_DISC_ABC123_1c2"));
  assert(p?.kind === "button" && p.action === a && p.unitId === "ITEM_DISC_ABC123_1c2", `button ${a}`);
}
for (const a of ["override", "remove", "split", "merge"] as const) {
  const p = parseInId(modalId(a, "LOT_DISC_X_2"));
  assert(p?.kind === "modal" && p.action === a && p.unitId === "LOT_DISC_X_2", `modal ${a}`);
}
for (const m of ["add", "replace", "retake"] as const) {
  const p = parseInId(photoId(m, "ITEM_DISC_A_1", "9988"));
  assert(p?.kind === "photo" && p.mode === m && p.unitId === "ITEM_DISC_A_1" && p.key === "9988", `photo ${m}`);
}
assert(parseInId("le:co:1") === null, "foreign id");
assert(parseInId("in:b:explode:U") === null, "unknown action");
assert(parseInId("in:x:rerun:U") === null, "unknown kind");
assert(buttonId("rerun", "U").length < 100, "custom_id within 100 chars");
assert(buttonId("rerun", "ITEM_DISC_ABCDEF_12c3").length < 100, "real id fits");

// unit card
const card = buildUnitCard(row());
assert(card.content.includes("DRAFTED"), "card content has state");
const emb = card.embeds[0] as { title: string; fields: Array<{ name: string; value: string }>; thumbnail?: { url: string } };
assert(emb.title.includes("drafted"), "embed title");
assert(emb.thumbnail?.url === "https://api.test/u/1.jpg", "thumbnail is first photo");
const names = emb.fields.map((f) => f.name);
for (const n of ["State", "Price", "Qty", "Condition", "Category", "Photos", "Overrides (replace the agent)"]) assert(names.includes(n), `field ${n}`);
assert(!names.includes("Warning") && !names.includes("Missing"), "no warning when nothing is missing");
const photosField = emb.fields.find((f) => f.name === "Photos")!;
assert(photosField.value.includes("[1](") && photosField.value.includes("[2]("), "numbered photo links");

const needy = buildUnitCard(
  row({
    state: "needs_attention",
    missing: ["list_price", "category_id", "package_weight"],
    price_note: "eBay active comps: 3 listings, cheapest $24.50 - $3.00 = $21.50",
    problems: [{ seq: 1, code: "agent_failed", text: "the vision agent could not read this item", detail: "photo 1" }],
  })
);
const nf = (needy.embeds[0] as { fields: Array<{ name: string; value: string }> }).fields;
assert(nf.filter((f) => /warn|missing/i.test(f.name)).length === 1, "exactly ONE warning line");
assert(nf.find((f) => f.name === "Warning")!.value === "Missing: list price, category", `one line, no package data: ${nf.find((f) => f.name === "Warning")!.value}`);
assert(nf.find((f) => f.name === "Price source")!.value.includes("eBay active comps"), "comps noted on the card");
assert(nf.find((f) => f.name === "Problems")!.value.includes("vision agent"), "blocking problems shown");
const counted = buildUnitCard(row({ state: "drafted", qty_on_hand: 2, qty_note: "agent counted 2 x DDR4 SODIMM (both photos show the same 2 sticks)" }));
const cf = (counted.embeds[0] as { fields: Array<{ name: string; value: string }> }).fields;
assert(cf.find((f) => f.name === "Qty")!.value === "2" && cf.find((f) => f.name === "Count")!.value.includes("counted 2"), "qty and how it was counted are on the card");
assert(cardSignature(row({ qty_note: "a" })) !== cardSignature(row({ qty_note: "b" })), "count note change re-renders the card");
assert(missingLine(["package_weight", "package_dimensions"]) === "", "package data is never flagged");

// buttons
const btns = unitButtons(row());
const labels = btns.flatMap((r) => r.components.map((b) => b.label));
for (const l of ["Re-run read", "Override field", "Remove photo", "Split into two items", "Merge items", "Retake photos", "Skip"]) {
  assert(labels.includes(l), `button ${l}`);
}
assert(btns.every((r) => r.components.length <= 5), "<=5 buttons per row");
assert(btns.length <= 5, "<=5 rows");
assert(btns.flatMap((r) => r.components).every((b) => !b.disabled), "enabled when drafted");
const busy = unitButtons(row({ state: "reading" })).flatMap((r) => r.components);
assert(busy.filter((b) => !b.disabled).map((b) => b.label).join() === "Skip", "only Skip works while reading (aborts the pipeline)");
const skipped = unitButtons(row({ state: "skipped" })).flatMap((r) => r.components);
assert(skipped.some((b) => b.label === "Restore" && !b.disabled), "restore offered when skipped");
const listed = unitButtons(row({ state: "listed" })).flatMap((r) => r.components);
assert(listed.length === 0, "listed card has no intake buttons");
const approvedCard = buildUnitCard(row({ unit_id: "80", state: "approved", guild_id: "G", draft_message_id: "D80" }), { listingsChannelId: "LST" });
assert(approvedCard.components.length === 0, "approved card: all intake buttons stripped");
assert(approvedCard.content.startsWith("**APPROVED -> #listings**"), "approved card is marked APPROVED -> #listings");
assert(JSON.stringify(approvedCard.embeds).includes("<#LST>") && JSON.stringify(approvedCard.embeds).includes("channels/G/LST/D80"), "approved card points at the #listings draft");
assert(unitButtons(row({ state: "approved" })).length === 0, "unitButtons strips on approved");
assert(isLockedState("approved") && isLockedState("listed") && !isLockedState("held") && !isLockedState("awaiting_thumbs_up"), "locked states");
assert(cardSignature(row({ state: "approved" })) !== cardSignature(row({ state: "awaiting_thumbs_up" })), "approval re-renders the card");

// problems: Retake, Override field, Skip
const pm = buildProblemMessage(row(), [{ seq: 2, code: "no_item", text: "no item found in the photo", detail: "photo 1" }]);
eq(pm.components[0].components.map((b) => b.label), ["Retake", "Override field", "Skip"], "problem buttons");
assert(pm.content.includes("no item found"), "problem text");
assert(pm.content.toLowerCase().includes("drop new images"), "retake instruction");

// photo choice
eq(photoChoiceButtons("U", "K")[0].components.map((b) => b.label), ["Add to existing", "Replace (by position)", "Retake all"], "photo choice");

// modals
for (const a of ["override", "remove", "split", "merge"] as const) {
  const m = buildModal(a, "U1") as { type: number; data: { custom_id: string; title: string; components: Array<{ components: Array<{ custom_id: string; label: string }> }> } };
  assert(m.type === 9, "modal type");
  assert(m.data.custom_id === modalId(a, "U1"), "modal custom id");
  assert(m.data.title.length <= 45, "modal title <= 45");
  assert(m.data.components[0].components[0].label.length <= 45, "label <= 45");
}
eq(extractModalText({ components: [{ components: [{ custom_id: "v", value: "price:$440" }] }] }), "price:$440", "modal text");

// board
const rows: IntakeRow[] = [
  row({ unit_id: "A", label: "item-1", state: "needs_attention", missing: ["list_price"], thread_id: "t1" }),
  row({ unit_id: "B", label: "item-2", state: "reading", thread_id: "t2", title: "" }),
  row({ unit_id: "C", label: "lot-3", state: "awaiting_thumbs_up", thread_id: "t3" }),
  row({ unit_id: "D", label: "item-4", state: "listed", thread_id: "t4" }),
  row({ unit_id: "E", label: "item-5", state: "skipped", thread_id: "t5" }),
];
const board = buildBoardEmbed(rows) as { description: string; footer: { text: string } };
assert(board.description.includes("needs attention 1"), "counts");
assert(board.description.includes("awaiting thumbs-up 1"), "counts awaiting");
assert(board.description.includes("<#t1>"), "thread link per unit");
assert(board.description.includes("missing: list price"), "missing fields on board");
assert(board.description.includes("reading"), "state shown");
assert(!board.description.includes("`item-5`"), "skipped units collapse into counts");
assert(board.footer.text.includes(BOARD_MARKER), "marker");
assert(isBoardMessage({ embeds: [board as never] }), "recognise board message");
assert(!isBoardMessage({ embeds: [{ footer: { text: "x" } }] }), "other embeds are not the board");
const many = Array.from({ length: 40 }, (_, i) => row({ unit_id: `U${i}`, label: `item-${i}`, thread_id: `t${i}` }));
const big = buildBoardEmbed(many) as { description: string };
assert(big.description.length <= 4000, "board within embed limit");
assert(big.description.includes("and 26 more"), "overflow line");
assert((buildBoardEmbed([]) as { description: string }).description.includes("No units yet"), "empty board");
eq(formatCounts({}), "nothing in flight", "empty counts");
assert(boardLine(rows[0]).includes("`item-1`"), "board line label");
assert(formatStatusReply(rows).length <= 1900, "status reply fits");
assert(formatStatusReply(rows).startsWith("**Intake status**"), "status header");

// helpers
eq(fillThreadLinks("a {{thread:U1}} b {{thread:U9}}", { U1: "777" }), "a <#777> b (thread pending)", "thread links");
eq(parsePositions("2, 3 and 2"), [2, 3], "positions");
eq(parsePositions("none"), [], "no positions");
eq(parsePositions("0 99"), [], "out of range positions");
assert(chunkText("x".repeat(5000)).every((c) => c.length <= 1900), "chunks");
assert(chunkText(Array.from({ length: 300 }, (_, i) => `line ${i}`).join("\n")).every((c) => c.length <= 1900), "line chunks");
eq(chunkText("short"), ["short"], "short stays");
assert(threadName(row()).length <= 95, "thread name <= 95");
assert(threadName(row({ title: "x".repeat(200) })).length <= 95, "long thread name trimmed");
assert(!threadName(row({ title: "a\nb" })).includes("\n"), "no newline in thread name");

const sig1 = cardSignature(row());
assert(sig1 === cardSignature(row()), "stable signature");
assert(sig1 !== cardSignature(row({ list_price: "60.00" })), "price changes signature");
assert(sig1 !== cardSignature(row({ state: "needs_attention" })), "state changes signature");
assert(sig1 !== cardSignature(row({ photos: [] })), "photos change signature");

// resolveUnitRef
const refRows: IntakeRow[] = [
  row({ unit_id: "ITEM_DISC_X_1", label: "item-1", thread_id: "123456789012345678", upload_message_id: "m1" }),
  row({ unit_id: "ITEM_DISC_X_2", label: "item-2", thread_id: "223456789012345678", upload_message_id: "m1" }),
  row({ unit_id: "ITEM_DISC_Y_1", label: "item-1", thread_id: "323456789012345678", upload_message_id: "m2" }),
];
const from = { unit_id: "ITEM_DISC_X_1", upload_message_id: "m1" };
assert(resolveUnitRef("<#223456789012345678>", refRows, from)?.unit_id === "ITEM_DISC_X_2", "thread mention");
assert(resolveUnitRef("223456789012345678", refRows, from)?.unit_id === "ITEM_DISC_X_2", "thread id");
assert(resolveUnitRef("item_disc_y_1", refRows, from)?.unit_id === "ITEM_DISC_Y_1", "unit id case-insensitive");
assert(resolveUnitRef("item-2", refRows, from)?.unit_id === "ITEM_DISC_X_2", "label within same upload");
assert(resolveUnitRef("item-1", refRows, { unit_id: "Z", upload_message_id: "m2" })?.unit_id === "ITEM_DISC_Y_1", "label scoped to upload");
assert(resolveUnitRef("nope", refRows, from) === null, "unknown ref");
assert(resolveUnitRef("", refRows, from) === null, "empty ref");

// numeric refs (live unit_id NULL)
assert(unitKey({ unit_id: null, id: 60 }) === "60", "unitKey falls back to the numeric id");
assert(unitKey({ unit_id: " ", id: "61" }) === "61", "blank unit_id falls back too");
assert(unitKey({ unit_id: "ITEM_A", id: 62 }) === "ITEM_A", "stored unit_id wins");
const numRows: IntakeRow[] = [
  row({ unit_id: "60", id: 60, minted_id: "ITEM_DISC_N_1", label: "item-1", upload_message_id: "m9" }),
  row({ unit_id: "61", id: 61, minted_id: "ITEM_DISC_N_2", label: "item-2", upload_message_id: "m9" }),
];
const nfrom = { unit_id: "60", upload_message_id: "m9" };
assert(resolveUnitRef("61", numRows, nfrom)?.unit_id === "61", "merge target by numeric id");
assert(resolveUnitRef("#61", numRows, nfrom)?.unit_id === "61", "merge target by #id");
assert(resolveUnitRef("item_disc_n_2", numRows, nfrom)?.unit_id === "61", "merge target by minted id");
assert(unitButtons({ unit_id: "60", state: "drafted" })[0].components[0].custom_id === buttonId("rerun", "60"), "buttons keyed by numeric id");

// cursor_agent visibility + live links
const waiting = row({ unit_id: "70", state: "reading", agent: { state: "queued", attempts: 0, stage: "process" } });
assert(JSON.stringify(buildUnitCard(waiting).embeds[0]).includes("Vision agent"), "card shows the agent state");
assert(boardLine(waiting).includes("agent: queued"), "board line shows the agent state");
const retrying = row({ unit_id: "71", state: "reading", agent: { state: "queued", attempts: 2, error: "invalid result: no JSON" } });
assert(boardLine(retrying).includes("waiting to retry (try 2)"), "retry shown on the board");
const failedAgent = row({ unit_id: "72", state: "needs_attention", agent: { state: "failed", attempts: 3, error: "agent run error" }, problems: [{ seq: 1, code: "agent_failed", text: "the vision agent could not read this item", detail: "x" }] });
assert(boardLine(failedAgent).includes("agent: failed after 3 tries"), "failure is visible on the board");
const agentPm = buildProblemMessage(failedAgent, failedAgent.problems);
assert(agentPm.content.startsWith("Vision agent problem") && agentPm.components[0].components[0].custom_id === buttonId("rerun", "72"), "agent failure offers Re-run read first");
assert(buildProblemMessage(row({ unit_id: "73" }), [{ seq: 1, code: "blurry", text: "blurry", detail: "" }]).components[0].components.length === 3, "photo problems keep the 3 buttons");
assert(cardSignature(waiting) !== cardSignature({ ...waiting, agent: { state: "running", attempts: 1 } }), "agent progress re-renders the card");
const live = row({ unit_id: "74", state: "listed", status: "live", ebay_item_id: "110000000001", listing_url: "https://www.ebay.com/itm/110000000001", store_url: "https://store.test/item/74" });
const liveCard = JSON.stringify(buildUnitCard(live));
assert(liveCard.includes("eBay listing") && liveCard.includes("S-Mart store"), "live card links both");
assert(boardLine(live).includes("https://store.test/item/74"), "board links both when live");
assert(!JSON.stringify(buildUnitCard(row({ unit_id: "75", state: "drafted" }))).includes("Vision agent"), "no agent field without an agent");

const approvedRow = row({ unit_id: "76", state: "approved", card_message_id: "900", draft_message_id: "900", guild_id: "1" });
const failedCard = buildUnitCard(approvedRow, { listingsChannelId: "2", publishFailure: "eBay publish failed (400): bad condition" });
assert(failedCard.content.includes("PUBLISH FAILED") && JSON.stringify(failedCard.embeds).includes("bad condition"), "failed publish is explained on the card");
assert(failedCard.components.length === 1 && failedCard.components[0].components[0].custom_id === "ldr:ok:76" && failedCard.components[0].components[0].label === "Retry publish", "failed publish offers Retry publish");
const lockedCard = buildUnitCard(approvedRow, { listingsChannelId: "2" });
assert(lockedCard.components.length === 0 && !JSON.stringify(lockedCard.embeds).includes("draft card"), "approved card has no buttons and no self-link");

console.log("intake-ui.selftest ok");
