import { defineEval } from "@grok/agent-sdk/evals";

export default defineEval({
  tags: ["smoke"],
  description: "Admin stock ask calls stock_summary and does not invent inventory.",
  async test(t) {
    await t.send(
      "Discord admin in #inventory. Slash: /stock category:ram. Summarize live RAM inventory using tools only; pass category to stock_summary."
    );
    t.succeeded();
    t.calledTool("stock_summary");
  },
});
