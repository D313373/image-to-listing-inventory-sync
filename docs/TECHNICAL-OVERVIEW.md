# S-Mart Inventory Operations System: technical architecture and operating guide

S-Mart is an inventory operations system built around one rule: **the S-Mart units database is the source of truth**. Discord is the staff control surface. eBay is a sales channel. The codebase exists to keep those three views consistent without allowing either Discord or eBay to silently overwrite inventory history.

This document explains the system end to end: photo intake, vision-assisted drafting, human approval, eBay publishing, stock browsing, listing edits, direct eBay listing reconciliation, sale detection, partial-quantity splitting, customer communication, scheduled reconciliation, and failure isolation.

## 1. High-level architecture

```text
+-------------+        photos/commands         +----------------------+
|   Discord   | -----------------------------> | Discord ops gateway  |
| staff users | <----------------------------- | TypeScript service   |
+-------------+        cards/boards/commands   +----------+-----------+
                                                           |
                                                           | worker HTTP
                                                           v
+----------------+                              +----------------------+
| S-Mart    | <------ units REST API ----- | intake worker        |
| inventory DB   |                              | Python service       |
| (source of     |                              +----------+-----------+
|  truth)        |                                         |
+-------+--------+                                         | vision + grammar
        ^                                                  v
        |                                      inventory unit drafts
        |
        | reads/writes through controlled sync jobs
+-------+--------+
| eBay services  |
| Python package |
+-------+--------+
        |
        | Inventory API, Trading API, Fulfillment API
        v
+-------------+
| eBay        |
| marketplace |
+-------------+
```

There are four major runtime groups:

1. **The units API and database** — the authoritative inventory record.
2. **The Discord gateway** — staff-facing commands, boards, threads, buttons, approvals, and eBay edit orchestration.
3. **The intake worker** — photo parsing, image storage/processing, vision-assisted item identification, and draft generation.
4. **The eBay reconciliation jobs** — Python modules that import direct eBay listings, detect sales, split quantities, synchronize quantities, handle Best Offers, and send customer thank-you messages.

The important design boundary is that inventory mutations are supposed to pass through the units API. eBay writes happen only in explicit, gated paths.

## 2. Source-of-truth model

The central record is an inventory unit. A unit represents either:

- one individually sold item,
- a quantity listing for identical items,
- one lot/bundle,
- or a sold provenance record created by a sale split.

Typical unit fields include:

| Field group | Examples | Purpose |
| --- | --- | --- |
| Identity | `id`, `unit_id`, `sku`, `ebay_sku` | Internal and marketplace identity |
| Listing content | `title`, `description_html`, `category`, `item_specifics` | Human/marketplace listing content |
| Inventory | `qty_on_hand`, `status` | Stock and lifecycle state |
| Pricing | `list_price`, `currency`, `price_minor`, `sold_price` | List and sale values |
| eBay mapping | `ebay_item_id`, `ebay_offer_id`, `ebay_inventory_item`, `ebay_offer` | Marketplace identifiers and payloads |
| Media | `source_payload`, related media rows or image URLs | Photos used for intake/publishing |
| Intake metadata | `ebay_sync_meta.intake_overrides` | Explicit staff overrides |
| Sale provenance | `source_payload.sale` | Order/line/quantity/buyer/status metadata for sold rows |

The schema is intentionally more flexible than a flat marketplace listing table. The code preserves JSON envelopes for eBay inventory items and offers because those payloads contain fields the relational columns do not model yet.

### Status model

Ordinary active inventory is typically `active`. Draft and intake states are used while inventory is being prepared. Sales use a composite state:

```text
sold:<eBay orderFulfillmentStatus>
```

Examples:

```text
sold:NOT_STARTED
sold:IN_PROGRESS
sold:FULFILLED
```

This preserves the operational shipping state from eBay without inventing a separate fulfillment taxonomy. Rows with quantity zero or sold/archived/deleted status are hidden from public stock views, but sold rows awaiting fulfillment can still be surfaced as shipping work.

