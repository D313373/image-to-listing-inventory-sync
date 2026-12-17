"""eBay Sell Logistics API — quote + purchase USPS labels (limited-release API).

Requires OAuth scope sell.logistics and an eBay billing agreement / payment method
on the seller account. USPS only via this API.

Flow:
  createShippingQuote → pick rate → createFromShippingQuote → download label file
"""

from __future__ import annotations

import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .auth import get_user_access_token
from .catalog_io import load_all_rows, update_row_fields
from .http_util import api_base, request_json
from .orders import create_shipping_fulfillment


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


class ShippingConfigError(RuntimeError):
    pass


def ship_from_contact() -> dict[str, Any]:
    required = [
        "EBAY_SHIP_FROM_NAME",
        "EBAY_SHIP_FROM_PHONE",
        "EBAY_SHIP_FROM_ADDRESS1",
        "EBAY_SHIP_FROM_CITY",
        "EBAY_SHIP_FROM_STATE",
        "EBAY_SHIP_FROM_POSTAL",
    ]
    missing = [k for k in required if not _env(k)]
    if missing:
        raise ShippingConfigError(
            "Ship-from address incomplete. Set in tools/.env: " + ", ".join(missing)
        )
    return {
        "fullName": _env("EBAY_SHIP_FROM_NAME"),
        "companyName": _env("EBAY_SHIP_FROM_COMPANY", "S-Mart"),
        "contactAddress": {
            "addressLine1": _env("EBAY_SHIP_FROM_ADDRESS1"),
            "addressLine2": _env("EBAY_SHIP_FROM_ADDRESS2"),
            "city": _env("EBAY_SHIP_FROM_CITY"),
            "stateOrProvince": _env("EBAY_SHIP_FROM_STATE"),
            "postalCode": _env("EBAY_SHIP_FROM_POSTAL"),
            "countryCode": _env("EBAY_SHIP_FROM_COUNTRY", "US") or "US",
        },
        "primaryPhone": {"phoneNumber": _env("EBAY_SHIP_FROM_PHONE")},
    }


def ship_to_contact_from_row(row: dict[str, str]) -> dict[str, Any]:
    if not (row.get("ship_to_address1") or "").strip():
        raise ShippingConfigError(
            f"unit {row.get('unit_id')}: missing ship_to_* — sync orders first"
        )
    contact: dict[str, Any] = {
        "fullName": row.get("ship_to_name") or "Buyer",
        "contactAddress": {
            "addressLine1": row["ship_to_address1"],
            "city": row.get("ship_to_city") or "",
            "stateOrProvince": row.get("ship_to_state") or "",
            "postalCode": row.get("ship_to_postal") or "",
            "countryCode": row.get("ship_to_country") or "US",
        },
    }
    if (row.get("ship_to_address2") or "").strip():
        contact["contactAddress"]["addressLine2"] = row["ship_to_address2"]
    if (row.get("ship_to_phone") or "").strip():
        contact["primaryPhone"] = {"phoneNumber": row["ship_to_phone"]}
    return contact


def package_spec_from_row(row: dict[str, str]) -> dict[str, Any]:
    item_type = (row.get("item_type") or "laptop").lower()
    # Defaults: laptop in a box; components smaller. Override via CSV or env.
    if item_type == "laptop":
        w = row.get("package_weight_oz") or _env("EBAY_DEFAULT_LAPTOP_WEIGHT_OZ", "96")
        L = row.get("package_length_in") or _env("EBAY_DEFAULT_LAPTOP_LEN_IN", "18")
        W = row.get("package_width_in") or _env("EBAY_DEFAULT_LAPTOP_WID_IN", "14")
        H = row.get("package_height_in") or _env("EBAY_DEFAULT_LAPTOP_HT_IN", "6")
    else:
        w = row.get("package_weight_oz") or _env("EBAY_DEFAULT_PART_WEIGHT_OZ", "8")
        L = row.get("package_length_in") or "8"
        W = row.get("package_width_in") or "6"
        H = row.get("package_height_in") or "2"
    return {
        "dimensions": {
            "length": str(L),
            "width": str(W),
            "height": str(H),
            "unit": "INCH",
        },
        "weight": {"value": str(w), "unit": "OUNCE"},
    }


def create_shipping_quote(
    row: dict[str, str], *, token: str | None = None
) -> dict[str, Any]:
    tok = token or get_user_access_token()
    order_id = (row.get("ebay_order_id") or "").strip()
    if not order_id:
        raise ShippingConfigError(f"unit {row.get('unit_id')}: no ebay_order_id")
    body = {
        "orders": [{"channel": "EBAY", "orderId": order_id}],
        "packageSpecification": package_spec_from_row(row),
        "shipFrom": ship_from_contact(),
        "shipTo": ship_to_contact_from_row(row),
    }
    status, payload = request_json(
        "POST",
        "/sell/logistics/v1_beta/shipping_quote",
        token=tok,
        body=body,
    )
    if status >= 300 or not isinstance(payload, dict):
        raise RuntimeError(f"createShippingQuote HTTP {status}: {payload}")
    return payload


def pick_rate(quote: dict[str, Any], *, prefer: str = "cheapest") -> dict[str, Any]:
    rates = list(quote.get("rates") or [])
    if not rates:
        raise RuntimeError(f"shipping quote has no rates: {quote.get('shippingQuoteId')}")
    if prefer == "fastest":

        def key(r: dict[str, Any]) -> str:
            return r.get("maxEstimatedDeliveryDate") or r.get("minEstimatedDeliveryDate") or "9999"

        return sorted(rates, key=key)[0]
    # cheapest by baseShippingCost
    def cost(r: dict[str, Any]) -> float:
        try:
            return float(((r.get("baseShippingCost") or {}).get("value")) or "9999")
        except ValueError:
            return 9999.0

    return sorted(rates, key=cost)[0]


