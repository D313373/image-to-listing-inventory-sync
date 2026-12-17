# S-Mart Inventory Operations System: technical architecture and operating guide

S-Mart is an inventory operations system built around one rule: **the S-Mart units database is the source of truth**. Discord is the staff control surface. eBay is a sales channel. The codebase exists to keep those three views consistent without allowing either Discord or eBay to silently overwrite inventory history.

This document explains the system end to end: photo intake, vision-assisted drafting, human approval, eBay publishing, stock browsing, listing edits, direct eBay listing reconciliation, sale detection, partial-quantity splitting, order screening, customer communication, the eBay message center in Discord, AI model roles, scheduled reconciliation, and failure isolation.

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

### 1.1 AI model roles

Three model roles are configured independently:

| Role | Used by | Output |
| --- | --- | --- |
| `vl` (intake vision) | intake worker | structured JSON: detected components, crops, listing fields |
| `cs` (buyer customer service) | `ebay.buyer_cs` | structured JSON: category, reply draft, escalation flag |
| `chat` (Discord agent) | gateway chat agent | plain-text replies to staff, with tool calls into a narrow local API |

Staff pick a provider and model per role from the `/models` panel in the admin channel. The selection is stored in `state/role-models.json`; API keys entered through the panel are stored in `state/role-api-keys.json` (or come from the environment). Supported providers include Vercel AI Gateway (OpenAI-compatible chat completions), Devin, Anthropic, Gemini, Cline and Cline CLI. A typical configuration is AI Gateway with `meituan/longcat-2.5` for vision and `reflection/beam-contributor` for customer service and chat.

Model output is always parsed and validated before it is used. Rate-limit responses (HTTP 429, common on free models at about 5 requests per minute) are retried with increasing waits. Models never decide prices, shipping eligibility, approvals or eBay side effects: those are fixed rules in code, and the model only words or drafts within them.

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
| `customer-messages` | One thread per eBay buyer conversation, with reply controls |
| `admin` | `/models` role-settings panel |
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
| `/models` | Choose the provider/model for each AI role and set provider API keys |

Staff can also @mention the bot in any channel or thread. Each channel or thread keeps its own chat session with the Discord agent, which can search stock, count units, look up a unit, list pending approvals, report status, propose listing edits (a staff 👍 still applies them) and escalate to `#orders-cs`.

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

After upload, the worker processes photos and asks the model selected for the `vl` role to infer listing fields. Depending on the image, this can include:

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

The agent is constrained by explicit overrides and does not publish anything by itself. It creates or updates a draft. A staff member remains the approval gate. Photos already used by another listing are flagged as possible duplicates.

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

A draft is approvable only with the eBay minimum: a name, a price and at least one photo. Drafts missing one of these show **needs attention** with the missing field named.

If publishing fails, the card shows **PUBLISH FAILED**, the reason, and a staff-only **Retry publish** button, so staff can fix the cause and publish again without re-approving from scratch.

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

### Pre-publish checks

Before publishing, the gateway asks eBay which item specifics the category requires and checks the unit has them. The condition is mapped to the closest condition the category allows (for example, "Used – Good" becomes "Used" in the SSD category 175669). The mapping never upgrades an item to New and never changes For parts.

### Listing compliance

Every title passes a legal-title sanitizer that removes configured blocked phrases; if nothing safe is left, the listing goes to staff review. Every description gets two blocks appended, once:

- a shipping notice: direct delivery addresses in the United States only, no freight forwarders or package forwarding/reshipping services;
- a resale disclaimer: brand and model names are used only for identification and compatibility reference.

These are applied on publish, on every Discord edit, and by a daily compliance sync across all live listings.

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

### 10.3 Buyer customer service

`ebay.buyer_cs` reads new Ask-Seller-Question messages every sync run. Each message is drafted by the `cs` model with the unit's DB listing data in the prompt:

| Message type | Handling |
| --- | --- |
| Routine (availability, shipping time, condition, compatibility, combining items) | answered automatically |
| Price offer in a message | the 97/90/85 policy decides in code; the model only words the decision; a countered price is accepted if the buyer then submits it as a Best Offer |
| Freight-forwarder or blocked-country delivery request | politely declined: direct US addresses only |
| Return, refund, cancellation, damage, missing item, or unclear | posted to `#approvals` with the draft; nothing is sent until staff approve |

Staff approve from the message's Discord thread (see 10.5) or by telling the Discord agent "send <message id>" (optionally with their own wording). Approved replies are written to an outbox and sent on the next run. If the model fails, the message goes to approval instead of being dropped.

### 10.4 Order screening

During sold-order sync, every new unshipped order is screened on its delivery address, not only the buyer's registered country:

- forwarder company names and customer codes in the name/address lines;
- known forwarding warehouse addresses;
- buyers registered abroad shipping to a US address;
- blocked destination countries (configurable; for example Turkey, Kazakhstan, Kyrgyzstan, Uzbekistan).

A match posts one "HOLD – do not ship" card to `#approvals` and `#orders-cs` and skips the thank-you message. Held orders are not cancelled automatically; staff cancel in eBay or ask the buyer for a direct address. Apartment/suite numbers alone do not trigger a hold.

### 10.5 eBay message center in Discord

The buyer-CS run also groups answered and unanswered Ask-Seller exchanges by item and buyer and writes them to `state/message-center.json`. The gateway mirrors each conversation into its own thread under `#customer-messages`, about once a minute, and records what it posted so reruns never duplicate:

- buyer messages appear as blue embeds, S-Mart replies as green embeds;
- one reply-controls card per thread tracks the latest buyer message: **Send draft**, **Reply** (opens an editable box), **Escalate to #approvals**, **Mark resolved** (archives the thread; a new buyer message reopens it);
- staff can also use Discord's own Reply on a buyer message; the text is queued as the eBay reply to that message and acknowledged with 📨;
- plain thread messages that are not replies are not sent to eBay; the bot explains how to reply once.

All controls are staff-only. Replies go through the same outbox and eBay `AddMemberMessageRTQ` path as approved CS replies.

## 11. Scheduled reconciliation

A recurring systemd timer runs the inventory orchestration script. The pipeline order is:

1. Trading/direct-listing import,
2. sold-order sync (with order screening and thank-you messages),
3. Best Offer sync,
4. buyer customer service and message-center export,
5. listing compliance (at most once every 24 hours),
6. storefront sync (only when enabled),
7. quantity sync.

This ordering is deliberate:

- new/changed listings are imported first,
- sales are applied before quantity comparison,
- customer offers are handled on the current inventory state,
- quantity sync runs last with the freshest sale information.

Each step is isolated so one failing step does not prevent later steps from running. If eBay reports the Trading API call limit, eBay steps pause for an hour. Reports are written as JSON and reports older than 14 days are pruned.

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

### If a publish fails

Read the reason on the card. Common causes are a missing required item specific, a condition the category does not accept, or a wrong category ID. Fix the field in the thread, then press **Retry publish**.

### If AI replies or drafts stop

Check the provider/model for the role in `/models`, then the service logs for HTTP 401 (bad key), 429 (rate limit) or quota errors. Switch the role to another provider from the panel if one is exhausted.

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
- The message center covers Ask-Seller-Question conversations; other eBay message types are not mirrored.
- Held forwarder orders are not cancelled automatically.
- Free AI Gateway models are limited to roughly 5 requests per minute per model, so bursts are slower.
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