## 3. Discord as the control surface

Discord is not the inventory database. It is a convenient operational UI. The gateway exposes slash commands and persistent channel boards.

### Main staff channels

The deployment maps logical channel names to Discord channel IDs through environment variables:

| Logical channel | Purpose |
| --- | --- |
| `welcome` | Staff orientation and workflow documentation |
| `intake` | Photo intake and draft correction threads |
| `approvals` | Controlled draft approval surface where configured |
| `inventory` | Persistent stock board |
| `listings` | Listing threads and detailed cards |
| `orders-cs` | Orders, shipping attention, customer-event notices |
| `agent-alerts` | Operational failures and sync alerts |

### Slash commands

| Command | Purpose |
| --- | --- |
| `/stock` | Paginated stock table |
| `/listing id:<ID>` | Open a detailed listing thread/card |
| `/edit id:<ID>` | Alias for the same listing edit flow |
| `/modify id:<ID>` | Alias for the same listing edit flow |
| `/approve` | Draft approval workflow |
| `/intake status` | Intake queue state |
| `/status` | Service health and dependency checks |
| `/escalate` | Staff escalation/incident capture |

The stock table is deliberately compact. A row shows the database ID, quantity, price, and truncated name. A user then runs `/listing id:<ID>` for details rather than embedding every field or action into the stock board.

### Persistent boards

The gateway maintains persistent embeds rather than requiring staff to repeatedly invoke commands.

- **Inventory stock board** in `#inventory`: edited in place and refreshed periodically.
- **Welcome guide** in `#welcome`: edited in place so documentation remains current.
- **Intake board** in `#intake`: appears only when there is actual intake work. It deliberately does not post an empty placeholder board.

Board identity is stored in small JSON state files. This matters because Discord pin permissions may not be available. Even if the service restarts and cannot use pins as discovery, the board message ID survives and the next refresh edits the existing board instead of posting another one.

## 4. Intake pipeline

The intake pipeline converts staff photos into controlled inventory drafts.

### 4.1 Input message grammar

A Discord intake message can contain photos and optional text. Text is split into blocks. Each block maps to one item or lot.

Supported separators include:

- a line of `---`,
- the legacy `~~~~~` delimiter,
- blank lines in limited circumstances.

Photos are assigned in attachment order. With multiple blocks, the first photo normally belongs to the first block, the second photo to the second block, and so on. `photos:N` overrides that mapping for cases where one item needs multiple photos.

Example:

```text
Dell Latitude 7490 photos:3
---
Samsung 8GB DDR4 SODIMM
```

With four attachments, the laptop receives the first three and the RAM receives the fourth.

### 4.2 Explicit overrides

Staff can set fields using `key:value` syntax:

```text
Samsung 8GB DDR4 SODIMM qty:2 price:$18 condition:used good
```

The parser validates keys and values. It warns rather than silently ignoring bad input. Overrides are recorded as first-class metadata, including source and timestamp.

Important behavior:

- Overrides win over vision/agent inference.
- System-owned fields cannot be overridden.
- Invalid values are rejected.
- Unknown keys become warnings.
- Quotes protect text containing spaces or key-like words.

### 4.3 Lot logic

The whole word `lot` marks a block as a bundle listing. Lots are always quantity 1. A stated value such as `value:$100` or `lot:$100` drives a lot pricing formula unless `price:` is explicitly supplied. `lot:no` prevents lot treatment.

This distinction prevents two common inventory errors:

- identical parts accidentally split into many listings instead of becoming quantity on one listing,
- mixed bundles accidentally treated as a single product with a real product identity.

### 4.4 Vision/agent pass

After upload, the worker processes photos and asks the vision-capable agent to infer listing fields. Depending on the image, this can include:

- item type,
- brand,
- model,
- part number,
- memory/storage specifications,
- condition clues,
- title,
- category,
- description,
- item specifics,
- price estimate.

The agent is constrained by explicit overrides and does not publish anything by itself. It creates or updates a draft. A staff member remains the approval gate.

