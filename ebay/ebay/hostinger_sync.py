"""Hostinger ecommerce <-> S-Mart units synchronization.

Order direction:
  Hostinger captured orders are imported first and only decrement ``inventory_units.qty_on_hand``
  through the units HTTP API. Customer names, emails, addresses, phone numbers and shipping details
  are deliberately not copied. If the remaining quantity reaches zero the unit becomes
  ``sold:<hostinger fulfillment status>``; partial sales only reduce quantity, per ops policy.

Catalog direction:
  Existing Hostinger products are matched to units by explicit ``source_payload.hostinger`` mapping,
  exact normalized SKU, then the legacy short-SKU token heuristic used by the original seven manually
  created products. Inventory is initialized when ``manage_inventory`` is off. Afterwards quantities
  are only pushed downward: a lower Hostinger quantity usually means an order is waiting for the
  order-import half of this sync, and pushing the DB quantity back up would oversell stock.

No raw DB writes. No customer PII leaves S-Mart or is sent to eBay.
"""

from __future__ import annotations

import argparse
import copy
import datetime as _dt
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from . import ops_alerts, units_sync
from .sold_sync import _ident, _json_obj, is_off_shelf_status

Transport = Callable[[str, str, Optional[Mapping[str, str]], Optional[bytes]], Tuple[int, Any]]

HOSTINGER_API_BASE = "https://developers.hostinger.com/api/ecommerce/v1"
DEFAULT_STORE_ID = "store_01KTSYG2NREKZTQQDFY5HBKFA7"
DEFAULT_STATE = "/opt/s-mart-discord-ops/state/hostinger-sync.json"
GENERIC_SKU_TOKENS = {"RAM", "DDR", "DDR3", "DDR4", "DDR5", "SODIMM", "PC3", "PC4", "PC5"}


