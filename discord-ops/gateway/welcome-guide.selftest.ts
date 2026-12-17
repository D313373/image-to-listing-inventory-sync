/** Run: npx --yes tsx gateway/welcome-guide.selftest.ts */
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { ensureWelcomeGuide, WELCOME_GUIDE_MARKER, welcomeGuideBody } from "./welcome-guide";

const assert = (c: unknown, m: string) => { if (!c) throw new Error(m); };
const calls: string[] = [];
const discord = {
  async postMessage(_c: string, body: Record<string, unknown>) {
    calls.push("post");
    assert(JSON.stringify(body).includes(WELCOME_GUIDE_MARKER), "marker in post");
    return { id: "W1" };
  },
  async editMessage() { calls.push("edit"); },
  async pin() { calls.push("pin"); },
  async listPins() { return []; },
};
const body = welcomeGuideBody("G1");
const embed = (body.embeds as Array<Record<string, unknown>>)[0];
const description = String(embed.description ?? "");
assert(description.length < 3900, "embed description fits Discord");
assert(description.indexOf("**1) Intake") < description.indexOf("**5) Orders"), "workflow ordered intake to shipping");
assert(description.includes("/listing id:<ID>"), "listing command documented");
assert(description.includes("/edit") && description.includes("/modify"), "aliases documented");
assert(JSON.stringify(body.components).includes("Orders + shipping"), "navigation buttons");
const state = join(mkdtempSync(join(tmpdir(), "welcome-guide-")), "state.json");
await ensureWelcomeGuide(discord, "C1", "G1", state, () => {});
assert(calls.join(",") === "post,pin", "posts and pins first guide");
await ensureWelcomeGuide(discord, "C1", "G1", state, () => {});
assert(calls.join(",") === "post,pin,edit", "state reuse edits instead of reposting");
console.log("welcome-guide.selftest: ok");
