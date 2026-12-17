# Apply PR #1 on the VPS (no checkout needed)

This PR adds: full units fields/envelopes in mail intake, the `/listing` and `/stock` gateway changes, and the read-only
eBay -> units backfill (`ebay.units_sync`). The VPS cannot clone this private repo, so everything ships as one tarball,
`deploy/s-mart-pr1-deploy.tgz`, that you copy over with `scp`. Nothing here needs git on the VPS.

Assumed VPS layout (same as the original deploy docs). Change the two variables in step 1 if yours differs:

| What | Path |
| --- | --- |
| Discord ops + mail-intake root | `/opt/s-mart-discord-ops` (`bot/ gateway/ evals/ mail-intake/ .env`) |
| eBay tools root (Python package `ebay`) | `/opt/s-mart/tools` |

Safe-by-default: this apply does **not** enable eBay writes. `EBAY_SELL_PATCH_ENABLED=0` and `EBAY_LIST_ENABLED=0` stay
as they are, and the sync is a dry run until you pass `--apply`.

All commands run as root on the VPS unless noted. Lines starting with `#` are comments.

---

## 0. Get the tarball onto the VPS

The tarball and its checksum are committed to the PR branch: `deploy/s-mart-pr1-deploy.tgz` and
`deploy/s-mart-pr1-deploy.tgz.sha256`.

**On your own machine** (any machine that can read the private repo; this is the only step that needs repo access):

```bash
git clone <your Origin remote for s-mart> s-mart && cd s-mart   # skip if you already have a clone
git fetch origin cursor/units-full-envelope-intake-sync-a0c6
git checkout cursor/units-full-envelope-intake-sync-a0c6
ls -l deploy/                                  # both files must be here
(cd deploy && sha256sum -c s-mart-pr1-deploy.tgz.sha256)     # prints: s-mart-pr1-deploy.tgz: OK

scp deploy/s-mart-pr1-deploy.tgz deploy/s-mart-pr1-deploy.tgz.sha256 root@203.0.113.10:/tmp/
```

No clone handy? Download both files in the Origin web UI, then run only the `scp` line from the folder you saved them in:

1. Open the PR: https://cursor.com/codebase/d-1337-edu/s-mart/pull/1 (sign in with your Cursor account).
2. Switch to the branch `cursor/units-full-envelope-intake-sync-a0c6` (the PR's branch link, or the repo's branch picker in the code browser).
3. Browse to the `deploy/` folder, open `s-mart-pr1-deploy.tgz`, and use the file view's Download / Raw action; repeat for
   `s-mart-pr1-deploy.tgz.sha256`. (The web file view may call it "Download" or show only "Raw"; either gives the exact bytes.
   If a browser tries to display the .tgz, use Save As.)
4. Check on your laptop before scp: `sha256sum -c s-mart-pr1-deploy.tgz.sha256` must print `OK`
   (macOS: `shasum -a 256 -c s-mart-pr1-deploy.tgz.sha256`).

The same files are also kept in the shared agent store at `docs/s-mart-pr1/`
(`s-mart-pr1-deploy.tgz`, `s-mart-pr1-deploy.tgz.sha256`, `APPLY.md`) if you can reach that instead. If you'd rather use `curl`, put the two files somewhere the VPS can fetch (a presigned URL or a private
host you control) and run on the VPS:
`curl -fL -o /tmp/s-mart-pr1-deploy.tgz "<url>" && curl -fL -o /tmp/s-mart-pr1-deploy.tgz.sha256 "<url>.sha256"`.
Do not paste a repo token into the VPS shell history.

If you rebuild it yourself (to confirm nothing changed): `./scripts/make-deploy-tgz.sh` in a checkout reproduces the same
bytes (the build is deterministic) and rewrites the `.sha256`.

## 1. Preflight on the VPS

