"""Per-item operator overrides for discord intake (`qty:3`, `price:$440`, ...).

An override *fully replaces* the agent value for that field on that listing only:
the VL read is told not to produce it, any value it returns is dropped, the
override is written to the unit (promoted column + eBay envelope path, same
overlay map as ``units-full-schema-contract.md``), and the field is recorded in
``ebay_sync_meta.intake_overrides`` so later re-reads and syncs leave it alone.

Pure functions, stdlib only. Values are validated here; nothing is guessed.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from envelope_core import (
    CONDITION_ENUM,
    deep_merge,
    package_columns,
    patch_body_for_field,
)

ITEM_TYPES = ("laptop", "ram", "ssd", "machine", "component")

# Keys users may type that are never unit-field overrides (system / ops owned).
NOT_OVERRIDABLE = frozenset(
    {
        "status", "id", "unit_id", "source", "source_item_id", "config_key",
        "photo_count", "ebay_item_id", "ebay_offer_id", "ebay_inventory_item",
        "ebay_offer", "ebay_offer_listing", "ebay_sync_meta",
        "ebay_product_compatibility", "specs_json", "sold_price", "sold_date",
    }
)

# Grammar-level keys that steer parsing instead of setting a unit field.
DIRECTIVE_KEYS = ("lot", "value", "photos")

_CONDITION_WORDS = {
    "new": "NEW",
    "brand new": "NEW",
    "new other": "NEW_OTHER",
    "open box": "NEW_OTHER",
    "new with defects": "NEW_WITH_DEFECTS",
    "like new": "LIKE_NEW",
    "refurbished": "SELLER_REFURBISHED",
    "seller refurbished": "SELLER_REFURBISHED",
    "manufacturer refurbished": "MANUFACTURER_REFURBISHED",
    "certified refurbished": "CERTIFIED_REFURBISHED",
    "for parts": "FOR_PARTS_OR_NOT_WORKING",
    "parts": "FOR_PARTS_OR_NOT_WORKING",
    "not working": "FOR_PARTS_OR_NOT_WORKING",
    "used excellent": "USED_EXCELLENT",
    "used very good": "USED_VERY_GOOD",
    "used good": "USED_GOOD",
    "used acceptable": "USED_ACCEPTABLE",
}


@dataclass(frozen=True)
class FieldSpec:
    field: str
    aliases: Tuple[str, ...]
    hint: str


FIELD_SPECS: Tuple[FieldSpec, ...] = (
    FieldSpec("title", ("title",), "<=80 chars"),
    FieldSpec("list_price", ("price", "list_price", "ask"), "$440 or 440.00"),
    FieldSpec("qty_on_hand", ("qty", "quantity", "qty_on_hand"), "whole number >= 1"),
    FieldSpec("condition_id", ("condition", "condition_id", "cond"), "eBay enum (USED_GOOD) or: new, new other, like new, refurbished, for parts, used good"),
    FieldSpec("condition_description", ("condition_description", "cond_desc", "defects"), "<=1000 chars"),
    FieldSpec("category_id", ("category", "category_id", "cat"), "numeric eBay category id"),
    FieldSpec("secondary_category_id", ("category2", "secondary_category", "secondary_category_id"), "numeric eBay category id"),
    FieldSpec("ebay_sku", ("sku", "ebay_sku"), "A-Z 0-9, <=50"),
    FieldSpec("description_html", ("description", "desc", "description_html"), "single line text/HTML"),
    FieldSpec("brand", ("brand",), "<=128 chars"),
    FieldSpec("mpn", ("mpn",), "<=128 chars"),
    FieldSpec("upc", ("upc",), "<=32 chars"),
    FieldSpec("epid", ("epid",), "<=32 chars"),
    FieldSpec("item_specifics", ("specifics", "aspects", "item_specifics"), "Name=v1|v2; Name2=v3"),
    FieldSpec("package_weight_oz", ("weight", "package_weight", "package_weight_oz"), "12oz, 1.5lb, 300g, 0.5kg (bare number = oz)"),
    FieldSpec("package_dimensions", ("dims", "size", "package_dimensions"), "6x3x1 in (or cm)"),
    FieldSpec("package_length_in", ("length", "package_length_in"), "inches (or 15cm)"),
    FieldSpec("package_width_in", ("width", "package_width_in"), "inches (or 15cm)"),
    FieldSpec("package_height_in", ("height", "package_height_in"), "inches (or 15cm)"),
    FieldSpec("fulfillment_policy_id", ("fulfillment_policy_id", "fulfillment_policy"), "policy id"),
    FieldSpec("payment_policy_id", ("payment_policy_id", "payment_policy"), "policy id"),
    FieldSpec("return_policy_id", ("return_policy_id", "return_policy"), "policy id"),
    FieldSpec("merchant_location_key", ("merchant_location_key", "location"), "location key"),
    FieldSpec("marketplace_id", ("marketplace_id", "marketplace"), "e.g. EBAY_US"),
    FieldSpec("item_type", ("type", "item_type"), "|".join(ITEM_TYPES)),
)

FIELD_BY_NAME: Dict[str, FieldSpec] = {s.field: s for s in FIELD_SPECS}
ALIAS_TO_FIELD: Dict[str, str] = {a: s.field for s in FIELD_SPECS for a in s.aliases}

_PRICE_RE = re.compile(r"^\d{1,6}(?:\.\d{1,2})?$")
_NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")


class OverrideError(ValueError):
    """Value rejected; message is user-facing."""


def canonical_field(key: str) -> Optional[str]:
    return ALIAS_TO_FIELD.get((key or "").strip().lower())


def all_known_keys() -> List[str]:
    """Every key the parser recognises (aliases + directives + system-owned)."""
    keys = set(ALIAS_TO_FIELD) | set(DIRECTIVE_KEYS) | set(NOT_OVERRIDABLE)
    return sorted(keys, key=lambda k: (-len(k), k))


def _tidy(n: float) -> Any:
    return int(n) if float(n).is_integer() else round(n, 3)


def parse_money(raw: str) -> str:
    s = re.sub(r"(?i)\s*(usd|dollars?)\s*$", "", (raw or "").strip())
    s = s.replace("$", "").replace(",", "").strip()
    if not _PRICE_RE.match(s) or float(s) <= 0:
        raise OverrideError(f"price `{raw}` is not a positive dollar amount (e.g. `$440` or `440.00`)")
    return f"{float(s):.2f}"


def parse_condition(raw: str) -> str:
    s = (raw or "").strip()
    enum = re.sub(r"[\s-]+", "_", s).upper()
    if enum in CONDITION_ENUM:
        return enum
    word = re.sub(r"[\s_-]+", " ", s).strip().lower()
    if word in _CONDITION_WORDS:
        return _CONDITION_WORDS[word]
    if word == "used":
        raise OverrideError(
            "condition `used` is ambiguous (category rules differ) — use USED_GOOD, USED_VERY_GOOD, "
            "USED_EXCELLENT, USED_ACCEPTABLE, NEW_OTHER, LIKE_NEW, SELLER_REFURBISHED or FOR_PARTS_OR_NOT_WORKING"
        )
    raise OverrideError(f"condition `{raw}` is not an eBay condition (e.g. USED_GOOD, NEW_OTHER, FOR_PARTS_OR_NOT_WORKING)")


def parse_weight_oz(raw: str) -> Tuple[Any, str]:
    """-> (ounces, display). Accepts oz/lb/g/kg; a bare number is ounces."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(oz|ounces?|lbs?|pounds?|g|grams?|kg|kilograms?)?\s*", raw or "", re.I)
    if not m:
        raise OverrideError(f"weight `{raw}` not understood (try `12oz`, `1.5lb`, `300g`)")
    val = float(m.group(1))
    unit = (m.group(2) or "oz").lower()
    if unit.startswith(("lb", "pound")):
        oz = val * 16.0
    elif unit.startswith("kg") or unit.startswith("kilo"):
        oz = val * 35.27396195
    elif unit in ("g",) or unit.startswith("gram"):
        oz = val / 28.349523125
    else:
        oz = val
    if oz <= 0:
        raise OverrideError("weight must be greater than 0")
    return _tidy(round(oz, 3)), f"{_tidy(round(oz, 3))} oz"


