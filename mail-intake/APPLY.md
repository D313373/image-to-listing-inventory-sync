# Apply Hostinger Mail intake on VPS

**As of:** Fri Dec 4, 2026 (America/Los_Angeles) · Tasks MEC-38 / MEC-39 / **MEC-41** (VL crop + lot pricing)  
**Mailbox:** `ops@example.com` · resourceId `ACc5d54300b5da2dc3d9fcf35e4645`  
**Install root:** `/opt/s-mart-discord-ops/mail-intake` (shares Discord ops `.env`)

## What you get

- Poller: Hostinger Mail API → lot / VL plan → **dry-run** Discord `#inventory` notify
- Discord notify via **local** `discord-gateway` `POST /v1/notify` (not `discord.com` from Python — Cloudflare 403/1010)
- Idempotent `email_state` (`processed_ids.json`) — do **not** wipe with inventory
- systemd **timer** (2 min) first; webhook stub optional later
- **No inventory invent** until `MAIL_INTAKE_DRY_RUN=0` + `MAIL_INTAKE_WRITE_UNITS=1` after `POST /v1/units` verified
- WRITE path sends `source=mail` + stable unique `source_item_id` per unit (`mail-{uid}-lot-{n}…` / `mail-{uid}-item-{n}…`) — never bare `ebay-`
- Optional media: `MAIL_INTAKE_UPLOAD_MEDIA=1` → after unit create, upload Mail attachments and/or VL `crop_NN.jpg` → multipart `POST /v1/units/{id}/media`
- Optional VL: `MAIL_INTAKE_VL_ENABLED=1` + API key → multi-component photos split into individual drafts ([VL-CROP.md](./VL-CROP.md), §7d)

Gateway file replace details: [GATEWAY-PATCH.md](./GATEWAY-PATCH.md)  
**Intake filter (sha256 + images):** [INTAKE-FILTER.md](./INTAKE-FILTER.md)

## 0b) HOTFIX — stop false WRITE/Discord on Stripe/PayPal (strict filter)

**Symptom:** Discord `#inventory` WRITE notices for verify emails with `plan=empty lots=0 images=0`.  
**Fix:** subject must have **`fuckshit` OR 64-hex OR keywords** + **≥1 image**; otherwise silent `skipped_not_intake` (no Discord, no WRITE).

```bash
# STOP timer first
systemctl stop s-mart-mail-intake.timer
systemctl stop s-mart-mail-intake.service 2>/dev/null || true

# Deploy updated pack (includes intake_filter.py)
tar -xzf /tmp/hostinger-mail-intake.tgz -C /opt/s-mart-discord-ops/mail-intake --strip-components=1

ENV=/opt/s-mart-discord-ops/.env
grep -q MAIL_INTAKE_STRICT "$ENV" || cat >> "$ENV" <<'EOF'
MAIL_INTAKE_STRICT=1
MAIL_INTAKE_REQUIRE_IMAGES=1
MAIL_INTAKE_MIN_IMAGES=1
MAIL_INTAKE_REQUIRE_SUBJECT_MARKER=1
MAIL_INTAKE_SUBJECT_MARKERS=fuckshit
MAIL_INTAKE_ACCEPT_SUBJECT_HEX=1
MAIL_INTAKE_MARK_NON_INTAKE=1
EOF
grep -q MAIL_INTAKE_SUBJECT_MARKERS "$ENV" || \
  echo 'MAIL_INTAKE_SUBJECT_MARKERS=fuckshit' >> "$ENV"
grep -q MAIL_INTAKE_ACCEPT_SUBJECT_HEX "$ENV" || \
  echo 'MAIL_INTAKE_ACCEPT_SUBJECT_HEX=1' >> "$ENV"
# While verifying, set MAIL_INTAKE_DRY_RUN=1 and MAIL_INTAKE_WRITE_UNITS=0
nano "$ENV"

cd /opt/s-mart-discord-ops/mail-intake
python3 -m unittest discover -s tests -v
set -a; source /opt/s-mart-discord-ops/.env; set +a
python3 mail_intake_poller.py --dry-run
# expect skipped_not_intake for Stripe/PayPal; fuckshit|hex + images pass

systemctl start s-mart-mail-intake.timer
```

