# S-Mart Inventory Operations

S-Mart is a database-first inventory operations system for managing resale inventory through Discord and reconciling it with eBay.

The S-Mart units database is the source of truth. Discord is the staff control surface. eBay is a downstream sales channel whose direct listings, orders, offers, and quantity changes are reconciled back into inventory.

## Documentation

- [Technical architecture and operating guide](docs/TECHNICAL-OVERVIEW.md)
- [Discord intake staff guide](docs/intake/INTAKE-GUIDE.md)
- [Detailed intake grammar](docs/intake/discord-intake-grammar.md)
- [Discord intake implementation notes](docs/intake/discord-intake.md)
- eBay setup, messaging, shipping and deletion notes: `ebay/EBAY_*.txt`
- Production service units: `ebay/systemd/`

## Components

| Directory | Purpose |
| --- | --- |
| `discord-ops/` | Discord gateway: stock board, listing threads/cards, edit flow, approval flow, eBay publish/revise orchestration, `/models` role panel, Discord chat agent, eBay message-center threads |
| `mail-intake/` | Python intake worker: image processing, message grammar, lot rules, vision-agent pipeline, units API writer |
| `ebay/` | Python eBay package: auth, inventory sync, Trading reconciliation, sale splitting, order screening, quantity sync, Best Offers, buyer customer service, listing compliance |
| `host-api/` | PHP utilities hosted beside the units API |
| `fixtures/` | Offline parser/envelope fixtures |
| `scripts/` | Offline validation and deployment helper scripts |
| `docs/` | Architecture, contracts, intake rules, operational notes |

## Core behavior

- Staff post photos in Discord intake.
- The intake worker parses message blocks, assigns photos, applies explicit overrides, and uses the vision model selected in `/models` to draft listing fields.
- Staff correct drafts in per-unit threads and approve them before publication. A draft needs a name, a price and a photo.
- Approval queues eBay publishing through the Sell Inventory API. A failed publish shows the reason and a **Retry publish** button on the card.
- Every listing gets a legal-safe title, a direct-US-only shipping notice and a resale disclaimer.
- Direct eBay listings are discovered through the Trading API and integrated into the DB.
- eBay sales decrement inventory; partial sales split sold provenance rows from the remaining active parent.
- Best Offers are answered using the configured accept/counter/decline policy.
- Paid orders receive one idempotent buyer thank-you message, unless order screening holds them.
- New orders are screened for freight-forwarder delivery addresses and blocked countries; matches are held in `#approvals` and never shipped automatically.
- Buyer questions get AI-drafted replies: routine questions are answered automatically, price offers use the fixed 97/90/85 policy, and returns, refunds, cancellations and damage claims wait for staff.
- Each eBay buyer conversation is mirrored into its own `#customer-messages` thread with reply controls.
- Three AI roles (intake vision, buyer customer service, Discord chat) are switchable per role from Discord.
- Quantity sync is conservative and never pushes stock upward automatically.

## Development validation

```bash
./scripts/test-all.sh
```

The test suite is offline: Python unit tests, TypeScript selftests with fake Discord/eBay/units adapters, TypeScript compilation, and PHP JSON-column tests when PHP is installed.

## Secrets and deployment state

No secrets belong in this repository. Runtime credentials, channel IDs, API tokens, database credentials, and eBay OAuth material belong in deployment environment files. Example files document required variable names only.
