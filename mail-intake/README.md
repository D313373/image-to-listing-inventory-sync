# Hostinger Mail intake worker (VPS)

Polls Hostinger Mail API for `intake@example.com`, applies S-Mart lot / VL rules, notifies Discord `#inventory` via the **local discord-gateway** (`POST /v1/notify`), and (when explicitly enabled) drafts units via inventory API + optional media upload.

**Apply steps + VPS commands:** [APPLY.md](./APPLY.md)  
**VL crop + lot pricing:** [VL-CROP.md](./VL-CROP.md)  
**Gateway replace notes:** [GATEWAY-PATCH.md](./GATEWAY-PATCH.md)

| Piece | Path |
| --- | --- |
| Poller | `mail_intake_poller.py` |
| Lot / block / machine rules | `lot_rules.py` |
| VL multi-item crop | `vl_crop.py` (default-on when keyed) |
| email_state | `email_state.py` → `state/processed_ids.json` (`unmark` / `unmark_uid` for surgical reprocess) |
| Gateway (notify) | `gateway/discord-gateway.ts` → copy to `/opt/s-mart-discord-ops/gateway/` |
| systemd | `systemd/s-mart-mail-intake.{service,timer}` |
| Discord `#intake` worker | `discord_intake_server.py` (loopback HTTP) + `discord_intake.py` (engine), `intake_grammar.py`, `intake_overrides.py`, `intake_shared.py` (shared with the poller), `units_api.py`; systemd `systemd/s-mart-intake-worker.service`; docs `../docs/intake/` |
| Env template | `env.mail-intake.example` |
| Webhook stub | `webhook_stub.py` (optional later) |
| Tests | `tests/test_lot_rules.py`, `tests/test_vl_crop.py`, `tests/test_source_item_id.py`, `tests/test_media_upload.py` |

**WRITE fix (MEC-38):** each unit POSTs `source=mail` + unique `source_item_id` (`mail-{uid}-lot-{n}…` or `mail-{uid}-item-{n}…`). Omitting it made the API store `ebay-` and 500 on `uq_inventory_source_item`. Hotfix + uid=17 reprocess: [APPLY.md](./APPLY.md) §0.

**Media (MEC-39):** with `MAIL_INTAKE_UPLOAD_MEDIA=1` (and WRITE on), after each successful `POST /v1/units` the poller resolves a **numeric** unit `id` then uploads Mail attachments and/or VL `crop_NN.jpg` blobs to `POST /v1/units/{id}/media` (field `file`). Default off. Backfill: `--backfill-media --uid N` ([APPLY.md](./APPLY.md) §7c).

**VL crop (MEC-41 / MEC-44):** multi items in one non-lot photo → individual draft units (crops). Lot keyword → one lot at ~96.96951% of stated value. Multi photos in a non-lot block → same item. **Machines** (laptops / whole systems) → always `individual_sku` (never multi-qty). **Identical components** → `bump_qty` on one listing. VL is **default-on** when an API key is present (`MAIL_INTAKE_VL_ENABLED=0` to force off). See [VL-CROP.md](./VL-CROP.md) + [APPLY.md](./APPLY.md) §7d.

**Strict filter:** subject must have **`inventory` OR 64-hex OR keywords** + ≥1 image, else silent skip (no Discord / no WRITE). See [INTAKE-FILTER.md](./INTAKE-FILTER.md) + [APPLY.md](./APPLY.md) §0b.

Base API: `https://api.mail.hostinger.com/api/v1/`  
Auth: `Authorization: Bearer` (`HOSTINGER_MAIL_API_TOKEN` or `EMAIL_API_TOKEN`)

Discord: poller never calls `discord.com` (Cloudflare 403/1010 on this VPS). It posts to `DISCORD_GATEWAY_NOTIFY_URL` (default `http://127.0.0.1:8787/v1/notify`) with `DISCORD_CHANNEL_BEARER`.
