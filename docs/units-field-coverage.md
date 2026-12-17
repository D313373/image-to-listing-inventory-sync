# Units field coverage (phase 2)

Spec: `docs/contracts/units-full-schema-contract.md` (columns, envelopes, overlay map) and the parity audit it was
checked against. Live `/v1/units` rows (20) had none of the 13 fields below filled. This is who fills each one now.

All writes go through the units HTTP API (`POST/PATCH /v1/units`, `/units/{id}/media`). eBay is only read (GET) by
the sync; Sell PATCH stays off (`EBAY_SELL_PATCH_ENABLED=0`) and listing stays off (`EBAY_LIST_ENABLED=0`).

## The 13 target fields

| Field | Intake (mail-intake poller) | Discord gateway (`/listing`, `/stock`, draft gate) | eBay -> units sync (`ebay.units_sync`) |
| --- | --- | --- | --- |
| `qty_on_hand` | POST payload (lot qty); verified by `finalize_unit_fields` | Qty button (column + `availability...quantity` + `offer.availableQuantity`); `/stock` reads it, falls back to the envelope | filled from `shipToLocationAvailability.quantity` / `offer.availableQuantity` when blank |
| `list_price` | POST payload (price rules); verified | Price button (column + `offer.pricingSummary.price.value`) | filled from `offer.pricingSummary.price.value` when blank |
| `ebay_sku` | `build_unit_fields` (deterministic SKU per unit; machines are individual SKUs) | read for Sell revise | filled from `offer.sku` / `item.sku` |
| `ebay_offer_id` | n/a until listed | read | filled from `offer.offerId` |
| `ebay_item_id` | n/a until listed | read | filled from `offer.listing.listingId` |
| `description_html` | VL `describe_item` text -> column + `product.description` + `offer.listingDescription` | Description button (all three) | filled from `product.description` / `offer.listingDescription` |
| `item_specifics` | VL aspects (never guessed) -> column + `product.aspects` | Specifics button (`Name: v1, v2` lines; names merge, value arrays replace) | filled from `product.aspects` |
| `category_id` | `item_type` -> `EBAY_CATEGORY_*` env, VL category override -> column + `offer.categoryId` | Category button | filled from `offer.categoryId` |
| `ebay_inventory_item` | full envelope: product (title, description, aspects, brand, mpn, imageUrls), condition, conditionDescription, packageWeightAndSize, availability | every edit deep-merges its fragment | GET inventory_item, deep-merged over stored (unknown keys kept) |
| `ebay_offer` | full envelope: sku, marketplaceId, format, categoryId, price, quantity, listingDescription, listingPolicies, merchantLocationKey | every edit deep-merges its fragment | GET offer, minus read-only `offerId/status/listing` |
| `ebay_offer_listing` | n/a until listed | n/a | `{offerId, status, listing}` slice of the GET offer |
| `ebay_product_compatibility` | n/a | n/a | GET `product_compatibility` (404 = none) |
| `ebay_sync_meta` | `intake_missing`, `intake_package_source`, `intake_enriched` | draft gate reads `intake_missing` | `last_pull_digest`, `last_pull_at`; unknown keys preserved |

Other promoted columns the same code now fills: `title`, `condition_id`, `condition_description`,
`condition_raw`/`condition_normalized` (the legacy top-level `condition` key is gone), `brand`, `mpn`, `upc`, `epid`,
`secondary_category_id`, `fulfillment_policy_id`, `payment_policy_id`, `return_policy_id`, `merchant_location_key`,
`marketplace_id`, `package_weight_oz`, `package_length_in`, `package_width_in`, `package_height_in`.

`status` is S-Mart's ops state: never written to eBay, never set by the sync.

## Rules the code follows

- Envelopes mirror eBay Sell Inventory payloads 1:1. Unknown / future keys survive every merge (objects merge, arrays and
  scalars replace, `None` never wipes).
- Promoted columns are projections of the envelopes (`promote_from_envelopes`); ops columns (`title`, `qty_on_hand`,
  `list_price`) are re-overlaid onto the envelopes (`overlay_ops`).
