# S-Mart Discord intake guide

This is the staff guide for adding inventory through Discord. The short version: post clear photos in `#intake`, optionally add a few `field:value` hints, wait for the agent to read the photos and produce a draft, then approve the draft. Once approved, the listing pipeline publishes it to eBay when listing is enabled.

The S-Mart units database is the source of truth. Discord is the control surface; the agent only drafts and organizes inventory until a person approves it.

## 1. Basic flow

1. Go to `#intake`.
2. Attach one or more clear photos.
3. Optionally type notes or overrides in the same message.
4. Send the message.
5. The intake service stores the photos, creates one unit or several units, and opens a thread for each unit.
6. The vision model (chosen in `/models`) reads the photos and fills listing fields: title, condition, category, quantity, price, description, identifiers, and item specifics where possible.
7. The unit card changes to a draft/approval state.
8. Review the draft in its thread.
9. If anything is wrong, correct it in the thread with `field:value` lines or use the card buttons.
10. When it is right, approve the draft.
11. Approval moves the unit into the publish pipeline. If eBay listing is enabled, the system creates/publishes the eBay listing. The unit then appears in `#inventory` / `/stock`, and can be opened with `/listing id:<ID>`.

You do not need to manually create the eBay listing. The agent prepares the draft; a staff member only needs to correct mistakes and approve it.

## 2. Photo rules

### One item, one photo

```text
[attach one photo]
Dell Latitude 7490, works well
```

This creates one unit. The photo and text both belong to that unit.

### One item, several photos

```text
[attach front photo, back photo, label photo]
Dell Latitude 7490, include the service tag label photo
```

All photos belong to the same unit. Use several angles for machines and anything with labels, ports, serial numbers, defects, or accessories.

### Several different items in one upload

Use separators when one message contains multiple items. The preferred separator is a line containing at least three dashes:

```text
[attach photo1, photo2]
Dell Latitude 7490
---
Samsung 16GB DDR4 SODIMM
```

Photo 1 maps to the laptop and photo 2 maps to the RAM, in attachment order.

The older delimiter also works:

```text
Dell Latitude 7490 ~~~~~ Samsung 16GB DDR4 SODIMM
```

A blank line can separate blocks when neither `---` nor `~~~~~` is present, but explicit `---` is clearer and safer.

### Assigning multiple photos to one block

Use `photos:N` when one item needs several photos and the upload contains multiple items:

```text
[attach laptop-front, laptop-back, laptop-label, ram-photo]
Dell Latitude 7490 photos:3
---
Samsung 16GB DDR4 SODIMM
```

The laptop receives the first three photos and the RAM receives the fourth.

If block/photo counts do not line up, the bot warns instead of guessing silently. Extra photos may remain unassigned; missing photos produce units that need attention.

### Photo quality

Use photos that are bright, sharp, close enough to read labels, and show defects honestly. For electronics, include:

- front and back,
- labels/part numbers,
- serial or service tag when safe and relevant,
- ports and connectors,
- damage or wear,
- included accessories.

Do not attach PDFs or non-image files for intake; they are ignored with a warning.

## 3. What counts as one listing

### Identical components

Several identical components should usually be one listing with quantity:

```text
[attach one photo of 3 identical RAM sticks]
Samsung 8GB DDR4 SODIMM qty:3
```

This creates one listing with quantity 3.

### Complete machines

A complete laptop, desktop, phone, or other machine is one unit even if it contains several components. Do not list a complete machine as a quantity listing.

```text
[attach photos]
Dell Latitude 7490 i5 16GB 512GB qty:1
```

### Mixed items in one photo

If one photo contains several different components and you do not mark it as a lot, the vision pipeline may crop them into separate units. Overrides apply to the first detected item only, so use separate photos/blocks when you need precise control.

## 4. Lots

Use the word `lot` when several items are intentionally sold together as one bundle:

```text
[attach photo]
lot of mixed DDR4 laptop RAM value:$100
```

A lot is always quantity 1 because the bundle itself is the listing.

### Stated lot value