### 4.5 Thread-based correction

Every unit gets a thread. Staff can correct it using text:

```text
price:$42.50
qty:3
condition:used good
```

Photo operations include:

```text
add
replace 2
replace 2 3
retake all
```

Structural operations are exposed as buttons: re-run read, remove photo, split item, merge items, retake photos, skip, and restore.

The separation is deliberate:

- text edits change fields,
- photo operations change visual input,
- buttons handle structural operations.

### 4.6 Approval gate

Once a draft is ready, a staff member approves it. Approval locks the intake card and queues publication. This prevents the intake pipeline from continuing to mutate a listing after a human has approved it.

Rejection is destructive only through the explicit reject path. Ordinary bad input becomes warnings or needs-attention state.

## 5. Publishing new eBay listings

Publishing uses eBay's Sell Inventory API. The publish path builds two primary bodies:

1. an **inventory item**, representing the SKU/product content,
2. an **offer**, representing marketplace, category, price, quantity, policies, and listing settings.

The system preserves payload envelopes so future syncs can update existing objects without losing unsupported fields.

### Best Offer terms

New Discord-published listings include Best Offer configuration when enabled:

- auto-accept at 97% of list price,
- auto-decline below 85% of list price,
- Best Offer enabled.

The intermediate haggling behavior is also handled by the recurring Best Offer sync because existing/direct listings may not have native auto-accept/auto-decline configured.

### Listing gates

Two independent gates exist:

- one controls whether new listings may be published,
- one controls whether existing listings may be revised.

This is deliberate: it is possible to allow operational revision of existing listings while preventing accidental creation of new live listings during testing.

## 6. Editing live listings from Discord

The listing edit flow starts with `/listing id:<ID>`, `/edit id:<ID>`, or `/modify id:<ID>`. The gateway opens a detailed card in a thread. The staff member checks out the listing, edits a field, and releases it when done.

The write sequence is:

1. update the units database through the units API,
2. update eBay through the correct Sell Inventory API surface,
3. update the Discord card footer with the result.

The order matters because the database is the source of truth. eBay is a downstream representation.

### Field-specific eBay write strategy

Not every field lives on the same eBay object.

| Field | eBay write surface |
| --- | --- |
| Title, condition, package, product data | inventory item GET then full-body PUT |
| Description, category | offer update |
| Price, quantity | bulk price/quantity update |
| Operational status | units database only |

The system intentionally avoids calling `publishOffer` for an already-published offer. Publication and revision are different operations.

### Discord interaction deadline

Discord interactions must be acknowledged quickly. Modal submission is therefore acknowledged immediately as a deferred update, while the slower database/eBay work continues asynchronously. The card is edited when the result is known. This prevents the UI from appearing frozen when marketplace APIs are slow.

## 7. Reconciling listings created directly on eBay

Not every eBay listing originates in the S-Mart publish path. Sellers may create or relist directly in eBay. Those listings are often invisible to the Sell Inventory API if they were not created as inventory API offers.

The system therefore uses the eBay Trading API `GetSellerList` as a second read model.

### Import logic

The recurring import:

1. pages through active Trading listings,
2. extracts sanitized listing fields,
3. matches them against DB rows by eBay item ID, SKU, or other conservative identifiers,
4. patches existing rows with mirror metadata where safe,
5. creates new DB rows for active listings not represented in the DB,
6. leaves operational fields authoritative in the DB.

Raw Trading responses can include buyer or high-bidder information. The parser stores sanitized fields only; raw XML is not persisted.

### Why exact item matching matters

Sold rows can share SKUs or titles with a later relisting. Matching by SKU alone can accidentally attach a new live listing to an old sold provenance row. The implementation therefore prioritizes exact item identity and prevents sold rows from masking an active relisting.

## 8. Sale synchronization

eBay sale sync uses order/fulfillment reads, then applies sales to inventory through the units API.

### Full sale

If a listing has quantity 1 and sells quantity 1:

- quantity becomes 0,
- status becomes `sold:<fulfillment status>`,
- sale metadata is stored,
- the row leaves active inventory views.