def parse_length_in(raw: str) -> Any:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(in|inch(?:es)?|\"|cm|mm)?\s*", raw or "", re.I)
    if not m:
        raise OverrideError(f"length `{raw}` not understood (try `6`, `6in`, `15cm`)")
    val = float(m.group(1))
    unit = (m.group(2) or "in").lower()
    if unit == "cm":
        val /= 2.54
    elif unit == "mm":
        val /= 25.4
    if val <= 0:
        raise OverrideError("length must be greater than 0")
    return _tidy(round(val, 3))


def parse_dims(raw: str) -> Dict[str, Any]:
    m = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*[x\u00d7*]\s*(\d+(?:\.\d+)?)\s*[x\u00d7*]\s*(\d+(?:\.\d+)?)\s*(in|inch(?:es)?|cm)?\s*",
        raw or "",
        re.I,
    )
    if not m:
        raise OverrideError(f"dims `{raw}` not understood (try `6x3x1 in` as length x width x height)")
    unit = "CENTIMETER" if (m.group(4) or "").lower() == "cm" else "INCH"
    dims = {
        "length": _tidy(float(m.group(1))),
        "width": _tidy(float(m.group(2))),
        "height": _tidy(float(m.group(3))),
        "unit": unit,
    }
    if min(dims["length"], dims["width"], dims["height"]) <= 0:
        raise OverrideError("dims must all be greater than 0")
    return dims