Hex regex default: `(?i)\b[a-f0-9]{64}\b`. Full pause/mark steps: [INTAKE-FILTER.md](./INTAKE-FILTER.md).

## 0) Hotfix — unique `source_item_id` (MEC-38 WRITE 500)

**Symptom:** `POST https://api.example.com/v1/units` → HTTP 500  
`Duplicate entry 'ebay-' for key uq_inventory_source_item`  
**Cause:** missing/empty `source_item_id` collapses to `ebay-`.

### Preferred: refresh pack file

```bash
# from operator machine with the updated tarball
scp docs/hostinger-mail-intake.tgz root@YOUR_VPS:/tmp/
ssh root@YOUR_VPS
tar -xzf /tmp/hostinger-mail-intake.tgz -C /opt/s-mart-discord-ops/mail-intake --strip-components=1
# or rsync the folder; at minimum replace:
#   mail_intake_poller.py  email_state.py  tests/test_source_item_id.py
python3 -m unittest discover -s /opt/s-mart-discord-ops/mail-intake/tests -v
```

### VPS one-liner (in-place replace of installed poller helpers)

If the pack is not handy, paste this on the VPS (replaces `maybe_write_units` guts via the installed file’s helper insertion point — safest is full-file copy above; this patches when `make_source_item_id` is missing):