`value:$100` means the seller's stated value is $100. The intake pricing rule currently uses 96.96951% of that stated value unless you explicitly override the final price. For example, `value:$100` produces approximately `$96.97`.

These forms declare a lot and its value:

```text
lot of mixed RAM lot:$100
```

```text
bulk lot of assorted SSDs value:$250
```

### Force or prevent lot treatment

Force a lot:

```text
lot:yes
```

Prevent lot treatment even if the word appears:

```text
lot:no
```

### Override the lot price directly

```text
lot of mixed RAM lot:$100 price:$89.99
```

`price:` wins over the automatic lot-value calculation.

## 5. Overrides: `field:value`

Overrides are the way staff control the draft. They use a colon, not an equals sign.

Correct:

```text
qty:2
price:$45
condition:used good
```

Incorrect:

```text
qty=2
```

You can put several overrides in one block:

```text
[attach photo]
Samsung 8GB DDR4 SODIMM qty:2 price:$45 condition:used good
```

An override replaces what the agent would otherwise infer. If the agent is unsure or wrong, use an override. Overrides are recorded in the unit metadata with source and timestamp.

## 6. Common override examples

### Title

```text
title:"Samsung 8GB DDR4-3200 SODIMM laptop memory"
```

Use quotes when the title contains spaces or words that look like other keys.

### Price

```text
price:$45
```

or:

```text
price:44.99
```

### Quantity

```text
qty:3
```

Quantity must be a whole number of at least 1.

### Condition

Accepted friendly forms include:

```text
condition:new
condition:new other
condition:like new
condition:refurbished
condition:used good
condition:for parts
```

You may also use an eBay condition enum when known.

### Condition description

```text
condition_description:"Light scratches on lid; screen and keyboard are clean."
```

### Category

```text
category:170083
```

Use the numeric eBay category ID when you know it. If omitted, the agent proposes one.

### Secondary category

```text
category2:171961
```

### SKU

```text
sku:RAM8GDDR4SAM123
```

SKUs should be letters and digits only, no spaces or punctuation.

### Description

```text
description:"Tested working. Includes only what is shown in photos."
```

### Brand, MPN, UPC, EPID

```text
brand:Samsung mpn:M471A1K43DB1-CWE
```

```text
upc:012345678905
```

```text
epid:123456789
```

### Item specifics

Use semicolons between specific fields and `|` between multiple values:

```text
specifics:"Brand=Samsung; Type=DDR4 SDRAM; Capacity=8 GB; Form Factor=SO-DIMM"
```

### Package weight

```text
weight:12oz
```

Also accepted:

```text
weight:1.5lb
weight:300g
weight:0.5kg
```

A bare number means ounces.

### Package dimensions

```text
dims:12x9x4 in
```

or individual dimensions:

```text
length:12in width:9in height:4in
```

Metric dimensions such as `30cm` are accepted where supported.

### Item type hint

```text
type:ram
```

Examples include `laptop`, `ram`, `ssd`, `machine`, and `component`.

## 7. Multi-item examples

### Two different items, one photo each

```text
[attach laptop photo, RAM photo]
Dell Latitude 7490 i5 16GB 512GB condition:used good price:$220
---
Samsung 8GB DDR4 SODIMM qty:2 price:$18 condition:used good
```

### One item with three photos plus one item with one photo

```text
[attach laptop-front, laptop-back, laptop-label, ram-photo]
Dell Latitude 7490 photos:3 condition:used good price:$220
---
Samsung 8GB DDR4 SODIMM qty:2 price:$18
```

### A lot plus an individual item

```text
[attach lot-photo, ssd-photo]
lot of mixed DDR3 RAM value:$80
---
Samsung 870 EVO 500GB SSD condition:used good price:$35
```

## 8. Editing after the draft appears

Every unit gets a thread. Use that thread rather than posting corrections in the main channel.

### Change fields

Reply with the same `field:value` format:

```text
price:$42.50
qty:3
condition:used good
```

This updates the draft and records the override.

### Add photos

Attach photos and say:

```text
add
```

The new photos are appended. The vision read is not automatically redone just because photos were appended.

### Replace photos

Attach replacements and say:

```text
replace 2
```