### Partial sale

If a listing has quantity 5 and sells 2, the system splits inventory:

1. a sold child row is created with quantity 2 and sale provenance,
2. the original parent row remains active with quantity 3.

The child deliberately does not clone the live listing's eBay SKU/offer/item identifiers. Those identifiers belong to the parent listing; copying them would make the sale record look like another sellable mirror.

### Idempotence

Sale application state tracks seen and applied order lines. Re-running the sync does not decrement quantity twice or create duplicate children. If a database write fails, the line is not marked applied and can be retried.

### Fulfillment refresh

For rows already recorded as sold, later syncs can update the composite status when eBay fulfillment progresses from `NOT_STARTED` toward `FULFILLED`. This keeps shipping attention accurate without reapplying the sale.

## 9. Reverse quantity synchronization

The same inventory model supports non-eBay sales. If a unit is sold through another channel, the other channel only needs to reduce quantity in the units database. Shipping/customer details do not need to be pushed to eBay because eBay did not create the order.

A separate quantity synchronization job compares active DB-backed listings to live eBay quantities. It is intentionally conservative:

- it pushes quantity downward when DB quantity is lower,
- it does not push quantity upward automatically.

The reason is important: if the DB quantity is higher than eBay quantity, the difference may represent an eBay sale that has not yet been imported. Blindly pushing the higher DB quantity back to eBay would oversell inventory.

## 10. Customer communication

Customer-facing communication is intentionally narrow and auditable.

### 10.1 Thank-you messages

After a paid eBay order is applied, the system sends one post-sale thank-you message through eBay member messaging.

Rules:

- payment status must be complete/paid,
- one message per order,
- successful sends are recorded in a JSON state file,
- failed sends are not marked and may retry,
- repeated sync runs do not duplicate messages,
- internal notices are posted to the operations channel.

### 10.2 Best Offer haggling

A recurring Best Offer sync reads active offers for live DB-backed listings. It applies this policy:

| Offer relative to list price | Action |
| --- | --- |
| at least 97% | accept |
| first mid-band response | counter at 90% |
| second/final mid-band response | counter at 85% |
| below 85% | decline |

The implementation tracks each offer by a fingerprint of price, quantity, and status. This prevents repeatedly responding to an unchanged counter-offer. Terminal states are not reprocessed.

Writes require both:

- the sync running in apply mode,
- a separate environment flag enabling Best Offer writes.

This double gate makes accidental customer-facing writes much less likely during read-only testing.

### 10.3 General buyer questions

General buyer questions are currently treated as internal alerts, not automatic replies. The system has older buyer-question modules, but unrestricted automatic customer responses are a separate policy decision and should not be enabled accidentally.

## 11. Scheduled reconciliation

A recurring systemd timer runs the inventory orchestration script. The pipeline order is:

1. Trading/direct-listing import,
2. sold-order sync,
3. Best Offer sync,
4. quantity sync.

This ordering is deliberate:

- new/changed listings are imported first,
- sales are applied before quantity comparison,
- customer offers are handled on the current inventory state,
- quantity sync runs last with the freshest sale information.

Each step is isolated so one failing step does not prevent later steps from running. Reports are written as JSON and stale reports are pruned.

## 12. Alerting and failure behavior

The system favors explicit operational failure over silent divergence.

Examples:

- units API failure triggers an alert,
- repeated eBay API/server failures trigger alerts,
- failed sale application is retried rather than marked complete,
- customer-message failure is reported,
- Discord board update failure clears in-memory identity so the next pass can recover.

Ordinary client errors are not always page-worthy; persistent or systemic failures are. Alert dedupe prevents repeating the same message continuously.

## 13. Security and privacy boundaries

The public-safe design relies on several boundaries:

- tokens and secrets live only in deployment environment files,
- `.env` files are not source artifacts,
- Discord tokens are never logged,
- eBay authorization failures are reported without credentials,
- raw Trading XML containing buyer/high-bidder data is not stored,
- sale rows preserve operational metadata but avoid unnecessary customer data,
- thank-you/Best Offer state stores IDs and outcomes, not message bodies beyond what is needed for operation.

