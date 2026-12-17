"""Screen eBay orders for freight forwarders and blocked destinations before anything ships.

Signals (any one holds the order for staff):
- ship-to or buyer registration country in ``SHIPPING_BLOCKED_COUNTRIES`` (ISO codes, default TR,KZ,KG,UZ);
- forwarder company names (Havvo, MyUS, Globalbox, ...) or freight words in the ship-to name/address;
- forwarder customer codes in the name/address (``A-4373``, ``VE-7764004``, ``ITB3547``, ``(1000049738)``, ``# 2660-6926``);
- a known forwarder warehouse address (built-in list + ``FREIGHT_FORWARDER_ADDRESSES_FILE`` JSON);
- a buyer registered outside the US shipping to a US address (the usual forwarder pattern).
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

DEFAULT_BLOCKED = "TR,KZ,KG,UZ"
DEFAULT_ADDRESSES_FILE = "/opt/s-mart-discord-ops/state/freight-forwarders.json"
US_TERRITORIES = {"US", "PR", "VI", "GU", "AS", "MP", "UM"}
COUNTRY_NAMES = {"TR": "Turkey", "KZ": "Kazakhstan", "KG": "Kyrgyzstan", "UZ": "Uzbekistan", "TJ": "Tajikistan", "TM": "Turkmenistan", "RU": "Russia", "BY": "Belarus", "UA": "Ukraine"}

FORWARDER_WORDS = re.compile(
    r"\b(havvo|myus|shipito|globalbox|aeropost|stackry|planet\s*express|skybox|ship7|usgobuy|eshopex|jetbox|"
    r"borderlinx|qwintry|bongo|viabox|shopandship|forward\w*|freight|cargo|logistics?|courier|grupo\s+genesis|"
    r"express\s+(?:inc|llc|corp)|\w+\s+express)\b",
    re.I,
)
SUITE_CODE = re.compile(r"#\s*\d{3,}-\d{3,}|\b\d{4,}-\d{4,}\b")
UNIT_DESIGNATOR = re.compile(r"\b(?:APT|APARTMENT|STE|SUITE|UNIT|SPC|SPACE|BLDG|RM|ROOM|LOT|FL|FLOOR|NO)\b\.?\s*#?\s*[A-Z0-9-]+")
CUSTOMER_CODE = re.compile(r"\b[A-Z]{1,4}[- ]?\d{4,}\b|\(\s*\d{5,}\s*\)")

SEED_ADDRESSES: List[Tuple[str, str, str]] = [
    ("705 CARSON DR", "19701", "Havvo Express, Bear DE"),
    ("4285 EXPRESS LN", "34249", "MyUS, Sarasota FL"),
    ("4283 EXPRESS LN", "34249", "MyUS, Sarasota FL"),
    ("8952 NW 24TH TER", "33172", "Venezuela forwarder, Doral FL"),
    ("1555 NW 82ND AVE", "33126", "Grupo Genesis, Doral FL"),
    ("8450 NW 68TH ST", "33166", "forwarder warehouse, Miami FL"),
    ("8578 NW 70TH ST", "33195", "Globalbox, Miami FL"),
    ("1800 W HAWTHORNE LN", "60185", "forwarder warehouse, West Chicago IL"),
    ("5253 SE 82ND AVE", "97266", "forwarder warehouse, Portland OR"),
]

_SUFFIX = {
    "STREET": "ST", "AVENUE": "AVE", "AV": "AVE", "TERRACE": "TER", "TERR": "TER", "LANE": "LN", "DRIVE": "DR",
    "ROAD": "RD", "BOULEVARD": "BLVD", "PLACE": "PL", "COURT": "CT", "WAY": "WAY", "PARKWAY": "PKWY", "HIGHWAY": "HWY",
    "NORTHWEST": "NW", "NORTHEAST": "NE", "SOUTHWEST": "SW", "SOUTHEAST": "SE", "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W",
}


def normalize_street(line: Any) -> str:
    s = re.sub(r"[^A-Z0-9 ]", " ", str(line or "").upper().split(",")[0])
    words = [_SUFFIX.get(w, w) for w in s.split()]
    out: List[str] = []
    for w in words:
        if w in {"STE", "SUITE", "UNIT", "APT", "#"}:
            break
        out.append(w)
    return " ".join(out)


def blocked_countries(env: Optional[Mapping[str, str]] = None) -> List[str]:
    e = env if env is not None else os.environ
    raw = (e.get("SHIPPING_BLOCKED_COUNTRIES") or DEFAULT_BLOCKED).upper()
    return [c for c in re.split(r"[\s,;]+", raw) if re.fullmatch(r"[A-Z]{2}", c)]


def country_label(code: str) -> str:
    return f"{COUNTRY_NAMES.get(code, code)} ({code})" if code else "unknown"


def load_addresses(env: Optional[Mapping[str, str]] = None) -> List[Tuple[str, str, str]]:
    e = env if env is not None else os.environ
    out = list(SEED_ADDRESSES)
    path = Path(e.get("FREIGHT_FORWARDER_ADDRESSES_FILE") or DEFAULT_ADDRESSES_FILE)
    try:
        for item in json.loads(path.read_text(encoding="utf-8")):
            if isinstance(item, dict) and item.get("street") and item.get("zip"):
                out.append((normalize_street(item["street"]), str(item["zip"])[:5], str(item.get("label") or "known forwarder")))
    except (OSError, ValueError):
        pass
    return out


def _ship_to(order: Mapping[str, Any]) -> Dict[str, Any]:
    for step in order.get("fulfillmentStartInstructions") or []:
        ship = ((step or {}).get("shippingStep") or {}).get("shipTo")
        if isinstance(ship, dict):
            return ship
    return {}


def screen_order(
    order: Mapping[str, Any],
    *,
    env: Optional[Mapping[str, str]] = None,
    addresses: Optional[Iterable[Tuple[str, str, str]]] = None,
) -> Dict[str, Any]:
    ship = _ship_to(order)
    addr = ship.get("contactAddress") or {}
    buyer = order.get("buyer") if isinstance(order.get("buyer"), dict) else {}
    reg = ((buyer.get("buyerRegistrationAddress") or {}).get("contactAddress") or {}) if isinstance(buyer, dict) else {}
    ship_country = str(addr.get("countryCode") or "").upper()
    reg_country = str(reg.get("countryCode") or "").upper()
    name = str(ship.get("fullName") or "")
    lines = [str(addr.get(k) or "") for k in ("addressLine1", "addressLine2")]
    text = " ".join([name, *lines])
    reasons: List[str] = []

    blocked = set(blocked_countries(env))
    if ship_country in blocked:
        reasons.append(f"ships to blocked country {country_label(ship_country)}")
    if reg_country in blocked:
        reasons.append(f"buyer registered in blocked country {country_label(reg_country)}")
    m = FORWARDER_WORDS.search(text)
    if m:
        reasons.append(f"freight forwarder name in address: \"{m.group(0)}\"")
    code_text = f"{name} {lines[1]} {lines[0].split(',', 1)[1] if ',' in lines[0] else ''}".upper()
    c = SUITE_CODE.search(code_text) or CUSTOMER_CODE.search(UNIT_DESIGNATOR.sub(" ", code_text))
    if c:
        reasons.append(f"forwarder customer code in name/address: \"{c.group(0).strip()}\"")
    street = normalize_street(lines[0])
    zip5 = str(addr.get("postalCode") or "")[:5]
    for known_street, known_zip, label in (addresses if addresses is not None else load_addresses(env)):
        if street and street == known_street and zip5 == known_zip:
            reasons.append(f"known forwarder warehouse ({label})")
            break
    if ship_country in US_TERRITORIES and reg_country and reg_country not in US_TERRITORIES:
        reasons.append(f"buyer registered in {country_label(reg_country)} but ships to a US address")

    return {
        "order_id": str(order.get("orderId") or ""),
        "hold": bool(reasons),
        "reasons": reasons,
        "ship_to": f"{name} / {', '.join(x for x in lines if x)} {addr.get('city') or ''} {addr.get('stateOrProvince') or ''} {addr.get('postalCode') or ''} {ship_country}".strip(),
        "registered": f"{reg.get('city') or ''} {reg_country}".strip(),
    }


def hold_message(result: Mapping[str, Any], buyer: str = "") -> str:
    reasons = "; ".join(result.get("reasons") or [])
    who = f" from {buyer}" if buyer else ""
    return (
        f"HOLD - do not ship eBay order {result.get('order_id')}{who}. {reasons}. "
        f"Ship-to: {result.get('ship_to')}. Buyer registered: {result.get('registered') or 'unknown'}. "
        "We do not ship to freight forwarders or blocked countries: ask the buyer for a direct US address or cancel the order in Seller Hub."
    )