def purchase_label(
    row: dict[str, str],
    *,
    rate_id: str | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    tok = token or get_user_access_token()
    quote = create_shipping_quote(row, token=tok)
    quote_id = quote.get("shippingQuoteId") or ""
    rate = None
    if rate_id:
        rate = next((r for r in (quote.get("rates") or []) if r.get("rateId") == rate_id), None)
    if rate is None:
        rate = pick_rate(quote, prefer=_env("EBAY_SHIP_RATE_PREFER", "cheapest") or "cheapest")
    body = {
        "shippingQuoteId": quote_id,
        "rateId": rate["rateId"],
        "labelSize": '4"x6"',
    }
    status, shipment = request_json(
        "POST",
        "/sell/logistics/v1_beta/shipment/create_from_shipping_quote",
        token=tok,
        body=body,
    )
    if status >= 300 or not isinstance(shipment, dict):
        raise RuntimeError(f"createFromShippingQuote HTTP {status}: {shipment}")
    return {
        "quote": quote,
        "rate": rate,
        "shipment": shipment,
    }


def download_label_bytes(
    shipment_id: str,
    *,
    token: str | None = None,
    accept: str = "application/pdf",
) -> bytes:
    tok = token or get_user_access_token()
    url = f"{api_base()}/sell/logistics/v1_beta/shipment/{shipment_id}/download_label_file"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {tok}",
            "Accept": accept,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.read()
    except urllib.error.HTTPError as err:
        detail = err.read()
        raise RuntimeError(
            f"downloadLabelFile HTTP {err.code}: {detail[:500]!r}"
        ) from err


def unit_label_dir(root: Path, unit_id: str) -> Path | None:
    from ms_paths import find_unit_folder

    return find_unit_folder(root, unit_id)


def save_label_file(root: Path, unit_id: str, data: bytes, *, ext: str) -> Path:
    from ms_paths import order_labels

    folder = unit_label_dir(root, unit_id)
    if folder is None:
        folder = order_labels(root) / unit_id
        folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"SHIPPING_LABEL.{ext.lstrip('.')}"
    path.write_bytes(data)
    return path


def purchase_and_record(root: Path, unit_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    row = next((r for _, r in load_all_rows(root) if r.get("unit_id") == unit_id), None)
    if not row:
        raise RuntimeError(f"unit not found: {unit_id}")
    if dry_run:
        return {
            "unit_id": unit_id,
            "dry_run": True,
            "ship_from_ok": True,
            "package": package_spec_from_row(row),
            "order_id": row.get("ebay_order_id"),
        }

    update_row_fields(root, unit_id, {"shipping_label_status": "pending", "shipping_label_error": ""})
    try:
        result = purchase_label(row)
    except Exception as exc:
        update_row_fields(
            root,
            unit_id,
            {"shipping_label_status": "failed", "shipping_label_error": str(exc)[:500]},
        )
        raise

    shipment = result["shipment"]
    rate = result["rate"]
    quote = result["quote"]
    tracking = (shipment.get("shipmentTrackingNumber") or "").strip()
    shipment_id = (shipment.get("shipmentId") or "").strip()
    carrier = (rate.get("shippingCarrierCode") or "USPS").strip()
    service = (rate.get("shippingServiceCode") or rate.get("shippingServiceName") or "").strip()

    fields = {
        "ebay_shipping_quote_id": quote.get("shippingQuoteId") or "",
        "ebay_shipment_id": shipment_id,
        "tracking_number": tracking,
        "ship_carrier": carrier,
        "ship_service": service,
        "shipping_label_status": "purchased",
        "shipping_label_error": "",
        "status": "sold",
    }
    update_row_fields(root, unit_id, fields)

    # Download PDF (official); also try ZPL for thermal printers
    label_paths: dict[str, str] = {}
    if shipment_id:
        try:
            pdf = download_label_bytes(shipment_id, accept="application/pdf")
            label_paths["pdf"] = str(save_label_file(root, unit_id, pdf, ext="pdf"))
        except Exception as exc:
            fields["shipping_label_error"] = f"pdf_download: {exc}"[:500]
            update_row_fields(root, unit_id, {"shipping_label_error": fields["shipping_label_error"]})
        try:
            zpl = download_label_bytes(shipment_id, accept="application/zpl")
            if zpl and (zpl[:3] in (b"^XA", b"^xa") or b"^XA" in zpl[:200]):
                label_paths["zpl"] = str(save_label_file(root, unit_id, zpl, ext="zpl"))
        except Exception:
            pass  # PDF-only is normal for Logistics API

    # Mark shipped on eBay when we have tracking
    line_id = (row.get("ebay_line_item_id") or "").strip()
    order_id = (row.get("ebay_order_id") or "").strip()
    fulfillment: dict[str, Any] = {}
    if tracking and line_id and order_id:
        code, payload = create_shipping_fulfillment(
            order_id, line_item_id=line_id, carrier=carrier, tracking=tracking
        )
        fulfillment = {"http": code, "payload": payload}

    return {
        "unit_id": unit_id,
        "shipment_id": shipment_id,
        "tracking": tracking,
        "carrier": carrier,
        "service": service,
        "label_paths": label_paths,
        "fulfillment": fulfillment,
        "rate_cost": (rate.get("baseShippingCost") or {}),
    }
