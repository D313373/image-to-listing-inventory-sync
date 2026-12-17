from __future__ import annotations

import os
import urllib.parse
from typing import Any

from .auth import EbayAuthError, get_app_token
from .http_util import request_json


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    return float(raw)


def laptop_floor() -> float:
    """Minimum list price for laptops only (components use component_floor)."""
    return _env_float("EBAY_MIN_LAPTOP_PRICE", 250.0)


def component_floor() -> float:
    return _env_float("EBAY_MIN_COMPONENT_PRICE", 1.0)


def price_undercut() -> float:
    """Dollars below the cheapest active comparable listing."""
    return _env_float("EBAY_PRICE_UNDERCUT", 3.0)


def build_search_query(row: dict[str, str]) -> str:
    item_type = (row.get("item_type") or "laptop").lower()
    if item_type == "laptop":
        bits = [
            row.get("brand", ""),
            row.get("model_name", "") or row.get("model_number", ""),
            row.get("cpu", ""),
            f"{row.get('ram_gb', '')}GB" if row.get("ram_gb") else "",
            f"{row.get('storage_gb', '')}GB" if row.get("storage_gb") else "",
            "Windows 11 Pro",
            "laptop",
        ]
        return " ".join(b for b in bits if b).strip()
    bits = [
        row.get("brand", ""),
        row.get("component_spec", ""),
        row.get("ram_type", ""),
        f"{row.get('ram_gb', '')}GB" if row.get("ram_gb") else "",
        f"{row.get('ram_speed_mhz', '')}" if row.get("ram_speed_mhz") else "",
        item_type,
    ]
    return " ".join(b for b in bits if b).strip()


def _extract_prices(payload: dict[str, Any]) -> list[float]:
    prices: list[float] = []
    for item in payload.get("itemSummaries") or []:
        price = (item.get("price") or {}).get("value")
        try:
            if price is not None:
                prices.append(float(price))
        except (TypeError, ValueError):
            continue
    return prices


def search_active_prices(query: str, *, limit: int = 20) -> list[float]:
    if not query:
        return []
    try:
        token = get_app_token()
    except EbayAuthError:
        return []

    marketplace = os.environ.get("EBAY_MARKETPLACE_ID", "EBAY_US").strip() or "EBAY_US"
    qs = urllib.parse.urlencode(
        {
            "q": query,
            "limit": str(limit),
            "filter": "buyingOptions:{FIXED_PRICE}",
        }
    )
    status, payload = request_json(
        "GET",
        f"/buy/browse/v1/item_summary/search?{qs}",
        token=token,
        extra_headers={"X-EBAY-C-MARKETPLACE-ID": marketplace},
    )
    if status >= 300 or not isinstance(payload, dict):
        return []
    return _extract_prices(payload)


def price_from_comps(comps: list[float], *, floor: float) -> tuple[float, str] | None:
    """Cheapest active listing minus undercut, never below floor."""
    if not comps:
        return None
    cheapest = min(comps)
    undercut = price_undercut()
    raw = cheapest - undercut
    price = round(max(floor, raw), 2)
    reason = (
        f"cheapest_active={cheapest:.2f}-undercut={undercut:.2f} "
        f"n={len(comps)}"
    )
    if raw < floor:
        reason += f"; floored_from={raw:.2f}_to={floor:.2f}"
    return price, reason


def competitive_price(row: dict[str, str]) -> tuple[float, str]:
    """
    Returns (price, reason).

    When live comps exist: list at (cheapest active - EBAY_PRICE_UNDERCUT),
    never below the item floor (laptops default $250; components use
    EBAY_MIN_COMPONENT_PRICE).
    When no comps: keep an existing list_price if present, else the floor.
    """
    item_type = (row.get("item_type") or "laptop").lower()
    floor = laptop_floor() if item_type == "laptop" else component_floor()

    query = build_search_query(row)
    market = search_active_prices(query)
    from_comps = price_from_comps(market, floor=floor)
    if from_comps:
        price, reason = from_comps
        return price, f"{reason} query={query!r}"

    manual = None
    if (row.get("list_price") or "").strip():
        try:
            manual = float(row["list_price"])
        except ValueError:
            manual = None

    if manual is not None:
        price = max(manual, floor)
        reason = f"no_market_comps; kept_list_price={manual:.2f} query={query!r}"
    else:
        price = floor
        reason = f"no_market_comps; fallback_floor query={query!r}"

    if price < floor:
        reason += f"; floored_from={price:.2f}_to={floor:.2f}"
        price = floor

    return round(price, 2), reason