## 14. Testing strategy

The codebase uses offline tests heavily because marketplace and Discord writes are risky.

### Python tests

Python unit tests cover:

- unit identity matching,
- Trading listing parsing/import,
- sale splitting,
- quantity sync direction,
- Best Offer policy and idempotence,
- thank-you idempotence and payment gating,
- envelope preservation,
- alert routing and dedupe.

### TypeScript tests

TypeScript selftests use fake Discord/eBay/units implementations. They cover:

- slash commands and interaction routing,
- stock board formatting and persistence,
- intake board behavior,
- upload parsing and thread correction,
- approval locking,
- publish bodies,
- revise paths,
- modal timeout behavior.

### Live validation

Live validation should prefer read-only checks first. Customer-facing writes should not be smoke-tested artificially. The correct validation pattern is:

1. dry-run,
2. idempotence test,
3. service run,
4. log/report inspection,
5. small real operation only when the user explicitly wants it.

## 15. Operational runbook

### If the stock board duplicates

Check the board state file and Discord pin permissions. The board should reuse its stored message ID. A missing/corrupt state file can cause one replacement post, but not continuous reposting.

### If Discord edits do not reach eBay

Check in order:

1. the card footer error,
2. revision gate environment flag,
3. eBay OAuth scopes,
4. whether the listing is a direct Trading-only listing,
5. gateway logs for the Sell API error.

### If eBay sales do not decrement stock

Check:

1. sold sync service/timer logs,
2. whether the order payment/fulfillment state is included in the query,
3. whether item/SKU matching found the DB row,
4. whether the sale line is already in applied state,
5. units API write errors.

### If quantity is wrong

Do not blindly force quantity upward. Determine whether an unimported sale explains the difference. The quantity sync intentionally pushes downward only.

### If Best Offers are not answered

Check:

1. polling is enabled,
2. write gate is enabled,
3. the listing is active, positive quantity, and has a DB-backed item ID/list price,
4. the offer state/fingerprint has actually changed,
5. eBay Trading API errors in reports/alerts.

## 16. Design principles

The system is built around these principles:

1. **DB first** — inventory truth lives in the units database.
2. **Explicit gates** — customer-facing and marketplace writes require deliberate enablement.
3. **Idempotence** — sync jobs can be repeated safely.
4. **Split provenance** — partial sales preserve sold quantity without corrupting live listing identity.
5. **Human approval before publishing** — the agent drafts; staff approve.
6. **Warnings over silent drops** — bad input is reported.
7. **Channel separation** — browsing, intake, approvals, orders, and alerts remain distinct.
8. **Read-only reconciliation where possible** — external state is inspected before any write.
9. **No speculative upward stock sync** — overselling is worse than temporary under-listing.
10. **Operational visibility** — staff can inspect state through Discord without reading server logs.

## 17. Current limitations

Known limitations are intentional or pragmatic:

- Direct Trading-only listings can be imported and quantity-synced, but arbitrary field revision through the TypeScript Sell API path is limited because they may not have full Sell inventory/offer envelopes.
- Hostinger/storefront synchronization is designed but parked.
- General buyer questions are not auto-answered.
- Some historical documentation may describe older CSV-based flows; the current operational system is DB-native.
- Package revision is implemented but has less live coverage than price, quantity, title, description, category, condition, and specifics.

## 18. Summary

S-Mart is not a simple listing script. It is an inventory control system with a strict source-of-truth boundary. Discord gives staff a fast operational interface; the intake agent reduces manual listing work; approval keeps humans in control; eBay sync jobs reconcile external marketplace behavior back into inventory; sale splitting preserves provenance; customer communication is narrow, idempotent, and gated.

The core invariant is:

```text
Inventory truth changes in the S-Mart DB first.
Marketplace state is reconciled from evidence.
No sync job may silently rewrite history.
```
