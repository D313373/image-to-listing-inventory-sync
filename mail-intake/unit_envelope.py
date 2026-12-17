"""Draft-unit eBay envelope + promoted fields for POST /v1/units.

Contract: units-full-schema-contract.md (envelope JSON + promoted columns).
Rules: never invent values. Anything not known at intake stays absent and is
listed in ``ebay_sync_meta.intake_missing`` so prep / the draft gate can see it.
Policy ids, merchant location and categories come from env only (same names as
Windows ``ebay/sync.py``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Dict, List, Mapping, Optional

from envelope_core import CONDITION_ENUM, normalize_condition, package_columns
from listing_compliance import ensure_resale_disclaimer, sanitize_listing_title

CATEGORY_ENV = {
    "laptop": ("EBAY_CATEGORY_LAPTOP", "177"),
    "ram": ("EBAY_CATEGORY_RAM", "170083"),
    "ssd": ("EBAY_CATEGORY_SSD", "175669"),
}
# Intake item_type is only lot|component|machine; a category is set only when a
# specific type (laptop|ram|ssd) is known. No 162 "other" guess.
SPECIFIC_TYPES = frozenset({"laptop", "ram", "ssd"})

# Fields eBay/the system truly needs before a fixed-price listing can publish.
# Item specifics, package size, and a free-text condition note improve quality but are not blanket requirements.
REQUIRED_FOR_READY = (
    "title",
    "description_html",
    "condition_id",
    "category_id",
    "fulfillment_policy_id",
    "payment_policy_id",
    "return_policy_id",
    "merchant_location_key",
    "qty_on_hand",
    "list_price",
    "photos",
)

# A listing draft card needs these three. Package weight/dimensions are optional at draft time and are
# checked by the publisher against the actual eBay shipping policy, so they are deliberately absent here.
DRAFT_REQUIRED_FIELDS = ("title", "list_price", "photos")


def ebay_sku_for(config_key: str) -> str:
    """Same rule as ebay.catalog_io.config_key_to_sku (alnum, <=50)."""
    raw = re.sub(r"[^A-Za-z0-9]+", "", config_key or "").upper()
    if not raw:
        return "ITEM"
    if len(raw) <= 50:
        return raw
    digest = hashlib.sha1((config_key or "").encode("utf-8")).hexdigest()[:8].upper()
    return f"{raw[:42]}{digest}"[:50]


def _env(environ: Mapping[str, str], name: str, default: str = "") -> str:
    return (environ.get(name) or default).strip()


def category_id_for(item_type: str, environ: Mapping[str, str]) -> str:
    ent = CATEGORY_ENV.get((item_type or "").lower())
    return _env(environ, ent[0], ent[1]) if ent else ""


def infer_category_id(item_type: str, title: str, aspects: Mapping[str, List[str]], environ: Mapping[str, str]) -> str:
    """High-confidence category inference only; never falls back to a generic bucket."""
    direct = category_id_for(item_type, environ)
    if direct:
        return direct
    bits = [title or "", (item_type or "").replace("_", " ")]
    for name, vals in (aspects or {}).items():
        if str(name).strip().lower() == "type":
            bits.extend(str(v) for v in vals)
    text = " ".join(bits).lower()
    if re.search(r"\b(toner|toner cartridge|print cartridge)\b", text):
        return _env(environ, "EBAY_CATEGORY_TONER", "16204") or "16204"
    if re.search(r"\bink cartridge\b", text):
        return _env(environ, "EBAY_CATEGORY_INK", "16191") or "16191"
    return ""


def _pkg_default(item_type: str, environ: Mapping[str, str]) -> Optional[dict]:
    """Operator-owned package defaults: MAIL_INTAKE_PKG_DEFAULTS_JSON.

    Shape: {"ram": {"weight": {"value": 1, "unit": "OUNCE"},
                    "dimensions": {"length": 6, "width": 3, "height": 1, "unit": "INCH"}}}
    Code ships no defaults; absent -> reported missing.
    """
    raw = _env(environ, "MAIL_INTAKE_PKG_DEFAULTS_JSON")
    if not raw:
        return None
    try:
        table = json.loads(raw)
    except json.JSONDecodeError:
        return None
    ent = table.get((item_type or "").lower()) if isinstance(table, dict) else None
    return ent if isinstance(ent, dict) else None


def _clean_aspects(raw: Any) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        name = str(k).strip()[:65]
        vals = v if isinstance(v, list) else [v]
        vals = [str(x).strip()[:65] for x in vals if x is not None and str(x).strip()]
        if name and vals:
            out[name] = vals
    return out


def description_html_from(title: str, aspects: Dict[str, List[str]], cond_desc: str) -> str:
    """Facts-only description (no marketing claims, no pricing note)."""
    lines = [f"<h2>{title}</h2>", "<ul>"]
    for name, vals in aspects.items():
        lines.append(f"<li><b>{name}:</b> {', '.join(vals)}</li>")
    lines.append("</ul>")
    if cond_desc:
        lines.append(f"<p>{cond_desc}</p>")
    return ensure_resale_disclaimer("\n".join(lines))


def build_unit_fields(
    *,
    unit_id: str,
    config_key: str,
    item_type: str,
    list_price: Optional[float],
    qty: int,
    photo_count: int,
    enrichment: Optional[Mapping[str, Any]] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """Extra POST /v1/units keys: promoted columns + envelopes + sync meta.

    ``enrichment`` is the VL ``describe_item`` JSON (title, brand, mpn, upc,
    aspects, condition_id, condition_description, description_text,
    package{weight,dimensions}); every key optional, nulls ignored.
    """
    environ = environ if environ is not None else os.environ
    enr = dict(enrichment or {})
    sku = ebay_sku_for(config_key)
    marketplace = _env(environ, "EBAY_MARKETPLACE_ID", "EBAY_US") or "EBAY_US"
    currency = _env(environ, "EBAY_CURRENCY", "USD") or "USD"
    enr_type = str(enr.get("item_type") or "").strip().lower()
    specific_type = enr_type if enr_type in SPECIFIC_TYPES else (item_type or "").lower()

    aspects = _clean_aspects(enr.get("aspects"))
    title = sanitize_listing_title(
        enr.get('title'), environ,
        identifiers=(enr.get('mpn'), aspects.get('MPN'), aspects.get('Model'),
                     aspects.get('Manufacturer Part Number')),
    )
    category = infer_category_id(specific_type, title, aspects, environ)
    brand = str(enr.get("brand") or "").strip()[:128]
    mpn = str(enr.get("mpn") or "").strip()[:128]
    upc = str(enr.get("upc") or "").strip()[:32]
    if brand:
        aspects.setdefault("Brand", [brand])
    if mpn:
        aspects.setdefault("MPN", [mpn])
    cond_id = str(enr.get("condition_id") or "").strip().upper()
    if cond_id not in CONDITION_ENUM:
        cond_id = ""
    cond_desc = str(enr.get("condition_description") or "").strip()[:1000]

    pkg = enr.get("package") if isinstance(enr.get("package"), dict) else None
    pkg_source = "vl_label" if pkg else ""
    if not pkg:
        # Existing dimension presets may still be used. Weight needs explicit evidence.
        defaults = _pkg_default(item_type, environ) or {}
        if isinstance(defaults.get("dimensions"), dict):
            pkg = {"dimensions": defaults["dimensions"]}
            pkg_source = "operator_default"
    weight = pkg.get("weight") if pkg else None
    dims = pkg.get("dimensions") if pkg else None

    policies = {
        "fulfillmentPolicyId": _env(environ, "EBAY_FULFILLMENT_POLICY_ID"),
        "paymentPolicyId": _env(environ, "EBAY_PAYMENT_POLICY_ID"),
        "returnPolicyId": _env(environ, "EBAY_RETURN_POLICY_ID"),
    }
    policies = {k: v for k, v in policies.items() if v}
    location = _env(environ, "EBAY_MERCHANT_LOCATION_KEY")

    product: Dict[str, Any] = {}
    if title:
        product["title"] = title
    description_html = ""
    if title:
        description_html = description_html_from(title, aspects, cond_desc)
        product["description"] = description_html
    if aspects:
        product["aspects"] = aspects
    if brand:
        product["brand"] = brand
    if mpn:
        product["mpn"] = mpn
    if upc:
        product["upc"] = [upc]

    inv: Dict[str, Any] = {
        "availability": {"shipToLocationAvailability": {"quantity": int(qty)}},
        "product": product,
    }
    if cond_id:
        inv["condition"] = cond_id
    if cond_desc:
        inv["conditionDescription"] = cond_desc
    pkg_env: Dict[str, Any] = {}
    if isinstance(weight, dict):
        pkg_env["weight"] = weight
    if isinstance(dims, dict):
        pkg_env["dimensions"] = dims
    if pkg_env:
        inv["packageWeightAndSize"] = pkg_env

    offer: Dict[str, Any] = {
        "sku": sku,
        "marketplaceId": marketplace,
        "format": "FIXED_PRICE",
        "availableQuantity": int(qty),
        "includeCatalogProductDetails": False,
    }
    if category:
        offer["categoryId"] = category
    if list_price is not None:
        offer["pricingSummary"] = {
            "price": {"value": f"{float(list_price):.2f}", "currency": currency}
        }
    if policies:
        offer["listingPolicies"] = dict(policies)
    if location:
        offer["merchantLocationKey"] = location
    if description_html:
        offer["listingDescription"] = description_html

    fields: Dict[str, Any] = {
        "ebay_sku": sku,
        "marketplace_id": marketplace,
        "ebay_inventory_item": inv,
        "ebay_offer": offer,
    }
    if category:
        fields["category_id"] = category
    if specific_type in SPECIFIC_TYPES and (item_type or "").lower() not in ("lot", "machine"):
        fields["item_type"] = specific_type
    if title:
        fields["title"] = title
        fields["description_html"] = description_html
    if aspects:
        fields["item_specifics"] = aspects
    if brand:
        fields["brand"] = brand
    if mpn:
        fields["mpn"] = mpn
    if upc:
        fields["upc"] = upc
    if cond_id:
        fields["condition_id"] = cond_id
    if cond_desc:
        fields["condition_description"] = cond_desc
    if policies.get("fulfillmentPolicyId"):
        fields["fulfillment_policy_id"] = policies["fulfillmentPolicyId"]
    if policies.get("paymentPolicyId"):
        fields["payment_policy_id"] = policies["paymentPolicyId"]
    if policies.get("returnPolicyId"):
        fields["return_policy_id"] = policies["returnPolicyId"]
    if location:
        fields["merchant_location_key"] = location
    fields.update(package_columns(pkg_env))

    condition_raw = _env(environ, "MAIL_INTAKE_DEFAULT_CONDITION", "Used")
    if condition_raw:
        fields["condition_raw"] = condition_raw
        norm = normalize_condition(condition_raw, cond_id)
        if norm:
            fields["condition_normalized"] = norm

    missing = missing_for_ready(
        {
            "title": title,
            "description_html": description_html,
            "item_specifics": aspects,
            "condition_id": cond_id,
            "condition_description": cond_desc,
            "category_id": category,
            "package_weight": weight,
            "package_dimensions": dims,
            "fulfillment_policy_id": policies.get("fulfillmentPolicyId"),
            "payment_policy_id": policies.get("paymentPolicyId"),
            "return_policy_id": policies.get("returnPolicyId"),
            "merchant_location_key": location,
            "qty_on_hand": qty,
            "list_price": list_price,
            "photos": photo_count,
        }
    )
    fields["ebay_sync_meta"] = {
        "intake_missing": missing,
        "intake_package_source": pkg_source or None,
        "intake_enriched": bool(enrichment),
    }
    return fields


def missing_for_ready(have: Mapping[str, Any]) -> List[str]:
    """Names from REQUIRED_FOR_READY with empty / zero values."""
    out = []
    for name in REQUIRED_FOR_READY:
        val = have.get(name)
        if val is None or val == "" or val == {} or val == [] or val == 0:
            out.append(name)
    return out
