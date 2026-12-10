"""Pull eBay orders and stamp Sold + ship-to PII onto matching catalog units."""

from __future__ import annotations

import os
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

from .auth import get_user_access_token
from .catalog_io import load_all_rows, update_row_fields
from .http_util import request_json


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def list_orders(
    *,
    token: str | None = None,
    limit: int = 50,
    order_fulfillment_status: str = "NOT_STARTED|IN_PROGRESS",
) -> list[dict[str, Any]]:
    tok = token or get_user_access_token()
    # filter uses eBay fulfillment filter syntax
    filt = urllib.parse.quote(
        f"orderfulfillmentstatus:{{{order_fulfillment_status}}}", safe=""
    )
    status, payload = request_json(
        "GET",
        f"/sell/fulfillment/v1/order?limit={limit}&filter={filt}",
        token=tok,
    )
    if status >= 300 or not isinstance(payload, dict):
        raise RuntimeError(f"list orders failed HTTP {status}: {payload}")
    return list(payload.get("orders") or [])


def _ship_to_from_order(order: dict[str, Any]) -> dict[str, str]:
    out = {
        "ship_to_name": "",
        "ship_to_phone": "",
        "ship_to_address1": "",
        "ship_to_address2": "",
        "ship_to_city": "",
        "ship_to_state": "",
        "ship_to_postal": "",
        "ship_to_country": "",
    }
    for instr in order.get("fulfillmentStartInstructions") or []:
        ship = ((instr.get("shippingStep") or {}).get("shipTo")) or {}
        addr = ship.get("contactAddress") or {}
        phone = (ship.get("primaryPhone") or {}).get("phoneNumber") or ""
        out["ship_to_name"] = (ship.get("fullName") or "").strip()
        out["ship_to_phone"] = str(phone).strip()
        out["ship_to_address1"] = (addr.get("addressLine1") or "").strip()
        out["ship_to_address2"] = (addr.get("addressLine2") or "").strip()
        out["ship_to_city"] = (addr.get("city") or "").strip()
        out["ship_to_state"] = (addr.get("stateOrProvince") or "").strip()
        out["ship_to_postal"] = (addr.get("postalCode") or "").strip()
        out["ship_to_country"] = (addr.get("countryCode") or "US").strip()
        if out["ship_to_address1"] or out["ship_to_name"]:
            break
    return out


def _buyer_from_order(order: dict[str, Any]) -> tuple[str, str]:
    buyer = order.get("buyer") or {}
    username = (buyer.get("username") or "").strip()
    # Fulfillment often has username only; userId is what deletion notifications send.
    # Store whichever we have; purge matches userId and/or username.
    user_id = (buyer.get("userId") or buyer.get("legacyUserId") or "").strip()
    return user_id, username


def _line_item_keys(line: dict[str, Any]) -> tuple[str, str]:
    """Return (legacy_item_id, sku_upper) for a line item."""
    sku = (line.get("sku") or "").strip().upper()
    legacy = (line.get("legacyItemId") or line.get("listingId") or "").strip()
    return legacy, sku


def match_units_for_order(
    root: Path, order: dict[str, Any]
) -> list[tuple[str, dict[str, str], dict[str, Any]]]:
    """Return (unit_id, catalog_row, line_item) for units that match this order.

    Prefer ebay_item_id == legacyItemId. Fall back to ebay_sku only when the
    catalog row has no item id, or its item id matches the line. Never attach an
    order for a *different* listing id just because the SKU collides.
    """
    rows = load_all_rows(root)
    by_sku: dict[str, list[tuple[str, dict[str, str]]]] = {}
    by_item: dict[str, list[tuple[str, dict[str, str]]]] = {}
    for _, row in rows:
        uid = (row.get("unit_id") or "").strip()
        if not uid:
            continue
        sku = (row.get("ebay_sku") or "").strip().upper()
        item = (row.get("ebay_item_id") or "").strip()
        if sku:
            by_sku.setdefault(sku, []).append((uid, row))
        if item:
            by_item.setdefault(item, []).append((uid, row))

    matches: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    for line in order.get("lineItems") or []:
        legacy, sku = _line_item_keys(line)
        candidates: list[tuple[str, dict[str, str]]] = []
        if legacy and legacy in by_item:
            candidates.extend(by_item[legacy])
        elif sku:
            for uid, row in by_sku.get(sku, []):
                row_item = (row.get("ebay_item_id") or "").strip()
                # Skip SKU hits that belong to a different live listing.
                if row_item and legacy and row_item != legacy:
                    continue
                candidates.append((uid, row))

        # Prefer units not already sold on a *different* order.
        order_id = (order.get("orderId") or "").strip()

        def sort_key(t: tuple[str, dict[str, str]]) -> tuple[int, int]:
            row = t[1]
            st = (row.get("status") or "").lower()
            existing = (row.get("ebay_order_id") or "").strip()
            already_other = 1 if existing and existing != order_id else 0
            soldish = 1 if st == "sold" else 0
            return (already_other, soldish)

        candidates = sorted(candidates, key=sort_key)
        qty = int(line.get("quantity") or 1)
        seen: set[str] = set()
        for uid, row in candidates:
            if uid in seen:
                continue
            existing = (row.get("ebay_order_id") or "").strip()
            # Do not steal a unit already bound to another open order.
            if existing and existing != order_id and (row.get("status") or "").lower() == "sold":
                continue
            seen.add(uid)
            matches.append((uid, row, line))
            if len(seen) >= qty:
                break
    return matches


