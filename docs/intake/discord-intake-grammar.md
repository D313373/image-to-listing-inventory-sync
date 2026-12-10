# Discord #intake message grammar

Spec for what staff type next to their photos in `#intake`. The parser is `mail-intake/intake_grammar.py` (pure Python, no network); the tests in
`mail-intake/tests/test_intake_grammar.py` and the golden cases in `fixtures/intake/cases.json` pin every rule below.

Everything the parser cannot honour comes back to you as a warning in the bot's reply. Nothing is dropped silently.

## 1. One message = one or more item blocks

Attach photos and (optionally) type text. The text is split into **blocks**; each block becomes one listing (or one lot).

| Separator | Example | Notes |
| --- | --- | --- |
| `~~~~~` | `Dell 7490 ~~~~~ lot of ram $100` | Same delimiter as the email intake (`EMAIL_UNIT_DELIMITER`). May be inline or on its own line. |
| a line of `---` (3 or more dashes) | `laptop`, `---`, `ram stick` | Friendlier alias. |
| a blank line | `laptop`, ``, `ram stick` | Only when neither of the above is present. A paragraph that has no `key:value` and no `lot` and would leave more blocks than photos is merged back into the previous block (the bot says so in a note), so a stray blank line inside one item's notes does not create a phantom item. |
| (none) | `Dell 7490 runs great` | One block. |

No text at all is fine: the photos become one item and the agent reads them.

## 2. Photos map to blocks by attachment order

* Images are counted in the order Discord lists the attachments. Non-images (PDFs, etc.) are ignored with a warning.
* One block: **all** photos belong to it. Several photos in a non-lot block are the **same item**.
* Several blocks: one photo each, in order. If the counts do not match, the bot warns (`photo_count_mismatch`); extra photos are left unassigned, missing ones leave the last block(s) without photos (they are created as *needs attention* so you can add photos in their thread).
* `photos:N` claims N attachments for a block, in order: `laptop photos:3 --- ssd` with 4 images gives the laptop 3 and the ssd 1.
* A block with no photo and no text (an empty block) is ignored with a warning (`empty_block`). A block with only a photo is valid.

## 3. Lot detection

* The whole word **lot** in a block (`lot of 4 DDR4`, `bulk lot`) makes that block **one lot unit**. `slot`, `pilot`, `lots of love` are not lots.
* `lot` / `lot:yes` declares it. `lot:$500` declares it and gives the stated value. `lot:no` forces individual items even if the word appears (the bot warns `lot_keyword_overridden`).
* Stated value: `lot:$500`, `value:$500`, or a dollar amount in the text (`asking $100`). The lot lists at **96.96951% of the stated value** (`$100` becomes `$96.97`), unless you override `price:` (the override replaces the formula for that lot).
* A lot with no stated value is created with no price (needs attention). Add `value:$500` or `price:$450` in its thread.
* `value:` / `lot:$` on a non-lot block is ignored with a warning (`value_ignored`; use `price:`).
* Lots are always qty 1.

## 4. What is *not* a lot

* Complete machines (laptops, whole systems) are individual SKUs, never multi-qty.
* Identical components (same part) bump quantity on one listing (`qty:3`).
* Several different components in **one photo** without the word lot are cropped by the vision model (VL) and sold individually: the first crop is the block's unit, the others get their own unit and thread. Overrides apply to the first crop only (a price for the RAM is not a price for the SSD).
* Several photos in one non-lot block are the same item (no crop).

## 5. Per-item overrides: `key:value`

Put them anywhere in the block, on their own lines or several per line (`qty:2 price:$440 condition:used good`). The value runs until the next recognised key or the end of the line. Use double quotes to protect text that contains a key (`title:"Dell price:list 7490"`). Keys are case-insensitive. The separator is a colon (`qty=3` is not read; the bot warns `bad_separator`).

**An override fully replaces the agent's value for that field, on that listing only.** The agent is told not to infer overridden fields, anything it returns for them is discarded, and the override is recorded in the unit's `ebay_sync_meta.intake_overrides` (`value`, `source: discord`, `by`, `at`). If every field the agent could fill is overridden, the vision read is skipped entirely.