```bash
python3 - <<'PY'
from pathlib import Path
p = Path("/opt/s-mart-discord-ops/mail-intake/mail_intake_poller.py")
t = p.read_text(encoding="utf-8")
if "def make_source_item_id(" in t:
    print("already patched:", p)
    raise SystemExit(0)
# Ensure imports
if "import hashlib" not in t:
    t = t.replace("import argparse\n", "import argparse\nimport hashlib\n", 1)
if "\nimport re\n" not in t and not t.startswith("import re\n"):
    t = t.replace("import hashlib\n", "import hashlib\nimport re\n", 1)
old = '''def maybe_write_units(
    *,
    inv_token: str,
    inv_base: str,
    plan: LotParseResult,
    subject: str,
    key: str,
) -> List[dict]:
    """Gated write path. Creates draft lot units only — no media download here
    until explicitly enabled (MAIL_INTAKE_UPLOAD_MEDIA=1). Does not invent
    catalog rows beyond draft API creates."""
    results = []
    for lot in plan.lots:
        if not lot.attachment_ids and plan.unassigned_attachment_ids:
            results.append({"lot": lot.label, "skipped": "no mapped attachments"})
            continue
        # Stable-ish draft unit_id from mail key + lot index (not a master_catalog SKU invent).
        digest = abs(hash(f"{key}:{lot.index}")) % (16**6)
        unit_id = f"LOT_MAIL_{digest:06X}_{lot.index}"
        payload = {
            "unit_id": unit_id,
            "item_type": "lot",
            "status": "draft",
            "condition": "Used",
            "qty_on_hand": 1,
            "list_price": None,
            "config_key": f"lot|mail|{unit_id}",
            "specs_json": {
                "is_lot": True,
                "lot_piece_count": len(lot.attachment_ids) or None,
                "mail_intake_key": key,
                "mail_subject": subject[:200],
                "lot_reason": lot.reason,
            },
            "photo_count": len(lot.attachment_ids),
        }
        _, data = http_json(
            "POST",
            f"{inv_base.rstrip('/')}/units",
            token=inv_token,
            body=payload,
        )
        results.append({"lot": lot.label, "unit": data})
    return results'''
new = '''_FORBIDDEN_SOURCE_ITEM_IDS = frozenset({"", "ebay", "ebay-"})


def make_source_item_id(*, uid: int, message_id: str = "", lot_index: int) -> str:
    mid = (message_id or "").strip()
    if mid:
        digest = __import__("hashlib").sha256(f"{mid}|lot|{lot_index}".encode()).hexdigest()[:12]
        sid = f"mail-{uid}-lot-{lot_index}-{digest}"
    else:
        sid = f"mail-{uid}-lot-{lot_index}"
    if not sid or sid in _FORBIDDEN_SOURCE_ITEM_IDS or not sid.startswith("mail-"):
        raise RuntimeError(f"refusing unsafe source_item_id={sid!r}")
    return sid


def make_unit_id(*, key: str, lot_index: int) -> str:
    digest = __import__("hashlib").sha256(f"{key}:{lot_index}".encode()).hexdigest()[:6].upper()
    return f"LOT_MAIL_{digest}_{lot_index}"


def maybe_write_units(
    *,
    inv_token: str,
    inv_base: str,
    plan: LotParseResult,
    subject: str,
    key: str,
    uid: int,
    message_id: str = "",
) -> List[dict]:
    """Gated write path — unique source_item_id per lot (never ebay-)."""
    results = []
    for lot in plan.lots:
        if not lot.attachment_ids and plan.unassigned_attachment_ids:
            results.append({"lot": lot.label, "skipped": "no mapped attachments"})
            continue
        source_item_id = make_source_item_id(uid=uid, message_id=message_id, lot_index=lot.index)
        unit_id = make_unit_id(key=key, lot_index=lot.index)
        payload = {
            "unit_id": unit_id,
            "source": "mail",
            "source_item_id": source_item_id,
            "item_type": "lot",
            "status": "draft",
            "condition": "Used",
            "qty_on_hand": 1,
            "list_price": None,
            "config_key": f"lot|mail|{unit_id}",
            "specs_json": {
                "is_lot": True,
                "lot_piece_count": len(lot.attachment_ids) or None,
                "mail_intake_key": key,
                "mail_uid": uid,
                "mail_message_id": (message_id or "")[:200],
                "mail_subject": subject[:200],
                "mail_source_item_id": source_item_id,
                "lot_reason": lot.reason,
            },
            "photo_count": len(lot.attachment_ids),
        }
        _, data = http_json("POST", f"{inv_base.rstrip('/')}/units", token=inv_token, body=payload)
        results.append({"lot": lot.label, "source_item_id": source_item_id, "unit_id": unit_id, "unit": data})
    return results'''
if old not in t:
    raise SystemExit("pattern not found — copy mail_intake_poller.py from pack instead")
t = t.replace(old, new, 1)
# call site: pass uid + message_id
t2 = t.replace(
    """        write_result = maybe_write_units(
            inv_token=inv_token,
            inv_base=inv_base,
            plan=plan,
            subject=subject,
            key=key,
        )""",
    """        write_result = maybe_write_units(
            inv_token=inv_token,
            inv_base=inv_base,
            plan=plan,
            subject=subject,
            key=key,
            uid=uid,
            message_id=message_id,
        )""",
    1,
)
if t2 == t:
    raise SystemExit("call-site pattern not found — copy mail_intake_poller.py from pack")
p.write_text(t2, encoding="utf-8")
print("patched", p)
PY
```

Compact **sed-style** sanity check after patch (must print a `mail-` id, never `ebay-`):

```bash
python3 - <<'PY'
import sys
sys.path.insert(0, "/opt/s-mart-discord-ops/mail-intake")
from mail_intake_poller import make_source_item_id
print(make_source_item_id(uid=17, message_id="", lot_index=0))
assert make_source_item_id(uid=17, lot_index=0) == "mail-17-lot-0"
PY
```

### Reprocess uid=17 after fix (do **not** wipe `email_state`)

`processed_ids.json` already marks uid=17 (usually from an earlier dry-run), so WRITE will skip until that **one** key is removed.

