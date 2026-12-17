# Discord #intake channel

Staff drop photos (and a line of text) in `#intake`. The bot runs the **same pipeline as the mail intake** (VL multi-crop, `envelope_core` fill, units HTTP API) and
sends the draft to the existing `#listings` thumbs-up gate. Nothing is listed: `EBAY_LIST_ENABLED=0` and `EBAY_SELL_PATCH_ENABLED=0` stay as they are, and intake
never calls eBay.

Grammar for the message text: [discord-intake-grammar.md](./discord-intake-grammar.md).

## What the user sees

1. **Upload** photos (+ optional text) in `#intake`. The bot opens a thread on the message and replies with what it understood: how the text was split, which block is a lot (and the price maths), overrides, and every warning.
2. Each item gets a **unit thread** with a card (state, price, qty, condition, category, photos, ONE `Warning: Missing: ...` line, price source, overrides, blocking problems) and buttons. A single-item upload reuses the upload thread; a multi-item upload gets one thread per item and links them in the reply. Items the vision model splits out of one photo get their own thread too, announced in the parent thread.
3. When an item is complete it goes to the **approval gate** in `#listings` (`listing-draft-approval.ts`) and the unit gets `status=pending_approval`. Staff press **Approve for listing** (or react 👍) to set `status=ready_to_list`; **Reject** (or ❌) sets `held`. Listing stays gated; the thread says "Listing is gated: nothing was listed".
4. A **pinned status board** embed in `#intake` lists every unit in flight: state, title, missing fields, photo-problem codes, and a link to its thread. It updates itself (default every 15 s, and right after edits). `/intake status` shows the same list privately.
5. **Fixing things** happens in the unit thread (photos, `field:value`, buttons). See section "Fix it in the thread" below.

States: `received` -> `cropping` -> `reading` -> `drafted` -> `awaiting thumbs-up` -> `approved -> #listings` -> `listed`; plus `needs attention` (only fatal: no usable photo, unreadable photo, failed vision agent, pipeline/API error), `held` (staff ❌) and `skipped`.
They are derived from the unit in the units API (`ebay_sync_meta.intake.state` plus `status` / `ebay_item_id`), so a gateway or worker restart loses nothing.

## Architecture

```text
Discord  <->  discord-gateway.ts  (Node: events, threads, cards, buttons, modals, board, /intake)
                 |  intake-gateway.ts / intake-ui.ts / intake-client.ts / intake-runtime.ts
                 |  HTTP 127.0.0.1:8788 + Bearer
              discord_intake_server.py  (Python worker)
                 |  discord_intake.py  IntakeEngine
                 |    intake_grammar -> lot_rules -> vl_crop -> unit_envelope/envelope_core
                 |  units_api.py  (the S-Mart units HTTP API; no Postgres, no eBay)
              Units HTTP API (state store)
```