```bash
ssh root@203.0.113.10

ROOT=/opt/s-mart-discord-ops          # discord-ops + mail-intake
TOOLS=/opt/s-mart/tools               # holds the `ebay` python package
cd /tmp && sha256sum -c s-mart-pr1-deploy.tgz.sha256        # expect: s-mart-pr1-deploy.tgz: OK

ls "$ROOT/gateway/discord-gateway.ts" "$ROOT/mail-intake/mail_intake_poller.py" "$TOOLS/ebay/auth.py"
python3 --version; node --version
systemctl list-units 's-mart-*' --all --no-pager        # note the exact gateway / agent / mail-intake unit names
```

Expected: the three `ls` paths print with no error; `sha256sum -c` says OK. If a path is missing, fix `ROOT`/`TOOLS` before
going on. (Pillow, needed by mail-intake, is checked in step 5.)

## 2. Back up (do this before touching anything)

```bash
TS=$(date -u +%Y%m%d-%H%M%S); BK=/opt/backups/pr1-$TS
umask 077; mkdir -p "$BK"; echo "$BK" > /opt/backups/pr1-latest.txt

# code + .env (NOT node_modules, NOT mail-intake/state: that is live poller state, left untouched)
tar -czf "$BK/discord-ops.tgz" -C "$ROOT" --exclude=node_modules --exclude=mail-intake/state .
tar -czf "$BK/tools-ebay.tgz" -C "$TOOLS" ebay
cp -a "$ROOT/mail-intake/state" "$BK/mail-intake-state"
ls -l "$BK"

# data snapshot of the units rows BEFORE any sync apply (for rollback of data). Needs the API token:
set -a; source "$ROOT/.env"; set +a
curl -fsS -H "Authorization: Bearer ${S_MART_API_TOKEN:-$S_MART_MCP_TOKEN}" \
  "${S_MART_API_BASE:-https://api.example.com/v1}/units?limit=200&offset=0" > "$BK/units-before.json"
python3 -c "import json,sys; d=json.load(open(sys.argv[1])); r=d if isinstance(d,list) else d.get('items') or d.get('units') or d.get('data'); print('units saved:', len(r))" "$BK/units-before.json"
```

Expected: `ls -l` shows `discord-ops.tgz`, `tools-ebay.tgz`, `mail-intake-state/`, `units-before.json`; the last line prints
`units saved: 20` (or your current count). Stop here if the curl fails: the token or base URL is wrong.

## 3. Unpack the tarball

```bash
rm -rf /tmp/pr1 && mkdir /tmp/pr1 && tar -xzf /tmp/s-mart-pr1-deploy.tgz -C /tmp/pr1
cd /tmp/pr1/s-mart-pr1-deploy
sha256sum -c MANIFEST.sha256 | grep -v ': OK$' || echo "manifest OK"       # expect: manifest OK
ls                                                                          # discord-ops docs ebay fixtures mail-intake MANIFEST.sha256
```

## 4. Install

Plain `cp` (no `rsync`, no deletes). Nothing below touches `.env`, `node_modules/`, or `mail-intake/state/`.

```bash
cd /tmp/pr1/s-mart-pr1-deploy

# 4a. mail-intake (the .py files travel together; the vendored envelope_core.py is required)
systemctl stop s-mart-mail-intake.timer
cp -a mail-intake/*.py mail-intake/requirements.txt mail-intake/env.mail-intake.example "$ROOT/mail-intake/"

# 4b. discord gateway + bot + evals
cp -a discord-ops/gateway/. "$ROOT/gateway/"
cp -a discord-ops/bot/.     "$ROOT/bot/"
cp -a discord-ops/evals/.   "$ROOT/evals/"
cp -a discord-ops/package.json discord-ops/package-lock.json discord-ops/tsconfig.json "$ROOT/"
mkdir -p "$ROOT/fixtures" && cp -a fixtures/envelope "$ROOT/fixtures/"      # the TS selftest reads these
(cd "$ROOT" && npm install --no-audit --no-fund)

# 4c. eBay tools: the three modules this PR adds/changes
cp -a ebay/ebay/envelope_core.py ebay/ebay/units_sync.py ebay/ebay/sync.py "$TOOLS/ebay/"

# 4d. docs (optional, handy on the box)
mkdir -p "$ROOT/docs" && cp -a docs/. "$ROOT/docs/"
```