```bash
STATE=/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json
cp -a "$STATE" "/root/backups/processed_ids-$(date +%Y%m%d-%H%M%S).json"

# 1) Inspect keys (look for uid 17 / that message)
python3 - <<'PY'
import json
from pathlib import Path
p = Path("/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json")
data = json.loads(p.read_text())
for k, v in sorted((data.get("ids") or {}).items()):
    uid = (v or {}).get("uid")
    mid = (v or {}).get("message_id") or ""
    if uid == 17 or k.endswith(":17") or "17" in k:
        print(f"KEY\t{k}\tuid={uid}\tstatus={(v or {}).get('status')}\tmid={mid[:60]}")
PY

# 2a) Prefer helper when email_state.py has unmark_uid (pack update):
python3 - <<'PY'
import sys
sys.path.insert(0, "/opt/s-mart-discord-ops/mail-intake")
from pathlib import Path
from email_state import EmailState
st = EmailState(Path("/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json"))
print("removed", st.unmark_uid(17))
PY

# 2b) Or delete one exact key (replace KEY from step 1) — surgical, keeps all other ids:
python3 - <<'PY'
import json
from pathlib import Path
p = Path("/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json")
data = json.loads(p.read_text())
KEY = "REPLACE_WITH_EXACT_KEY"  # e.g. msgid:<…> or uid:ACc5…:INBOX:17
assert KEY != "REPLACE_WITH_EXACT_KEY"
ids = data.setdefault("ids", {})
print("pop", KEY, "->", ids.pop(KEY, None))
p.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
PY

# 3) Re-run WRITE once (env already has WRITE_UNITS=1 / DRY_RUN=0)
set -a; source /opt/s-mart-discord-ops/.env; set +a
cd /opt/s-mart-discord-ops/mail-intake
python3 mail_intake_poller.py --write
# expect source_item_id like mail-17-lot-0… — not ebay-
```

**Do not** `rm` the whole `processed_ids.json` (re-notifies / re-ingests every old message).

## Lot / VL rules (2026-12-04)

Delimiter `~~~~~` (override `EMAIL_UNIT_DELIMITER`):

1. Block contains **lot** → one lot unit; `list_price ≈ 96.96951%` of stated `$` / asking value  
2. Non-lot block with **multiple photos** → one component unit (same item)  
3. Non-lot **one photo** + VL on → if ≥2 components detected, one draft unit per `crop_NN.jpg`  
4. VL off / unkeyed / ≤1 component → one unit with the original photo  

Details: [VL-CROP.md](./VL-CROP.md).

## 1) Copy pack to VPS

From a machine that has the pack tarball (or this folder):

```bash
# on operator machine / agent that can scp
scp docs/hostinger-mail-intake.tgz root@YOUR_VPS:/tmp/
ssh root@YOUR_VPS
```

On the VPS:

```bash
install -d -m 755 /opt/s-mart-discord-ops/mail-intake
tar -xzf /tmp/hostinger-mail-intake.tgz -C /opt/s-mart-discord-ops/mail-intake --strip-components=1
# expect: mail_intake_poller.py lot_rules.py email_state.py gateway/discord-gateway.ts systemd/ …
chmod 755 /opt/s-mart-discord-ops/mail-intake/mail_intake_poller.py
install -d -m 755 /opt/s-mart-discord-ops/mail-intake/state
```

If unpacking from the project docs folder already on the VPS:

```bash
rsync -a /path/to/hostinger-mail-intake/ /opt/s-mart-discord-ops/mail-intake/
```

## 2) Replace gateway + restart (required for Discord notify)

```bash
set -euo pipefail
DEST=/opt/s-mart-discord-ops
TS=$(date +%Y%m%d-%H%M%S)
mkdir -p /root/backups/discord-ops-$TS
cp -a "$DEST/gateway/discord-gateway.ts" /root/backups/discord-ops-$TS/
cp -a "$DEST/mail-intake/gateway/discord-gateway.ts" "$DEST/gateway/discord-gateway.ts"
systemctl restart s-mart-discord-gateway.service
systemctl --no-pager --full status s-mart-discord-gateway.service
curl -sS http://127.0.0.1:8787/healthz; echo
```