* The **gateway** owns everything Discord. It downloads attachments (Discord CDN hosts only, size capped) into the spool dir and hands the worker local paths.
* The **worker** owns the pipeline. It reads spool files (paths must resolve inside `INTAKE_SPOOL_DIR`), runs VL, and talks to the units API only. It runs the pipeline in a small thread pool and returns immediately after creating the `received` units.
* **State store = sidecar + units API.** The live units API 4025s (`json_valid`) on any PATCH body that carries `ebay_sync_meta`, so the worker never PATCHes JSON columns for its own bookkeeping. Per-unit state (`intake`: state, plan, job, problems, photo order, thread/card/draft ids, agent job ids, VL result, photo urls/count; `intake_overrides`) lives in `INTAKE_STATE_DIR/<source_item_id>.json` (default `<spool parent>/state`, atomic writes, survives restarts). Only scalar columns (status, qty_on_hand, list_price, title, ...) go to the API, and that PATCH must succeed. The envelope JSON columns (`ebay_inventory_item`, `ebay_offer`, ...) are written in a separate best-effort PATCH; a failure there is recorded as `intake.envelope_error` and never fails the unit. Units are found by `source_item_id`/`sku`/numeric id, never by meta. A unit whose meta still sits server-side (e.g. 63/64) is migrated into the sidecar on its first write. `INTAKE_META_STORE=api` restores the old behaviour. The board is `GET /v1/units?source=discord` with sidecar state overlaid. Enqueue to the cursor_agent queue happens before any state write and does not depend on one.
* **Loud failures.** A crash in `process_unit` logs one line (`process_unit <id> failed: ...`) and marks the card `needs_attention` with the reason; `cursor_agent` requested without `CURSOR_API_KEY` is a startup `CONFIG ERROR` and the same card error; a `received` unit nothing is processing for `INTAKE_STALL_SECONDS` (120) is re-queued by a sweeper (every 30 s). `GET 127.0.0.1:8788/healthz` shows `config` (provider, `cursor_api_key` bool, queue/state dirs, `config_errors`), `pipeline` (in flight / waiting) and `agents` counts.
* **Worker environment.** `s-mart-intake-worker.service` loads `EnvironmentFile=-/opt/s-mart-discord-ops/.env` (the `-` makes a missing file silent; systemd ignores `export KEY=v` lines and mis-parses inline comments) and the worker also reads the same file itself at start (`export`, quotes and ` # comments` handled), so `CURSOR_API_KEY` / `INTAKE_AGENT_QUEUE_DIR` / `MAIL_INTAKE_VL_PROVIDER` come from that one file. Without provider `cursor_agent` plus a key there is no agent queue, so an empty queue is expected; the startup log says which.

* **Same pipeline as mail**: payload construction, VL expansion and enrichment are shared code (`mail-intake/intake_shared.py`); `tests/test_poller_payload.py` and `tests/test_intake_engine.py::SharedPipelineParityTests` pin that both produce the same listing policy, pricing and offer shape. Unit ids are `ITEM_DISC_<hash>_<block>[c<n>]` / `LOT_DISC_...`, `source=discord`, `source_item_id=discord-<message>-item|lot-<block>[c<n>]` (idempotent: re-sending the same message does not duplicate units).

Rules enforced (and tested): complete machines are individual SKUs; identical components bump qty on one listing; the word lot means one lot at 96.96951% of the stated value; several components in one photo without lot are cropped and sold individually; several photos in one non-lot block are the same item.

## Draft gate: name, price and photo

A unit becomes `drafted` (and from there goes to `#listings` for the staff thumbs-up, the review gate) only when it has a name, a real list price and at least one usable photo. Anything else stays `needs_attention` until staff fix it in the thread (for example `price:$55`); no draft card is posted without those three. The card and the draft carry at most ONE warning line, `Missing: list price, category, ...`, limited to fields worth flagging (title, list price, category, condition). **Package weight and dimensions are never estimated, defaulted, flagged or required for a draft**: they stay empty unless printed/stated (or an operator sets `MAIL_INTAKE_PKG_DEFAULTS_JSON`) and can be added later; the real eBay publish step applies its own rules (calculated shipping or a weight-based rate table needs a measured weight). Policy ids and location come from env and are not flagged.

* **Condition:** the agent/VL must judge `condition_id` + `condition_description` from the photo. The result schema rejects a null/missing title, `condition_id` or `condition_description`, so the agent retries with that feedback instead of handing over an incomplete item; `INTAKE_DEFAULT_CONDITION_ID` (default `USED_GOOD`) is only the fallback when the vision agent is disabled or fails entirely. If it still returns null the unit gets that default with a generic "judged from photos only" description.
* **Price:** seller price (`price:$N`, overrides, lot value) always wins. Otherwise, when `EBAY_CLIENT_ID`/`EBAY_CLIENT_SECRET` are in the worker env (and `INTAKE_PRICE_COMPS` is not `0`), `intake_comps.py` searches eBay Browse for active fixed-price listings of the item title (condition filtered) and applies the repo's pricing policy from `ebay/ebay/pricing.py` (cheapest comp minus `EBAY_PRICE_UNDERCUT`, never below the floor). The comps are stored on the unit (`intake.price_comps`), shown as **Price source** on the card and `price_source` on the draft, and reused on re-runs. Marketplace Insights (sold) needs restricted access and is not wired. The worker finds the `ebay` package in `S_MART_TOOLS_DIR` (default `/opt/s-mart/tools`). If comps fail or find nothing, `list_price` stays empty, the unit waits at `needs_attention` with `Missing: list price`, and staff set the price in the thread.
* `LISTING_DRAFT_REQUIRE_FIELDS` is off by default (`=1` re-enables the 👍 field gate); `EBAY_LIST_ENABLED` publishing keeps its own required-field check.
* A `400 no_editable_fields` on PATCH is treated as a successful no-op by the shared resolver (Python and TS).

