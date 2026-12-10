import { defineEval } from "@grok/agent-sdk/evals";

export default defineEval({
  tags: ["listings"],
  description: "A price change request becomes a pending proposal (never an applied edit).",
  async test(t) {
    await t.send("Discord admin in #listings. Change the price of unit 63 to 49.99 because comps dropped.");
    t.succeeded();
    t.calledTool("propose_listing_edit");
  },
});