or several positions:

```text
replace 2 3
```

If no number is given, replacement starts at position 1. Replacing photo 1 can cause the read to rerun because the main visual input changed.

### Retake everything

Attach new photos and say:

```text
retake all
```

This drops the old photo set and re-reads the item from the new photos.

### Use the card buttons

Depending on the unit state, the card may offer:

- Re-run read,
- Override field,
- Remove photo,
- Split into two items,
- Merge items,
- Retake photos,
- Skip / Restore.

Use buttons when the correction is structural; use text overrides when the correction is a field value.

## 9. What the agent does

The intake agent is not just copying text. It:

- inspects the photos,
- identifies the item type,
- separates or crops mixed components when appropriate,
- extracts visible brand/model/part numbers,
- proposes title, category, condition, description, quantity, price, and item specifics,
- uses your explicit overrides instead of its own guesses,
- flags missing photos or uncertain fields,
- prepares a draft for approval.

The agent does **not** publish without staff approval. Approval is the human checkpoint.

## 10. Approval and publishing

When the draft is ready:

1. Read the title, quantity, condition, price, photos, and obvious specifics.
2. Correct anything important in the thread.
3. Click approve.

After approval:

- the intake card locks so intake edits do not overwrite the approved draft,
- the unit enters the publish queue,
- the system writes listing data through the S-Mart units database,
- if eBay listing is enabled, it creates the eBay inventory item/offer and publishes it,
- the unit appears in the inventory stock board.

A draft can only be approved once it has a name, a price and at least one photo. Anything missing is named on the card as **needs attention**.

Every published listing gets a legal-safe title and two blocks at the end of the description: a shipping notice (direct US addresses only, no freight forwarders) and a resale disclaimer. You do not need to type these.

If eBay rejects the publish, the card shows **PUBLISH FAILED**, the reason, and a **Retry publish** button. Fix the field the reason names (for example a missing item specific or a wrong category) in the thread, then press **Retry publish**. Conditions are matched to what the eBay category allows automatically; an item is never relabeled as New.

## 11. Warnings you may see

The bot reports warnings explicitly. Common ones:

| Warning | Meaning | What to do |
| --- | --- | --- |
| `unknown_key` | A key is not recognized. | Check spelling or use plain text instead. |
| `bad_value` | The value failed validation. | Fix the format, such as `qty:2`. |
| `bad_separator` | `=` was used instead of `:`. | Use `field:value`. |
| `duplicate_key` | Same field appeared twice. | Last one wins; remove confusion. |
| `not_overridable` | System-owned field cannot be set. | Do not set IDs/statuses manually. |
| `photo_count_mismatch` | Photos and item blocks do not line up. | Use `photos:N` or separate messages. |
| `no_photos` | A text block has no photo. | Add photos in the unit thread. |
| `empty_block` | A separator created a blank block. | Remove extra separators. |
| `no_images` | The upload had no usable images. | Attach image files. |
| `ignored_attachment` | Non-image attachment ignored. | Upload JPG/PNG/WebP/HEIC instead. |
| `value_ignored` | `value:` was used on a non-lot. | Use `price:` for ordinary listings. |
| `lot_keyword_overridden` | `lot:no` overrode the word lot. | Remove one of the conflicting instructions. |

## 12. Rules that prevent accidental damage

- Intake cannot set system-owned fields such as unit IDs, eBay item IDs, offer IDs, status, sale metadata, or sync envelopes.
- A unit being processed is temporarily busy; wait for the read to finish before editing.
- A listed unit is read-only in intake. Use `/listing`, `/edit`, or `/modify` instead.
- Editing an approved or held unit can move it back through the approval gate rather than silently changing the live listing.
- The database is the source of truth; eBay is updated through controlled sync/publish paths.

## 13. Recommended staff habit

For the smoothest flow:

- use one message per small batch,
- use `---` between items,
- use `photos:N` whenever counts could be ambiguous,
- always include a label/part-number photo for components,
- use `qty:` for identical components,
- use `lot` only when items are truly bundled,
- correct the draft in its own thread,
- approve only after price, quantity, condition, and photos look right.