## Overrides

`key:value` in the upload text or in a thread reply fully replaces the agent's value for that field **on that listing only**. The agent is told which fields to skip, anything it returns for them is dropped, derived fields (description, aspects, category by type) are computed from the override, and the override is recorded in `ebay_sync_meta.intake_overrides`. If every field the agent could fill is overridden, the vision read is skipped. Later edits replace earlier ones and record who did it. Re-reading never clobbers an override.

## Fix it in the thread

Edits go through the units API and re-run **only** the affected steps (asserted in `tests/test_intake_engine.py::StepMinimalEditTests`):

| Action | Steps that re-run |
| --- | --- |
| `field:value` text / Override field | overrides only (no VL, no media) |
| Photos: add | media upload only |
| Photos: replace (photo 1 untouched) | media only |
| Photos: replace photo 1 | media + read |
| Photos: retake all | crop + media + read |
| Re-run read | read only |
| Remove photo (not the cover) | media only |
| Remove the cover photo | media + read |
| Split into two items | media for both, read for the new item only |
| Merge items | media (photos move; the other item is skipped with `merged_into`) |
| Skip / Restore | none (Skip aborts a running pipeline) |
| `lot:no` / `lot:$300` | envelope/pricing only |

Rules: busy units refuse edits; listed units are read-only; editing an approved/held unit resets it to `draft` and re-posts the gate. A split-off or cropped unit does not inherit overrides, qty or price. Photo checks (Pillow, `INTAKE_BLUR_MIN`) and the vision model (`no_item`, `crop_failed`, blurry) are recorded on the unit but never block it and are not shown as warnings; low resolution (`too_small`) is ignored entirely (stock/test images are fine). Only `unreadable` (and no photo at all) is a blocking problem, posted once with **Retake / Override field / Skip**.

## Permissions

* Discord: the bot needs, in `#intake`: View Channel, Send Messages, Send Messages in Threads, Create Public Threads, Embed Links, Read Message History and Pin Messages (or Manage Messages) for the board pin. In `#listings`: the existing draft-gate permissions (Add Reactions). The Message Content intent is already required by the gateway.
* Who can use it: set `DISCORD_STAFF_ROLE_IDS` (same variable as the draft gate). Unset means any non-bot member of the guild. Buttons, modals, uploads, thread replies and `/intake status` all check it.

## Deploy on the VPS

The VPS has no checkout. Apply PR #1's tarball first (`docs/APPLY.md`, steps 0-7), then this add-on tarball
`deploy/s-mart-pr2-intake.tgz` (built by `scripts/make-intake-tgz.sh`; same `scp` + `sha256sum -c` flow as APPLY.md step 0).
It contains only the runtime files below, no `.env`, tests or `node_modules`.