- Package weight/dimensions only come from the VL label read or `MAIL_INTAKE_PKG_DEFAULTS_JSON`; nothing is guessed.
  Missing fields are listed in `ebay_sync_meta.intake_missing`, and the Discord thumbs-up refuses `ready_to_list`
  while any are missing (`LISTING_DRAFT_REQUIRE_FIELDS=0` disables the check).
- After each POST the poller GETs the unit and PATCHes only what the API did not keep (`finalize_unit_fields`,
  `MAIL_INTAKE_VERIFY_FILL=1` default). Stored values always win over intake values.
- Sell-revise PUT bodies strip GET-only keys (`sku`, `locale`, `groupIds`, `inventoryItemGroupKeys`).
- Windows CSV sync (`ebay/ebay/sync.py`): `category_id` wins; `lot|component|machine` with no category raises
  `CategoryUnresolved` instead of falling through to 162; the `Type` aspect never emits intake item types; no invented
  `Operating System` aspect (only the row's `os`).

## Code map

| Piece | Where |
| --- | --- |
| Canonical Python core | `ebay/ebay/envelope_core.py` (stdlib only); vendored byte-for-byte into `mail-intake/envelope_core.py` |
| eBay -> units sync CLI | `ebay/ebay/units_sync.py` |
| Intake envelopes / VL prompts / finalize | `mail-intake/unit_envelope.py`, `vl_crop.py` (`describe_item`), `mail_intake_poller.py` (`finalize_unit_fields`) |
| TS core (port) | `discord-ops/gateway/envelope-core.ts` |
| Gateway | `listing-edit.ts` (9 fields), `stock-slash.ts` + `bot/lib/s-mart.ts` (`/stock`), `listing-draft-approval.ts` |
| Shared golden fixtures | `fixtures/envelope/*.json` (run by Python and TS) |
| All tests | `scripts/test-all.sh` |

## Deploy on the VPS

The VPS has no checkout of this repo. Follow `docs/APPLY.md`: it ships `deploy/s-mart-pr1-deploy.tgz`
(built by `scripts/make-deploy-tgz.sh`) and covers backup, install, env keys, restarts, dry run, rollback.
Keep `EBAY_SELL_PATCH_ENABLED=0` and `EBAY_LIST_ENABLED=0` in the VPS `.env`.

## eBay -> units backfill

Exact commands, expected output, the `--sku-map` for units with no eBay identity, and the single-unit then
`--apply --limit 3` sequence are in `docs/APPLY.md` step 8. Short form (dry run is the default and writes nothing):

```bash
set -a; source /opt/s-mart-discord-ops/.env; set +a
cd /opt/s-mart/tools
python3 -m ebay.units_sync --dry-run --report /tmp/units-sync-dry.json
```

Flags: `--unit-id ID` (repeatable), `--limit N`, `--only-incomplete`, `--sku-map FILE`, `--list-skus`, `--adopt-ebay-ops`
(let eBay overwrite title/qty/price instead of reporting drift), `--pause S`, `--full`, `--env-file F`. Exit code 3 = at least
one unit errored.

## Not done / open risks

- Not run against production: the live units API behavior was not exercised from here. If the API drops or rejects
  envelope keys, the sync PATCH and the poller's fill-only PATCH are the safety nets; the listing-edit PATCH retries with
  promoted columns only on 400/422. Verify with the single-unit dry run, then `--apply --limit 3`.
- `item_specifics` on edit: PATCH deep-merges objects, so an aspect name cannot be removed through the API, only its
  values replaced.
- Sell-revise write-back of `ebay_sync_meta.last_push_at/last_error` is not implemented.
- `ebay/ebay/sync.py` (Windows CSV listing builder) still overwrites `list_price` with its own pricing agent; moving it
  to read units through the API is a separate change.
- The `finalize_unit_fields` fill is skipped for units whose media upload failed (the poller `continue`s earlier).