def parse_specifics(raw: str) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for part in re.split(r"\s*;\s*", (raw or "").strip()):
        if not part:
            continue
        if "=" not in part:
            raise OverrideError(f"specifics `{part}` needs `Name=value` (separate values with `|`, pairs with `;`)")
        name, _, vals = part.partition("=")
        name = name.strip()[:65]
        values = [v.strip()[:65] for v in vals.split("|") if v.strip()]
        if not name or not values:
            raise OverrideError(f"specifics `{part}` needs a name and at least one value")
        out[name] = values
    if not out:
        raise OverrideError("specifics is empty (use `Name=value; Name2=a|b`)")
    return out


def _text(max_len: int, label: str) -> Callable[[str], str]:
    def f(raw: str) -> str:
        v = " ".join((raw or "").split())
        if not v:
            raise OverrideError(f"{label} is empty")
        if len(v) > max_len:
            raise OverrideError(f"{label} is {len(v)} chars; max {max_len} (not truncated)")
        return v

    return f


def _digits(label: str, max_len: int = 12) -> Callable[[str], str]:
    def f(raw: str) -> str:
        v = (raw or "").strip()
        if not re.fullmatch(rf"\d{{1,{max_len}}}", v):
            raise OverrideError(f"{label} `{raw}` must be digits only")
        return v

    return f


def _qty(raw: str) -> int:
    v = (raw or "").strip()
    if not re.fullmatch(r"\d{1,5}", v) or int(v) < 1:
        raise OverrideError(f"qty `{raw}` must be a whole number >= 1")
    return int(v)