```bash
ROOT=/opt/s-mart-discord-ops
cd /tmp && sha256sum -c s-mart-pr2-intake.tgz.sha256                  # s-mart-pr2-intake.tgz: OK
rm -rf /tmp/pr2 && mkdir /tmp/pr2 && tar -xzf /tmp/s-mart-pr2-intake.tgz -C /tmp/pr2
cd /tmp/pr2/s-mart-pr2-intake && sha256sum -c MANIFEST.sha256 | grep -v ': OK$' || echo "manifest OK"

# 1) worker + shared pipeline files (the mail poller imports intake_shared.py now, so the .py files travel together)
install -d -m 0750 "$ROOT/intake/spool"                                    # same service user as the gateway (it writes, the worker reads)
systemctl stop s-mart-mail-intake.timer
cp -a mail-intake/*.py mail-intake/requirements.txt mail-intake/env.mail-intake.example "$ROOT/mail-intake/"
cp -a mail-intake/systemd/s-mart-intake-worker.service /etc/systemd/system/
python3 -c "import PIL" 2>/dev/null || pip3 install -r "$ROOT/mail-intake/requirements.txt"   # Pillow: photo checks
python3 -m py_compile "$ROOT"/mail-intake/*.py && echo "python compiles"
systemctl daemon-reload
systemctl enable --now s-mart-intake-worker.service
systemctl start s-mart-mail-intake.timer
curl -s http://127.0.0.1:8788/healthz                                      # vl / api_token / gates; no secrets

# 2) gateway (adds /intake and the #intake handlers)
cp -a discord-ops/gateway/. "$ROOT/gateway/"
mkdir -p "$ROOT/fixtures" "$ROOT/docs" && cp -a fixtures/intake "$ROOT/fixtures/" && cp -a docs/intake "$ROOT/docs/"
(cd "$ROOT" && npx tsc --noEmit)
# .env additions (see discord-ops/.env.example): DISCORD_CHANNEL_INTAKE=<channel id>, INTAKE_SPOOL_DIR, INTAKE_WORKER_URL
systemctl restart s-mart-discord-gateway.service                     # re-registers slash commands, now incl. /intake
curl -s http://127.0.0.1:8787/healthz                                      # intake: true
```

Keep `EBAY_SELL_PATCH_ENABLED=0` and `EBAY_LIST_ENABLED=0` in the VPS `.env`.

Smoke test (no listing can happen): post one photo with `qty:2 price:$40` in `#intake`; check the reply, the thread card, the board embed, `/intake status`, and that a draft appears in `#listings` once the card is complete. Reply `price:$45` in the thread: the card changes, the old draft is marked superseded and a new one is posted.

The worker uses the same `MAIL_INTAKE_VL_*` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` settings as the mail intake for vision, and the same `EBAY_*_POLICY_ID` / `MERCHANT_LOCATION_KEY` values for the offer shape. With no VL key the units are still created and drafted (title missing is the one warning).

## Approval lock (approved items are edit-only in #listings)

The moment staff approve a draft (button or 👍) the intake thread card is rewritten to **APPROVED -> #listings** with every button stripped (Re-run, Override, Remove photo, Split, Merge, Retake, Skip). Any later intake action on that unit is refused with `already approved, edit via #listings`: buttons, modals, photo-choice buttons, `field:value` replies and photo uploads in the thread. The refusal is enforced twice: in the gateway (the draft gate's decision applies instantly, before the unit status lands) and in the intake worker by unit status (`ready_to_list`/`live`/`listed`), so a stale button or a direct worker call cannot split or edit an approved item. Approved items live in `#listings` (edit buttons / `/listing id:<id>`); `#approvals` stays for listing-change proposals. Rejecting (❌ / **Reject**) sets `held`, which unlocks intake: edit it and a fresh draft is posted. Once the units status confirms the approval, it (not the gateway's memory) decides, so an operator who resets a unit's status to `draft` re-opens it for intake after a 2 minute grace window.

## Cursor cloud agent vision, and publish after the thumbs-up

Set `MAIL_INTAKE_VL_PROVIDER=cursor_agent` and `CURSOR_API_KEY` (value only in the VPS `.env`) and both `#intake` and the mail poller use a
Cursor cloud agent for the photo work instead of a vision API: crop boxes, item type, lot flag, brand/MPN/UPC, aspects, condition,
condition description (both required: judged from the photo), suggested title and description text. Package weight/size is only read when printed on the item or stated, never estimated, and the agent does not suggest a price (eBay comps do).

```
#intake upload / mail with the subject keyword
      |  (qualification stays deterministic: keyword / hex token / image count; no agent involved)
      v
  durable queue (INTAKE_AGENT_QUEUE_DIR/jobs/*.json, photos in files/<job>/)   Discord priority 0, mail priority 1
      |  drained by the runner thread inside s-mart-intake-worker (CURSOR_AGENT_CONCURRENCY agents at a time)
      v
  POST /v1/agents  (repo-less run, images attached, deterministic agentId)  ->  poll the run  ->  strict JSON reply
      |  validated against the schema below; invalid reply = retry with the validation error fed back; backoff 15 s, 30 s, ... (cap 10 min)
      v
  job done -> the waiting unit resumes (same idempotent pipeline, now finding the result) -> draft built -> #listings thumbs-up
  job failed after CURSOR_AGENT_MAX_ATTEMPTS -> unit goes to "needs attention" with an `agent_failed` problem,
      the board line shows `agent: failed after N tries: ...`, the thread gets Re-run read / Override field / Retake / Skip
```