def apply_sold_from_order(root: Path, order: dict[str, Any]) -> list[dict[str, str]]:
    """Mark matched units Sold and store ship-to + buyer fields. Sets label status pending.

    For components with qty_on_hand > line qty: decrement qty and still mark sold
    so shipping can proceed for this order; remaining stock stays in qty_on_hand
    for a later re-list after photos are fixed.
    """
    order_id = (order.get("orderId") or "").strip()
    ship = _ship_to_from_order(order)
    buyer_id, buyer_user = _buyer_from_order(order)
    payment = order.get("pricingSummary") or {}
    total = ((payment.get("total") or {}).get("value")) or ""
    sold_date = (order.get("creationDate") or datetime.now().isoformat())[:10]

    results: list[dict[str, str]] = []
    for uid, row, line in match_units_for_order(root, order):
        existing_order = (row.get("ebay_order_id") or "").strip()
        if existing_order and existing_order != order_id:
            # Already attributed to another order — leave it alone.
            continue

        line_qty = int(line.get("quantity") or 1)
        try:
            on_hand = int(float(row.get("qty_on_hand") or "1"))
        except ValueError:
            on_hand = 1

        # First time we apply this order: decrement stock. Re-sync of same order
        # must not keep subtracting.
        if existing_order == order_id:
            new_qty = on_hand
        else:
            new_qty = max(0, on_hand - line_qty)

        line_price = (
            ((line.get("lineItemCost") or {}).get("value"))
            or total
            or row.get("list_price")
            or ""
        )
        prev_status = (row.get("status") or "").strip().lower()
        status = (row.get("shipping_label_status") or "").strip().lower()
        # Don't clobber purchased/printed/shipped (tracking may already be on the row)
        label_status = (
            status
            if status in {"quoted", "purchased", "printed", "shipped", "purged"}
            else "pending"
        )
        fulf = (order.get("orderFulfillmentStatus") or "").strip()
        pay = (order.get("orderPaymentStatus") or "").strip()
        fields = {
            "status": "sold",
            "qty_on_hand": str(new_qty),
            "sold_price": str(line_price),
            "sold_date": sold_date,
            "ebay_order_id": order_id,
            "ebay_line_item_id": (line.get("lineItemId") or "").strip(),
            "ebay_buyer_user_id": buyer_id,
            "ebay_buyer_username": buyer_user,
            **ship,
            "shipping_label_status": label_status or "pending",
        }
        if fulf:
            fields["ebay_order_fulfillment_status"] = fulf
        if pay:
            fields["ebay_order_payment_status"] = pay
        # Prefer catalog item id from the line when we matched by SKU with empty item.
        legacy = (line.get("legacyItemId") or "").strip()
        item_id = (row.get("ebay_item_id") or "").strip() or legacy
        if legacy and not (row.get("ebay_item_id") or "").strip():
            fields["ebay_item_id"] = legacy
        elif item_id:
            fields.setdefault("ebay_item_id", item_id)

        # Already linked to this order as sold — only surface as "applied" when
        # ship-to / buyer / label status actually changed (avoids watch spam).
        already_applied = existing_order == order_id and prev_status == "sold"
        meaningful_change = False
        if already_applied:
            watch_keys = (
                "ebay_line_item_id",
                "ebay_buyer_user_id",
                "ebay_buyer_username",
                "shipping_label_status",
                "ebay_order_fulfillment_status",
                "tracking_number",
                "ship_carrier",
                "sold_price",
                *ship.keys(),
            )
            for key in watch_keys:
                if (fields.get(key) or "").strip() != (row.get(key) or "").strip():
                    meaningful_change = True
                    break

        update_row_fields(root, uid, fields)
        if already_applied and not meaningful_change:
            continue
        results.append(
            {
                "unit_id": uid,
                "order_id": order_id,
                "ebay_item_id": fields.get("ebay_item_id") or item_id,
                "newly_sold": not already_applied,
                "ebay_order_payment_status": pay,
                **fields,
            }
        )
    return results


def sync_unfulfilled_orders(root: Path) -> dict[str, Any]:
    token = get_user_access_token()
    orders = list_orders(token=token)
    applied: list[dict[str, str]] = []
    empty: list[str] = []
    for order in orders:
        hits = apply_sold_from_order(root, order)
        if hits:
            applied.extend(hits)
        else:
            empty.append(order.get("orderId") or "?")
    return {
        "orders_seen": len(orders),
        "units_marked_sold": len(applied),
        "applied": applied,
        "unmatched_order_ids": empty,
    }


def create_shipping_fulfillment(
    order_id: str,
    *,
    line_item_id: str,
    carrier: str,
    tracking: str,
    token: str | None = None,
) -> tuple[int, Any]:
    tok = token or get_user_access_token()
    body = {
        "lineItems": [{"lineItemId": line_item_id, "quantity": 1}],
        "shippingCarrierCode": carrier,
        "trackingNumber": tracking,
    }
    return request_json(
        "POST",
        f"/sell/fulfillment/v1/order/{order_id}/shipping_fulfillment",
        token=tok,
        body=body,
    )
