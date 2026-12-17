"""Codex vision schema v2: physical components, observations, listing groups.

Kept independent of the Cursor adapter so it can be unit-tested offline and reused by the
Discord/Codex services. The existing v1 ``items`` view is generated from the v2 result so the
current intake envelope, pricing and draft code keep working unchanged.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = 2
ITEM_TYPES = ("laptop", "desktop", "ram", "ssd", "cpu", "gpu", "wifi", "charger", "other")
CONDITIONS = (
    "NEW", "NEW_OTHER", "USED_EXCELLENT", "USED_GOOD", "USED_ACCEPTABLE",
    "SELLER_REFURBISHED", "FOR_PARTS_OR_NOT_WORKING",
)
CONDITION_ALIASES = {
    "new": "NEW", "new other": "NEW_OTHER", "new_other": "NEW_OTHER",
    "like new": "USED_EXCELLENT", "used excellent": "USED_EXCELLENT",
    "used_excellent": "USED_EXCELLENT", "used": "USED_GOOD", "used good": "USED_GOOD",
    "used_good": "USED_GOOD", "used acceptable": "USED_ACCEPTABLE",
    "used_acceptable": "USED_ACCEPTABLE", "refurbished": "SELLER_REFURBISHED",
    "seller refurbished": "SELLER_REFURBISHED", "for parts": "FOR_PARTS_OR_NOT_WORKING",
    "for parts or not working": "FOR_PARTS_OR_NOT_WORKING", "parts": "FOR_PARTS_OR_NOT_WORKING",
}


class CodexSchemaError(ValueError):
    """Validated Codex output was not usable."""


def _text(value: Any, limit: int = 200) -> str:
    return " ".join(str(value or "").split())[:limit]


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if n == n else None


def _box(value: Any) -> Optional[Tuple[float, float, float, float]]:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    nums = [_number(v) for v in value]
    if any(n is None for n in nums):
        return None
    x0, y0, x1, y1 = (float(n) for n in nums)  # type: ignore[arg-type]
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        return None
    if (x1 - x0) < 0.002 or (y1 - y0) < 0.002:
        return None
    return (x0, y0, x1, y1)


def condition_id(value: Any) -> Optional[str]:
    raw = _text(value, 60)
    if not raw:
        return None
    upper = raw.upper().replace(" ", "_")
    if upper in CONDITIONS:
        return upper
    return CONDITION_ALIASES.get(raw.lower()) or CONDITION_ALIASES.get(upper.lower())


def _identity(comp: Mapping[str, Any]) -> Optional[Tuple[Any, ...]]:
    """Conservative grouping key; None means "not enough evidence to group safely"."""
    item_type = _text(comp.get("item_type"), 30).lower()
    manufacturer = _text(comp.get("manufacturer") or comp.get("brand"), 80).lower()
    mpn = _text(comp.get("mpn"), 120).lower()
    capacity = _number(comp.get("capacity_gb"))
    memory_type = _text(comp.get("memory_type"), 30).lower()
    speed = _number(comp.get("speed_mt_s"))
    form = _text(comp.get("form_factor"), 40).lower()
    cond = _text(comp.get("condition_id"), 40).upper()
    functional = _text(comp.get("functional_status"), 30).lower() or "untested"
    if mpn:
        return (item_type, mpn, capacity, memory_type, speed, form, cond, functional)
    # No MPN: require the visible identity fields to be present; never group on appearance alone.
    if not (manufacturer and item_type and capacity is not None and form and (memory_type or speed)):
        return None
    return (item_type, manufacturer, capacity, memory_type, speed, form, cond, functional)


def _component_title(comp: Mapping[str, Any]) -> str:
    explicit = _text(comp.get("title"), 80)
    if explicit:
        return explicit
    bits: List[str] = []
    cap = _number(comp.get("capacity_gb"))
    speed = _number(comp.get("speed_mt_s"))
    for value in (
        comp.get("manufacturer") or comp.get("brand"), comp.get("mpn"),
        f"{cap:g}GB" if cap is not None else "", _text(comp.get("memory_type"), 20),
        f"{speed:g}" if speed is not None else "", _text(comp.get("form_factor"), 20),
    ):
        text = _text(value, 80)
        if text and text.lower() not in {b.lower() for b in bits}:
            bits.append(text)
    return " ".join(bits)[:80] or _text(comp.get("item_type"), 30) or "Item"


def _component_aspects(comp: Mapping[str, Any]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    raw = comp.get("aspects")
    if isinstance(raw, Mapping):
        for name, values in raw.items():
            vals = values if isinstance(values, list) else [values]
            clean = [_text(v, 65) for v in vals if _text(v, 65)]
            if clean and _text(name, 65):
                out[_text(name, 65)] = clean
    def add(name: str, value: Any) -> None:
        text = _text(value, 65)
        if text and name not in out:
            out[name] = [text]
    add("Brand", comp.get("manufacturer") or comp.get("brand"))
    add("MPN", comp.get("mpn"))
    add("Type", comp.get("memory_type"))
    cap = _number(comp.get("capacity_gb"))
    if cap is not None:
        add("Capacity", f"{cap:g} GB")
    speed = _number(comp.get("speed_mt_s"))
    if speed is not None:
        add("Speed", f"{speed:g} MT/s")
    add("Form Factor", comp.get("form_factor"))
    if _text(comp.get("item_type"), 30).lower() == "ram":
        out["Number of Modules"] = ["1"]
    return out

def _observation(raw: Mapping[str, Any], *, image_ids: Sequence[str], path: str) -> Dict[str, Any]:
    image_id = _text(raw.get("image_id"), 60)
    if image_id and image_id not in image_ids:
        raise CodexSchemaError(f"{path}.image_id: {image_id!r} is not a source image")
    object_box = _box(raw.get("object_box"))
    if object_box is None:
        raise CodexSchemaError(f"{path}.object_box: normalized [x0,y0,x1,y1] required")
    label_box = _box(raw.get("label_box"))
    if raw.get("label_box") is not None and label_box is None:
        raise CodexSchemaError(f"{path}.label_box: normalized [x0,y0,x1,y1] or null")
    return {
        "image_id": image_id or (image_ids[0] if image_ids else "photo_001"),
        "object_box": [round(v, 6) for v in object_box],
        "label_box": [round(v, 6) for v in label_box] if label_box else None,
    }


def _normalize_component(raw: Mapping[str, Any], *, index: int, image_ids: Sequence[str]) -> Dict[str, Any]:
    path = f"physical_components[{index}]"
    cid = _text(raw.get("component_id"), 80) or f"component_{index + 1:03d}"
    item_type = _text(raw.get("item_type"), 30).lower()
    if item_type not in ITEM_TYPES:
        raise CodexSchemaError(f"{path}.item_type: one of {'/'.join(ITEM_TYPES)}")
    observations_raw = raw.get("observations")
    if not isinstance(observations_raw, list) or not observations_raw:
        raise CodexSchemaError(f"{path}.observations: non-empty array required")
    observations = [
        _observation(o, image_ids=image_ids, path=f"{path}.observations[{j}]")
        for j, o in enumerate(observations_raw) if isinstance(o, Mapping)
    ]
    if len(observations) != len(observations_raw):
        raise CodexSchemaError(f"{path}.observations: every entry must be an object")
    cond = condition_id(raw.get("condition_id") or raw.get("condition"))
    reasons: List[str] = []
    if cond is None:
        cond = "USED_GOOD"
        reasons.append("condition not reported; defaulted for review")
    requires_review = bool(raw.get("requires_review")) or bool(reasons)
    raw_reasons = raw.get("review_reasons")
    if isinstance(raw_reasons, list):
        reasons.extend(_text(r, 160) for r in raw_reasons if _text(r, 160))
    return {
        "component_id": cid,
        "item_type": item_type,
        "observations": observations,
        "manufacturer": _text(raw.get("manufacturer") or raw.get("brand"), 80) or None,
        "brand": _text(raw.get("brand") or raw.get("manufacturer"), 80) or None,
        "mpn": _text(raw.get("mpn"), 120) or None,
        "serial_number": _text(raw.get("serial_number"), 120) or None,
        "capacity_gb": _number(raw.get("capacity_gb")),
        "memory_type": _text(raw.get("memory_type"), 30) or None,
        "speed_mt_s": _number(raw.get("speed_mt_s")),
        "form_factor": _text(raw.get("form_factor"), 40) or None,
        "condition_id": cond,
        "condition_description": _text(raw.get("condition_description"), 1000) or None,
        "functional_status": _text(raw.get("functional_status"), 30) or "untested",
        "title": _text(raw.get("title"), 80) or None,
        "aspects": dict(raw.get("aspects") or {}) if isinstance(raw.get("aspects"), Mapping) else {},
        "package": raw.get("package") if isinstance(raw.get("package"), Mapping) else None,
        "confidence": _number(raw.get("confidence")),
        "requires_review": requires_review,
        "review_reasons": list(dict.fromkeys(reasons)),
    }


def _group_id(key: Optional[Tuple[Any, ...]], fallback: str) -> str:
    raw = json.dumps(key, sort_keys=True, default=str) if key is not None else fallback
    return "group_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def group_components(
    components: Sequence[Mapping[str, Any]],
    *,
    is_lot: bool = False,
    proposed_groups: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Group physical components into commercial listings deterministically."""
    if is_lot:
        return [{
            "group_id": "group_lot",
            "component_ids": [str(c["component_id"]) for c in components],
            "quantity": 1,
            "sale_configuration": "lot",
            "requires_review": any(bool(c.get("requires_review")) for c in components),
            "review_reasons": list(dict.fromkeys([r for c in components for r in c.get("review_reasons") or []])),
        }]
    by_id = {str(c["component_id"]): c for c in components}
    used: set[str] = set()
    groups: List[Dict[str, Any]] = []
    # Explicit lot/kit/bundle groups in model output are preserved as one sale unit.
    for i, raw in enumerate(proposed_groups or []):
        if not isinstance(raw, Mapping):
            continue
        sale = _text(raw.get("sale_configuration"), 30).lower()
        ids = [str(x) for x in raw.get("component_ids") or [] if str(x) in by_id]
        if sale not in {"lot", "kit", "bundle", "pair", "set"} or not ids or any(cid in used for cid in ids):
            continue
        used.update(ids)
        groups.append({
            "group_id": _text(raw.get("group_id"), 80) or f"group_explicit_{i + 1}",
            "component_ids": ids,
            "quantity": 1,
            "sale_configuration": sale,
            "requires_review": any(bool(by_id[cid].get("requires_review")) for cid in ids),
            "review_reasons": list(dict.fromkeys([r for cid in ids for r in by_id[cid].get("review_reasons") or []])),
        })
    by_key: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for comp in components:
        cid = str(comp["component_id"])
        if cid in used:
            continue
        key = _identity(comp)
        if key is None:
            groups.append({
                "group_id": _group_id(None, cid),
                "component_ids": [cid],
                "quantity": 1,
                "sale_configuration": "individual",
                "requires_review": True,
                "review_reasons": list(dict.fromkeys(list(comp.get("review_reasons") or []) + ["insufficient identifiers to group safely"])),
            })
            used.add(cid)
            continue
        if key not in by_key:
            by_key[key] = {
                "group_id": _group_id(key, cid),
                "component_ids": [],
                "quantity": 0,
                "sale_configuration": "individual",
                "requires_review": False,
                "review_reasons": [],
            }
            groups.append(by_key[key])
        group = by_key[key]
        group["component_ids"].append(cid)
        group["quantity"] += 1
        group["requires_review"] = bool(group["requires_review"] or comp.get("requires_review"))
        group["review_reasons"] = list(dict.fromkeys(list(group["review_reasons"]) + list(comp.get("review_reasons") or [])))
        used.add(cid)
    # Never silently drop a component: any ungrouped component gets its own review group.
    for comp in components:
        cid = str(comp["component_id"])
        if cid not in used:
            groups.append({
                "group_id": _group_id(None, cid),
                "component_ids": [cid],
                "quantity": 1,
                "sale_configuration": "individual",
                "requires_review": True,
                "review_reasons": ["component was not assigned by grouping logic"],
            })
    return groups