## 3) Env (append — do not paste tokens into chat)

```bash
ENV=/opt/s-mart-discord-ops/.env
test -f "$ENV" || touch "$ENV"
chmod 600 "$ENV"

# Append Mail vars if missing (edit token values with nano — never echo them)
grep -q HOSTINGER_MAIL_MAILBOX_RESOURCE_ID "$ENV" || cat >> "$ENV" <<'EOF'

# --- Mail intake (MEC-38) ---
# HOSTINGER_MAIL_API_TOKEN=   # or EMAIL_API_TOKEN=
HOSTINGER_MAIL_MAILBOX_RESOURCE_ID=ACc5d54300b5da2dc3d9fcf35e4645
HOSTINGER_MAIL_INTAKE_ADDRESS=ops@example.com
HOSTINGER_MAIL_FOLDER=INBOX
EMAIL_UNIT_DELIMITER=~~~~~
MAIL_INTAKE_DRY_RUN=1
MAIL_INTAKE_WRITE_UNITS=0
MAIL_INTAKE_UPLOAD_MEDIA=0
MAIL_INTAKE_DISCORD_NOTIFY=1
MAIL_INTAKE_STATE_PATH=/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json
DISCORD_CHANNEL_INVENTORY=1000000000000000103
DISCORD_GATEWAY_NOTIFY_URL=http://127.0.0.1:8787/v1/notify
EOF

# ensure notify URL + media gate present on upgrades
grep -q DISCORD_GATEWAY_NOTIFY_URL "$ENV" || \
  echo 'DISCORD_GATEWAY_NOTIFY_URL=http://127.0.0.1:8787/v1/notify' >> "$ENV"
grep -q MAIL_INTAKE_UPLOAD_MEDIA "$ENV" || \
  echo 'MAIL_INTAKE_UPLOAD_MEDIA=0' >> "$ENV"
grep -q MAIL_INTAKE_VL_ENABLED "$ENV" || cat >> "$ENV" <<'EOF'
MAIL_INTAKE_VL_ENABLED=0
MAIL_INTAKE_VL_PROVIDER=openai
# MAIL_INTAKE_VL_API_KEY=
# MAIL_INTAKE_VL_MODEL=gpt-4o-mini
EOF
grep -q MAIL_INTAKE_STRICT "$ENV" || cat >> "$ENV" <<'EOF'
MAIL_INTAKE_STRICT=1
MAIL_INTAKE_REQUIRE_IMAGES=1
MAIL_INTAKE_MIN_IMAGES=1
MAIL_INTAKE_REQUIRE_SUBJECT_MARKER=1
MAIL_INTAKE_SUBJECT_MARKERS=fuckshit
MAIL_INTAKE_ACCEPT_SUBJECT_HEX=1
MAIL_INTAKE_MARK_NON_INTAKE=1
EOF

nano "$ENV"   # set HOSTINGER_MAIL_API_TOKEN or EMAIL_API_TOKEN;
              # confirm DISCORD_CHANNEL_BEARER + S_MART_API_TOKEN exist
              # remove DISCORD_WEBHOOK_URL_INVENTORY if set (blocked on this VPS)
              # leave MAIL_INTAKE_VL_ENABLED=0 until Pillow + VL key ready (§7d)
              # keep STRICT + SUBJECT_MARKERS=fuckshit (skip Stripe/PayPal)
```

## 4) Dry-run Discord notify (gateway only)

```bash
set -a; source /opt/s-mart-discord-ops/.env; set +a

# direct gateway ping → #inventory
curl -sS -X POST http://127.0.0.1:8787/v1/notify \
  -H "Authorization: Bearer ${DISCORD_CHANNEL_BEARER}" \
  -H "Content-Type: application/json" \
  -d "{\"channelId\":\"${DISCORD_CHANNEL_INVENTORY}\",\"content\":\"mail-intake gateway notify dry-run OK\"}"
echo
```

