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


def _norm_text(text: str) -> str:
    return " ".join((text or "").upper().replace("SO-DIMM", "SODIMM").split())


def _memory_signature(text: str) -> Dict[str, Any]:
    """Key identity attributes for RAM/memory comparables.

    Browse search is broad: a query for one 16GB HMA82 stick also returns 8GB
    HMA81 sticks and 2x8GB kits. Pricing must never treat those as equivalent.
    """
    import re

    t = _norm_text(text)
    kit = re.search(r"(?<!\d)(\d+)\s*[X×]\s*(\d{1,3})\s*GB\b", t)
    module_gb = int(kit.group(2)) if kit else None
    kit_count = int(kit.group(1)) if kit else None
    if module_gb is None:
        caps = [int(x) for x in re.findall(r"(?<!\d)(\d{1,3})\s*GB\b", t)]
        module_gb = caps[0] if caps else None
    rank = None
    rm = re.search(r"(?<![A-Z0-9])([12])R\s*X\s*([48])(?![A-Z0-9])", t)
    if rm:
        rank = f"{rm.group(1)}RX{rm.group(2)}"
    part = None
    pm = re.search(r"\b((?:HMA|HMT|HMCG|M471|MTA|CT|KVR|F4)[A-Z0-9][A-Z0-9-]{4,})\b", t)
    if pm:
        part = pm.group(1).rstrip("-.,;")
    speed = None
    sm = re.search(r"(?:DDR\d-|PC\d-|(?<!\d))(\d{4})(?:T?\s*MHZ|(?=\b))", t)
    if sm and 1600 <= int(sm.group(1)) <= 6400:
        speed = int(sm.group(1))
    generation = None
    gm = re.search(r"\b(?:DDR|PC)([345])\b", t)
    if gm:
        generation = "DDR" + gm.group(1)
    form = None
    if "SODIMM" in t or "SO DIMM" in t or "LAPTOP RAM" in t or "LAPTOP MEMORY" in t:
        form = "sodimm"
    elif "SERVER RAM" in t or "SERVER MEMORY" in t or "RDIMM" in t or "ECC REG" in t:
        form = "server"
    elif "UDIMM" in t or re.search(r"\bDIMM\b", t):
        form = "dimm"
    is_memory = bool(module_gb or part or generation or "SODIMM" in t or re.search(r"\bRAM\b", t))
    return {"module_gb": module_gb, "kit_count": kit_count, "rank": rank, "part": part, "speed": speed, "generation": generation, "form": form, "is_memory": is_memory}


def _memory_compatible(query_sig: Mapping[str, Any], listing_title: str) -> Tuple[bool, str]:
    sig = _memory_signature(listing_title)
    if query_sig.get("part") and sig.get("part") != query_sig.get("part"):
        return False, "part"
    for key in ("module_gb", "rank", "generation", "speed"):
        if query_sig.get(key) is not None and sig.get(key) is not None and sig.get(key) != query_sig.get(key):
            return False, key
    # Kits are not equivalent to one higher-capacity stick even when the total GB matches.
    if query_sig.get("kit_count") != sig.get("kit_count"):
        if query_sig.get("kit_count") or sig.get("kit_count"):
            return False, "kit"
    if query_sig.get("form") == "sodimm" and sig.get("form") == "server":
        return False, "form"
    if query_sig.get("form") == "server" and sig.get("form") == "sodimm":
        return False, "form"
    return True, ""


def filter_relevant_listings(query: str, listings: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Drop clear spec mismatches. Currently conservative and memory-specific; non-memory queries are unchanged."""
    sig = _memory_signature(query)
    if not sig.get("is_memory") or not (sig.get("part") or sig.get("module_gb")):
        return list(listings), []
    good: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    for item in listings:
        ok, why = _memory_compatible(sig, str(item.get("title") or ""))
        (good if ok else rejected).append({**item, **({} if ok else {"mismatch": why})})
    return good, rejected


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
    raw_count = len(listings)
    listings, rejected = filter_relevant_listings(q, listings)
    if not listings:
        return None, f"no comparable active listings after spec filtering (ignored {raw_count} mismatched result{'s' if raw_count != 1 else ''})"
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
            "filter_version": 2,
            "n_raw": raw_count,
            "ignored": len(rejected),
            "ignored_reasons": sorted({str(x.get("mismatch") or "spec") for x in rejected}),
            "listings": [{"title": x.get("title", ""), "price": x["price"], "url": x.get("url", "")} for x in best],
        },
        "ok",
    )


def note_for(c: Mapping[str, Any]) -> str:
    """One line for the card / draft."""
    ls = c.get("listings") or []
    shown = "; ".join(f"${x['price']:.2f}" + (f" {x['title'][:40]}" if x.get("title") else "") for x in ls[:KEEP])
    ignored = int(c.get("ignored") or 0)
    filtered = f" ({ignored} spec mismatch{'es' if ignored != 1 else ''} ignored)" if ignored else ""
    return (f"eBay active comps: {c.get('n')} listings{filtered}, cheapest ${float(c.get('cheapest') or 0):.2f} - ${float(c.get('undercut') or 0):.2f} "
            f"= ${float(c.get('price') or 0):.2f} ({shown})")[:400]