def _http_transport(method: str, url: str, headers: Optional[Mapping[str, str]], body: Optional[bytes]) -> Tuple[int, Any]:
    req = urllib.request.Request(url, data=body, headers=dict(headers or {}), method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, (json.loads(raw) if raw.strip() else {})
        except json.JSONDecodeError:
            return err.code, {"raw": raw[:500]}


def _query(params: Mapping[str, Any]) -> str:
    pairs: List[Tuple[str, str]] = []
    for key, value in params.items():
        if value in (None, ""):
            continue
        values = value if isinstance(value, (list, tuple)) else [value]
        for item in values:
            pairs.append((key, str(item)))
    return urllib.parse.urlencode(pairs)


class HostingerApi:
    """Small JSON client for the public Hostinger ecommerce API."""

    def __init__(self, token: str, store_id: str, *, base: str = HOSTINGER_API_BASE, transport: Transport = _http_transport):
        self.token = token
        self.store_id = store_id
        self.base = base.rstrip("/")
        self._t = transport

    def _headers(self, body: bool = False) -> Dict[str, str]:
        out = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "User-Agent": "SMartSync/1.0 (+https://example.com)",
        }
        if body:
            out["Content-Type"] = "application/json"
        return out

    def request(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> Tuple[int, Any]:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        status, data = self._t(method, f"{self.base}{path}", self._headers(body is not None), payload)
        if not (200 <= status < 300):
            raise RuntimeError(f"Hostinger {method} {path} HTTP {status}: {str(data)[:220]}")
        return status, data

    def _paged(self, path: str, params: Optional[Mapping[str, Any]] = None) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        page = 1
        while True:
            q = dict(params or {})
            q["page"] = page
            sep = "&" if "?" in path else "?"
            _, data = self.request("GET", f"{path}{sep}{_query(q)}")
            rows = data.get("data") if isinstance(data, Mapping) else []
            if not isinstance(rows, list):
                return out
            out.extend(x for x in rows if isinstance(x, dict))
            meta = data.get("meta") if isinstance(data, Mapping) and isinstance(data.get("meta"), Mapping) else {}
            total = meta.get("total")
            per_page = meta.get("per_page") or len(rows)
            try:
                if total is not None and page * int(per_page) >= int(total):
                    return out
            except (TypeError, ValueError):
                pass
            if not rows:
                return out
            page += 1
            if page > 100:
                raise RuntimeError("Hostinger pagination exceeded 100 pages")

    def list_products(self) -> List[Dict[str, Any]]:
        return self._paged(f"/stores/{self.store_id}/products", {"include": ["variants", "media"]})

    def list_captured_orders(self, *, created_at_from: str = "") -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {"payment_status": ["captured"]}
        if created_at_from:
            params["created_at_from"] = created_at_from
        return self._paged(f"/stores/{self.store_id}/orders", params)

    def get_order(self, order_id: str) -> Dict[str, Any]:
        _, data = self.request("GET", f"/stores/{self.store_id}/orders/{urllib.parse.quote(order_id, safe='')}")
        obj = data.get("data") if isinstance(data, Mapping) else None
        return dict(obj) if isinstance(obj, Mapping) else {}

    def update_variants(self, product_id: str, variants: List[Mapping[str, Any]]) -> Tuple[int, Any]:
        return self.request("PATCH", f"/stores/{self.store_id}/products/{urllib.parse.quote(product_id, safe='')}/variants/batch", {"variants": variants})

    def create_physical_product(self, *, name: str, price_minor: int, description: str = "", currency: str = "usd") -> Dict[str, Any]:
        body: Dict[str, Any] = {"name": name[:255], "price": max(1, int(price_minor)), "currency": (currency or "usd").lower()[:3]}
        if description:
            body["description"] = description[:5000]
        _, data = self.request("POST", f"/stores/{self.store_id}/products/physical", body)
        product = data.get("product") if isinstance(data, Mapping) else None
        return dict(product) if isinstance(product, Mapping) else {}

    def attach_image_url(self, product_id: str, image_url: str, *, is_thumbnail: bool = False) -> Tuple[int, Any]:
        return self.request(
            "POST",
            f"/stores/{self.store_id}/products/{urllib.parse.quote(product_id, safe='')}/images",
            {"image_url": image_url, "is_thumbnail": bool(is_thumbnail)},
        )


def load_state(path: Path) -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    return {
        "seen": dict(data.get("seen") or {}),
        "applied": dict(data.get("applied") or {}),
        "image_uploaded": dict(data.get("image_uploaded") or {}),
        "image_failed": dict(data.get("image_failed") or {}),
    }


def save_state(path: Path, state: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _norm(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _price_minor(row: Mapping[str, Any]) -> Optional[int]:
    try:
        if row.get("price_minor") not in (None, ""):
            return max(1, int(float(str(row.get("price_minor")))))
        if row.get("list_price") not in (None, ""):
            return max(1, int((Decimal(str(row.get("list_price"))) * 100).quantize(Decimal("1"))))
    except (TypeError, ValueError, InvalidOperation):
        return None
    return None


def _variant_price(variant: Mapping[str, Any]) -> Optional[int]:
    prices = variant.get("prices")
    if isinstance(prices, list) and prices and isinstance(prices[0], Mapping):
        try:
            return int(float(str(prices[0].get("amount"))))
        except (TypeError, ValueError):
            return None
    return None


def _variant_qty(variant: Mapping[str, Any]) -> Optional[int]:
    try:
        if variant.get("inventory_quantity") in (None, ""):
            return None
        return max(0, int(float(str(variant.get("inventory_quantity")))))
    except (TypeError, ValueError):
        return None


def _product_media_urls(product: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    media = product.get("media")
    if isinstance(media, list):
        for item in media:
            if isinstance(item, Mapping) and _ident(item.get("url")):
                out.append(_ident(item.get("url")))
    return out


def _unit_image_urls(row: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    media = row.get("media")
    if isinstance(media, list):
        for item in media:
            if isinstance(item, Mapping) and _ident(item.get("url")):
                out.append(_ident(item.get("url")))
    payload = _json_obj(row.get("source_payload"))
    urls = payload.get("image_urls")
    if isinstance(urls, list):
        for url in urls:
            if isinstance(url, str) and url.startswith("https://") and url not in out:
                out.append(url)
    return out


def _hostinger_mapping(row: Mapping[str, Any]) -> Dict[str, Any]:
    payload = _json_obj(row.get("source_payload"))
    mapping = payload.get("hostinger")
    return dict(mapping) if isinstance(mapping, Mapping) else {}


def _with_hostinger_mapping(row: Mapping[str, Any], mapping: Mapping[str, Any]) -> Dict[str, Any]:
    payload = _json_obj(row.get("source_payload"))
    current = payload.get("hostinger") if isinstance(payload.get("hostinger"), Mapping) else {}
    merged = dict(current)
    merged.update(dict(mapping))
    payload["hostinger"] = merged
    return payload


def _sku_tokens(sku: str) -> List[str]:
    return [x for x in re.split(r"[^A-Z0-9]+", str(sku or "").upper()) if len(x) >= 3 and x not in GENERIC_SKU_TOKENS]


def _legacy_short_sku_score(hostinger_sku: str, row: Mapping[str, Any]) -> int:
    """Score the original manually-created short Hostinger SKU against a units row.

    Legacy examples look like ``RAM_SAMSUNG_4GB_2133_FD43EA`` while DB SKUs are longer
    generated strings containing those tokens plus model/condition text. Every meaningful token
    must be present, which avoids matching the duplicate direct-eBay rows that share only a model.
    """
    tokens = _sku_tokens(hostinger_sku)
    if not tokens:
        return 0
    haystack = _norm(row.get("sku")) + "|" + _norm(row.get("title"))
    compact = haystack.replace("|", "")
    matched = [token for token in tokens if _norm(token) in compact]
    if len(matched) != len(tokens):
        return 0
    distinctive = sum(len(token) * 2 for token in matched if len(token) >= 5)
    ordinary = sum(len(token) for token in matched if len(token) < 5)
    return distinctive + ordinary


def match_variant_row(rows: Iterable[Mapping[str, Any]], product: Mapping[str, Any], variant: Mapping[str, Any], *, sellable_only: bool = False) -> Optional[Dict[str, Any]]:
    candidates = []
    for row in rows:
        if sellable_only and is_off_shelf_status(row.get("status")):
            continue
        candidates.append(row)
    product_id = _ident(product.get("id"))
    variant_id = _ident(variant.get("id"))
    for row in candidates:
        mapping = _hostinger_mapping(row)
        if variant_id and _ident(mapping.get("variant_id")) == variant_id:
            return dict(row)
        if product_id and variant_id and _ident(mapping.get("product_id")) == product_id and not _ident(mapping.get("variant_id")):
            return dict(row)
    sku_norm = _norm(variant.get("sku"))
    if sku_norm:
        exact = [row for row in candidates if sku_norm and _norm(row.get("sku")) == sku_norm]
        if len(exact) == 1:
            return dict(exact[0])
    scored: List[Tuple[int, Dict[str, Any]]] = []
    for row in candidates:
        score = _legacy_short_sku_score(_ident(variant.get("sku")), row)
        if score:
            scored.append((score, row))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0], reverse=True)
    if len(scored) == 1 or scored[0][0] > scored[1][0]:
        return dict(scored[0][1])
    return None


def variant_entries(products: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for product in products:
        variants = product.get("variants")
        if not isinstance(variants, list):
            continue
        for variant in variants:
            if isinstance(variant, Mapping):
                out.append({"product": dict(product), "variant": dict(variant)})
    return out


def sale_key(order: Mapping[str, Any], item: Mapping[str, Any]) -> str:
    return f"{_ident(order.get('id'))}:{_ident(item.get('id'))}"


def sale_payload(order: Mapping[str, Any], item: Mapping[str, Any], row: Mapping[str, Any]) -> Dict[str, Any]:
    """Minimal internal sale provenance; intentionally no customer/address/phone/email fields."""
    qty = max(1, int(float(_ident(item.get("quantity")) or 1)))
    return {
        "kind": "hostinger_order_sale",
        "order_id": _ident(order.get("id")),
        "order_display_id": str(order.get("display_id") or ""),
        "line_item_id": _ident(item.get("id")),
        "variant_id": _ident(item.get("variant_id")),
        "sku": _ident(item.get("sku")),
        "quantity": qty,
        "unit_price_minor": int(float(_ident(item.get("unit_price")) or 0)),
        "total_minor": int(float(_ident(item.get("total")) or 0)),
        "currency": _ident(order.get("currency_code")) or _ident(row.get("currency")) or "usd",
        "order_created_at": _ident(order.get("created_at")),
        "order_payment_status": _ident(order.get("payment_status")),
        "order_fulfillment_status": _ident(order.get("fulfillment_status")),
        "parent_unit_id": _ident(row.get("id")) or _ident(row.get("unit_id")),
    }


def _hostinger_sales(row: Mapping[str, Any]) -> Dict[str, Any]:
    payload = _json_obj(row.get("source_payload"))
    sales = payload.get("hostinger_sales")
    return dict(sales) if isinstance(sales, Mapping) else {}


def _merged_sales_payload(row: Mapping[str, Any], key: str, sale: Mapping[str, Any]) -> Dict[str, Any]:
    payload = _json_obj(row.get("source_payload"))
    sales = payload.get("hostinger_sales") if isinstance(payload.get("hostinger_sales"), Mapping) else {}
    merged_sales = dict(sales)
    merged_sales[key] = dict(sale)
    payload["hostinger_sales"] = merged_sales
    return payload


def _sold_status(order: Mapping[str, Any]) -> str:
    fulfillment = _ident(order.get("fulfillment_status"))
    return f"sold:{fulfillment}" if fulfillment else "sold"


def _row_with_sale(rows: Iterable[Mapping[str, Any]], key: str) -> Optional[Dict[str, Any]]:
    for row in rows:
        if key in _hostinger_sales(row):
            return dict(row)
    return None


def run_order_sync(
    orders: Iterable[Mapping[str, Any]],
    rows: List[Dict[str, Any]],
    units: Any,
    *,
    state_path: Path,
    apply: bool = False,
    notify: bool = True,
    environ: Optional[Mapping[str, str]] = None,
    post: Optional[Callable[..., Any]] = None,
    clock: Callable[[], str] = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
) -> Dict[str, Any]:
    env = environ if environ is not None else os.environ
    post = post or ops_alerts.channel_post
    state = load_state(state_path)
    report: Dict[str, Any] = {"orders": 0, "new_lines": 0, "applied": 0, "would_apply": 0, "unmatched": 0, "status_updates": 0, "errors": [], "lines": []}
    products_rows = [dict(r) for r in rows]

    for summary in orders:
        report["orders"] += 1
        order = dict(summary)
        if not order.get("items"):
            # Tests and callers can pass detail objects directly; the CLI resolves summaries first.
            continue
        for item in order.get("items") or []:
            if not isinstance(item, Mapping):
                continue
            key = sale_key(order, item)
            qty = max(1, int(float(_ident(item.get("quantity")) or 1)))
            entry: Dict[str, Any] = {"order": _ident(order.get("id")), "line": _ident(item.get("id")), "qty": qty, "title": _ident(item.get("title"))[:70]}
            existing = _row_with_sale(products_rows, key)
            if existing is not None:
                sale = sale_payload(order, item, existing)
                old = _hostinger_sales(existing).get(key) if isinstance(_hostinger_sales(existing).get(key), Mapping) else {}
                changed = any((old.get(f) or "") != (sale.get(f) or "") for f in ("order_fulfillment_status", "order_payment_status"))
                desired_status = _sold_status(order)
                status_mismatch = is_off_shelf_status(existing.get("status")) and _ident(existing.get("status")) != desired_status
                if changed or status_mismatch:
                    body: Dict[str, Any] = {"source_payload": _merged_sales_payload(existing, key, sale)}
                    if status_mismatch:
                        body["status"] = desired_status
                    if apply:
                        try:
                            st, data = units.patch_unit(_ident(existing.get("id")) or _ident(existing.get("unit_id")), body)
                        except Exception as e:  # noqa: BLE001
                            st, data = 0, str(e)
                        if 200 <= st < 300:
                            report["status_updates"] += 1
                            existing["source_payload"] = body["source_payload"]
                            if "status" in body:
                                existing["status"] = body["status"]
                        else:
                            report["errors"].append(f"{key}: status PATCH HTTP {st} {str(data)[:100]}")
                    entry["status_update"] = True
                state["applied"].setdefault(key, clock())
                report["lines"].append(entry)
                continue

            row = match_variant_row(products_rows, {}, {"id": _ident(item.get("variant_id")), "sku": _ident(item.get("sku"))}, sellable_only=True)
            if row is None:
                # Order line SKUs are the legacy Hostinger SKU; match by that full fake variant shape.
                fake_product: Dict[str, Any] = {}
                fake_variant = {"id": "", "sku": _ident(item.get("sku"))}
                row = match_variant_row(products_rows, fake_product, fake_variant, sellable_only=True)
            entry["unit"] = _ident((row or {}).get("id")) or None
            if key not in state["seen"]:
                report["new_lines"] += 1
                if row is None:
                    report["unmatched"] += 1
                    msg = f"Hostinger order {_ident(order.get('display_id')) or _ident(order.get('id'))}: {entry['title'] or 'item'} x{qty} matches NO unit (sku {_ident(item.get('sku')) or '-'}). Needs a human."
                else:
                    on_hand = int(float(_ident(row.get("qty_on_hand")) or 0))
                    msg = f"Hostinger order {_ident(order.get('display_id')) or _ident(order.get('id'))}: {entry['title'] or 'item'} x{qty} -> unit {_ident(row.get('id'))} (qty {on_hand} -> {max(0, on_hand - qty)}) {'will apply' if apply else 'dry run, not applied'}"
                if notify:
                    post("orders-cs", msg, environ=env)
                state["seen"][key] = clock()
                entry["notice"] = msg
            if row is None or key in state["applied"]:
                report["lines"].append(entry)
                continue
            on_hand = int(float(_ident(row.get("qty_on_hand")) or 0))
            new_qty = max(0, on_hand - qty)
            sale = sale_payload(order, item, row)
            body = {"qty_on_hand": new_qty, "source_payload": _merged_sales_payload(row, key, sale)}
            if new_qty == 0 and not is_off_shelf_status(row.get("status")):
                body["status"] = _sold_status(order)
            if not apply:
                report["would_apply"] += 1
                entry["would_apply"] = {"qty_on_hand": new_qty, **({"status": body["status"]} if "status" in body else {})}
                report["lines"].append(entry)
                continue
            try:
                st, data = units.patch_unit(_ident(row.get("id")) or _ident(row.get("unit_id")), body)
            except Exception as e:  # noqa: BLE001
                st, data = 0, str(e)
            if 200 <= st < 300:
                state["applied"][key] = clock()
                report["applied"] += 1
                entry["applied"] = {"qty_on_hand": new_qty, **({"status": body["status"]} if "status" in body else {})}
                row["qty_on_hand"] = new_qty
                row["source_payload"] = body["source_payload"]
                if "status" in body:
                    row["status"] = body["status"]
                for idx, original in enumerate(products_rows):
                    if _ident(original.get("id")) == _ident(row.get("id")):
                        products_rows[idx] = dict(row)
                        break
            else:
                report["errors"].append(f"{key}: PATCH HTTP {st} {str(data)[:100]}")
                ops_alerts.alert("hostinger-sync", f"could not apply Hostinger order {_ident(order.get('id'))} to unit {_ident(row.get('id'))}: HTTP {st}", key="hostinger-sync:order-patch")
            report["lines"].append(entry)

    save_state(state_path, state)
    return report


def product_sync_action(row: Mapping[str, Any], product: Mapping[str, Any], variant: Mapping[str, Any]) -> Dict[str, Any]:
    db_qty = int(float(_ident(row.get("qty_on_hand")) or 0))
    host_qty = _variant_qty(variant)
    manage = bool(variant.get("manage_inventory"))
    patch: Dict[str, Any] = {"variant_id": _ident(variant.get("id"))}
    reasons: List[str] = []
    price = _price_minor(row)
    host_price = _variant_price(variant)
    if price is not None and price != host_price:
        patch["prices"] = [{"amount": price, "currency": (_ident(row.get("currency")) or "usd").lower()[:3]}]
        reasons.append("price")
    if not manage:
        patch["manage_inventory"] = True
        patch["inventory_quantity"] = db_qty
        reasons.append("initialize_inventory")
    elif host_qty is not None and db_qty < host_qty:
        patch["inventory_quantity"] = db_qty
        reasons.append("decrease_inventory")
    elif host_qty is not None and db_qty > host_qty:
        reasons.append("hostinger_lower_than_db_possible_unimported_sale")
    return {"patch": patch, "reasons": reasons, "db_qty": db_qty, "host_qty": host_qty, "price": price, "host_price": host_price}


def _plain_description(row: Mapping[str, Any]) -> str:
    text = _ident(row.get("description_html"))
    if not text:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</p>", "\n\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(re.sub(r"\n{3,}", "\n\n", text)).strip()[:5000]


def run_product_sync(
    rows: List[Dict[str, Any]],
    products: List[Dict[str, Any]],
    hostinger: Any,
    units: Any,
    *,
    state_path: Path,
    apply: bool = False,
    create_missing: bool = False,
    upload_images: bool = True,
    pause: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], str] = lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
) -> Dict[str, Any]:
    state = load_state(state_path)
    entries = variant_entries(products)
    matched_units: set[str] = set()
    report: Dict[str, Any] = {"products": len(products), "variants": len(entries), "matched": 0, "unmatched_variants": 0, "mapping_would_update": 0, "mapping_updated": 0, "variant_would_update": 0, "variant_updated": 0, "image_would_upload": 0, "image_uploaded": 0, "created": 0, "errors": [], "actions": []}

    for entry in entries:
        product, variant = entry["product"], entry["variant"]
        row = match_variant_row(rows, product, variant)
        action: Dict[str, Any] = {"product_id": _ident(product.get("id")), "variant_id": _ident(variant.get("id")), "sku": _ident(variant.get("sku")), "title": _ident(product.get("title"))[:70]}
        if row is None:
            report["unmatched_variants"] += 1
            action["unmatched"] = True
            report["actions"].append(action)
            continue
        report["matched"] += 1
        unit_key = _ident(row.get("id")) or _ident(row.get("unit_id"))
        matched_units.add(unit_key)
        action["unit"] = unit_key
        mapping = {
            "store_id": getattr(hostinger, "store_id", ""),
            "product_id": _ident(product.get("id")),
            "variant_id": _ident(variant.get("id")),
            "hostinger_sku": _ident(variant.get("sku")),
        }
        existing_mapping = _hostinger_mapping(row)
        mapping_needed = any(_ident(existing_mapping.get(k)) != _ident(v) for k, v in mapping.items() if v)
        if mapping_needed:
            payload = _with_hostinger_mapping(row, mapping)
            if apply:
                try:
                    st, data = units.patch_unit(unit_key, {"source_payload": payload})
                except Exception as e:  # noqa: BLE001
                    st, data = 0, str(e)
                if 200 <= st < 300:
                    report["mapping_updated"] += 1
                    row["source_payload"] = payload
                else:
                    report["errors"].append(f"unit {unit_key}: mapping PATCH HTTP {st} {str(data)[:100]}")
            else:
                report["mapping_would_update"] += 1
            action["mapping"] = mapping

        sync = product_sync_action(row, product, variant)
        action.update({k: sync[k] for k in ("reasons", "db_qty", "host_qty", "price", "host_price")})
        patch = dict(sync["patch"])
        write_needed = len(patch) > 1 and sync["reasons"] and "hostinger_lower_than_db_possible_unimported_sale" not in sync["reasons"]
        # Price-only patches are valid; possible-sale mismatch alone never writes.
        if len(patch) > 1 and ("price" in sync["reasons"] or "initialize_inventory" in sync["reasons"] or "decrease_inventory" in sync["reasons"]):
            write_needed = True
        if write_needed:
            if apply:
                try:
                    st, data = hostinger.update_variants(_ident(product.get("id")), [patch])
                    ok = True
                except Exception as e:  # noqa: BLE001
                    ok, data = False, str(e)
                if ok:
                    report["variant_updated"] += 1
                    action["variant_patch"] = patch
                else:
                    report["errors"].append(f"product {_ident(product.get('id'))}: variant PATCH failed {str(data)[:140]}")
            else:
                report["variant_would_update"] += 1
                action["variant_patch"] = patch

        if upload_images and not _product_media_urls(product):
            urls = _unit_image_urls(row)[:4]
            for index, url in enumerate(urls):
                digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
                image_key = f"{_ident(product.get('id'))}:{digest}"
                if image_key in state["image_uploaded"]:
                    continue
                failed_at = _ident(state["image_failed"].get(image_key))
                if failed_at:
                    # Retry failures at most once per day.
                    try:
                        failed_dt = _dt.datetime.fromisoformat(failed_at.replace("Z", "+00:00"))
                        if (_dt.datetime.now(_dt.timezone.utc) - failed_dt).total_seconds() < 86400:
                            continue
                    except ValueError:
                        pass
                report["image_would_upload"] += 1
                action.setdefault("images", []).append(url)
                if apply:
                    try:
                        hostinger.attach_image_url(_ident(product.get("id")), url, is_thumbnail=index == 0)
                        state["image_uploaded"][image_key] = clock()
                        state["image_failed"].pop(image_key, None)
                        report["image_uploaded"] += 1
                    except Exception as e:  # noqa: BLE001
                        state["image_failed"][image_key] = clock()
                        report["errors"].append(f"product {_ident(product.get('id'))}: image upload failed {str(e)[:140]}")
                    if pause:
                        sleep(pause)
        report["actions"].append(action)

    if create_missing:
        for row in rows:
            unit_key = _ident(row.get("id")) or _ident(row.get("unit_id"))
            if unit_key in matched_units or is_off_shelf_status(row.get("status")) or int(float(_ident(row.get("qty_on_hand")) or 0)) <= 0:
                continue
            price = _price_minor(row)
            if price is None:
                continue
            action = {"unit": unit_key, "title": _ident(row.get("title"))[:70], "create_missing": True}
            if apply:
                try:
                    created = hostinger.create_physical_product(name=_ident(row.get("title")) or _ident(row.get("sku")), price_minor=price, description=_plain_description(row), currency=_ident(row.get("currency")) or "usd")
                    action["created_product"] = created
                    report["created"] += 1
                except Exception as e:  # noqa: BLE001
                    report["errors"].append(f"unit {unit_key}: product create failed {str(e)[:140]}")
            report["actions"].append(action)

    save_state(state_path, state)
    return report


def _resolve_order_details(api: HostingerApi, summaries: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for summary in summaries:
        oid = _ident(summary.get("id"))
        if not oid:
            continue
        detail = api.get_order(oid)
        if detail:
            out.append(detail)
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Synchronize Hostinger ecommerce orders/products with S-Mart units")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true", help="write S-Mart/Hostinger (also needs HOSTINGER_SYNC_APPLY=1)")
    p.add_argument("--store-id", default=os.environ.get("HOSTINGER_STORE_ID") or DEFAULT_STORE_ID)
    p.add_argument("--state", help=f"state file (default {DEFAULT_STATE})")
    p.add_argument("--skip-orders", action="store_true")
    p.add_argument("--skip-products", action="store_true")
    p.add_argument("--create-missing", action="store_true", help="create Hostinger products for active units with no matched product")
    p.add_argument("--no-images", action="store_true")
    p.add_argument("--pause", type=float, default=0.1)
    p.add_argument("--env-file")
    p.add_argument("--report")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.env_file:
        units_sync._load_env_file(args.env_file)
    else:
        units_sync._load_env_file("/opt/s-mart-discord-ops/.env")
    apply = bool(args.apply) and os.environ.get("HOSTINGER_SYNC_APPLY") == "1"
    if args.apply and not apply:
        print("--apply ignored: HOSTINGER_SYNC_APPLY is not 1 (dry run)", file=sys.stderr)
    units_token = os.environ.get("S_MART_API_TOKEN") or os.environ.get("S_MART_MCP_TOKEN") or ""
    hostinger_token = os.environ.get("HOSTINGER_ECOMMERCE_API_TOKEN") or os.environ.get("HOSTINGER_API_TOKEN") or os.environ.get("S_MART_API_TOKEN_2") or ""
    if not units_token or not hostinger_token:
        print("S_MART_API_TOKEN and a Hostinger ecommerce API token are required", file=sys.stderr)
        return 2
    units_base = os.environ.get("S_MART_API_BASE") or "https://api.example.com/v1"
    units = units_sync.UnitsApi(units_base, units_token)
    hostinger = HostingerApi(hostinger_token, args.store_id)
    state_path = Path(args.state or os.environ.get("HOSTINGER_SYNC_STATE") or DEFAULT_STATE)
    try:
        rows = list(units.iter_units())
        products = hostinger.list_products()
        summaries = [] if args.skip_orders else hostinger.list_captured_orders()
        orders = [] if args.skip_orders else _resolve_order_details(hostinger, summaries)
    except Exception as e:  # noqa: BLE001
        ops_alerts.alert("hostinger-sync", f"could not load Hostinger/units state: {str(e)[:140]}", key="hostinger-sync:load")
        print(f"load failed: {e}", file=sys.stderr)
        return 1

    combined: Dict[str, Any] = {"apply": apply, "store_id": args.store_id}
    errors = 0
    if not args.skip_orders:
        order_report = run_order_sync(orders, rows, units, state_path=state_path, apply=apply)
        combined["orders"] = {k: v for k, v in order_report.items() if k != "lines"}
        errors += len(order_report.get("errors") or [])
        # Re-fetch is intentionally avoided; run_order_sync mutates its row copies enough for same-run product sync.
    if not args.skip_products:
        product_report = run_product_sync(rows, products, hostinger, units, state_path=state_path, apply=apply, create_missing=args.create_missing, upload_images=not args.no_images, pause=args.pause)
        combined["products"] = {k: v for k, v in product_report.items() if k != "actions"}
        errors += len(product_report.get("errors") or [])
    if args.report:
        Path(args.report).write_text(json.dumps(combined, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps(combined, sort_keys=True))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
