"""Pipeline pieces shared by mail intake and discord intake.

Both front doors plan blocks with ``lot_rules``, expand single photos with VL
multi-crop, and POST the same draft unit body. Keeping these here means the two
cannot drift: ``mail_intake_poller`` and ``discord_intake`` both call them.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional

from lot_rules import LotParseResult, LotPlan, MediaBlob, expand_unit_with_vl_crops
from unit_envelope import build_unit_fields
from vl_crop import detect_and_crop_multi, vl_enabled, vl_status


def unit_item_type(lot: LotPlan) -> str:
    return lot.item_type if lot.item_type else ("lot" if lot.is_lot else "component")


def unit_listing_policy(lot: LotPlan, item_type: str) -> str:
    return getattr(lot, "listing_policy", None) or (
        "lot" if lot.is_lot else ("individual_sku" if item_type == "machine" else "bump_qty")
    )


def config_prefix_for(lot: LotPlan, item_type: str) -> str:
    """Machines / lots never share a multi-qty listing; components may bump later."""
    return "lot" if lot.is_lot else ("machine" if item_type == "machine" else "component")


def build_unit_payload(
    *,
    lot: LotPlan,
    source: str,
    source_item_id: str,
    unit_id: str,
    specs_extra: Mapping[str, Any],
    enrichment: Optional[Mapping[str, Any]] = None,
    list_price: Optional[float] = None,
    qty: Optional[int] = None,
    photo_count: Optional[int] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    """The draft ``POST /v1/units`` body (columns + envelopes + sync meta).

    ``qty`` defaults to what the vision agent counted for identical components (``agent_qty``), else 1; an operator
    override passes ``qty`` explicitly. Machines stay individual SKUs (qty 1) and a lot is one listing.
    """
    item_type = unit_item_type(lot)
    listing_policy = unit_listing_policy(lot, item_type)
    prefix = config_prefix_for(lot, item_type)
    if qty is None:
        qty = agent_qty(enrichment, lot) or 1
    photos = (
        photo_count
        if photo_count is not None
        else (len(lot.media_blobs) if lot.media_blobs else len(lot.attachment_ids))
    )
    price = lot.list_price if list_price is None else list_price
    payload: Dict[str, Any] = {
        "unit_id": unit_id,
        "source": source,
        "source_item_id": source_item_id,
        "item_type": item_type,
        "status": "draft",
        "qty_on_hand": int(qty),
        "list_price": price,
        "config_key": f"{prefix}|{source}|{unit_id}",
        "specs_json": {
            "is_lot": bool(lot.is_lot),
            "lot_piece_count": len(lot.attachment_ids) if lot.is_lot else None,
            "stated_lot_value": lot.stated_lot_value,
            "listing_policy": listing_policy,
            "never_multi_qty": listing_policy == "individual_sku",
            **dict(specs_extra),
            "lot_reason": lot.reason,
            "vl_label": lot.vl_label or None,
            "vl_crop": bool(lot.media_blobs),
        },
        "photo_count": photos,
    }
    payload.update(
        build_unit_fields(
            unit_id=unit_id,
            config_key=payload["config_key"],
            item_type=item_type,
            list_price=price,
            qty=payload["qty_on_hand"],
            photo_count=photos,
            enrichment=enrichment,
            **({"environ": environ} if environ is not None else {}),
        )
    )
    return payload


def agent_qty(enrichment: Optional[Mapping[str, Any]], lot: LotPlan) -> Optional[int]:
    """qty_on_hand the vision agent counted for this unit (physical units of the identical item), or None.

    Only components bump qty: a lot is one listing and a machine is an individual SKU, so they never get a count.
    """
    n = (enrichment or {}).get("qty_count")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1:
        return None
    item_type = unit_item_type(lot)
    if lot.is_lot or unit_listing_policy(lot, item_type) != "bump_qty":
        return None
    return n


def renumber_units(units: List[LotPlan]) -> None:
    for i, u in enumerate(units, start=1):
        u.index = i
        if u.is_lot:
            u.label = f"lot-{i}"
            u.kind = "lot"
        else:
            suffix = ""
            if u.media_blobs and u.vl_label:
                suffix = f"-{u.vl_label[:24].replace(' ', '_')}"
            u.label = f"item-{i}{suffix}"
            u.kind = "item"


def expand_plan_with_vl(
    plan: LotParseResult,
    *,
    fetch_bytes: Callable[[str], bytes],
    attachments_by_id: Mapping[str, Any],
) -> LotParseResult:
    """For non-lot single-photo units, VL-detect multi components -> crop units.

    ``fetch_bytes(attachment_id)`` supplies the photo (Hostinger Mail download
    for mail intake, the spool file for discord). No-op when VL is gated off or
    unkeyed. Failures leave the original unit and append notes (never invents
    crops).
    """
    if not vl_enabled():
        st = vl_status()
        if not st.get("enabled_flag"):
            plan.notes.append("VL off (MAIL_INTAKE_VL_ENABLED=0) — no multi-crop")
        elif not st.get("keyed"):
            plan.notes.append(
                "VL default-on but API key missing — skipped multi-crop "
                "(set MAIL_INTAKE_VL_API_KEY / OPENAI_API_KEY once)"
            )
        return plan

    new_units: List[LotPlan] = []
    changed = False
    for unit in plan.lots:
        if unit.is_lot or len(unit.attachment_ids) != 1 or unit.media_blobs:
            new_units.append(unit)
            continue
        att_id = unit.attachment_ids[0]
        meta = attachments_by_id.get(att_id)
        try:
            raw = fetch_bytes(att_id)
        except Exception as e:  # noqa: BLE001
            plan.notes.append(f"VL download failed for {att_id}: {e}"[:200])
            new_units.append(unit)
            continue
        detected, crops = detect_and_crop_multi(
            raw,
            filename=(getattr(meta, "filename", "") or "") if meta else "",
            content_type=(getattr(meta, "content_type", "") or "") if meta else "",
            source_attachment_id=att_id,
        )
        for n in detected.notes[:3]:
            plan.notes.append(f"VL {unit.label}: {n}")
        if detected.skipped:
            plan.notes.append(
                f"VL skipped for {unit.label}: {detected.skip_reason or 'gated'}"
            )
            new_units.append(unit)
            continue
        if len(crops) < 2:
            new_units.append(unit)
            continue
        blobs = [
            MediaBlob(
                filename=c.filename,
                content_type=c.content_type,
                data=c.data,
                label=c.label,
                source_attachment_id=c.source_attachment_id,
                group_key=getattr(c, "group_key", "") or "",
                component_id=getattr(c, "component_id", "") or "",
            )
            for c in crops
        ]
        expanded = expand_unit_with_vl_crops(unit, blobs)
        new_units.extend(expanded)
        changed = True
        plan.notes.append(
            f"VL expanded {unit.label} → {len(expanded)} individual unit(s)"
        )

    if not changed:
        plan.lots = new_units
        return plan

    renumber_units(new_units)
    plan.lots = new_units
    if plan.mode in ("whole_email", "delimiter_blocks"):
        plan.mode = f"{plan.mode}+vl"
    return plan
