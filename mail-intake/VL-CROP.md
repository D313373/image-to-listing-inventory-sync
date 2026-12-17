# Mail intake VL multi-item crop + lot pricing

**As of:** Fri Dec 4, 2026 (America/Los_Angeles) · MEC-41  
Prefs: Project `preferences.md` (2026-12-04 email intake).

Desktop `process_inbox` / VL crop source was **not** in Hostinger packs — this pack ships a clean env-gated VL module compatible with `mail_intake_poller.py`.

## Rules → draft units / media

| Email situation | Draft unit(s) | `item_type` / ids | Media uploaded |
| --- | --- | --- | --- |
| Block contains word **lot** | **One** lot unit (all images in block) | `lot` · `mail-{uid}-lot-{n}` · `LOT_MAIL_*` | All block attachments |
| Lot + stated `$` / asking price | Same lot unit with `list_price` | `list_price = round(stated × 0.9696951, 2)` (~96.96951%) | Same |
| Non-lot block, **multiple photos** | **One** component unit (same item) | `component` · `mail-{uid}-item-{n}` · `ITEM_MAIL_*` | All photos in block |
| Non-lot block, **one photo**, VL finds ≥2 components | **N** component units | one `ITEM_MAIL_*` per crop | `crop_01.jpg` … (not full pile) |
| Non-lot one photo, VL off / ≤1 component | **One** component unit | `ITEM_MAIL_*` | Original attachment |
| Delimiter `~~~~~` | Still splits blocks; lot keyword is per-block | — | — |

`qty_on_hand` stays **1** for lots (one lot listing). Specs include `is_lot`, `stated_lot_value`, `vl_label`, `vl_crop`.

## Env gate (no secrets in chat)

Default: VL **off**. Missing keys → no crash; keep whole photo as one unit + Discord/plan note.

```bash
MAIL_INTAKE_VL_ENABLED=0          # set 1 to allow VL
MAIL_INTAKE_VL_PROVIDER=openai    # openai | anthropic | stub
MAIL_INTAKE_VL_API_KEY=           # preferred; else OPENAI_API_KEY / ANTHROPIC_API_KEY
MAIL_INTAKE_VL_MODEL=             # default gpt-4o-mini or claude-sonnet-4-20250514
MAIL_INTAKE_VL_BASE_URL=          # optional OpenAI-compatible base (default api.openai.com/v1)
```

| Provider | Required | Behavior |
| --- | --- | --- |
| `openai` (default) | `MAIL_INTAKE_VL_API_KEY` or `OPENAI_API_KEY` | Chat Completions + image_url → JSON bboxes → Pillow crops |
| `anthropic` | `MAIL_INTAKE_VL_API_KEY` or `ANTHROPIC_API_KEY` | Messages API + base64 image |
| `stub` | none (flag only) | Always 1 whole-image component — **no** multi-crop (dry wiring) |

Also needs **Pillow** on the VPS (`pip install pillow`) for actual JPEG crops.

## Pipeline hook

1. `plan_lots` → photo blocks → base units (lot / same-item / single photo)  
2. `apply_vl_expansion` (poller) → if VL active and unit is non-lot + exactly one attachment → detect → if ≥2 boxes crop → replace with N units holding `media_blobs`  
3. `maybe_write_units` → `POST /v1/units` then optional `POST /v1/units/{numericId}/media` (blobs and/or Mail attachments)

## Files

- `vl_crop.py` — detect + crop + gate  
- `lot_rules.py` — blocks, haggle factor, expand helper  
- `mail_intake_poller.py` — `apply_vl_expansion`, write/media for blobs  
- Tests: `tests/test_vl_crop.py`, `tests/test_lot_rules.py`

Apply steps: [APPLY.md](./APPLY.md) §7d.
