#!/bin/bash
# Recurring eBay <-> units reconciliation (systemd timer, every 10 min).
# eBay's Trading API allows ~5,000 calls/day for this app, so per-listing
# checks (title/disclaimer compliance) run once a day and a 518 "call usage
# limit" response pauses eBay steps for an hour.
set -u
cd /opt/s-mart/tools
state=/opt/s-mart-discord-ops/state
reports="$state/sync-reports"
mkdir -p "$reports"
ts=$(date -u +%Y%m%dT%H%M%SZ)
cooldown="$state/ebay-trading-cooldown-until"
compliance_stamp="$state/listing-compliance-last-run"
rc=0
now=$(date -u +%s)
if [ -f "$cooldown" ] && [ "$(cat "$cooldown" 2>/dev/null || echo 0)" -gt "$now" ]; then
  echo "[inventory-sync] eBay Trading call limit cooldown until $(date -u -d @"$(cat "$cooldown")" +%FT%TZ); skipping eBay steps"
  exit 0
fi
log=$(mktemp)
trap 'rm -f "$log"' EXIT
run_step() {
  name="$1"
  shift
  echo "[inventory-sync] start $name"
  if "$@" >"$log" 2>&1; then
    cat "$log"
    echo "[inventory-sync] ok $name"
  else
    step_rc=$?
    cat "$log"
    echo "[inventory-sync] FAILED $name rc=$step_rc" >&2
    rc=1
  fi
  if grep -q "Call usage limit" "$log"; then
    # Retry hourly: a failed first call costs one request, and the daily reset time varies.
    until=$(( $(date -u +%s) + 3600 ))
    echo "$until" >"$cooldown"
    echo "[inventory-sync] eBay Trading call limit reached; pausing eBay steps until $(date -u -d @"$until" +%FT%TZ)" >&2
    exit 1
  fi
}
run_step trading-import /usr/bin/python3 -m ebay.units_sync --apply --only-trading-import --pause 0.05 --report "$reports/trading-$ts.json"
run_step sold-sync /usr/bin/python3 -m ebay.sold_sync --apply --limit 100
run_step best-offer-sync /usr/bin/python3 -m ebay.best_offer_sync --apply --pause 0.05 --report "$reports/best-offers-$ts.json"
run_step buyer-cs /usr/bin/python3 -m ebay.buyer_cs --apply --report "$reports/buyer-cs-$ts.json"
if [ ! -f "$compliance_stamp" ] || [ -n "$(find "$compliance_stamp" -mmin +1440 2>/dev/null)" ]; then
  run_step listing-compliance env EBAY_COMPLIANCE_APPLY=1 /usr/bin/python3 -m ebay.listing_compliance_sync --apply --pause 0.05 --report "$reports/listing-compliance-$ts.json"
  [ "$rc" = 0 ] && touch "$compliance_stamp"
else
  echo "[inventory-sync] skip listing-compliance (ran within 24h; publish/revise paths apply compliance on every edit)"
fi
if [ "${HOSTINGER_SYNC_ENABLE:-0}" = "1" ]; then
  run_step hostinger-sync /usr/bin/python3 -m ebay.hostinger_sync --apply --pause 0.05 --report "$reports/hostinger-$ts.json"
else
  echo "[inventory-sync] skip hostinger-sync (HOSTINGER_SYNC_ENABLE!=1)"
fi
run_step quantity-sync /usr/bin/python3 -m ebay.quantity_sync --apply --pause 0.05 --report "$reports/quantity-$ts.json"
find "$reports" -type f -name "*.json" -mtime +14 -delete 2>/dev/null || true
exit "$rc"