## 5. Verify before restarting anything

```bash
# python: Pillow for mail-intake (installs it if missing), then both envelope_core copies must be identical and import cleanly
python3 -c "import PIL" 2>/dev/null || pip3 install -r "$ROOT/mail-intake/requirements.txt"
cmp "$ROOT/mail-intake/envelope_core.py" "$TOOLS/ebay/envelope_core.py" && echo "envelope_core identical"
python3 -m py_compile "$ROOT"/mail-intake/*.py "$TOOLS"/ebay/{envelope_core,units_sync,sync}.py && echo "python compiles"
(cd "$TOOLS" && python3 -m ebay.units_sync --help | head -3)

# typescript: typecheck + all selftests (offline, no secrets, no network)
cd "$ROOT" && npx tsc --noEmit && npm run -s selftest
```

Expected:

```
envelope_core identical
python compiles
usage: python3 -m ebay.units_sync [-h] [--dry-run | --apply]
                                  [--unit-id UNIT_ID] [--limit LIMIT]
...
ok envelope-core (fixtures + round-trip)
ok unitMissingForReady
ok listing-edit fields
listing-edit.selftest: ok
stock-slash.selftest: ok
ok stock-slash units enrichment
...
[ok] verify-ed25519.selftest passed
```

`tsc` prints nothing on success. If anything fails, stop and go to **Rollback**.

## 6. Environment keys (`$ROOT/.env`)

Never paste values into chat; edit on the VPS only. Check which keys are present (names only, no values):

```bash
for k in S_MART_API_TOKEN EBAY_CLIENT_ID EBAY_CLIENT_SECRET EBAY_REFRESH_TOKEN \
         EBAY_SELL_PATCH_ENABLED EBAY_LIST_ENABLED LISTING_DRAFT_REQUIRE_FIELDS \
         EBAY_FULFILLMENT_POLICY_ID EBAY_PAYMENT_POLICY_ID EBAY_RETURN_POLICY_ID EBAY_MERCHANT_LOCATION_KEY \
         MAIL_INTAKE_ENRICH MAIL_INTAKE_VL_API_KEY; do
  grep -qE "^$k=.+" "$ROOT/.env" && echo "set      $k" || echo "MISSING  $k"
done
```

| Key | Needed for | Value |
| --- | --- | --- |
| `S_MART_API_TOKEN` | gateway, intake, sync (units API) | already set (alias `S_MART_MCP_TOKEN` also works) |
| `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET`, `EBAY_REFRESH_TOKEN` | the sync's read-only eBay GETs | existing eBay app credentials. If they live in another file (for example `$TOOLS/.env`), `source` that file too in step 8 |
| `EBAY_SELL_PATCH_ENABLED` | Sell revise gate | **`0`** (leave) |
| `EBAY_LIST_ENABLED` | marketplace list gate | **`0`** (leave) |
| `LISTING_DRAFT_REQUIRE_FIELDS` | draft thumbs-up refuses incomplete units | unset or `1` (default on) |
| `EBAY_FULFILLMENT_POLICY_ID`, `EBAY_PAYMENT_POLICY_ID`, `EBAY_RETURN_POLICY_ID`, `EBAY_MERCHANT_LOCATION_KEY` | intake copies them into `ebay_offer`; unset = listed in `intake_missing` | your eBay business policy ids / inventory location key |
| `EBAY_MARKETPLACE_ID` | optional | `EBAY_US` |
| `EBAY_CATEGORY_LAPTOP` / `_RAM` / `_SSD` | optional overrides | defaults `177` / `170083` / `175128` |
| `MAIL_INTAKE_ENRICH` | VL fills title/aspects/condition/package per unit | `1` to turn on (off by default); needs `MAIL_INTAKE_VL_API_KEY` (or `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`) |
| `MAIL_INTAKE_PKG_DEFAULTS_JSON` | optional operator package defaults when no label shows weight/size | e.g. `{"ram":{"weight":{"value":1,"unit":"OUNCE"},"dimensions":{"length":6,"width":3,"height":1,"unit":"INCH"}}}` |
| `MAIL_INTAKE_VERIFY_FILL` | read-back + fill-only PATCH after each unit | default on; `0` to disable |
| `MAIL_INTAKE_DEFAULT_CONDITION` | `condition_raw` text | default `Used` |