## 5) Probe Mail API + dry-run poll (no inventory write)

```bash
set -a; source /opt/s-mart-discord-ops/.env; set +a
cd /opt/s-mart-discord-ops/mail-intake

python3 mail_intake_poller.py --probe
# expect resourceId ACc5d543… and address ops@example.com in /me

# one dry-run poll (lists attachment meta + Discord #inventory via gateway)
python3 mail_intake_poller.py --dry-run
```

Offline lot-rule + VL + source_item_id + media-helper smoke (no secrets):

```bash
cd /opt/s-mart-discord-ops/mail-intake
python3 -m unittest discover -s tests -v
# need Pillow for VL crop tests: pip install pillow
```

Inventory health only (optional):

```bash
python3 mail_intake_poller.py --health-inventory
```

## 6) Install systemd timer

```bash
cp /opt/s-mart-discord-ops/mail-intake/systemd/s-mart-mail-intake.service /etc/systemd/system/
cp /opt/s-mart-discord-ops/mail-intake/systemd/s-mart-mail-intake.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now s-mart-mail-intake.timer
systemctl start s-mart-mail-intake.service   # kick one run
systemctl status s-mart-mail-intake.timer --no-pager
journalctl -u s-mart-mail-intake.service -n 50 --no-pager
```

## 7) Enable writes later (only after POST /units verified)

```bash
# on VPS — still no token paste in chat
nano /opt/s-mart-discord-ops/.env
# set:
#   MAIL_INTAKE_DRY_RUN=0
#   MAIL_INTAKE_WRITE_UNITS=1
# leave MAIL_INTAKE_UPLOAD_MEDIA=0 until unit create looks good
systemctl start s-mart-mail-intake.service
```

Write path creates **draft** `LOT_MAIL_*` units via `POST /v1/units` only, with:

| Field | Value |
| --- | --- |
| `source` | `mail` |
| `source_item_id` | `mail-{uid}-lot-{n}` or `mail-{uid}-lot-{n}-{sha12(messageId)}` |

Never omit `source_item_id` (API collapses empty → `ebay-` → unique key collision). Cutover preference: no inventing listed catalog SKUs — drafts are intake staging.

## 7b) Enable media upload (MEC-39 — after WRITE verified)

Requires WRITE already on (`MAIL_INTAKE_DRY_RUN=0`, `MAIL_INTAKE_WRITE_UNITS=1`) and `S_MART_API_TOKEN` (same Bearer as unit create — do **not** invent a second inventory token).

```bash
# 1) Refresh pack so mail_intake_poller.py has upload helpers
scp docs/hostinger-mail-intake.tgz root@YOUR_VPS:/tmp/
ssh root@YOUR_VPS
tar -xzf /tmp/hostinger-mail-intake.tgz -C /opt/s-mart-discord-ops/mail-intake --strip-components=1
python3 -m unittest discover -s /opt/s-mart-discord-ops/mail-intake/tests -v

# 2) Gate on (edit — no token paste)
ENV=/opt/s-mart-discord-ops/.env
grep -q MAIL_INTAKE_UPLOAD_MEDIA "$ENV" || echo 'MAIL_INTAKE_UPLOAD_MEDIA=0' >> "$ENV"
nano "$ENV"
# set MAIL_INTAKE_UPLOAD_MEDIA=1
# confirm S_MART_API_TOKEN is set (reuse discord-ops token)

# 3) One-shot poll (or surgically unmark one uid first — see §0)
set -a; source /opt/s-mart-discord-ops/.env; set +a
cd /opt/s-mart-discord-ops/mail-intake
python3 mail_intake_poller.py --write --upload-media
# JSON report should include write[].media.uploaded_ok / items[].url
# Discord may post a short "**Mail intake media**" summary via gateway

# 4) Leave timer running with the same env gates
systemctl start s-mart-mail-intake.service
journalctl -u s-mart-mail-intake.service -n 80 --no-pager
```

