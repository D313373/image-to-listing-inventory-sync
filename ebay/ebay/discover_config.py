"""Find the eBay ids the sync/listing code needs (read-only; GET only).

    python3 -m ebay.discover_config                       # print KEY=value lines (notes go to stderr)
    python3 -m ebay.discover_config --write-env /path/.env  # append ONLY the keys missing from that file

Reads, with the existing OAuth refresh token:

* Account API  GET /sell/account/v1/{fulfillment,payment,return}_policy?marketplace_id=EBAY_US
* Inventory    GET /sell/inventory/v1/location

and resolves EBAY_FULFILLMENT_POLICY_ID, EBAY_PAYMENT_POLICY_ID, EBAY_RETURN_POLICY_ID and
EBAY_MERCHANT_LOCATION_KEY. When there are several candidates the one used by most of your existing
offers wins (ties: eBay's default policy for ALL_EXCLUDING_MOTORS_VEHICLES, then name); the others
are listed on stderr. No secret is ever printed or written; ``--write-env`` never overwrites a key
that already has a value.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
import urllib.parse
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import envelope_core as core
from .units_sync import EbayReader, _load_env_file

SCOPE_ACCOUNT = "https://api.ebay.com/oauth/api_scope/sell.account"
SCOPE_INVENTORY = "https://api.ebay.com/oauth/api_scope/sell.inventory"

POLICY_KINDS: Tuple[Tuple[str, str, str, str, str], ...] = (
    # env key, path segment, list key in response, id field, label
    ("EBAY_FULFILLMENT_POLICY_ID", "fulfillment_policy", "fulfillmentPolicies", "fulfillmentPolicyId", "fulfillment (shipping)"),
    ("EBAY_PAYMENT_POLICY_ID", "payment_policy", "paymentPolicies", "paymentPolicyId", "payment"),
    ("EBAY_RETURN_POLICY_ID", "return_policy", "returnPolicies", "returnPolicyId", "return"),
)
LOCATION_KEY = "EBAY_MERCHANT_LOCATION_KEY"
ALL_KEYS = tuple(k[0] for k in POLICY_KINDS) + (LOCATION_KEY,)
USAGE_SAMPLE = 25

_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_\-.:]+$")


class ScopeError(RuntimeError):
    def __init__(self, scope: str, what: str, detail: str = ""):
        super().__init__(f"missing OAuth scope {scope} ({what}) {detail}".strip())
        self.scope = scope
        self.what = what


def reconsent_help(scope: str) -> str:
    return (
        f"eBay refused the call: the refresh token does not carry the scope\n"
        f"    {scope}\n"
        "  Fix (once): on the machine that runs ebay_oauth_consent.py (warehouse PC) run\n"
        "    python3 ebay_oauth_consent.py\n"
        "  sign in as the seller and click Allow. That script already requests sell.account together with\n"
        "  sell.inventory/sell.fulfillment, and saves the new EBAY_REFRESH_TOKEN. Copy that one value into the\n"
        "  VPS .env (EBAY_REFRESH_TOKEN=...) and rerun discover_config.\n"
        "  If eBay still says insufficient permissions, enable the sell.account scope for your keyset's RuName\n"
        "  in the eBay developer portal (User Tokens -> OAuth scopes), then consent again."
    )


def _check(status: int, payload: Any, scope: str, what: str) -> None:
    if status in (401, 403):
        raise ScopeError(scope, what, f"HTTP {status}")
    if status != 200 or not isinstance(payload, dict):
        raise RuntimeError(f"GET {what} HTTP {status}: {str(payload)[:200]}")


def fetch_policies(ebay: EbayReader, kind: Tuple[str, str, str, str, str], marketplace: str) -> List[Dict[str, Any]]:
    _env_key, segment, list_key, id_field, _label = kind
    path = f"/sell/account/v1/{segment}?marketplace_id={urllib.parse.quote(marketplace)}"
    status, payload = ebay.get(path)
    _check(status, payload, SCOPE_ACCOUNT, f"{segment} list")
    out: List[Dict[str, Any]] = []
    for p in payload.get(list_key) or []:
        if not isinstance(p, dict) or not p.get(id_field):
            continue
        cats = [c for c in (p.get("categoryTypes") or []) if isinstance(c, dict)]
        out.append({
            "id": str(p[id_field]),
            "name": str(p.get("name") or ""),
            "default": any(bool(c.get("default")) for c in cats),
            "all_categories": any(c.get("name") == "ALL_EXCLUDING_MOTORS_VEHICLES" for c in cats),
        })
    return out


def fetch_locations(ebay: EbayReader) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    offset = 0
    while True:
        status, payload = ebay.get(f"/sell/inventory/v1/location?limit=100&offset={offset}")
        _check(status, payload, SCOPE_INVENTORY, "inventory location list")
        locs = [x for x in (payload.get("locations") or []) if isinstance(x, dict)]
        for x in locs:
            if x.get("merchantLocationKey"):
                out.append({
                    "id": str(x["merchantLocationKey"]),
                    "name": str(x.get("name") or ""),
                    "enabled": str(x.get("merchantLocationStatus") or "ENABLED").upper() == "ENABLED",
                })
        if len(locs) < 100:
            break
        offset += 100
    return out


def offer_usage(ebay: EbayReader, sample: int = USAGE_SAMPLE) -> Dict[str, Dict[str, int]]:
    """Count policy ids / location keys on your existing offers (published ones weigh double). Best effort."""
    usage: Dict[str, Dict[str, int]] = {}
    status, payload = ebay.get(f"/sell/inventory/v1/inventory_item?limit={sample}&offset=0")
    if status != 200 or not isinstance(payload, dict):
        return usage
    for item in payload.get("inventoryItems") or []:
        sku = item.get("sku") if isinstance(item, dict) else None
        if not sku:
            continue
        st, po = ebay.get(f"/sell/inventory/v1/offer?sku={urllib.parse.quote(str(sku), safe='')}")
        if st != 200 or not isinstance(po, dict):
            continue
        for o in po.get("offers") or []:
            if not isinstance(o, dict):
                continue
            w = 2 if str(o.get("status")).upper() == "PUBLISHED" else 1
            pol = core.as_obj(o.get("listingPolicies"))
            for env_key, _seg, _lk, id_field, _lb in POLICY_KINDS:
                v = pol.get(id_field)
                if v:
                    usage.setdefault(env_key, {})[str(v)] = usage.setdefault(env_key, {}).get(str(v), 0) + w
            if o.get("merchantLocationKey"):
                k = str(o["merchantLocationKey"])
                usage.setdefault(LOCATION_KEY, {})[k] = usage.setdefault(LOCATION_KEY, {}).get(k, 0) + w
    return usage


def choose(cands: Sequence[Mapping[str, Any]], used: Mapping[str, int]) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """(picked, others). Rank: usage by existing offers, eBay default, all-categories policy, enabled, name."""
    if not cands:
        return None, []
    ranked = sorted(
        (dict(c) for c in cands),
        key=lambda c: (-used.get(c["id"], 0), not c.get("default"), not c.get("all_categories", True), not c.get("enabled", True), c.get("name", ""), c["id"]),
    )
    return ranked[0], ranked[1:]


def discover(ebay: EbayReader, marketplace: str = "EBAY_US", *, sample: int = USAGE_SAMPLE) -> Dict[str, Any]:
    found: Dict[str, Dict[str, Any]] = {}
    scope_errors: List[ScopeError] = []
    cands: Dict[str, List[Dict[str, Any]]] = {}
    for kind in POLICY_KINDS:
        try:
            cands[kind[0]] = fetch_policies(ebay, kind, marketplace)
        except ScopeError as err:
            scope_errors.append(err)
            break  # same scope for all three; report once
    try:
        cands[LOCATION_KEY] = fetch_locations(ebay)
    except ScopeError as err:
        scope_errors.append(err)
    usage: Dict[str, Dict[str, int]] = {}
    if any(len(v) > 1 for v in cands.values()):
        try:
            usage = offer_usage(ebay, sample)
        except Exception:  # noqa: BLE001 - usage is a tie-breaker only
            usage = {}
    for key in ALL_KEYS:
        if key not in cands:
            continue
        pool = cands[key]
        if key == LOCATION_KEY and any(c.get("enabled") for c in pool):
            pool = [c for c in pool if c.get("enabled")]
        picked, others = choose(pool, usage.get(key, {}))
        found[key] = {"picked": picked, "others": others, "used_by_offers": usage.get(key, {}).get(picked["id"], 0) if picked else 0}
    return {"marketplace": marketplace, "found": found, "scope_errors": scope_errors}


def env_lines(result: Mapping[str, Any]) -> Dict[str, str]:
    return {k: v["picked"]["id"] for k, v in result["found"].items() if v.get("picked")}


def _present_keys(path: str) -> Dict[str, str]:
    have: Dict[str, str] = {}
    if not os.path.exists(path):
        return have
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line.rstrip("\n"))
            if m:
                have[m.group(1)] = m.group(2).strip("'\"")
    return have


def write_missing_env(path: str, values: Mapping[str, str], now: Optional[str] = None) -> Tuple[List[str], List[str]]:
    """Append KEY=value for keys that are absent (or empty) in ``path``. Returns (added, kept)."""
    have = _present_keys(path)
    added = [k for k in values if not have.get(k)]
    kept = [k for k in values if have.get(k)]
    for k in added:
        if not _SAFE_VALUE.match(values[k]):
            raise ValueError(f"refusing to write unsafe value for {k}")
    if not added:
        return [], kept
    existing = ""
    mode = 0o600
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            existing = fh.read()
        mode = os.stat(path).st_mode & 0o777
    stamp = now or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    block = f"# added by ebay.discover_config {stamp}\n" + "".join(f"{k}={values[k]}\n" for k in added)
    sep = "" if (not existing or existing.endswith("\n")) else "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, mode)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(sep + block)
    return added, kept


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python3 -m ebay.discover_config", description=__doc__.split("\n\n")[0])
    p.add_argument("--marketplace", default="EBAY_US")
    p.add_argument("--write-env", metavar="PATH", help="append only the keys missing (or empty) in this .env file; never overwrites")
    p.add_argument("--env-file", help="KEY=VALUE file with the eBay credentials (default: the --write-env file); values already in the environment win")
    p.add_argument("--json", action="store_true", help="print the full result as JSON instead of KEY=value lines")
    return p


def main(argv: Optional[List[str]] = None, *, ebay: Optional[EbayReader] = None) -> int:
    args = build_parser().parse_args(argv)
    for path in (args.env_file, args.write_env):
        if path and os.path.exists(path):
            _load_env_file(path)
    if ebay is None:
        from .auth import EbayAuthError, get_user_access_token

        ebay = EbayReader(get_user_access_token)
    else:
        from .auth import EbayAuthError
    try:
        result = discover(ebay, args.marketplace)
    except EbayAuthError as err:
        text = str(err)
        if "invalid_scope" in text:
            print("[discover_config] " + reconsent_help(SCOPE_ACCOUNT), file=sys.stderr)
        else:
            print(f"[discover_config] eBay auth error: {text[:300]}", file=sys.stderr)
        return 1
    except RuntimeError as err:
        print(f"[discover_config] eBay API error: {err}", file=sys.stderr)
        return 5

    out = sys.stderr
    for key, info in result["found"].items():
        pick = info["picked"]
        if not pick:
            print(f"[discover_config] {key}: none found on {args.marketplace} (create one in Seller Hub, then rerun)", file=out)
            continue
        note = f"{key}={pick['id']}  # {pick.get('name') or ''}".rstrip()
        if info["others"]:
            note += f"  (picked among {1 + len(info['others'])}; used by {info['used_by_offers']} of your sampled offers)"
        print("[discover_config] " + note, file=out)
        for o in info["others"]:
            print(f"[discover_config]     other: {o['id']}  # {o.get('name') or ''}{'  (default)' if o.get('default') else ''}", file=out)
    scope_errors: List[ScopeError] = result["scope_errors"]
    if scope_errors:
        seen = []
        for err in scope_errors:
            if err.scope not in seen:
                seen.append(err.scope)
                print("[discover_config] " + reconsent_help(err.scope), file=out)

    values = env_lines(result)
    if args.json:
        print(json.dumps({
            "marketplace": result["marketplace"],
            "env": values,
            "found": result["found"],
            "scope_errors": [e.scope for e in scope_errors],
        }, indent=2))
    else:
        for k in ALL_KEYS:
            if k in values:
                print(f"{k}={values[k]}")
    if args.write_env and values:
        try:
            added, kept = write_missing_env(args.write_env, values)
        except ValueError as err:
            print(f"[discover_config] {err}", file=sys.stderr)
            return 5
        print(f"[discover_config] {args.write_env}: added {added or 'nothing'}; kept existing {kept or 'none'}", file=sys.stderr)
    if scope_errors:
        return 1
    return 0 if len(values) == len(ALL_KEYS) else 3


if __name__ == "__main__":
    raise SystemExit(main())
