"""Pull eBay Fulfillment (+ optional Post-Order returns) into catalog rows.

Tracking/carrier land in inventory/catalog.csv and master_catalog.csv even when
Logistics auto-purchase is gated off — we read what eBay already knows.
"""

from __future__ import annotations

import os
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

from .auth import get_user_access_token
from .catalog_io import load_all_rows, update_row_fields
from .http_util import request_json
from .orders import (
    apply_sold_from_order,
    list_orders,
    match_units_for_order,
)


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def get_order(order_id: str, *, token: str | None = None) -> dict[str, Any]:
    tok = token or get_user_access_token()
    oid = urllib.parse.quote(order_id, safe="")
    status, payload = request_json(
        "GET", f"/sell/fulfillment/v1/order/{oid}", token=tok
    )
    if status >= 300 or not isinstance(payload, dict):
        raise RuntimeError(f"get order {order_id} HTTP {status}: {payload}")
    return payload


def list_shipping_fulfillments(
    order_id: str, *, token: str | None = None
) -> list[dict[str, Any]]:
    tok = token or get_user_access_token()
    oid = urllib.parse.quote(order_id, safe="")
    status, payload = request_json(
        "GET",
        f"/sell/fulfillment/v1/order/{oid}/shipping_fulfillment",
        token=tok,
    )
    if status == 404:
        return []
    if status >= 300 or not isinstance(payload, dict):
        # Some accounts return empty 204-ish; treat soft.
        if status in {204, 404}:
            return []
        raise RuntimeError(
            f"list shipping_fulfillment {order_id} HTTP {status}: {payload}"
        )
    return list(payload.get("fulfillments") or [])


def _tracking_fields_from_fulfillments(
    fulfillments: list[dict[str, Any]],
) -> dict[str, str]:
    """Pick the most useful tracking/carrier from shipping fulfillments."""
    out = {
        "tracking_number": "",
        "ship_carrier": "",
        "ship_service": "",
        "ebay_shipment_id": "",
        "shipped_date": "",
    }
    for ful in fulfillments:
        # eBay uses shipmentTrackingNumber on GET shipping_fulfillment
        tracking = (
            ful.get("shipmentTrackingNumber")
            or ful.get("trackingNumber")
            or ""
        ).strip()
        carrier = (ful.get("shippingCarrierCode") or "").strip()
        shipment_id = (ful.get("fulfillmentId") or ful.get("shipmentId") or "").strip()
        created_raw = ful.get("shippedDate") or ful.get("creationDate") or ""
        created = str(created_raw)[:10]
        service = (ful.get("shippingServiceCode") or "").strip()
        if not tracking and not carrier and not shipment_id:
            continue
        out["tracking_number"] = tracking or out["tracking_number"]
        out["ship_carrier"] = carrier or out["ship_carrier"]
        out["ebay_shipment_id"] = shipment_id or out["ebay_shipment_id"]
        out["shipped_date"] = created or out["shipped_date"]
        if service:
            out["ship_service"] = service
        if out["tracking_number"]:
            break
    return out


def _search_returns_for_order(
    order_id: str, *, token: str | None = None
) -> dict[str, str]:
    """Best-effort Post-Order return lookup. Soft-fails if scope missing."""
    tok = token or get_user_access_token()
    qs = urllib.parse.urlencode({"order_ids": order_id, "limit": "10"})
    try:
        status, payload = request_json(
            "GET",
            f"https://api.ebay.com/post-order/v2/return/search?{qs}",
            token=tok,
            extra_headers={"X-EBAY-C-MARKETPLACE-ID": "EBAY_US"},
        )
    except Exception:
        return {}
    if status >= 300 or not isinstance(payload, dict):
        return {}
    members = payload.get("members") or payload.get("returns") or []
    if not members:
        return {}
    first = members[0] if isinstance(members[0], dict) else {}
    rid = str(first.get("returnId") or first.get("return_id") or "").strip()
    st = str(
        first.get("status")
        or (first.get("summary") or {}).get("status")
        or first.get("state")
        or ""
    ).strip()
    out: dict[str, str] = {}
    if rid:
        out["ebay_return_id"] = rid
    if st:
        out["return_status"] = st
    return out