**Behavior:** for each lot after successful `POST /v1/units`, download each planned attachment from Hostinger Mail (`…/messages/{uid}/attachments/{id}`) and multipart-POST to `POST {S_MART_API_BASE}/units/{id}/media` with form field **`file`** (see [media-upload-report.md](../media-upload-report.md)).

**Numeric media path (required):** live create often returns only `{"ok":true,"written":1}` with **no** numeric `id`. String `LOT_MAIL_*` paths 404 (`not_found`) on `/media`. After create the poller:

1. Parses create body for a numeric `id` when present  
2. Else `GET /v1/units?source_item_id=…`  
3. Else `GET /v1/units/{unit_id}` / `?unit_id=`  
4. Else list+filter  

Media POSTs only to `/v1/units/{numericId}/media` (same shape as media-upload-report: `/v1/units/19/media`). Per-file media errors are recorded in the JSON report and do **not** roll back the draft unit. Default remains `MAIL_INTAKE_UPLOAD_MEDIA=0`.

## 7c) Hotfix — refresh pack + backfill media (no double-create)

**Symptom:** media POST to `/v1/units/LOT_MAIL_0ABFE2_1/media` → **404 not_found**. Unit already exists from WRITE; only media is missing.

### Refresh pack on VPS

```bash
# operator machine
scp docs/hostinger-mail-intake.tgz root@YOUR_VPS:/tmp/
ssh root@YOUR_VPS
tar -xzf /tmp/hostinger-mail-intake.tgz -C /opt/s-mart-discord-ops/mail-intake --strip-components=1
python3 -m unittest discover -s /opt/s-mart-discord-ops/mail-intake/tests -v
# expect tests.test_media_upload.* OK (resolve after {ok,written})
```

### Backfill media for existing `LOT_MAIL_0ABFE2_1` / mail uid 18

Do **not** unmark + `--write` (that re-POSTs `/units`). Use `--backfill-media` (GET-resolve numeric id → multipart media only):

```bash
set -a; source /opt/s-mart-discord-ops/.env; set +a
cd /opt/s-mart-discord-ops/mail-intake

# Optional: confirm numeric id first (no secrets in chat output beyond ids)
python3 - <<'PY'
import json, os, urllib.parse, urllib.request
base = os.environ.get("S_MART_API_BASE", "https://api.example.com/v1").rstrip("/")
tok = os.environ["S_MART_API_TOKEN"]
for q in (
    {"source_item_id": "mail-18-lot-1", "limit": 20},
    {"unit_id": "LOT_MAIL_0ABFE2_1", "limit": 20},
):
    url = f"{base}/units?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode() or "{}")
    except Exception as e:
        print("GET fail", q, e)
        continue
    rows = data if isinstance(data, list) else (data.get("items") or data.get("data") or data.get("units") or [data])
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        print("HIT", {"id": row.get("id"), "unit_id": row.get("unit_id"), "source_item_id": row.get("source_item_id")})
PY

# Backfill: no POST /units — resolves numeric id then uploads Mail attachments
python3 mail_intake_poller.py --backfill-media --uid 18 \
  --unit-id LOT_MAIL_0ABFE2_1
# If source_item_id has a messageId hash suffix, pass it explicitly:
#   --source-item-id 'mail-18-lot-1-<sha12>'
# Expect write[].media_unit_ref to be digits (e.g. "55") and items[].url present
```

If the lot index is `0` instead of `1`, omit `--unit-id` and let the poller recompute, or pass the exact existing `unit_id` / `source_item_id` from the GET probe above.

Leave `MAIL_INTAKE_UPLOAD_MEDIA=1` on for future mail so new writes resolve numeric id automatically after create.

## 7d) Enable VL multi-item crop (MEC-41)

Requires pack refresh (`vl_crop.py` + updated `lot_rules.py` / poller). **Pillow** on the VPS for JPEG crops. Vision API key in `.env` only — never paste into chat.

