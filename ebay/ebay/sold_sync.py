"""Sold sync: eBay orders -> S-Mart units (HTTP API only) + one #orders-cs line per new order.

    python3 -m ebay.sold_sync            # dry run: report + #orders-cs notices, no unit writes
    python3 -m ebay.sold_sync --apply    # also decrement qty_on_hand / set status sold (needs EBAY_SOLD_SYNC_APPLY=1)

Never touches eBay (read-only Fulfillment GET), never the raw DB, never ``ebay_sync_meta``. Idempotent: each order line
is recorded in a small JSON state file (``seen`` after the notice, ``applied`` after the unit write), so a re-run, a
crash or a dry-run followed by ``--apply`` never double-counts. A partial sale first creates a deterministic sold child
unit (source ``ebay_order``), then decrements the parent; per-step state makes retries safe. Full sales update the parent
row in place. eBay buyer/order/fulfillment status metadata is copied into ``source_payload``; buyer shipping/address
PII is not copied. A line that matches no unit is reported once as needing a human. Columns beyond
``qty_on_hand``/``status`` (order id, sold price, buyer) are written only when the units row already exposes that column.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from . import ops_alerts, order_screening

DEFAULT_STATE = "/opt/s-mart-discord-ops/state/sold-sync.json"
OFF_SHELF = {"sold", "held", "archived", "deleted", "skipped", "retired", "returned"}
OPTIONAL_COLUMNS = ("ebay_order_id", "ebay_line_item_id", "sold_price", "sold_date", "ebay_buyer_username")

def is_off_shelf_status(status: Any) -> bool:
    s = _ident(status).lower()
    return s in OFF_SHELF or any(s.startswith(prefix + ":") for prefix in OFF_SHELF)


def sale_status_value(sold_status: str, sale: Mapping[str, Any]) -> str:
    fulfillment = _ident(sale.get("order_fulfillment_status"))
    return f"{sold_status}:{fulfillment}" if fulfillment else sold_status




def _env(env: Mapping[str, str], name: str, default: str = "") -> str:
    return (env.get(name) or default).strip()


def _ident(v: Any) -> str:
    return "" if v is None or isinstance(v, (dict, list)) else str(v).strip()


def _is_sale_record(row: Mapping[str, Any]) -> bool:
    if _ident(row.get("source")).lower() == "ebay_order":
        return True
    payload = _json_obj(row.get("source_payload"))
    return isinstance(payload.get("sale"), dict) and payload["sale"].get("kind") == "ebay_order_sale"


def index_units(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """eBay item id / ebay_sku / sku / source_item_id / unit_id / numeric id -> sellable row. First row wins.

    Sold sale records are internal inventory provenance, not live listing stock, so they never win order matches.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        if _is_sale_record(r) or is_off_shelf_status(r.get("status")):
            continue
        for k in (r.get("ebay_item_id"), r.get("ebay_sku"), r.get("sku"), r.get("source_item_id"), r.get("unit_id"), r.get("id")):
            key = _ident(k).lower()
            if key and key not in out:
                out[key] = dict(r)
    return out