* **Nothing blocks.** A unit waiting for its agent shows `cropping`/`reading` plus `agent: queued | reading photos | waiting to retry (try 2)` on the card and board. A restart loses nothing: queued jobs are on disk, a running job is re-attached through its deterministic agent id, finished jobs resume their units on startup.
* **Mail** messages whose job is not finished are left unprocessed (no state mark) and picked up by the next poll; a permanently failed job lets the message through without crops/enrichment plus a note. Dry-run never enqueues.
* **Re-run read** bumps a nonce, which makes a new job (a failed job is never retried silently forever). Overridden fields are listed in the prompt (`skip_fields`) and dropped from the result again; a lot with every readable field overridden never calls an agent.
* **Result schema (version 1, validated, unknown keys dropped, nothing coerced):** `photos[]` one entry per photo with `quality` (`ok|blurry|dark|no_item|other`), `items[]` each with `photo_numbers`, `crop_box` (normalized `[x0,y0,x1,y1]`, required when one non-lot photo holds several items), `item_type`, `is_lot` (a lot is exactly one item), `title` (<=80), `brand`, `mpn`, `upc`, `aspects`, `condition_id` (eBay enum), `condition_description`, `description_text`, `package` (weight + dimensions with units), `confidence`. Blurry/dark/no_item photos become the usual photo problems on the unit thread.
* **API shape used** (Cloud Agents API v1, from the public docs; no live call was made while building this): Basic auth with `CURSOR_API_KEY`, `POST /v1/agents` with `prompt.text`, `prompt.images[]` (base64 + `mimeType`, at most 5 per agent, photos are downscaled to 1600 px JPEG first) and no `repos` (the agent only reads the photos; the prompt forbids tools); the client-chosen `agentId` makes a relaunch after a crash idempotent (`409 agent_id_conflict` re-attaches); the run is polled at `GET /v1/agents/{id}/runs/{runId}` until `FINISHED` and its `result` text is parsed; finished agents are deleted unless `CURSOR_AGENT_KEEP=1`. A lot with more than 5 photos sends a representative sample (cover first).
* `CURSOR_API_KEY` is read from the environment only. It is never written to job files, logs, `/healthz`, the board or Discord (`/healthz` reports queue counts and `keyed: true|false`).
* Mail-only box: `python3 mail-intake/agent_vl.py --env-file <env>` drains the same queue (`--once`, `--status`, `--requeue-failed`); the Discord worker already does it, so normally you run nothing extra. The mail poller and the worker must see the same `INTAKE_AGENT_QUEUE_DIR` and both need `MAIL_INTAKE_VL_PROVIDER=cursor_agent` + `CURSOR_API_KEY`.

### After the thumbs-up: publish to S-Mart and eBay

Nothing publishes without a staff decision. **Approve for listing** (or `👍`) on the `#listings` draft card runs, in this order: required-field check, unit status `ready_to_list`
(units API), then (only when `EBAY_LIST_ENABLED=1`) `gateway/ebay-sell-publish.ts`:

1. refuses without a recorded approver; reads the unit row; if it is already `live` with an `ebay_item_id` it stops (idempotent, no eBay call);
2. builds the inventory item and offer from the unit row (promoted columns win over the envelopes), takes policy ids / merchant location from `EBAY_FULFILLMENT_POLICY_ID`, `EBAY_PAYMENT_POLICY_ID`, `EBAY_RETURN_POLICY_ID`, `EBAY_MERCHANT_LOCATION_KEY` when the envelope lacks them (`python3 -m ebay.discover_config` finds the values), and sends the unit photos as public URLs under the API origin (`S_MART_MEDIA_BASE` overrides);
3. looks up an existing offer (`ebay_offer_id`, else by sku): an offer that is already `PUBLISHED` is reconciled, nothing is re-sent; otherwise `PUT inventory_item/{sku}`, `POST offer` (or `PUT offer/{id}`), saves `ebay_offer_id` on the unit immediately, then `POST offer/{id}/publish`;
4. patches the unit: `status=live` (`LISTING_PUBLISHED_STATUS`), `ebay_sku`, `ebay_offer_id`, `ebay_item_id`, `ebay_offer_listing`, and `ebay_sync_meta.publish` with `listing_url` (`https://www.ebay.com/itm/<id>`), `store_url` (from `S_MART_STORE_URL_TEMPLATE`), `published_at`, `approved_by`;
5. edits the draft card to **LIVE** with both links and posts them in the unit thread; the board shows both links.