def _photo_numbers(observations: Sequence[Mapping[str, Any]], image_ids: Sequence[str]) -> List[int]:
    out = sorted({image_ids.index(str(o.get("image_id"))) + 1 for o in observations if str(o.get("image_id")) in image_ids})
    return out or [1]


def to_legacy_items(
    components: Sequence[Mapping[str, Any]],
    groups: Sequence[Mapping[str, Any]],
    *,
    image_ids: Sequence[str],
) -> List[Dict[str, Any]]:
    """Generate the v1 ``items`` view used by the existing intake envelope."""
    by_id = {str(c["component_id"]): c for c in components}
    items: List[Dict[str, Any]] = []
    for group in groups:
        comps = [by_id[cid] for cid in group["component_ids"] if cid in by_id]
        if not comps:
            continue
        first = comps[0]
        observations: List[Dict[str, Any]] = []
        for comp in comps:
            for obs in comp.get("observations") or []:
                observations.append({**obs, "component_id": comp["component_id"], "serial_number": comp.get("serial_number")})
        aspects: Dict[str, List[str]] = {}
        for comp in comps:
            for name, values in _component_aspects(comp).items():
                if name not in aspects:
                    aspects[name] = list(values)
        quantity = int(group.get("quantity") or len(comps) or 1)
        cond = first.get("condition_id") or "USED_GOOD"
        cond_desc = next((c.get("condition_description") for c in comps if c.get("condition_description")), None)
        if not cond_desc:
            cond_desc = "Condition estimated from the photo; see photos for details."
        items.append({
            "label": str(group.get("group_id") or _component_title(first)),
            "group_id": str(group.get("group_id") or ""),
            "sale_configuration": str(group.get("sale_configuration") or "individual"),
            "component_ids": list(group.get("component_ids") or []),
            "photo_numbers": _photo_numbers(observations, image_ids),
            "crop_box": observations[0]["object_box"] if observations else [0.0, 0.0, 1.0, 1.0],
            "observations": observations,
            "item_type": first.get("item_type") or "other",
            "is_lot": bool(group.get("sale_configuration") == "lot"),
            "count": quantity,
            "count_note": f"{len(comps)} physical component(s); {quantity} sale unit(s)",
            "title": _component_title(first),
            "brand": first.get("brand") or first.get("manufacturer"),
            "mpn": first.get("mpn"),
            "upc": None,
            "aspects": aspects,
            "condition_id": cond,
            "condition_description": cond_desc,
            "description_text": None,
            "package": first.get("package"),
            "confidence": first.get("confidence"),
            "serial_numbers": [c.get("serial_number") for c in comps if c.get("serial_number")],
            "requires_review": bool(group.get("requires_review") or any(c.get("requires_review") for c in comps)),
            "review_reasons": list(dict.fromkeys(list(group.get("review_reasons") or []) + [r for c in comps for r in c.get("review_reasons") or []])),
        })
    return items