def sale_record_index(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """``order_id:line_item_id`` -> unit row carrying ``source_payload.sale`` provenance."""
    out: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        sale = _json_obj(row.get("source_payload")).get("sale")
        if isinstance(sale, dict) and sale.get("kind") == "ebay_order_sale":
            key = f"{_ident(sale.get('order_id'))}:{_ident(sale.get('line_item_id'))}"
            if key.strip(":"):
                out[key] = dict(row)
    return out



def match_line(index: Mapping[str, Dict[str, Any]], line: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Prefer the eBay item id; fall back to the SKU (never attach an order to a row whose item id differs)."""
    item = _ident(line.get("legacyItemId") or line.get("listingId")).lower()
    sku = _ident(line.get("sku")).lower()
    if item and item in index:
        return index[item]
    row = index.get(sku) if sku else None
    if row and (not _ident(row.get("ebay_item_id")) or not item or _ident(row.get("ebay_item_id")).lower() == item):
        return row
    return None


def _json_obj(v: Any) -> Dict[str, Any]:
    if isinstance(v, dict):
        return copy.deepcopy(v)
    if isinstance(v, str) and v.strip():
        try:
            parsed = json.loads(v)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def load_state(path: Path) -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            "seen": dict(data.get("seen") or {}),
            "applied": dict(data.get("applied") or {}),
            "steps": dict(data.get("steps") or {}),
            "holds": dict(data.get("holds") or {}),
        }
    except (OSError, ValueError):
        return {"seen": {}, "applied": {}, "steps": {}, "holds": {}}


def save_state(path: Path, state: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _money(line: Mapping[str, Any]) -> str:
    v = ((line.get("lineItemCost") or {}).get("value")) if isinstance(line.get("lineItemCost"), dict) else None
    return f"${v}" if v not in (None, "") else ""


def _sale_payload(order: Mapping[str, Any], line: Mapping[str, Any], row: Mapping[str, Any], qty: int, buyer: str) -> Dict[str, Any]:
    cost = line.get("lineItemCost") if isinstance(line.get("lineItemCost"), dict) else {}
    return {
        "kind": "ebay_order_sale",
        "order_id": _ident(order.get("orderId")),
        "line_item_id": _ident(line.get("lineItemId")),
        "ebay_item_id": _ident(line.get("legacyItemId") or line.get("listingId")),
        "buyer_username": buyer,
        "quantity": qty,
        "line_total": _ident(cost.get("value")),
        "currency": _ident(cost.get("currency")) or _ident(row.get("currency")) or "USD",
        "order_created_at": _ident(order.get("creationDate")),
        "order_fulfillment_status": _ident(order.get("orderFulfillmentStatus")),
        "order_payment_status": _ident(order.get("orderPaymentStatus")),
        "parent_unit_id": _ident(row.get("id")) or _ident(row.get("unit_id")),
    }


def _merged_sale_source_payload(row: Mapping[str, Any], sale: Mapping[str, Any]) -> Dict[str, Any]:
    payload = _json_obj(row.get("source_payload"))
    payload["sale"] = dict(sale)
    return payload


def sale_child_body(row: Mapping[str, Any], order: Mapping[str, Any], line: Mapping[str, Any], qty: int, buyer: str, *, sold_status: str) -> Dict[str, Any]:
    """Deterministic sold child row for a partial eBay order line.

    The child deliberately does not clone ebay_sku/offer/item ids: those belong to the parent's live listing. Keeping
    them off the child prevents sale provenance rows from being treated as another sellable eBay listing mirror.
    """
    sale = _sale_payload(order, line, row, qty, buyer)
    key = f"{sale['order_id']}:{sale['line_item_id']}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12].upper()
    body: Dict[str, Any] = {
        "unit_id": f"EBAYSALE-{digest}",
        "sku": f"EBAYSALE-{digest}",
        "source": "ebay_order",
        "source_item_id": key,
        "title": _ident(row.get("title")) or _ident(line.get("title")),
        "category": row.get("category"),
        "condition_raw": row.get("condition_raw"),
        "condition_normalized": row.get("condition_normalized"),
        "status": sale_status_value(sold_status, sale),
        "qty_on_hand": qty,
        "currency": row.get("currency") or sale.get("currency"),
        "list_price": row.get("list_price"),
        "price_minor": row.get("price_minor"),
        "description_html": row.get("description_html"),
        "item_specifics": copy.deepcopy(row.get("item_specifics")) if isinstance(row.get("item_specifics"), (dict, list)) else row.get("item_specifics"),
        "source_payload": _merged_sale_source_payload(row, sale),
    }
    return {k: v for k, v in body.items() if v not in (None, "", {}, [])}


def run_sold_sync(
    orders: List[Mapping[str, Any]],
    units: Any,
    *,
    state_path: Path,
    apply: bool = False,
    notify: bool = True,
    environ: Optional[Mapping[str, str]] = None,
    post: Optional[Callable[..., Any]] = None,
    clock: Callable[[], str] = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
) -> Dict[str, Any]:
    """``units`` needs ``iter_units()`` and ``patch_unit(ref, body)`` (``units_sync.UnitsApi``). Returns a report dict."""
    env = environ if environ is not None else os.environ
    post = post or ops_alerts.channel_post
    state = load_state(state_path)
    unit_rows = list(units.iter_units())
    index = index_units(unit_rows)
    sale_index = sale_record_index(unit_rows)
    report: Dict[str, Any] = {"apply": apply, "orders": len(orders), "new_lines": 0, "applied": 0, "unmatched": 0, "status_updates": 0, "status_would_update": 0, "errors": [], "lines": [], "thank_you": [], "thank_you_errors": [], "holds": []}
    holds = state.setdefault("holds", {})

    for order in orders:
        oid = _ident(order.get("orderId"))
        buyer = _ident((order.get("buyer") or {}).get("username")) if isinstance(order.get("buyer"), dict) else ""
        is_new = any(f"{oid}:{_ident(li.get('lineItemId'))}" not in state["seen"] for li in order.get("lineItems") or [])
        if is_new and oid not in holds and _ident(order.get("orderFulfillmentStatus")).upper() != "FULFILLED":
            screen = order_screening.screen_order(order, env=env)
            if screen["hold"]:
                holds[oid] = {"reasons": screen["reasons"], "at": clock()}
                report["holds"].append(screen)
                if notify:
                    text = order_screening.hold_message(screen, buyer)
                    post("approvals", text, environ=env)
                    post("orders-cs", text, environ=env)
        sold_date = _ident(order.get("creationDate"))[:10]
        for line in order.get("lineItems") or []:
            lid = _ident(line.get("lineItemId"))
            key = f"{oid}:{lid}"
            qty = max(1, int(float(_ident(line.get("quantity")) or 1)))
            title = _ident(line.get("title"))[:60]
            row = match_line(index, line)
            entry: Dict[str, Any] = {"order": oid, "line": lid, "title": title, "qty": qty, "unit": _ident((row or {}).get("id")) or None}
            sale_row = sale_index.get(key)
            if key in state["applied"] and sale_row is not None:
                payload = _json_obj(sale_row.get("source_payload"))
                old_sale = payload.get("sale") if isinstance(payload.get("sale"), dict) else {}
                desired_sale = _sale_payload(order, line, sale_row, qty, buyer)
                changed = {
                    field: (old_sale.get(field) or "", desired_sale.get(field) or "")
                    for field in ("order_fulfillment_status", "order_payment_status")
                    if (old_sale.get(field) or "") != (desired_sale.get(field) or "")
                }
                merged_sale = dict(old_sale)
                merged_sale.update(desired_sale)
                sold_status = _env(env, "SOLD_STATUS", "sold")
                desired_status = sale_status_value(sold_status, merged_sale)
                status_mismatch = is_off_shelf_status(sale_row.get("status")) and _ident(sale_row.get("status")) != desired_status
                if changed or status_mismatch:
                    entry["status_update"] = changed
                    if status_mismatch:
                        entry["status_update"]["unit_status"] = (_ident(sale_row.get("status")), desired_status)
                    if apply:
                        body = {"source_payload": _merged_sale_source_payload(sale_row, merged_sale)}
                        if status_mismatch:
                            body["status"] = desired_status
                        try:
                            st, data = units.patch_unit(_ident(sale_row.get("id")) or _ident(sale_row.get("unit_id")), body)
                        except Exception as e:  # noqa: BLE001
                            st, data = 0, str(e)
                        if 200 <= st < 300:
                            report["status_updates"] += 1
                            sale_row["source_payload"] = body["source_payload"]
                        else:
                            report["errors"].append(f"{key}: status PATCH HTTP {st} {str(data)[:80]}")
                            ops_alerts.alert("sold-sync", f"could not refresh order status for {oid} on unit {_ident(sale_row.get('id'))}: HTTP {st}", key="sold-sync:status-patch")
                    else:
                        report["status_would_update"] += 1
            if key not in state["seen"]:
                report["new_lines"] += 1
                if row is None:
                    report["unmatched"] += 1
                    msg = f"eBay order {oid}: {title or 'item'} x{qty} {_money(line)} matches NO unit (sku {_ident(line.get('sku')) or '-'}, item {_ident(line.get('legacyItemId')) or '-'}). Needs a human."
                else:
                    on_hand = int(float(_ident(row.get("qty_on_hand")) or 0))
                    msg = f"eBay order {oid}: {title or 'item'} x{qty} {_money(line)} -> unit {_ident(row.get('id'))} (qty {on_hand} -> {max(0, on_hand - qty)}) {'will apply' if apply else 'dry run, not applied'}"
                if notify:
                    post("orders-cs", msg, environ=env)
                state["seen"][key] = clock()
                entry["notice"] = msg
            if apply and row is not None and key not in state["applied"]:
                on_hand = int(float(_ident(row.get("qty_on_hand")) or 0))
                new_qty = max(0, on_hand - qty)
                sold_status = _env(env, "SOLD_STATUS", "sold")
                sale = _sale_payload(order, line, row, qty, buyer)
                partial = new_qty > 0
                steps = state.setdefault("steps", {})
                step = steps.setdefault(key, {})

                if partial and not step.get("child"):
                    child = sale_child_body(row, order, line, qty, buyer, sold_status=sold_status)
                    try:
                        st, data = units.create_unit(child)
                    except Exception as e:  # noqa: BLE001
                        st, data = 0, str(e)
                    if 200 <= st < 300:
                        step["child"] = clock()
                        save_state(state_path, state)
                        entry["sold_child"] = {"unit_id": child["unit_id"], "qty_on_hand": qty, "order_fulfillment_status": sale.get("order_fulfillment_status")}
                    else:
                        report["errors"].append(f"{key}: sold-child POST HTTP {st} {str(data)[:80]}")
                        ops_alerts.alert("sold-sync", f"could not create sold child for order {oid} unit {_ident(row.get('id'))}: HTTP {st}", key="sold-sync:sale-child")
                        report["lines"].append(entry)
                        continue

                body: Dict[str, Any] = {"qty_on_hand": new_qty}
                status = _ident(row.get("status")).lower()
                if new_qty == 0 and not is_off_shelf_status(status):
                    body["status"] = sale_status_value(sold_status, sale)
                    body["source_payload"] = _merged_sale_source_payload(row, sale)
                extra = {"ebay_order_id": oid, "ebay_line_item_id": lid, "sold_price": _ident((line.get("lineItemCost") or {}).get("value")) if isinstance(line.get("lineItemCost"), dict) else "", "sold_date": sold_date, "ebay_buyer_username": buyer}
                for col in OPTIONAL_COLUMNS:
                    if col in row and extra.get(col):
                        body[col] = extra[col]
                if not step.get("parent"):
                    try:
                        st, data = units.patch_unit(_ident(row.get("id")) or _ident(row.get("unit_id")), body)
                    except Exception as e:  # noqa: BLE001
                        st, data = 0, str(e)
                    if 200 <= st < 300:
                        step["parent"] = clock()
                        save_state(state_path, state)
                    else:
                        report["errors"].append(f"{key}: PATCH HTTP {st} {str(data)[:80]}")
                        ops_alerts.alert("sold-sync", f"could not apply order {oid} to unit {_ident(row.get('id'))}: HTTP {st}", key="sold-sync:patch")
                        report["lines"].append(entry)
                        continue

                if step.get("parent") and (not partial or step.get("child")):
                    state["applied"][key] = clock()
                    report["applied"] += 1
                    entry["applied"] = {"qty_on_hand": new_qty, **({"status": body["status"]} if "status" in body else {})}
                    row["qty_on_hand"] = new_qty
                    if "status" in body:
                        row["status"] = body["status"]

            if apply and key in state["applied"] and oid not in holds and _env(env, "EBAY_THANK_YOU_ENABLED").lower() in {"1", "true", "yes", "on"}:
                from .thank_you import DEFAULT_DB_STATE, send_thank_you_for_order

                thanked_row = sale_row if sale_row is not None else row
                ty_state = Path(_env(env, "EBAY_THANK_YOU_STATE") or DEFAULT_DB_STATE)
                item_id = _ident(line.get("legacyItemId") or line.get("listingId"))
                try:
                    ty = send_thank_you_for_order(
                        order_id=oid,
                        item_id=item_id,
                        buyer_username=buyer,
                        unit_id=_ident((thanked_row or {}).get("unit_id")) or _ident((thanked_row or {}).get("id")),
                        payment_status=_ident(order.get("orderPaymentStatus")),
                        state_path=ty_state,
                        environ=env,
                    )
                except Exception as e:  # noqa: BLE001
                    ty = {"ok": False, "error": str(e)}
                entry["thank_you"] = {k: v for k, v in ty.items() if k in {"ok", "skipped", "error", "order_id"}}
                if ty.get("ok") and not ty.get("skipped"):
                    report["thank_you"].append({"order_id": oid, "item_id": item_id})
                    post("orders-cs", f"Thank-you message sent for eBay order {oid} (item {item_id}).", environ=env)
                elif not ty.get("ok"):
                    err = _ident(ty.get("error")) or "send_failed"
                    report["thank_you_errors"].append({"order_id": oid, "item_id": item_id, "error": err[:200]})
                    ops_alerts.alert("thank-you", f"could not send buyer thank-you for order {oid}: {err[:140]}", key=f"thank-you:{oid}", environ=env)
            report["lines"].append(entry)

    save_state(state_path, state)
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="eBay orders -> S-Mart units (qty/status) + #orders-cs notices")
    p.add_argument("--apply", action="store_true", help="write qty/status to units (also needs EBAY_SOLD_SYNC_APPLY=1)")
    p.add_argument("--no-notify", action="store_true")
    p.add_argument("--state", help=f"state file (default {DEFAULT_STATE})")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--env-file")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    from . import units_sync
    from .orders import list_orders

    if args.env_file:
        units_sync._load_env_file(args.env_file)
    else:
        units_sync._load_env_file("/opt/s-mart-discord-ops/.env")
    apply = bool(args.apply) and os.environ.get("EBAY_SOLD_SYNC_APPLY") == "1"
    if args.apply and not apply:
        print("--apply ignored: EBAY_SOLD_SYNC_APPLY is not 1 (dry run)", file=sys.stderr)
    token = os.environ.get("S_MART_API_TOKEN") or os.environ.get("S_MART_MCP_TOKEN") or ""
    if not token:
        print("S_MART_API_TOKEN unset", file=sys.stderr)
        return 2
    base = os.environ.get("S_MART_API_BASE") or "https://api.example.com/v1"
    try:
        orders = list_orders(limit=args.limit)
    except Exception as e:  # noqa: BLE001
        ops_alerts.alert("sold-sync", f"could not list eBay orders: {str(e)[:140]}", key="sold-sync:orders")
        print(f"list orders failed: {e}", file=sys.stderr)
        return 1
    api = units_sync.UnitsApi(base, token)
    report = run_sold_sync(orders, api, state_path=Path(args.state or os.environ.get("SOLD_SYNC_STATE") or DEFAULT_STATE), apply=apply, notify=not args.no_notify)
    print(json.dumps({k: v for k, v in report.items() if k != "lines"}))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
