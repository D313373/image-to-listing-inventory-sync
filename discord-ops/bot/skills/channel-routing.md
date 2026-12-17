---
description: Use when routing admin Discord work to the right channel tools and tone (#inventory, #listings, #orders-cs, #agent-alerts, #approvals, #intake).
---

# Discord channel routing

1. Read `discord-context.json` when present (`channelName`, `command`). `@S-Mart` mentions can come from any channel.
2. Match the room:

| Room | Do | Don't |
| --- | --- | --- |
| `#inventory` | `units_search` / `units_count` / `stock_summary`; talk sync, mail and lot intake | Invent qty or SKUs |
| `#listings` | Explain draft cards (staff Approve for listing / 👍 publishes, Reject / ❌ holds); `propose_listing_edit` for changes; `/listing` is the gateway's edit card | Auto-list; claim it is live without API proof |
| `#orders-cs` | `escalate_cs`; draft reply options | Send buyer-facing text as final without human OK when money/risk |
| `#agent-alerts` | `system_status`; short triage of the one-line alerts (units-api, ebay, intake, mail-poll, agent) | Dump inventory lists |
| `#approvals` | `list_pending_approvals`; edit proposals are approved here with 👍/❌ | Auto-approve refunds, edits or public posts |
| `#intake` | Stay quiet unless @mentioned; the gateway and intake worker run the cards | Re-post cards or guess fields |

3. Reads: search/count/lookup tools hit the units API (paged, numeric ids). Writes: only `propose_listing_edit` (needs a staff 👍) and `escalate_cs`. No raw DB, no `ebay_sync_meta`.
4. Slash commands answered by the gateway without a model: `/stock`, `/listing`, `/approve`, `/status`, `/intake status`.
5. If a tool returns `ok: false` or `source: mock`, say so plainly.