def validate_codex_result(obj: Any, *, n_photos: int, is_lot: bool = False) -> Dict[str, Any]:
    if not isinstance(obj, Mapping):
        raise CodexSchemaError("top level must be a JSON object")
    version = obj.get("schema_version", obj.get("version"))
    if int(version or 0) != SCHEMA_VERSION:
        raise CodexSchemaError(f"schema_version must be {SCHEMA_VERSION}")
    raw_images = obj.get("source_images")
    image_ids: List[str] = []
    if isinstance(raw_images, list):
        for i, raw in enumerate(raw_images):
            if isinstance(raw, Mapping):
                image_ids.append(_text(raw.get("image_id"), 80) or f"photo_{i + 1:03d}")
            elif isinstance(raw, str):
                image_ids.append(_text(raw, 80) or f"photo_{i + 1:03d}")
    if not image_ids:
        image_ids = [f"photo_{i + 1:03d}" for i in range(max(1, n_photos))]
    raw_components = obj.get("physical_components")
    if not isinstance(raw_components, list) or not raw_components:
        raise CodexSchemaError("physical_components: non-empty array required")
    components = [
        _normalize_component(c, index=i, image_ids=image_ids)
        for i, c in enumerate(raw_components) if isinstance(c, Mapping)
    ]
    if len(components) != len(raw_components):
        raise CodexSchemaError("physical_components: every entry must be an object")
    ids = [str(c["component_id"]) for c in components]
    if len(ids) != len(set(ids)):
        raise CodexSchemaError("physical_components: component_id values must be unique")
    proposed = obj.get("listing_groups") if isinstance(obj.get("listing_groups"), list) else []
    groups = group_components(components, is_lot=is_lot, proposed_groups=proposed)
    items = to_legacy_items(components, groups, image_ids=image_ids)
    if not items:
        raise CodexSchemaError("result produced no listing groups")
    return {
        "version": SCHEMA_VERSION,
        "schema_version": SCHEMA_VERSION,
        "source_images": [{"image_id": i} for i in image_ids],
        "physical_components": list(components),
        "listing_groups": groups,
        "items": items,
        "notes": _text(obj.get("notes"), 500) or None,
    }