```bash
# 1) Refresh pack
scp docs/hostinger-mail-intake.tgz root@YOUR_VPS:/tmp/
ssh root@YOUR_VPS
tar -xzf /tmp/hostinger-mail-intake.tgz -C /opt/s-mart-discord-ops/mail-intake --strip-components=1
pip3 install pillow
python3 -m unittest discover -s /opt/s-mart-discord-ops/mail-intake/tests -v

# 2) Env (edit values in nano — no echo of secrets)
ENV=/opt/s-mart-discord-ops/.env
grep -q MAIL_INTAKE_VL_ENABLED "$ENV" || echo 'MAIL_INTAKE_VL_ENABLED=0' >> "$ENV"
grep -q MAIL_INTAKE_VL_PROVIDER "$ENV" || echo 'MAIL_INTAKE_VL_PROVIDER=openai' >> "$ENV"
nano "$ENV"
# set:
#   MAIL_INTAKE_VL_ENABLED=1
#   MAIL_INTAKE_VL_PROVIDER=openai          # or anthropic | stub
#   MAIL_INTAKE_VL_API_KEY=…               # or OPENAI_API_KEY / ANTHROPIC_API_KEY
#   MAIL_INTAKE_VL_MODEL=gpt-4o-mini       # optional
# stub needs no key (always 1 component — wiring only)

# 3) Dry-run poll — Discord shows VL=on/openai and plan notes
set -a; source /opt/s-mart-discord-ops/.env; set +a
cd /opt/s-mart-discord-ops/mail-intake
python3 mail_intake_poller.py --dry-run
# JSON: vl.active true; non-lot multi-photo → one item; lot → list_price ~96.97% of stated
```

**Mapping reminder**

| Plan unit | `source_item_id` | `unit_id` | Media |
| --- | --- | --- | --- |
| Lot block | `mail-{uid}-lot-{n}…` | `LOT_MAIL_*` | all block attachments |
| Same-item multi-photo | `mail-{uid}-item-{n}…` | `ITEM_MAIL_*` | all photos |
| VL crop individual | `mail-{uid}-item-{n}…` | `ITEM_MAIL_*` | `crop_01.jpg` … only |

If `MAIL_INTAKE_VL_ENABLED=1` but no key (and provider ≠ stub), poller notes “API key missing” and keeps the whole photo as one unit.

## 8) Webhook (optional, later)

Poller-first is intentional. Stub: `webhook_stub.py` on `127.0.0.1:8791` behind nginx HTTPS, then Mail API `POST .../webhooks` with `HOSTINGER_MAIL_WEBHOOK_SECRET`. Do not expose until signature header name is confirmed against a live webhook create response.

## Discord notify

- **Required path:** poller → `http://127.0.0.1:8787/v1/notify` (`DISCORD_GATEWAY_NOTIFY_URL`) with `Bearer DISCORD_CHANNEL_BEARER` → gateway Bot REST → `#inventory` (`DISCORD_CHANNEL_INVENTORY=1000000000000000103`)
- **Do not** call `discord.com` or channel webhooks from Python on this VPS (Cloudflare 403/1010)
- Gateway must be up (`s-mart-discord-gateway.service`) before mail notify works

## Safety checklist

| Rule | How |
| --- | --- |
| No invent inventory | `MAIL_INTAKE_DRY_RUN=1` default; media gate separate (`MAIL_INTAKE_UPLOAD_MEDIA=0`) |
| Keep email_state | path under `mail-intake/state/`; never delete on inventory wipe |
| Tokens | VPS `.env` / Cursor secrets only; media reuses `S_MART_API_TOKEN` |
| Discord egress | gateway localhost only; loopback + Bearer on `/v1/notify` |
| Failures | poller posts error summary to `#inventory` via gateway; escalate infra to `#agent-alerts` manually if needed |

## Rollback

```bash
systemctl disable --now s-mart-mail-intake.timer
# optional: restore previous gateway from /root/backups/discord-ops-*/discord-gateway.ts
# state file can remain; deleting it will re-notify old messages on next dry-run
```
