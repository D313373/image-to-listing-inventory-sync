/** Persistent #welcome orientation guide. */
import { existsSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";

export const WELCOME_GUIDE_MARKER = "s-mart-welcome-guide-v1";

export const WELCOME_GUIDE_DESCRIPTION = `Use the channels in this order. The S-Mart inventory DB is the source of truth; Discord keeps it visible and actionable.

**1) Intake — <#1000000000000000109>**
Post clear photos plus optional notes. For multiple items, separate blocks with \`---\`; photos map to blocks in order, and \`photos:N\` overrides that. Useful overrides: \`price:$45\`, \`qty:2\`, \`condition:used good\`, \`title:"..."\`, \`category:170083\`, \`lot:$100\`.
The bot opens a thread per item. Fix missing or wrong details in that thread with \`field:value\` lines or its buttons; you can also ask questions there, such as why a price was chosen. Reposting the same photos for an active draft/listing is blocked as a duplicate; sold, rejected, or zero-qty units can be restocked normally. \`/intake status\` privately lists everything in flight. Nothing is listed automatically.

**2) Review and publish — <#1000000000000000104>**
Ready drafts appear here. Staff click **Approve for listing** (or 👍) to publish; **Reject** (or ❌) deletes the draft and closes its intake thread. Check any \`Missing:\` line first. After approval, edit from <#1000000000000000104> or <#1000000000000000103>, not the intake thread.

**3) Inventory and listing edits — <#1000000000000000103>**
The stock board stays current with \`ID | Qty | Price | Name\`. \`/stock\` shows the same inventory, optionally by category. Open an item with \`/listing id:<ID>\` — \`/edit\` and \`/modify\` work too. In the new thread: **Checkout** → edit fields → save → **Release** when done. Changes write the DB first, then the live eBay listing.

**4) Controlled changes — <#1000000000000000105>**
Agent-proposed edits and sensitive/public/money changes appear here. 👍 applies; ❌ discards. Do not approve anything you have not reviewed.

**5) Orders and shipping — <#1000000000000000102>**
New eBay sales and unmatched order lines post here. \`SHIP!\` on the inventory board means sold and awaiting shipment. Fulfill or print the label in eBay; sync then refreshes the unit status and removes it from shipping attention. For buyer problems use \`/escalate summary:<what happened> buyer:<handle>\`.

**6) System health — <#1000000000000000101>**
Infrastructure and sync failures post here. \`/status\` gives the current service, inventory, approval, and alert summary.

**Commands:** \`/stock\` · \`/listing id:<ID>\` · \`/edit id:<ID>\` · \`/modify id:<ID>\` · \`/intake status\` · \`/approve\` · \`/status\` · \`/escalate\``;

export interface WelcomeGuideDiscord {
  postMessage(channelId: string, body: Record<string, unknown>): Promise<{ id: string }>;
  editMessage(channelId: string, messageId: string, body: Record<string, unknown>): Promise<void>;
  pin(channelId: string, messageId: string): Promise<void>;
  listPins(channelId: string): Promise<Array<{ id: string; embeds?: Array<{ footer?: { text?: string } }> }>>;
}

function readState(stateFile?: string): string | undefined {
  if (!stateFile || !existsSync(stateFile)) return undefined;
  try {
    const parsed = JSON.parse(readFileSync(stateFile, "utf8")) as { messageId?: unknown };
    return typeof parsed.messageId === "string" && parsed.messageId ? parsed.messageId : undefined;
  } catch {
    return undefined;
  }
}

function writeState(stateFile: string | undefined, messageId: string | undefined): void {
  if (!stateFile) return;
  mkdirSync(dirname(stateFile), { recursive: true });
  const tmp = `${stateFile}.tmp`;
  writeFileSync(tmp, JSON.stringify({ messageId }), "utf8");
  renameSync(tmp, stateFile);
}

export function welcomeGuideBody(guildId: string): Record<string, unknown> {
  const ch = (id: string) => `https://discord.com/channels/${guildId}/${id}`;
  const links = [
    ["Intake", "1000000000000000109"],
    ["Listings", "1000000000000000104"],
    ["Inventory", "1000000000000000103"],
    ["Approvals", "1000000000000000105"],
    ["Orders + shipping", "1000000000000000102"],
    ["System alerts", "1000000000000000101"],
  ];
  return {
    embeds: [
      {
        title: "Welcome to S-Mart ops",
        description: WELCOME_GUIDE_DESCRIPTION,
        color: 0x2b6cb0,
        footer: { text: `${WELCOME_GUIDE_MARKER} · workflow: intake → review → inventory → shipping` },
      },
    ],
    components: [
      { type: 1, components: links.slice(0, 3).map(([label, id]) => ({ type: 2, style: 5, label, url: ch(id) })) },
      { type: 1, components: links.slice(3).map(([label, id]) => ({ type: 2, style: 5, label, url: ch(id) })) },
    ],
    allowed_mentions: { parse: [] },
  };
}

/** Create once, edit on gateway restart/config changes, and pin when permitted. */
export async function ensureWelcomeGuide(
  discord: WelcomeGuideDiscord,
  channelId: string,
  guildId: string,
  stateFile?: string,
  log: (msg: string) => void = (m) => console.error(`[welcome-guide] ${m}`),
): Promise<void> {
  const body = welcomeGuideBody(guildId);
  let messageId = readState(stateFile);
  if (!messageId) {
    try {
      const pins = await discord.listPins(channelId);
      messageId = pins.find((p) =>
        (p.embeds ?? []).some((e) => String(e.footer?.text ?? "").includes(WELCOME_GUIDE_MARKER)),
      )?.id;
    } catch (e) {
      log(`pins lookup failed: ${e instanceof Error ? e.message.slice(0, 100) : e}`);
    }
  }
  if (messageId) {
    try {
      await discord.editMessage(channelId, messageId, body);
      writeState(stateFile, messageId);
      return;
    } catch (e) {
      log(`edit failed; posting fresh guide: ${e instanceof Error ? e.message.slice(0, 120) : e}`);
      writeState(stateFile, undefined);
    }
  }
  const posted = await discord.postMessage(channelId, body);
  writeState(stateFile, posted.id);
  await discord.pin(channelId, posted.id).catch((e) => {
    log(`pin failed (guide remains latest in-channel): ${e instanceof Error ? e.message.slice(0, 100) : e}`);
  });
  log(`posted guide ${posted.id}`);
}
