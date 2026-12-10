"""S-Mart quantity reductions -> eBay listing quantity.

This is the reverse half of sale synchronization. The units DB is the source of truth. A S-Mart website sale (or
any other ops/manual DB decrement) lowers ``qty_on_hand`` first; this job then lowers the eBay listing quantity. It
only pushes quantities downward: when DB quantity is higher than eBay, that usually means an eBay sale is waiting for
``sold_sync`` to import, so pushing the DB quantity back up would risk re-listing already-sold stock.

No buyer, shipping, address, or payment details are sent to eBay. The only write is listing quantity.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from . import ops_alerts, units_sync
from .sold_sync import _ident, is_off_shelf_status

Transport = Callable[..., Tuple[int, Any]]


def _int_qty(v: Any) -> Optional[int]:
    try:
        if v in (None, ""):
            return None
        return max(0, int(float(str(v))))
    except (TypeError, ValueError):
        return None


def _ship_quantity(item: Mapping[str, Any]) -> Optional[int]:
    avail = item.get("availability") if isinstance(item.get("availability"), Mapping) else {}
    ship = avail.get("shipToLocationAvailability") if isinstance(avail.get("shipToLocationAvailability"), Mapping) else {}
    return _int_qty(ship.get("quantity"))


def _offer_quantity(offer: Mapping[str, Any], item: Mapping[str, Any]) -> Optional[int]:
    qty = _int_qty(offer.get("availableQuantity"))
    return qty if qty is not None else _ship_quantity(item)


def _sku_path(sku: str) -> str:
    return urllib.parse.quote(sku, safe="")


class EbayQuantityClient:
    """Live eBay read/write client used by the CLI. Tests normally use fakes."""

    def __init__(
        self,
        token_fn: Callable[[], str],
        *,
        request: Optional[Transport] = None,
        trading_listings: Optional[Iterable[Mapping[str, Any]]] = None,
    ):
        self.token_fn = token_fn
        self.request = request
        self.trading_by_item = {
            _ident(x.get("item_id")): dict(x)
            for x in (trading_listings or [])
            if _ident(x.get("item_id"))
        }

    def _request_json(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> Tuple[int, Any]:
        request = self.request
        if request is None:
            from .http_util import request_json as request  # type: ignore[assignment]
        return request(method, path, token=self.token_fn(), body=dict(body) if body is not None else None)

    def fetch_state(self, row: Mapping[str, Any]) -> Dict[str, Any]:
        sku = _ident(row.get("ebay_sku"))
        offer_id = _ident(row.get("ebay_offer_id"))
        item_id = _ident(row.get("ebay_item_id"))
        if sku or offer_id:
            reader = units_sync.EbayReader(self.token_fn, request=self.request)
            pulled = units_sync.pull_from_ebay(row, reader)
            offer = pulled.get("offer") if isinstance(pulled.get("offer"), Mapping) else {}
            item = pulled.get("item") if isinstance(pulled.get("item"), Mapping) else {}
            sku = _ident(pulled.get("sku")) or sku or _ident(offer.get("sku"))
            offer_id = offer_id or _ident(offer.get("offerId"))
            qty = _offer_quantity(offer, item)
            return {
                "channel": "sell",
                "active": bool(offer) and _ident(offer.get("status")).upper() == "PUBLISHED",
                "sku": sku,
                "offer_id": offer_id,
                "item_id": item_id,
                "ebay_qty": qty,
                "notes": pulled.get("notes") or [],
            }
        if item_id:
            listing = self.trading_by_item.get(item_id) or {}
            return {
                "channel": "trading",
                "active": bool(listing.get("active")) and _ident(listing.get("listing_status")).lower() == "active",
                "sku": "",
                "offer_id": "",
                "item_id": item_id,
                "ebay_qty": _int_qty(listing.get("qty_available")),
                "notes": [] if listing else ["trading_listing_not_active"],
            }
        return {"channel": "none", "active": False, "ebay_qty": None, "notes": ["no_ebay_identity"]}

    def set_quantity(self, state: Mapping[str, Any], qty: int) -> Tuple[bool, str]:
        channel = _ident(state.get("channel"))
        if channel == "sell":
            sku = _ident(state.get("sku"))
            offer_id = _ident(state.get("offer_id"))
            if not sku or not offer_id:
                return False, "missing sell sku/offer id"
            body = {
                "requests": [
                    {
                        "sku": sku,
                        "shipToLocationAvailability": {"quantity": qty},
                        "offers": [{"offerId": offer_id, "availableQuantity": qty}],
                    }
                ]
            }
            status, payload = self._request_json("POST", "/sell/inventory/v1/bulk_update_price_quantity", body)
            responses = payload.get("responses") if isinstance(payload, Mapping) else None
            first = responses[0] if isinstance(responses, list) and responses and isinstance(responses[0], Mapping) else {}
            inner = _int_qty(first.get("statusCode"))
            inner_status = inner if inner is not None else status
            if 200 <= status < 300 and inner_status < 300:
                return True, f"sell HTTP {inner_status}"
            return False, f"sell HTTP {inner_status}: {str(payload)[:160]}"
        if channel == "trading":
            from . import trading

            result = trading.revise_item_quantity(_ident(state.get("item_id")), qty, token=self.token_fn())
            if result.get("ok"):
                return True, "trading ReviseItem ok"
            return False, f"trading HTTP {result.get('http_status')}: {result.get('error', 'unknown')}"
        return False, "no writable eBay channel"


def quantity_action(row: Mapping[str, Any], state: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Return a downward quantity-push action, or None. Conservative by design."""
    if _ident(row.get("source")).lower() == "ebay_order" or is_off_shelf_status(row.get("status")):
        return None
    if not state.get("active"):
        return None
    db_qty = _int_qty(row.get("qty_on_hand"))
    ebay_qty = _int_qty(state.get("ebay_qty"))
    if db_qty is None or ebay_qty is None or db_qty >= ebay_qty:
        return None
    return {
        "unit": _ident(row.get("id")) or _ident(row.get("unit_id")),
        "title": _ident(row.get("title"))[:70],
        "channel": _ident(state.get("channel")),
        "sku": _ident(state.get("sku")),
        "offer_id": _ident(state.get("offer_id")),
        "item_id": _ident(state.get("item_id")),
        "db_qty": db_qty,
        "ebay_qty": ebay_qty,
        "set_qty": db_qty,
    }


