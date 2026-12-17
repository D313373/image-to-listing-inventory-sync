# Strict Mail intake filter (hotfix)

**As of:** Fri Dec 4, 2026 (America/Los_Angeles)

Discord showed WRITE notices for Stripe/PayPal verify emails with `plan=empty lots=0 images=0`. That must not happen.

## Qualify rule (confirmed)

**Subject** must match **any one** of:

1. Literal marker **`fuckshit`** (legacy desktop; override list via env) — **case-insensitive** (`FuckShit` / `FUCKSHIT` / `fuckshit` all match). All `MAIL_INTAKE_SUBJECT_MARKERS` and `SUBJECT_KEYWORDS` are matched the same way (subject + markers lowercased).  
2. Hex token — default **64-char sha256** `(?i)\b[a-f0-9]{64}\b`  
3. Configurable **keyword** list (`MAIL_INTAKE_SUBJECT_KEYWORDS`) and/or optional `MAIL_INTAKE_SUBJECT_ALLOW_REGEX`

**AND** message must have **≥1 image** attachment.

Otherwise: silent skip (`skipped_not_intake`) — **no Discord**, **no inventory WRITE**, mark state.

## Env gates

```bash
MAIL_INTAKE_STRICT=1
MAIL_INTAKE_REQUIRE_IMAGES=1
MAIL_INTAKE_MIN_IMAGES=1
MAIL_INTAKE_REQUIRE_SUBJECT_MARKER=1
MAIL_INTAKE_SUBJECT_MARKERS=fuckshit
MAIL_INTAKE_ACCEPT_SUBJECT_HEX=1
# MAIL_INTAKE_SUBJECT_SHA256_REGEX=(?i)\b[a-f0-9]{64}\b
# MAIL_INTAKE_SUBJECT_KEYWORDS=lot,intake
# MAIL_INTAKE_SUBJECT_ALLOW_REGEX=
MAIL_INTAKE_MARK_NON_INTAKE=1
# Optional from allowlist:
# MAIL_INTAKE_FROM_ALLOWLIST=ops@example.com,@yourdomain.com
```

Compat: `MAIL_INTAKE_REQUIRE_SUBJECT_SHA256` still works as an alias for `MAIL_INTAKE_ACCEPT_SUBJECT_HEX`.

| Example subject | Images | Result |
| --- | --- | --- |
| `fuckshit DDR4` | ≥1 | **intake** |
| `FUCKSHIT DDR4` / `FuckShit …` | ≥1 | **intake** (case-insensitive) |
| `batch aaaa…(64 hex)…ffff` | ≥1 | **intake** |
| keyword from `SUBJECT_KEYWORDS` | ≥1 | **intake** (case-insensitive) |
| `Verify your email for Stripe` | 0 | silent skip |
| `fuckshit` text-only | 0 | silent skip |
| random subject + photos | ≥1 | silent skip (no marker/hex/keyword) |

Code: `intake_filter.py` + early return in `mail_intake_poller.process_message`.

## VPS hotfix — pause timer, deploy, resume

```bash
systemctl stop s-mart-mail-intake.timer
systemctl stop s-mart-mail-intake.service 2>/dev/null || true

# scp docs/hostinger-mail-intake.tgz root@YOUR_VPS:/tmp/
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
# Prefer ACCEPT_SUBJECT_HEX; keep WRITE off until dry-run clean
grep -q MAIL_INTAKE_SUBJECT_MARKERS "$ENV" || \
  echo 'MAIL_INTAKE_SUBJECT_MARKERS=fuckshit' >> "$ENV"
grep -q MAIL_INTAKE_ACCEPT_SUBJECT_HEX "$ENV" || \
  echo 'MAIL_INTAKE_ACCEPT_SUBJECT_HEX=1' >> "$ENV"
nano "$ENV"   # MAIL_INTAKE_DRY_RUN=1 / WRITE_UNITS=0 while verifying

cd /opt/s-mart-discord-ops/mail-intake
python3 -m unittest discover -s tests -v
set -a; source /opt/s-mart-discord-ops/.env; set +a
python3 mail_intake_poller.py --dry-run

systemctl start s-mart-mail-intake.timer
```

## Mark / unmark state

```bash
STATE=/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json
cp -a "$STATE" "/root/backups/processed_ids-$(date +%Y%m%d-%H%M%S).json"

python3 - <<'PY'
import json
from pathlib import Path
p = Path("/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json")
data = json.loads(p.read_text())
for k, v in (data.get("ids") or {}).items():
    st = (v or {}).get("status")
    sub = ((v or {}).get("subject") or "")
    if st == "skipped_not_intake" or "stripe" in sub.lower() or "paypal" in sub.lower():
        print(st, (v or {}).get("uid"), sub[:70])
PY

# Surgical unmark one uid if a real lot was wrongly skipped:
python3 - <<'PY'
import sys
sys.path.insert(0, "/opt/s-mart-discord-ops/mail-intake")
from pathlib import Path
from email_state import EmailState
st = EmailState(Path("/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json"))
print("removed", st.unmark_uid(REPLACE_UID))
PY
```

Do **not** wipe whole `processed_ids.json`. See [APPLY.md](./APPLY.md) §0b.