Add missing ones with `nano "$ROOT/.env"` (keep `chmod 600`). Intake and the gateway pick up `.env` on their next start.

## 7. Restart services

```bash
systemctl start s-mart-mail-intake.timer
# restart whichever of these exist (names from step 1; the agent unit name varies):
systemctl restart s-mart-discord-gateway.service
systemctl restart s-mart-discord-agent.service 2>/dev/null || systemctl restart s-mart-agent.service 2>/dev/null || true
systemctl --no-pager --full status s-mart-discord-gateway.service | head -12
systemctl list-timers 's-mart-mail-intake*' --no-pager
journalctl -u s-mart-discord-gateway.service -n 30 --no-pager
```

Expected: gateway `active (running)`, timer listed with a next run, no stack traces in the log.
Optional intake smoke (runs one poll now, then read the end of the log):
`systemctl start s-mart-mail-intake.service; journalctl -u s-mart-mail-intake.service -n 60 --no-pager`.
For a unit it creates you should see a `fields` result with `coverage_missing` listing only what is genuinely unknown yet
(`ebay_item_id`, `ebay_offer_id`, `ebay_offer_listing`, `ebay_product_compatibility`, and anything VL/policies could not fill).

Discord smoke: `/stock category:ram` shows `qty=N $price` per row and `missing N` where fields are empty; a `/listing` card,
after Checkout, shows two button rows (Title/Price/Qty/Status and Description/Condition/Category/Specifics/Package).

## 8. eBay -> units backfill: dry run, then 1 unit, then 3

The sync only **reads** eBay (GET inventory_item, offer, product_compatibility) and only **writes** through the units API,
and only when you pass `--apply`. Run from the tools root with the env loaded:

```bash
set -a; source /opt/s-mart-discord-ops/.env; set +a
cd /opt/s-mart/tools
```

### 8a. Dry run, all units (writes nothing)

```bash
python3 -m ebay.units_sync --dry-run --report /tmp/units-sync-dry.json
```

If your 20 live rows have no `ebay_sku` / `ebay_offer_id` yet, every unit is skipped. That is expected, and it means the
unit has no eBay identity to look up:

```
{
  "mode": "dry-run",
  "units_seen": 20,
  "outcomes": { "skipped": 20 },
  "coverage": { "qty_on_hand": { "before": 0, "after_if_applied": 0, "of": 20 }, ... },
  "units": [ { "unit_id": "ITEM_MAIL_AAAAAA_1", "id": 99, "outcome": "skipped", "reason": "no_ebay_identity" }, ... ]
}
```

Give the sync the identity for units that are already on eBay. List the SKUs eBay has (read-only), then write a small JSON
map `{"<unit_id>": "<ebay sku>"}`; use `"offer:<offerId>"` instead of a SKU if you only know the offer id:

```bash
python3 -m ebay.units_sync --list-skus | python3 -c "import json,sys; [print(i['sku'], '|', i['quantity'], '|', i['title']) for i in json.load(sys.stdin)]"

cat > /tmp/sku-map.json <<'EOF'
{
  "RAM_CRUCIAL_16GB_3200_7F153E": "RAMCRUCIAL16GBDDR43200SODIMMCL2216DDR432007F153E2D"
}
EOF
python3 -m ebay.units_sync --dry-run --sku-map /tmp/sku-map.json --report /tmp/units-sync-dry.json
```

