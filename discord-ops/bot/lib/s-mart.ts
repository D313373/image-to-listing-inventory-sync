/** Shared result types for admin ops tools. Inventory reads live in gateway/units-query.ts (units API via the shared resolver). */

export type EscalationRecord = {
  source: "mcp" | "kv" | "mock";
  ok: boolean;
  escalationId: string;
  summary: string;
  buyer?: string;
  itemId?: string;
  recordedAt: string;
};
