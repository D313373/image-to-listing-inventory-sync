import { prompt } from "@grok/agent-sdk";
import { defineTool } from "@grok/agent-sdk/tools";
import * as z from "zod/v4";
import { fetchStockSummary } from "../../gateway/stock-slash";

export default defineTool({
  description: prompt`
    Return a live inventory / stock summary from S-Mart public catalog.
    Call this for /stock or #inventory questions.
    Pass category when the admin filters (slash /stock category:… or natural language).
    Supported filters: all (default), ram (aliases: memory, sodimm), laptops (aliases: laptop).
    Unknown category strings match catalog category literally.
    Never invent SKUs, quantities, or titles — only report what the tool returns.
    Blank status fields are OK; leave them blank.
  `,
  inputSchema: z.object({
    category: z
      .string()
      .optional()
      .describe(
        'Category filter: "all" (default), "ram", "laptops", or any catalog category. Aliases: memory/sodimm→ram, laptop→laptops.'
      ),
    note: z
      .string()
      .optional()
      .describe("Optional admin note to include in the reply context."),
  }),
  effect: "read",
  async execute({ category, note }) {
    const summary = await fetchStockSummary(category);
    return {
      source: "api" as const,
      ...summary,
      note: note ?? null,
    };
  },
});