Units not in the map and without an identity stay `skipped` (that is correct: they are not on eBay). Expected shape for
a mapped unit (abridged):

```
{
  "mode": "dry-run",
  "units_seen": 20,
  "outcomes": { "would_patch": 1, "skipped": 19 },
  "coverage": {
    "qty_on_hand":     { "before": 0, "after_if_applied": 1, "of": 20 },
    "list_price":      { "before": 0, "after_if_applied": 1, "of": 20 },
    "ebay_sku":        { "before": 0, "after_if_applied": 1, "of": 20 },
    "ebay_offer_id":   { "before": 0, "after_if_applied": 1, "of": 20 },
    "ebay_item_id":    { "before": 0, "after_if_applied": 1, "of": 20 },
    "description_html":{ "before": 0, "after_if_applied": 1, "of": 20 },
    "item_specifics":  { "before": 0, "after_if_applied": 1, "of": 20 },
    "category_id":     { "before": 0, "after_if_applied": 1, "of": 20 },
    "ebay_inventory_item": { "before": 0, "after_if_applied": 1, "of": 20 },
    "ebay_offer":          { "before": 0, "after_if_applied": 1, "of": 20 },
    "ebay_offer_listing":  { "before": 0, "after_if_applied": 1, "of": 20 },
    "ebay_product_compatibility": { "before": 0, "after_if_applied": 1, "of": 20 },
    "ebay_sync_meta":      { "before": 0, "after_if_applied": 1, "of": 20 }
  },
  "units": [
    { "unit_id": "RAM_CRUCIAL_16GB_3200_7F153E", "id": 24, "outcome": "would_patch",
      "patch_fields": ["category_id", "description_html", "ebay_inventory_item", "ebay_item_id", "ebay_offer", "ebay_offer_id",
                       "ebay_offer_listing", "ebay_product_compatibility", "ebay_sync_meta", "item_specifics", "list_price",
                       "qty_on_hand", "..."],
      "drift": [ { "field": "title", "units": "Crucial 16GB DDR4-3200", "ebay": "Crucial 16GB DDR4-3200 SODIMM CL22 ..." } ],
      "notes": [] },
    { "unit_id": "ITEM_MAIL_AAAAAA_1", "id": 99, "outcome": "skipped", "reason": "no_ebay_identity" }
  ]
}
```

How to read it:
- `outcomes.would_patch` is the number of units it would write; nothing was written (`mode: dry-run`).
- `coverage.<field>.before -> after_if_applied` out of `of` units is the field-fill table you are trying to move.
- `drift` lists values where your units row (the system of record for title, qty, price) disagrees with eBay. The sync
  does not overwrite those unless you pass `--adopt-ebay-ops`. `status` is never touched.
- `/tmp/units-sync-dry.json` has the full PATCH bodies. Read at least one before applying. `notes` with `offer_id_not_found`
  or `inventory_item_not_found` means eBay has no such object for that identity: fix the sku-map entry.

Exit code `0` = fine, `3` = at least one unit errored (look for `"outcome": "error"`), `2` = no API token in the env,
`1` = eBay auth failure (check the three `EBAY_*` credentials).

### 8b. Apply to ONE unit

```bash
python3 -m ebay.units_sync --apply --sku-map /tmp/sku-map.json --unit-id RAM_CRUCIAL_16GB_3200_7F153E --report /tmp/units-sync-one.json
```

Expected: `"mode": "apply"`, `"outcomes": { "patched": 1 }`. Verify on the API:

