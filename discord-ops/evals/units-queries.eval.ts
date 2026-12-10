import { defineEval } from "@grok/agent-sdk/evals";

export default defineEval({
  tags: ["inventory"],
  description: "Availability and count questions use the units tools instead of guessing.",
  async test(t) {
    await t.send("Discord admin in #inventory. Do we have any RAM in stock right now? Use tools only.");
    t.succeeded();
    t.calledTool("units_search");
    await t.send("How many units do we have by status?");
    t.calledTool("units_count");
  },
});