def parse_codex_result_text(text: str, *, n_photos: int, is_lot: bool = False) -> Dict[str, Any]:
    raw = (text or "").strip()
    if not raw:
        raise CodexSchemaError("empty reply")
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, re.DOTALL | re.IGNORECASE)
    if fence:
        raw = fence.group(1)
    else:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise CodexSchemaError("no JSON object in the reply")
        raw = raw[start : end + 1]
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as e:
        raise CodexSchemaError(f"invalid JSON: {e.msg} at char {e.pos}") from e
    try:
        return validate_codex_result(obj, n_photos=n_photos, is_lot=is_lot)
    except CodexSchemaError:
        # Backward compatibility: an older v1 adapter response still fits the existing queue consumers.
        if isinstance(obj, Mapping) and "items" in obj and "physical_components" not in obj:
            from agent_vl import parse_result_text

            legacy = parse_result_text(raw, n_photos=n_photos, is_lot=is_lot)
            legacy["schema_version"] = 1
            return legacy
        raise


def build_codex_prompt(job: Mapping[str, Any], *, photo_ids: Optional[Sequence[str]] = None) -> str:
    n = int(job.get("n_photos") or len(job.get("files") or []))
    ids = list(photo_ids or [f"photo_{i + 1:03d}" for i in range(max(1, n))])
    feedback = _text(job.get("feedback"), 600)
    lines = [
        "You are a data-extraction and merchandising function for a used PC hardware reseller.",
        "Return ONE JSON object only. Do not use tools, do not browse, do not run commands.",
        f"Photos attached in order: {', '.join(ids)}. Bounding boxes use normalized coordinates [x0,y0,x1,y1], origin top-left.",
        f"Seller context: {_text(job.get('context_text'), 1500) or '(none)'}",
        f"Item type hint: {job.get('item_type') or 'unknown'}",
        f"Block kind: {'LOT: all photos are one lot; one listing group, sale_configuration=lot' if job.get('is_lot') else 'NOT a lot'}",
        "",
        "CRITICAL RULES:",
        "- FIRST detect every physical component. Preserve one component entry per physical unit, even when several are identical.",
        "- Every component must have at least one observation with image_id and a full-component object_box.",
        "- object_box must contain the complete physical item (full RAM stick, SSD/CPU/card, connectors and labels), not just the label.",
        "- label_box is optional and may only cover the label/part-number area; it is never the marketplace crop.",
        "- Do not crop away adjacent components; use a small margin and keep the intended component complete.",
        "- Group identical components only when type, manufacturer/MPN or visible identity fields, capacity, speed, form factor and condition agree.",
        "- Do not group different parts because they look similar. Never group on missing identifiers.",
        "- Quantity is the number of physical components in an individual group; never use a model-invented total.",
        "- Multiple photos may show the same physical units: do not add duplicates across photos. Use serial numbers when visible, but NEVER require them.",
        "- serial_number is optional and must be null when absent, obstructed or unreadable. Never substitute an MPN or manufacturer code.",
        "- Estimate condition_id from the photo: one of NEW/NEW_OTHER/USED_EXCELLENT/USED_GOOD/USED_ACCEPTABLE/SELLER_REFURBISHED/FOR_PARTS_OR_NOT_WORKING. It is required; use USED_GOOD only when genuinely unclear and explain that in condition_description.",
        "- title is required, <=80 chars, factual, no hype. condition_description is required: visible wear/defects and what could not be verified.",
        "- Never invent package weight or dimensions; package is null unless printed/stated.",
        "- Do not suggest a price and do not invent UPC, serial, capacity, speed or part numbers.",
        "- Preserve explicit lot/kit/pair/bundle semantics; do not turn a quantity of three modules into a three-module kit.",
        "",
        "JSON shape (schema_version 2):",
        json.dumps(SCHEMA_EXAMPLE, indent=2),
        "",
        f"Fields the seller already fixed (leave null / do not contradict): {job.get('skip_fields') or 'none'}",
    ]
    if feedback:
        lines += ["", f"Your previous reply was rejected: {feedback}. Return the corrected JSON only."]
    return "\n".join(lines)


