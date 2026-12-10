# S-Mart layout (ADHD-friendly)

Open this folder. You should find anything in **≤2 clicks**.

## 30-second map

| I want… | Go here |
|--------|---------|
| **All inventory (Excel)** | `master_catalog.csv` (one file — filter `status`) |
| **A unit’s photos/specs** | `inventory/units/<UNIT_ID>/` |
| **What still needs shipping** | `orders/need-to-ship/` |
| **Label PDFs** | `orders/labels/` |
| **Buyer question alerts** | `buyers/alerts/` |
| **Drop new photos** | `intake/drop-photos-here/` |
| **Shelf map** | `inventory/shelves/` |
| **Scripts / .env** | `tools/` |

## Top level (target)

```
S-Mart/
  START_HERE.txt          ← read first
  LAYOUT.md               ← this file
  master_catalog.csv      ← ONLY master rollup (laptops + RAM + …)

  inventory/              ← stock on hand
    units/                ← every unit folder (flat: one folder per unit_id)
    catalog.csv           ← source-of-truth rows (code reads/writes this)
    shelves/              ← laptop shelf slots

  orders/                 ← sold → ship
    need-to-ship/         ← one .txt alert per unit waiting on label
    labels/               ← purchased label PDFs

  buyers/                 ← messages / offers / thank-you state
    alerts/               ← unanswered buyer questions
    state/                ← JSON dedupe (best offer, thank-you, Q&A)

  intake/                 ← photo pipeline
    drop-photos-here/     ← put new batches here
    working/  done/  failed/  logs/
    email-state/          ← IMAP processed Message-IDs (do not delete)
    needs-attention/      ← quarantine (retakes, dupes, hold, …)

  brand/   templates/   tools/   docs/
```

## Source of truth (important)

1. **Unit folders** `inventory/units/<id>/` — photos, specs, shipping notes.
2. **`inventory/catalog.csv`** — row-level SoR the tools write.
3. **`master_catalog.csv`** — Excel rollup of (2); rebuilt after intake/sync. **Not** a second inventory.

There is **no** `master_components.csv` / `master_catalogue.csv` / `master_catalog_updated.csv`.

## What we removed / renamed (mental model)

| Old | New |
|-----|-----|
| `Catalog/AMD/.../units/X` labyrinth | `inventory/units/X` (flat) |
| `Catalog/**/catalog.csv` gens | single `inventory/catalog.csv` |
| `_Processing/shipping_alerts` | `orders/need-to-ship/` |
| `Shipping/Labels` | `orders/labels/` |
| `_Processing/buyer_question_alerts` | `buyers/alerts/` |
| `_Processing/ebay_messaging` | `buyers/state/` |
| `_Processing/inbox` | `intake/drop-photos-here/` |
| `_NeedsAttention/*` | `intake/needs-attention/` |
| `_Processing/email_state` | `intake/email-state/` |
| Root docs CS_TOKEN_*.md | `docs/` |

## Email “lot” rule
- With `~~~~~` sections: word **lot** in a section → that section’s images = one unit.
- No delimiters: **lot** in subject/body → **all** email images = one unit.
Catalog: `is_lot=true`, `lot_piece_count`, `qty_on_hand=1`, one `list_price`
(`config_key` starts with `lot|`).

## Shipping status in ≤2 clicks

1. Open `orders/need-to-ship/` — files = units that still need a label/print attention.  
2. Or open `master_catalog.csv` → filter `status=sold` and look at `tracking_number`, `ship_carrier`, `shipped_date`, `ebay_order_fulfillment_status`.

Tracking is pulled from **eBay Fulfillment** even when Logistics purchase is gated off.

Logistics auto-buy/print stay **off** until you turn them on in `tools/.env`.

## Marketplace deletion (PC off)
Host queues + ACKs eBay; desktop drains on `run_intake` start. Details: `docs/fulfillment-and-deletion.md`.