def _sku(raw: str) -> str:
    v = (raw or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{1,50}", v):
        raise OverrideError(f"sku `{raw}` must be letters/digits only, <=50 chars")
    return v


def _item_type(raw: str) -> str:
    v = (raw or "").strip().lower()
    if v not in ITEM_TYPES:
        raise OverrideError(f"type `{raw}` must be one of {', '.join(ITEM_TYPES)}")
    return v


_NORMALIZERS: Dict[str, Callable[[str], Any]] = {
    "title": _text(80, "title"),
    "list_price": parse_money,
    "qty_on_hand": _qty,
    "condition_id": parse_condition,
    "condition_description": _text(1000, "condition_description"),
    "category_id": _digits("category"),
    "secondary_category_id": _digits("category2"),
    "ebay_sku": _sku,
    "description_html": _text(20000, "description"),
    "brand": _text(128, "brand"),
    "mpn": _text(128, "mpn"),
    "upc": _text(32, "upc"),
    "epid": _text(32, "epid"),
    "item_specifics": parse_specifics,
    "package_weight_oz": lambda raw: parse_weight_oz(raw)[0],
    "package_dimensions": parse_dims,
    "package_length_in": parse_length_in,
    "package_width_in": parse_length_in,
    "package_height_in": parse_length_in,
    "fulfillment_policy_id": _text(64, "fulfillment_policy_id"),
    "payment_policy_id": _text(64, "payment_policy_id"),
    "return_policy_id": _text(64, "return_policy_id"),
    "merchant_location_key": _text(100, "merchant_location_key"),
    "marketplace_id": _text(32, "marketplace_id"),
    "item_type": _item_type,
}


def normalize_value(field: str, raw: str) -> Any:
    """Validate/normalise one override. Raises OverrideError (user-facing)."""
    fn = _NORMALIZERS.get(field)
    if fn is None:
        raise OverrideError(f"`{field}` cannot be overridden from intake")
    return fn(raw)


def display_value(field: str, value: Any) -> str:
    if field == "list_price":
        return f"${value}"
    if field == "item_specifics" and isinstance(value, dict):
        return "; ".join(f"{k}={'|'.join(v)}" for k, v in value.items())
    if field == "package_weight_oz":
        return f"{value} oz"
    if field == "package_dimensions" and isinstance(value, dict):
        u = "cm" if value.get("unit") == "CENTIMETER" else "in"
        return f"{value['length']}x{value['width']}x{value['height']} {u}"
    if field in ("package_length_in", "package_width_in", "package_height_in"):
        return f"{value} in"
    s = str(value)
    return s if len(s) <= 60 else s[:57] + "..."


def fragment(field: str, value: Any) -> Dict[str, Any]:
    """PATCH body for one normalised override: promoted column + envelope path.

    The units API deep-merges envelopes, so siblings survive. Uses the same
    overlay map as the Discord /listing edit (``patch_body_for_field``) where
    one exists.
    """
    if field == "title":
        return patch_body_for_field("title", value) or {}
    if field == "list_price":
        return patch_body_for_field("price", value) or {}
    if field == "qty_on_hand":
        return patch_body_for_field("qty", str(value)) or {}
    if field == "description_html":
        return patch_body_for_field("description", value) or {}
    if field == "condition_id":
        return patch_body_for_field("condition", value) or {}
    if field == "category_id":
        return patch_body_for_field("category", value) or {}
    if field == "condition_description":
        return {"condition_description": value, "ebay_inventory_item": {"conditionDescription": value}}
    if field == "secondary_category_id":
        return {"secondary_category_id": value, "ebay_offer": {"secondaryCategoryId": value}}
    if field == "ebay_sku":
        return {"ebay_sku": value, "ebay_offer": {"sku": value}}
    if field == "brand":
        return {
            "brand": value,
            "item_specifics": {"Brand": [value]},
            "ebay_inventory_item": {"product": {"brand": value, "aspects": {"Brand": [value]}}},
        }
    if field == "mpn":
        return {
            "mpn": value,
            "item_specifics": {"MPN": [value]},
            "ebay_inventory_item": {"product": {"mpn": value, "aspects": {"MPN": [value]}}},
        }
    if field == "upc":
        return {"upc": value, "ebay_inventory_item": {"product": {"upc": [value]}}}
    if field == "epid":
        return {"epid": value, "ebay_inventory_item": {"product": {"epid": value}}}
    if field == "item_specifics":
        return {
            "item_specifics": copy.deepcopy(value),
            "ebay_inventory_item": {"product": {"aspects": copy.deepcopy(value)}},
        }
    if field == "package_weight_oz":
        pkg = {"weight": {"value": value, "unit": "OUNCE"}}
        body: Dict[str, Any] = {"ebay_inventory_item": {"packageWeightAndSize": pkg}}
        body.update(package_columns(pkg))
        return body
    if field == "package_dimensions":
        pkg = {"dimensions": dict(value)}
        body = {"ebay_inventory_item": {"packageWeightAndSize": pkg}}
        body.update(package_columns(pkg))
        return body
    if field in ("package_length_in", "package_width_in", "package_height_in"):
        axis = {"package_length_in": "length", "package_width_in": "width", "package_height_in": "height"}[field]
        return {
            field: value,
            "ebay_inventory_item": {"packageWeightAndSize": {"dimensions": {axis: value, "unit": "INCH"}}},
        }
    if field in ("fulfillment_policy_id", "payment_policy_id", "return_policy_id"):
        key = {
            "fulfillment_policy_id": "fulfillmentPolicyId",
            "payment_policy_id": "paymentPolicyId",
            "return_policy_id": "returnPolicyId",
        }[field]
        return {field: value, "ebay_offer": {"listingPolicies": {key: value}}}
    if field == "merchant_location_key":
        return {field: value, "ebay_offer": {"merchantLocationKey": value}}
    if field == "marketplace_id":
        return {field: value, "ebay_offer": {"marketplaceId": value}}
    if field == "item_type":
        return {"item_type": value} if value in ("laptop", "ram", "ssd") else {}
    raise OverrideError(f"`{field}` cannot be overridden from intake")


# Fields the VL read produces; a matching override means the agent skips them.
VL_KEYS_BY_FIELD = {
    "title": ("title",),
    "brand": ("brand",),
    "mpn": ("mpn",),
    "upc": ("upc",),
    "item_specifics": ("aspects",),
    "condition_id": ("condition_id",),
    "condition_description": ("condition_description",),
    "item_type": ("item_type",),
}
VL_ALL_KEYS = ("title", "brand", "mpn", "upc", "aspects", "condition_id", "condition_description", "package", "item_type")


def vl_keys_overridden(overrides: Mapping[str, Any]) -> frozenset:
    keys = set()
    for f in overrides:
        keys.update(VL_KEYS_BY_FIELD.get(f, ()))
    if "package_weight_oz" in overrides and (
        "package_dimensions" in overrides
        or all(k in overrides for k in ("package_length_in", "package_width_in", "package_height_in"))
    ):
        keys.add("package")
    return frozenset(keys)


def read_needed(overrides: Mapping[str, Any]) -> bool:
    """False when every field the VL read could fill is already overridden."""
    return bool(set(VL_ALL_KEYS) - vl_keys_overridden(overrides))


def describe_hint(overrides: Mapping[str, Any]) -> str:
    skip = sorted(vl_keys_overridden(overrides))
    if not skip:
        return ""
    return "Seller already set these fields; do not infer or return them: " + ", ".join(skip) + "."


def merge_enrichment(enrichment: Mapping[str, Any], overrides: Mapping[str, Any]) -> Dict[str, Any]:
    """VL JSON with overridden keys dropped, override values injected.

    Feeding the final values into ``build_unit_fields`` keeps derived fields
    (description HTML, aspects Brand/MPN, category by type) consistent with the
    overrides instead of with a discarded agent value.
    """
    enr = {k: v for k, v in dict(enrichment or {}).items() if k not in vl_keys_overridden(overrides)}
    if "package_weight_oz" in overrides or "package_dimensions" in overrides:
        pkg = dict(enr.get("package") or {}) if isinstance(enr.get("package"), dict) else {}
        if "package_weight_oz" in overrides:
            pkg["weight"] = {"value": overrides["package_weight_oz"], "unit": "OUNCE"}
        if "package_dimensions" in overrides:
            pkg["dimensions"] = dict(overrides["package_dimensions"])
        enr["package"] = pkg
    for field, key in (
        ("title", "title"),
        ("brand", "brand"),
        ("mpn", "mpn"),
        ("upc", "upc"),
        ("condition_id", "condition_id"),
        ("condition_description", "condition_description"),
    ):
        if field in overrides:
            enr[key] = overrides[field]
    if "item_specifics" in overrides:
        enr["aspects"] = copy.deepcopy(overrides["item_specifics"])
    if overrides.get("item_type") in ("laptop", "ram", "ssd"):
        enr["item_type"] = overrides["item_type"]
    return enr


FRAGMENT_ORDER = [s.field for s in FIELD_SPECS]


def apply_overrides(row: Dict[str, Any], overrides: Mapping[str, Any]) -> Dict[str, Any]:
    """Deep-merge every override fragment over ``row`` (a POST/PATCH body)."""
    out = copy.deepcopy(row)
    for field in FRAGMENT_ORDER:
        if field not in overrides:
            continue
        out = deep_merge(out, fragment(field, overrides[field]))
    return out


def patch_for_overrides(overrides: Mapping[str, Any]) -> Dict[str, Any]:
    """PATCH body that applies ``overrides`` to an existing unit."""
    return apply_overrides({}, overrides)


def overrides_meta(
    overrides: Mapping[str, Any], *, by: str = "", at: str = ""
) -> Dict[str, Dict[str, Any]]:
    """``ebay_sync_meta.intake_overrides`` entries."""
    out: Dict[str, Dict[str, Any]] = {}
    for f, v in overrides.items():
        ent: Dict[str, Any] = {"value": v, "source": "discord"}
        if by:
            ent["by"] = by
        if at:
            ent["at"] = at
        out[f] = ent
    return out


def values_from_meta(meta: Any) -> Dict[str, Any]:
    """Stored overrides back to ``{field: value}``."""
    raw = (meta or {}).get("intake_overrides") if isinstance(meta, Mapping) else None
    out: Dict[str, Any] = {}
    if isinstance(raw, Mapping):
        for f, ent in raw.items():
            if f in FIELD_BY_NAME and isinstance(ent, Mapping) and "value" in ent:
                out[f] = ent["value"]
    return out