SCHEMA_EXAMPLE = {
    "schema_version": 2,
    "source_images": [{"image_id": "photo_001"}],
    "physical_components": [{
        "component_id": "component_001", "item_type": "ram",
        "observations": [{"image_id": "photo_001", "object_box": [0.05, 0.10, 0.95, 0.25], "label_box": [0.30, 0.12, 0.65, 0.21]}],
        "manufacturer": "Samsung", "mpn": "M378A1K43DB2-CWE", "serial_number": None,
        "capacity_gb": 8, "memory_type": "DDR4", "speed_mt_s": 3200, "form_factor": "UDIMM",
        "condition_id": "USED_GOOD", "condition_description": "Light contact wear; testing not shown.",
        "functional_status": "untested", "title": "Samsung 8GB DDR4-3200 UDIMM M378A1K43DB2-CWE",
        "aspects": {"Brand": ["Samsung"], "Type": ["DDR4 SDRAM"], "Capacity": ["8 GB"], "Speed": ["3200 MT/s"], "Form Factor": ["UDIMM"], "Number of Modules": ["1"]},
        "package": None, "confidence": 0.96, "requires_review": False, "review_reasons": [],
    }],
    "listing_groups": [{"group_id": "group_001", "component_ids": ["component_001"], "quantity": 1, "sale_configuration": "individual"}],
    "notes": None,
}

def review_candidates(result: Mapping[str, Any], *, threshold: float = 0.55, limit: int = 4) -> List[Dict[str, Any]]:
    """Components worth a selective second read (never a full-batch re-run)."""
    out: List[Dict[str, Any]] = []
    for comp in result.get("physical_components") or []:
        conf = _number(comp.get("confidence"))
        reasons = list(comp.get("review_reasons") or [])
        if comp.get("requires_review"):
            reasons.append("flagged for review")
        if conf is not None and conf < threshold:
            reasons.append(f"low confidence {conf:.2f}")
        if not comp.get("mpn"):
            reasons.append("missing MPN")
        if not reasons:
            continue
        out.append({
            "component_id": comp.get("component_id"),
            "item_type": comp.get("item_type"),
            "observations": list(comp.get("observations") or []),
            "reasons": list(dict.fromkeys(reasons)),
        })
        if len(out) >= max(1, limit):
            break
    return out


__all__ = [
    "SCHEMA_VERSION", "CodexSchemaError", "condition_id", "group_components",
    "to_legacy_items", "validate_codex_result", "parse_codex_result_text", "build_codex_prompt",
    "review_candidates",
]

