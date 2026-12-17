"""Human-readable "what I understood" reply for a #intake upload (golden-tested)."""

from __future__ import annotations

from typing import Any, List, Mapping, Sequence

from intake_overrides import display_value
from lot_rules import LOT_HAGGLE_FACTOR

MODE_TEXT = {
    "single": "one item",
    "delimiter": "split on `~~~~~`",
    "dashes": "split on `---`",
    "blank": "split on blank lines",
}


def _plural(n: int, one: str, many: str = "") -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def unit_line(u: Mapping[str, Any]) -> str:
    """One line per unit: kind, photos, lot maths, overrides."""
    bits: List[str] = []
    if u.get("is_lot"):
        src = u.get("lot_source")
        why = {
            "keyword": 'the word "lot" in the text',
            "declared": "declared `lot`",
        }.get(src or "", "lot")
        bits.append(f"**LOT** ({why})")
    elif u.get("item_type") == "machine":
        bits.append("**item** · complete machine, its own SKU")
    else:
        bits.append("**item**")
    bits.append(_plural(int(u.get("photos") or 0), "photo"))
    ov: Mapping[str, Any] = u.get("overrides") or {}
    if u.get("is_lot"):
        stated = u.get("stated_lot_value")
        if "list_price" in ov:
            bits.append(f"price override ${ov['list_price']} (replaces the lot rule)")
        elif stated is not None:
            lp = u.get("lot_price")
            bits.append(
                f"stated ${float(stated):.2f} → list ${float(lp):.2f} "
                f"({LOT_HAGGLE_FACTOR * 100:.5f}% of stated)"
            )
        else:
            bits.append("no stated lot value found: price stays empty (add `value:$500` or `price:`)")
    elif not u.get("is_lot") and not u.get("photos"):
        bits.append("no photo yet: add some in its thread")
    elif u.get("check_crop"):
        bits.append("VL will look for several components in the photo and split them")
    if ov:
        shown = ", ".join(f"{k}={display_value(k, v)}" for k, v in ov.items())
        bits.append(f"overrides: {shown} (replace the agent's values)")
    return " · ".join(bits)


def render_understood(
    *,
    parsed: Mapping[str, Any],
    units: Sequence[Mapping[str, Any]],
    image_count: int,
) -> str:
    """Markdown reply. Thread links are `{{thread:UNIT_ID}}` tokens the gateway fills in."""
    n = len(units)
    mode = MODE_TEXT.get(str(parsed.get("mode")), str(parsed.get("mode")))
    lines = [
        f"**Understood: {_plural(n, 'item')} from {_plural(image_count, 'photo')}** ({mode})",
    ]
    for i, u in enumerate(units, start=1):
        link = f" → {{{{thread:{u['unit_id']}}}}}" if u.get("unit_id") and not u.get("error") else ""
        err = f" · ERROR: {u['error']}" if u.get("error") else ""
        lines.append(f"{i}. {unit_line(u)}{link}{err}")
    for note in parsed.get("notes") or []:
        lines.append(f"• note: {note}")
    warns = parsed.get("warnings") or []
    if warns:
        lines.append("**Warnings**")
        for w in warns:
            where = f"item {w['block']}: " if w.get("block") else ""
            lines.append(f"• {where}{w['message']}")
    lines.append(
        "_Wrong? Fix it in the item's thread: reply `field:value` (e.g. `qty:3`, `price:$440`, `lot:no`) or with photos, "
        "or use the buttons (Re-run read, Remove photo, Split, Merge, Skip)._"
    )
    return "\n".join(lines)


def render_edit_reply(res: Mapping[str, Any]) -> str:
    """Reply in a unit thread after an edit (steps show what re-ran)."""
    lines: List[str] = []
    changed = res.get("changed") or {}
    if changed:
        lines.append(
            "Set " + ", ".join(f"`{k}`={display_value(k, v)}" for k, v in changed.items()) + " (override replaces the agent's value)"
        )
    for m in res.get("messages") or []:
        lines.append(m)
    steps = res.get("steps") or []
    lines.append("Re-ran: " + (", ".join(steps) if steps else "nothing (no pipeline step affected)"))
    missing = res.get("missing") or []
    lines.append(f"State: **{res.get('state')}**" + (f" · still missing: {', '.join(missing)}" if missing else ""))
    for w in res.get("warnings") or []:
        lines.append(f"• {w['message'] if isinstance(w, dict) else w}")
    return "\n".join(lines)
