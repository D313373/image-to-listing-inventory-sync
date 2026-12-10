"""List price from similar active eBay listings (Browse API) when the seller gave none.

Reuses the repo's own pricing policy from ``ebay/ebay/pricing.py`` (cheapest comparable minus ``EBAY_PRICE_UNDERCUT``, never below the
item floor) and its app-token auth; this module only adds a search that keeps the listings so the draft can say which comps were used.
Never raises: any failure returns ``(None, reason)`` and intake leaves the price empty. No package weight / dimensions are involved.
Marketplace Insights (sold items) is a restricted API and is not wired; Browse shows active listings only.
"""

from __future__ import annotations

import os
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

CompsSearch = Callable[[str, Mapping[str, str]], List[Dict[str, Any]]]
SEARCH_LIMIT = 20
KEEP = 3


def _ebay_modules(environ: Mapping[str, str]) -> Tuple[Any, Any, Any]:
    here = Path(__file__).resolve().parent
    for d in (environ.get("S_MART_TOOLS_DIR") or "/opt/s-mart/tools", str(here.parent / "ebay")):
        if d and Path(d, "ebay", "pricing.py").exists() and d not in sys.path:
            sys.path.insert(0, d)
    from ebay import auth, http_util, pricing  # type: ignore

    return auth, http_util, pricing


def enabled(environ: Mapping[str, str]) -> bool:
    if str(environ.get("INTAKE_PRICE_COMPS", "1")).strip().lower() in ("0", "false", "no", "off"):
        return False
    return bool((environ.get("EBAY_CLIENT_ID") or "").strip() and (environ.get("EBAY_CLIENT_SECRET") or "").strip())


def browse_search(query: str, environ: Mapping[str, str], *, condition: str = "") -> List[Dict[str, Any]]:
    """Active fixed-price listings for ``query``: [{title, price, url, condition}] (raises on auth / HTTP errors)."""
    auth, http_util, _ = _ebay_modules(environ)
    token = auth.get_app_token()
    flt = "buyingOptions:{FIXED_PRICE}"
    cond = (condition or "").upper()
    if cond.startswith("USED"):
        flt += ",conditions:{USED}"
    elif cond.startswith("NEW"):
        flt += ",conditions:{NEW}"
    qs = urllib.parse.urlencode({"q": query, "limit": str(SEARCH_LIMIT), "filter": flt})
    status, payload = http_util.request_json(
        "GET",
        f"/buy/browse/v1/item_summary/search?{qs}",
        token=token,
        extra_headers={"X-EBAY-C-MARKETPLACE-ID": (environ.get("EBAY_MARKETPLACE_ID") or "EBAY_US").strip() or "EBAY_US"},
    )
    if status >= 300 or not isinstance(payload, dict):
        raise RuntimeError(f"Browse search HTTP {status}")
    out: List[Dict[str, Any]] = []
    for it in payload.get("itemSummaries") or []:
        try:
            price = float((it.get("price") or {}).get("value"))
        except (TypeError, ValueError):
            continue
        out.append({"title": str(it.get("title") or "")[:90], "price": price, "url": str(it.get("itemWebUrl") or ""), "condition": str(it.get("condition") or "")})
    return out


def comps_price(
    query: str,
    *,
    item_type: str = "",
    condition: str = "",
    environ: Mapping[str, str],
    search: Optional[CompsSearch] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """-> (result, why). ``result`` = {price, n, cheapest, undercut, floor, query, source, listings[<=3]}; None when no price could be derived."""
    q = " ".join((query or "").split())[:100]
    if not q:
        return None, "no search text (no title yet)"
    try:
        listings = search(q, environ) if search is not None else browse_search(q, environ, condition=condition)
    except Exception as e:  # noqa: BLE001
        return None, f"eBay comps failed: {type(e).__name__}: {str(e)[:120]}"
    listings = [x for x in listings if isinstance(x.get("price"), (int, float)) and x["price"] > 0]
    if not listings:
        return None, "no comparable active listings"
    try:
        _, _, pricing = _ebay_modules(environ)
        floor = pricing.laptop_floor() if (item_type or "").lower() == "laptop" else pricing.component_floor()
        undercut = pricing.price_undercut()
        got = pricing.price_from_comps([float(x["price"]) for x in listings], floor=floor)
    except Exception as e:  # noqa: BLE001
        return None, f"pricing policy unavailable: {type(e).__name__}: {str(e)[:120]}"
    if not got:
        return None, "no price from comps"
    price, reason = got
    best = sorted(listings, key=lambda x: x["price"])[:KEEP]
    return (
        {
            "price": float(price),
            "n": len(listings),
            "cheapest": min(float(x["price"]) for x in listings),
            "undercut": undercut,
            "floor": floor,
            "query": q,
            "source": "ebay_browse_active",
            "reason": reason,
            "listings": [{"title": x.get("title", ""), "price": x["price"], "url": x.get("url", "")} for x in best],
        },
        "ok",
    )


def note_for(c: Mapping[str, Any]) -> str:
    """One line for the card / draft."""
    ls = c.get("listings") or []
    shown = "; ".join(f"${x['price']:.2f}" + (f" {x['title'][:40]}" if x.get("title") else "") for x in ls[:KEEP])
    return (f"eBay active comps: {c.get('n')} listings, cheapest ${float(c.get('cheapest') or 0):.2f} - ${float(c.get('undercut') or 0):.2f} "
            f"= ${float(c.get('price') or 0):.2f} ({shown})")[:400]