| Key (aliases) | Field | Value |
| --- | --- | --- |
| `title` | title | <=80 chars |
| `price` / `list_price` / `ask` | list_price | $440 or 440.00 |
| `qty` / `quantity` / `qty_on_hand` | qty_on_hand | whole number >= 1 |
| `condition` / `condition_id` / `cond` | condition_id | eBay enum (USED_GOOD) or: new, new other, like new, refurbished, for parts, used good |
| `condition_description` / `cond_desc` / `defects` | condition_description | <=1000 chars |
| `category` / `category_id` / `cat` | category_id | numeric eBay category id |
| `category2` / `secondary_category` / `secondary_category_id` | secondary_category_id | numeric eBay category id |
| `sku` / `ebay_sku` | ebay_sku | letters and digits only, <=50 |
| `description` / `desc` / `description_html` | description_html | single line text/HTML |
| `brand` | brand | <=128 chars |
| `mpn` | mpn | <=128 chars |
| `upc` | upc | <=32 chars |
| `epid` | epid | <=32 chars |
| `specifics` / `aspects` / `item_specifics` | item_specifics | `Name=v1\|v2; Name2=v3` |
| `weight` / `package_weight` / `package_weight_oz` | package_weight_oz | `12oz`, `1.5lb`, `300g`, `0.5kg` (bare number = oz) |
| `dims` / `size` / `package_dimensions` | package_dimensions | `6x3x1 in` (or cm) |
| `length` / `package_length_in` | package_length_in | inches (or `15cm`) |
| `width` / `package_width_in` | package_width_in | inches (or `15cm`) |
| `height` / `package_height_in` | package_height_in | inches (or `15cm`) |
| `fulfillment_policy_id` / `fulfillment_policy` | fulfillment_policy_id | policy id |
| `payment_policy_id` / `payment_policy` | payment_policy_id | policy id |
| `return_policy_id` / `return_policy` | return_policy_id | policy id |
| `merchant_location_key` / `location` | merchant_location_key | location key |
| `marketplace_id` / `marketplace` | marketplace_id | e.g. EBAY_US |
| `type` / `item_type` | item_type | `laptop`, `ram`, `ssd`, `machine`, `component` |

Directives (not fields): `lot` (section 3), `value` (section 3), `photos:N` (section 2).

System-owned fields (`status`, `unit_id`, `source`, `source_item_id`, `ebay_item_id`, `ebay_offer_id`, `ebay_sync_meta`, `ebay_inventory_item`, `ebay_offer`, `config_key`, `photo_count`, `specs_json`, `sold_price`, `sold_date`, ...) cannot be set from intake (`not_overridable` warning). Listing and Sell revise stay gated (`EBAY_LIST_ENABLED=0`, `EBAY_SELL_PATCH_ENABLED=0`); intake never calls eBay.

## 6. Warnings (the bot replies with all of them)

| Code | Meaning |
| --- | --- |
| `unknown_key` | `colour:red` is not a known key. The line is kept as plain description text and **not applied**. |
| `bad_value` | The value did not validate (`qty:abc`, `condition:pristine`, `sku:A-B`). Not applied. |
| `duplicate_key` | Same field twice in a block; the last one wins. |
| `not_overridable` | System-owned field; ignored. |
| `bad_separator` | `qty=3` instead of `qty:3`; not read. |
| `photo_count_mismatch` | Blocks and photos do not line up (see section 2). |
| `no_photos` | A block with text but no photo; created as needs attention. |
| `empty_block` | A block with neither photo nor text; ignored. |
| `no_images` / `ignored_attachment` | No image attached / a non-image attachment was ignored. |
| `lot_keyword_overridden` | The word lot is present but `lot:no` wins. |
| `value_ignored` | `value:`/`lot:$` on a non-lot block. |
| `photos_ignored` / `ignored_text` | In a thread reply (section 7): `photos:` or free text was not used. |

## 7. Fixing an item in its thread

Every item gets its own thread (a single-item upload reuses the upload thread). Reply in it:

* **`field:value` lines** edit any field with the same override rules (section 5), e.g. `price:$440`, `qty:3`, `condition:used good`, `lot:no`, `lot:$300`. Only the overrides step re-runs; the vision read and the photos are not touched. Free text that is not `key:value` is reported, not silently dropped.
* **Photos** you attach are added, replace existing ones, or retake everything. Say it in the message on its own line, or answer the bot's three buttons:
  * `add` (or Add to existing): upload the new photos after the current ones. Nothing is re-read.
  * `replace 2` / `replace 2 3` (or Replace): put the new photos in those positions (the numbers on the card). Without numbers they replace from position 1. The vision read re-runs only if photo 1 changed.
  * `retake` / `retake all` (or Retake all): drop every current photo, re-crop and re-read from the new ones.
* `field:value` and a photo word can share a message (`qty:2` newline `add`).
* Buttons on the unit card: **Re-run read**, **Override field** (modal, same `field:value` lines), **Remove photo** (modal: photo numbers), **Split into two items** (modal: photo numbers for the new item), **Merge items** (modal: unit id, label such as `item-2`, or its thread link), **Retake photos**, **Skip** (and **Restore**).
* Photo problems (blurry, too small, unreadable, no item found, crop failed) are posted in the thread with **Retake / Override field / Skip**. Setting any field by hand clears the problems.

Rules for edits: a unit that is being processed (`received`, `cropping`, `reading`) is busy and edits are refused with a message (Skip still works and aborts the pipeline). A **listed** unit is read-only (use `/listing`). Editing an **approved** or **held** unit sends it back to `draft` and back to the thumbs-up gate.
