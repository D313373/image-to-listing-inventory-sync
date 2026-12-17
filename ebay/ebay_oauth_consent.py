#!/usr/bin/env python3
"""Start eBay User OAuth consent (refresh token).

RuName Auth URLs must be HTTPS on api.example.com (eBay requirement):
  Auth Accepted: https://api.example.com/oauth/ebay/callback
  Auth Declined: https://api.example.com/oauth/ebay/declined
  Privacy:       https://api.example.com/privacy

Flow:
  1) Warehouse PC runs this script (writes pending state).
  2) Browser opens eBay consent → Allow.
  3) eBay redirects to api.example.com (HTTPS).
  4) That host forwards {code,state} to the desktop agent tunnel
     POST /oauth/ebay/agent/callback  (Bearer EBAY_DELETION_FORWARD_TOKEN)
  5) Desktop exchanges code, saves EBAY_REFRESH_TOKEN.

Requires the marketplace-deletion agent tunnel to be running
(ebay_marketplace_deletion_server.py --tunnel) so Hostinger can reach us.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import webbrowser

from ebay_oauth_exchange import (
    PUBLIC_CALLBACK,
    PUBLIC_DECLINED,
    begin_pending,
    done_path,
    load_env,
    read_pending,
    _env,
)


def main() -> int:
    try:
        from logutil import enable_timestamps

        enable_timestamps()
    except Exception:
        pass

    load_env()
    parser = argparse.ArgumentParser(description="Start eBay OAuth consent (hosted HTTPS callback)")
    parser.add_argument("--runame", default="", help="or EBAY_RUNAME in .env")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--wait-seconds", type=int, default=600)
    args = parser.parse_args()

    runame = (args.runame or _env("EBAY_RUNAME")).strip()
    if not _env("EBAY_CLIENT_ID") or not _env("EBAY_CLIENT_SECRET"):
        print("Set EBAY_CLIENT_ID / EBAY_CLIENT_SECRET", file=sys.stderr)
        return 1
    if not runame:
        print(
            "Set EBAY_RUNAME in tools/.env (Production RuName string).\n"
            f"Portal Auth Accepted URL must be: {PUBLIC_CALLBACK}\n"
            f"Portal Auth Declined URL must be: {PUBLIC_DECLINED}",
            file=sys.stderr,
        )
        return 1

    state, url = begin_pending(runame)
    print("=" * 72)
    print("RuName portal URLs (HTTPS required by eBay):")
    print(f"  Accepted: {PUBLIC_CALLBACK}")
    print(f"  Declined: {PUBLIC_DECLINED}")
    print("=" * 72)
    print("Open this consent URL (seller login → Allow):")
    print(url)
    print("=" * 72)
    print(f"pending state={state}")
    print("Keep ebay_marketplace_deletion_server.py --tunnel running so")
    print("api.example.com can forward the code to this PC.")
    if not args.no_browser:
        webbrowser.open(url)

    deadline = time.time() + max(60, args.wait_seconds)
    while time.time() < deadline:
        if done_path().is_file():
            data = json.loads(done_path().read_text(encoding="utf-8"))
            print(json.dumps(data, indent=2))
            return 0 if data.get("ok") else 1
        time.sleep(1)
    print("Timed out waiting for hosted callback forward.", file=sys.stderr)
    print("pending:", read_pending(), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