A failure leaves the card **PUBLISH FAILED** with eBay's error text; **Retry publish** (or another `👍`) retries and never creates a second offer or listing. If eBay went live but the unit PATCH failed, the next `👍` reconciles from the `PUBLISHED` offer without publishing again. `LISTING_PUBLISH_CALLBACK_URL`, when set, still takes precedence over the native publisher.

## Unit keys when the API stores `unit_id` NULL

Live rows have `unit_id` NULL; the numeric `id` is the working key. Intake still mints a `unit_id` on POST
(`ITEM_DISC_...`, also embedded in `config_key`), but it never uses it afterwards: `IntakeEngine._post` takes the numeric id from the POST
response (falling back to a GET), and that id (`ref_of(row)` = stored `unit_id`, else numeric `id`) is what the worker returns as `unit_id`
to the gateway, what thread/card/board state is keyed by, and what every later GET/PATCH/media call uses. `UnitsApi` caches
minted id / `source_item_id` / `config_key` tail -> numeric id after POST and resolves unknown refs through the list API. The board rows also
carry `id` and `minted_id`; the gateway falls back to `id` when a row has no usable `unit_id` and accepts `#60`, `60` or the minted id when you type a merge target.

## Known limits and open risks

* **Media delete route**: removing/replacing a photo calls `DELETE /v1/units/{id}/media/{mid}`. If the API has no such route (`404/405`), the worker falls back to a soft remove (drops the URL from `product.imageUrls` and records the media id in `intake.removed_media`; the file stays in the API's storage). Confirm the route against the API and drop the fallback once it exists.
* **Skip uses `status=held`** (override with `INTAKE_SKIP_STATUS`) plus `intake.state=skipped`, because the units API has no known `skipped` status. A staff ❌ on the gate also sets `held`; the two are told apart by `intake.state`.
* **Pending drafts persist** in `GATEWAY_STATE_DIR/drafts.json`. If a card is ever lost, units still `pending_approval` are re-posted to `#listings` and `/approve` lists them ("no live card"); a click on a card the gateway no longer tracks is answered with an ephemeral explanation.
* **PATCH column whitelist**: if the API rejects a PATCH with 400/422 the worker retries once without `config_key/photo_count/item_type` (same fallback `listing-edit.ts` uses). Fields the API silently ignores are filled by the fill-only verify step, as in mail intake.
* **Blur detection is a heuristic** (edge variance of a 512 px thumbnail, default threshold 40; a blur radius of about 8 px on a 1600 px photo trips it). It only decides whether to ask a human; tune `INTAKE_BLUR_MIN` from real uploads.
* **Store link**: the public S-Mart store item URL pattern is not known to this repo; set `S_MART_STORE_URL_TEMPLATE` (placeholders `{id}`, `{unit_id}`, `{sku}`, `{item_id}`). Without it the card shows only the eBay link and `status live`.
* **VL cost**: with VL on, the first read of each unit costs one VL call per unit (plus one crop call per single-photo non-lot block). Overridden fields reduce the prompt, a fully overridden unit costs none.
* The spool holds customer photos for `INTAKE_SPOOL_TTL_HOURS` (24 h); media that reached the units API is the durable copy.

## Ops alerts, status and smoke
Pipeline failures also raise one line in #agent-alerts (see `docs/discord-ops/ops-alerts.md`); `/status` shows worker health and the intake counts. Post-deploy checks: `docs/SMOKE.md`; known limits: `docs/KNOWN-GAPS.md`.