def apply_fulfillment_to_matched(
    root: Path,
    order: dict[str, Any],
    *,
    fulfillments: list[dict[str, Any]] | None = None,
    token: str | None = None,
) -> list[dict[str, str]]:
    """Write fulfillment status + tracking onto matched catalog units."""
    order_id = (order.get("orderId") or "").strip()
    if not order_id:
        return []
    tok = token or get_user_access_token()
    ful = (
        fulfillments
        if fulfillments is not None
        else list_shipping_fulfillments(order_id, token=tok)
    )
    track = _tracking_fields_from_fulfillments(ful)
    fulf_status = (order.get("orderFulfillmentStatus") or "").strip()
    returns = {}
    if _env("EBAY_SYNC_RETURNS", "true").lower() in {"1", "true", "yes", "on"}:
        try:
            returns = _search_returns_for_order(order_id, token=tok)
        except Exception:
            returns = {}

    results: list[dict[str, str]] = []
    for uid, row, line in match_units_for_order(root, order):
        existing_order = (row.get("ebay_order_id") or "").strip()
        if existing_order and existing_order != order_id:
            continue

        fields: dict[str, str] = {
            "ebay_order_fulfillment_status": fulf_status,
        }
        # Always stamp tracking when eBay has it (even if Logistics gated).
        for k, v in track.items():
            if v:
                fields[k] = v
        for k, v in returns.items():
            if v:
                fields[k] = v

        prev_label = (row.get("shipping_label_status") or "").strip().lower()
        if track.get("tracking_number"):
            # Don't clobber purchased/printed/purged pipeline states.
            if prev_label in {"", "none", "pending", "quoted", "failed", "shipped"}:
                fields["shipping_label_status"] = "shipped"
        elif fulf_status.upper() == "FULFILLED" and prev_label in {
            "",
            "none",
            "pending",
        }:
            fields["shipping_label_status"] = "shipped"

        # delivered_date: Fulfillment rarely exposes carrier delivery; leave blank
        # unless order payload has something obvious.
        delivered = ""
        for key in ("deliveryDate", "actualDeliveryDate"):
            raw = order.get(key) or ""
            if isinstance(raw, str) and raw[:10]:
                delivered = raw[:10]
                break
        if delivered:
            fields["delivered_date"] = delivered

        # Detect meaningful change
        changed = False
        for k, v in fields.items():
            if (row.get(k) or "").strip() != (v or "").strip():
                changed = True
                break
        if not changed and existing_order == order_id:
            continue

        # Ensure sold + line id when applying fulfillment on an already-linked order
        if (row.get("status") or "").lower() != "sold":
            # Prefer apply_sold_from_order for first-time sold; still stamp fulfillment.
            pass
        update_row_fields(root, uid, fields)
        results.append(
            {
                "unit_id": uid,
                "order_id": order_id,
                "line_item_id": (line.get("lineItemId") or "").strip(),
                **fields,
            }
        )

        # Clear need-to-ship alert when tracking is known
        if fields.get("tracking_number") or fields.get("shipping_label_status") == "shipped":
            try:
                from ms_paths import need_to_ship

                alert = need_to_ship(root) / f"{uid}.txt"
                if alert.is_file():
                    alert.unlink(missing_ok=True)
            except Exception:
                pass
    return results


def sync_fulfillment_state(root: Path) -> dict[str, Any]:
    """Full order/fulfillment sync into catalog (sold + tracking + returns)."""
    token = get_user_access_token()
    applied_sold: list[dict[str, str]] = []
    applied_ful: list[dict[str, str]] = []
    unmatched: list[str] = []
    errors: list[dict[str, str]] = []

    # Unfulfilled (needs shipping attention)
    try:
        open_orders = list_orders(
            token=token,
            order_fulfillment_status="NOT_STARTED|IN_PROGRESS",
        )
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "orders_seen": 0,
            "units_marked_sold": 0,
            "fulfillment_updates": 0,
            "applied": [],
        }

    for order in open_orders:
        try:
            hits = apply_sold_from_order(root, order)
            if hits:
                applied_sold.extend(hits)
            else:
                unmatched.append(order.get("orderId") or "?")
            # Still try fulfillments (partial ship)
            ful_hits = apply_fulfillment_to_matched(root, order, token=token)
            applied_ful.extend(ful_hits)
        except Exception as exc:
            errors.append({"order_id": order.get("orderId") or "?", "error": str(exc)})

    # eBay list filter does NOT accept FULFILLED — catch up via GET order for
    # every sold unit that has an ebay_order_id (pulls tracking even if Logistics gated).
    seen_orders: set[str] = {
        (o.get("orderId") or "").strip() for o in open_orders if o.get("orderId")
    }
    catchup = 0
    for _, row in load_all_rows(root):
        if (row.get("status") or "").lower() != "sold":
            continue
        oid = (row.get("ebay_order_id") or "").strip()
        if not oid or oid in seen_orders:
            continue
        seen_orders.add(oid)
        try:
            order = get_order(oid, token=token)
            # Ensure sold/ship-to still current
            hits = apply_sold_from_order(root, order)
            applied_sold.extend(hits)
            ful = list_shipping_fulfillments(oid, token=token)
            ful_hits = apply_fulfillment_to_matched(
                root, order, fulfillments=ful, token=token
            )
            applied_ful.extend(ful_hits)
            catchup += 1
        except Exception as exc:
            errors.append({"order_id": oid, "error": str(exc)})

    return {
        "ok": not errors,
        "orders_seen": len(open_orders) + catchup,
        "open_orders": len(open_orders),
        "catchup_orders": catchup,
        "units_marked_sold": len(applied_sold),
        "fulfillment_updates": len(applied_ful),
        "applied": applied_sold,
        "fulfillment_applied": applied_ful,
        "unmatched_order_ids": unmatched,
        "errors": errors,
        "synced_at": datetime.now().isoformat(timespec="seconds"),
    }