```bash
curl -fsS -H "Authorization: Bearer $S_MART_API_TOKEN" \
  "${S_MART_API_BASE:-https://api.example.com/v1}/units/RAM_CRUCIAL_16GB_3200_7F153E" |
python3 -c "
import json,sys
r=json.load(sys.stdin); r=r.get('unit',r)
for f in ['qty_on_hand','list_price','ebay_sku','ebay_offer_id','ebay_item_id','description_html','item_specifics','category_id',
          'ebay_inventory_item','ebay_offer','ebay_offer_listing','ebay_product_compatibility','ebay_sync_meta']:
    v=r.get(f); print(('FILLED ' if v not in (None,'',{},[]) else 'EMPTY  ')+f)
print('status =', r.get('status'))"
```

Expected: every line `FILLED` (`ebay_product_compatibility` may legitimately be empty for items without compatibility),
and `status` unchanged. If the API dropped envelope keys (EMPTY on the five `ebay_*` envelopes while the columns filled),
stop and tell the dev: the API build does not accept envelopes yet. Rerun the same command: it must report
`"outcomes": { "unchanged": 1 }` (the sync is idempotent).

### 8c. Apply to 3 units

```bash
python3 -m ebay.units_sync --apply --sku-map /tmp/sku-map.json --limit 3 --report /tmp/units-sync-apply3.json
```

Note `--limit 3` takes the first 3 units the API returns, including ones that will be `skipped`. To target exact units use
`--unit-id A --unit-id B --unit-id C` instead of `--limit`. Expected: `"patched": 3` (or fewer plus skipped). Re-run the
identical command: expect `unchanged` for those units and zero PATCHes.

### 8d. Everything else (only after 8a-8c looked right)

```bash
python3 -m ebay.units_sync --apply --sku-map /tmp/sku-map.json --only-incomplete --report /tmp/units-sync-apply.json
```

Add `--pause 0.5` if eBay returns rate-limit errors (the reader already retries 429/5xx).

## 9. Rollback

Code (restores exactly what was there before; `.env` and `state` are inside/next to the backup too):

```bash
BK=$(cat /opt/backups/pr1-latest.txt)
systemctl stop s-mart-mail-intake.timer
tar -xzf "$BK/discord-ops.tgz" -C "$ROOT"            # overwrites files; .env restored from the backup copy
tar -xzf "$BK/tools-ebay.tgz" -C "$TOOLS"
# remove the files this PR added (harmless if left, but this returns the tree to the old shape)
rm -f "$ROOT"/gateway/envelope-core.ts "$ROOT"/gateway/envelope-core.selftest.ts \
      "$ROOT"/gateway/listing-edit.fields.selftest.ts "$ROOT"/gateway/stock-slash.units.selftest.ts \
      "$ROOT"/gateway/ebay-sell-revise.roundtrip.selftest.ts "$ROOT"/gateway/listing-draft-approval.fields.selftest.ts \
      "$ROOT"/evals/listing-fields.eval.ts "$ROOT"/mail-intake/envelope_core.py "$ROOT"/mail-intake/unit_envelope.py \
      "$TOOLS"/ebay/envelope_core.py "$TOOLS"/ebay/units_sync.py
rm -rf "$ROOT/fixtures"
(cd "$ROOT" && npm install --no-audit --no-fund)
systemctl start s-mart-mail-intake.timer
systemctl restart s-mart-discord-gateway.service
systemctl restart s-mart-discord-agent.service 2>/dev/null || systemctl restart s-mart-agent.service 2>/dev/null || true
```

Data: `--apply` only fills fields and merges envelopes through the units API; it never deletes and never edits `status`.
To undo a sync apply, the pre-change rows are in `$BK/units-before.json`; PATCH the fields you want back (or ask the dev to
run a restore). The report of what was written is `/tmp/units-sync-apply*.json`. The eBay side is never modified by any step
here (Sell PATCH/list stay off).

## 10. Clean up

```bash
rm -rf /tmp/pr1 /tmp/s-mart-pr1-deploy.tgz /tmp/s-mart-pr1-deploy.tgz.sha256 /tmp/sku-map.json
```

Keep `$BK` for as long as you want the rollback option.
