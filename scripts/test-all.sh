#!/usr/bin/env bash
# Runs every offline test: python (ebay, mail-intake), TS selftests, tsc. No network, no secrets.
set -euo pipefail
cd "$(dirname "$0")/.."

cmp -s ebay/ebay/envelope_core.py mail-intake/envelope_core.py \
  || { echo "mail-intake/envelope_core.py differs from ebay/ebay/envelope_core.py (cp the canonical one)"; exit 1; }

cmp -s ebay/ebay/ops_alerts.py mail-intake/ops_alerts.py \
  || { echo "mail-intake/ops_alerts.py differs from ebay/ebay/ops_alerts.py (cp the canonical one)"; exit 1; }

echo "== ebay (python) =="
(cd ebay && python3 -m unittest discover -s tests)
echo "== mail-intake (python) =="
(cd mail-intake && python3 -m unittest discover -s tests)
echo "== discord-ops (selftests + tsc) =="
(cd discord-ops && { [ -d node_modules ] || npm install --no-audit --no-fund; } && npm run -s selftest && npx tsc --noEmit)
if command -v php >/dev/null; then
  echo "== host-api units-json (php) =="
  php host-api/units-json/json_columns_test.php
else
  echo "== host-api units-json: php not installed, skipped =="
fi
echo "all ok"