def run_quantity_sync(
    rows: Iterable[Mapping[str, Any]],
    client: Any,
    *,
    apply: bool = False,
    pause: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    report: Dict[str, Any] = {"apply": apply, "units": 0, "checked": 0, "would_update": 0, "updated": 0, "errors": [], "actions": []}
    for row in rows:
        report["units"] += 1
        if _ident(row.get("source")).lower() == "ebay_order" or is_off_shelf_status(row.get("status")):
            continue
        try:
            state = client.fetch_state(row)
        except Exception as e:  # noqa: BLE001
            unit = _ident(row.get("id")) or _ident(row.get("unit_id"))
            report["errors"].append(f"unit {unit}: eBay quantity read failed: {str(e)[:140]}")
            ops_alerts.alert("quantity-sync", f"quantity read failed for unit {unit}: {str(e)[:100]}", key="quantity-sync:read")
            continue
        action = quantity_action(row, state)
        if action is None:
            continue
        report["checked"] += 1
        report["actions"].append(action)
        if not apply:
            report["would_update"] += 1
            continue
        try:
            ok, detail = client.set_quantity(state, int(action["set_qty"]))
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"{type(e).__name__}: {e}"
        if ok:
            report["updated"] += 1
            action["result"] = detail
        else:
            report["errors"].append(f"unit {action['unit']}: quantity push failed: {detail[:160]}")
            ops_alerts.alert("quantity-sync", f"quantity push failed for unit {action['unit']}: {detail[:100]}", key="quantity-sync:write")
        if pause:
            sleep(pause)
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Push S-Mart DB quantity reductions back to eBay listings")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true", help="write eBay quantities (also needs EBAY_QTY_SYNC_APPLY=1)")
    p.add_argument("--pause", type=float, default=0.2)
    p.add_argument("--trading-lookback-days", type=int, default=120)
    p.add_argument("--env-file")
    p.add_argument("--report")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    from .auth import get_user_access_token
    from . import trading

    if args.env_file:
        units_sync._load_env_file(args.env_file)
    else:
        units_sync._load_env_file("/opt/s-mart-discord-ops/.env")
    apply = bool(args.apply) and os.environ.get("EBAY_QTY_SYNC_APPLY") == "1"
    if args.apply and not apply:
        print("--apply ignored: EBAY_QTY_SYNC_APPLY is not 1 (dry run)", file=sys.stderr)
    token = os.environ.get("S_MART_API_TOKEN") or os.environ.get("S_MART_MCP_TOKEN") or ""
    if not token:
        print("S_MART_API_TOKEN unset", file=sys.stderr)
        return 2
    base = os.environ.get("S_MART_API_BASE") or "https://api.example.com/v1"
    api = units_sync.UnitsApi(base, token)
    try:
        rows = list(api.iter_units())
        trading_listings = trading.fetch_seller_listings(
            token=get_user_access_token(),
            since_days=args.trading_lookback_days,
            active_only=True,
        )
    except Exception as e:  # noqa: BLE001
        ops_alerts.alert("quantity-sync", f"could not load units/eBay quantities: {str(e)[:140]}", key="quantity-sync:load")
        print(f"load failed: {e}", file=sys.stderr)
        return 1
    client = EbayQuantityClient(get_user_access_token, trading_listings=trading_listings)
    report = run_quantity_sync(rows, client, apply=apply, pause=args.pause)
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "actions"}))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
