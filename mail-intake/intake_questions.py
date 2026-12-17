"""Deterministic answers to staff questions inside intake draft threads.

The intake worker is deliberately not an open-ended chatbot. These answers use
only the unit row plus the stored intake evidence, so staff can ask what the
agent saw or why a field was chosen without risking invented facts.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

_QUESTION_START = re.compile(
    r"^\s*(why|what|whats|what's|how|howmuch|how much|where|when|who|which|is|are|was|were|does|did|can|could|should|tell me|show me)\b",
    re.IGNORECASE,
)


def looks_like_question(text: str) -> bool:
    t = (text or "").strip()
    return bool(t) and ("?" in t or bool(_QUESTION_START.search(t)))


def _money(value: Any) -> str:
    try:
        return f"${float(value):.2f}"
    except (TypeError, ValueError):
        return "(blank)"


def _line_list(items: list[str]) -> str:
    return "\n".join(f"• {x}" for x in items)


def _price_answer(row: Mapping[str, Any], intake: Mapping[str, Any]) -> str:
    price = row.get("list_price")
    comps = intake.get("price_comps") if isinstance(intake.get("price_comps"), Mapping) else None
    if comps and comps.get("price"):
        lines = [
            f"The price {_money(price)} came from active fixed-price eBay comparable listings, not from the vision agent.",
            f"Policy: cheapest spec-matching active listing {_money(comps.get('cheapest'))} minus {_money(comps.get('undercut'))} = {_money(comps.get('price'))}.",
        ]
        ignored = int(comps.get("ignored") or 0)
        if ignored:
            reasons = ", ".join(str(x) for x in comps.get("ignored_reasons") or []) or "spec mismatch"
            lines.append(f"Ignored {ignored} mismatched search result(s): {reasons}.")
        elif int(comps.get("n_raw") or comps.get("n") or 0) != int(comps.get("n") or 0):
            lines.append(f"Using {comps.get('n')} of {comps.get('n_raw')} search results after filtering.")
        examples = []
        for item in (comps.get("listings") or [])[:3]:
            title = str(item.get("title") or "").strip()
            if title:
                examples.append(f"{_money(item.get('price'))} — {title[:95]}")
        if examples:
            lines.append("Closest comp(s) used:\n" + _line_list(examples))
        lines.append("These are active asking prices, not sold prices. Reply `price:$50` (or another amount) to override it.")
        return "\n".join(lines)[:1900]
    if price not in (None, ""):
        return (
            f"The draft price is currently {_money(price)}. No comparable-pricing evidence is stored for this value, "
            "so it was manually set, carried forward, or set before evidence logging. Reply `price:$50` (or another amount) to change it."
        )
    return "No price is set yet. The pricing agent either found no suitable active eBay comps or comps are disabled; reply `price:$50` (or another amount) to set one."


def answer_draft_question(text: str, row: Mapping[str, Any], intake: Mapping[str, Any]) -> Optional[str]:
    """Answer a staff question from draft evidence, or None when this is not a question."""
    if not looks_like_question(text):
        return None
    q = (text or "").strip().lower()
    if any(k in q for k in ("price", "cost", "expensive", "cheap", "comp", "valuation", "worth")):
        return _price_answer(row, intake)

    if any(k in q for k in ("qty", "quantity", "how many", "count")):
        qty = row.get("qty_on_hand") or "blank"
        note = intake.get("qty_note")
        out = [f"Quantity is currently `{qty}`."]
        if note:
            out.append(f"Count evidence: {note}")
        out.append("Reply `qty:N` to change it.")
        return "\n".join(out)

    if any(k in q for k in ("title", "name", "called")):
        return f"Title is currently: {row.get('title') or '(blank)'}\nReply `title:\"New title\"` to change it."

    if any(k in q for k in ("condition", "used", "new")):
        cond = row.get("condition_id") or row.get("condition") or "(blank)"
        desc = row.get("condition_description") or ""
        out = [f"Condition is currently `{cond}`."]
        if desc:
            out.append(str(desc)[:500])
        out.append("Reply `condition:used good` (or another supported condition) to change it.")
        return "\n".join(out)

    if "category" in q:
        return f"Category is currently `{row.get('category_id') or '(blank)'}`. Reply `category:<eBay category id>` to change it."

    if any(k in q for k in ("photo", "image", "picture")):
        media = row.get("media") or []
        count = len(media) if isinstance(media, list) else row.get("photo_count") or intake.get("photos_attached") or "unknown"
        return f"The draft currently has `{count}` photo(s). Send replacement photos with `add`, `replace N`, or `retake all`."

    if any(k in q for k in ("status", "state", "approved", "approval", "publish")):
        state = intake.get("state") or row.get("status") or "unknown"
        inv_status = row.get("status") or "(blank)"
        return (
            f"The draft state is `{state}` and the inventory status is `{inv_status}`. "
            "Approve the card when the draft is correct; reject it to delete/close the draft."
        )

    if any(k in q for k in ("agent", "vision", "read", "detect", "identify")):
        agent = intake.get("agent") if isinstance(intake.get("agent"), Mapping) else {}
        bits = [f"Agent state: `{agent.get('state') or 'not recorded'}`."]
        if intake.get("qty_note"):
            bits.append(f"Vision/count note: {intake.get('qty_note')}")
        if agent.get("url"):
            bits.append(f"Agent run: {agent.get('url')}")
        return "\n".join(bits)

    missing = intake.get("missing") or []
    if any(k in q for k in ("missing", "needed", "need", "wrong")) and missing:
        return "Missing/uncertain fields: " + ", ".join(f"`{x}`" for x in missing) + "."

    return (
        "I can answer questions from the draft evidence: price/comps, quantity/count evidence, title, condition, category, photos, status, and agent state. "
        "For edits, reply `field:value` such as `price:$50` or `qty:2`."
    )
