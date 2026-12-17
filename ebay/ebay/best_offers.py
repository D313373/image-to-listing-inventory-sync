"""Poll active Best Offers and haggle within the configured discount band.

List price L; accept floor = L * (1 - EBAY_BEST_OFFER_MAX_DISCOUNT) default 15%.
Mid-band: first counter at 90% of list; final counter at 85% ("as low as we're going").
Near-list (~97%) auto-accepts; below 85% declines.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .auth import get_user_access_token
from .catalog_io import load_all_rows
from .trading import get_best_offers_for_item, respond_to_best_offer


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_bool(name: str, default: bool = True) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


def state_path(root: Path) -> Path:
    from ms_paths import buyer_state

    d = buyer_state(root)
    d.mkdir(parents=True, exist_ok=True)
    return d / "best_offer_state.json"


def load_state(root: Path) -> dict[str, Any]:
    path = state_path(root)
    if not path.is_file():
        return {"offers": {}}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"offers": {}}


def save_state(root: Path, state: dict[str, Any]) -> None:
    state_path(root).write_text(json.dumps(state, indent=2), encoding="utf-8")


def accept_floor(list_price: float) -> float:
    disc = min(0.5, max(0.0, _env_float("EBAY_BEST_OFFER_MAX_DISCOUNT", 0.15)))
    return round(list_price * (1.0 - disc), 2)


def near_list_threshold(list_price: float) -> float:
    pct = min(1.0, max(0.85, _env_float("EBAY_BEST_OFFER_AUTO_ACCEPT_PCT", 0.97)))
    return round(list_price * pct, 2)


def _money(value: str | float) -> float | None:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def decide_action(
    *,
    list_price: float,
    offer_price: float,
    rounds_done: int,
) -> tuple[str, float | None, str]:
    """
    Returns (Accept|Decline|Counter, counter_price_or_None, seller_note).
    rounds_done = how many times we already Countered this BestOfferID.

    Strategy:
      - >= near-list (~97%) → Accept immediately
      - < 85% of list → Decline
      - first mid-band response → Counter at **90% of list**
      - if they come back still below 90% → final Counter at **85%**
        (message: as low as we're going)
      - if they meet/beat the open counter → Accept
      - after final 85% counter, only Accept (>=85%) or Decline
    """
    floor = accept_floor(list_price)  # list * 0.85
    near = near_list_threshold(list_price)
    step1 = round(list_price * 0.90, 2)  # first counter
    step2 = floor  # final counter = 85%

    # Accept notes are offer-acceptance only — never a post-sale thank-you.
    # Thank-you AAQ fires only after a paid order lands in sold sync.
    if offer_price >= near:
        return (
            "Accept",
            None,
            "We can accept that price — please complete checkout to finalize.",
        )
    if offer_price < floor:
        return (
            "Decline",
            None,
            f"We can't go that low on this one "
            f"(lowest we can consider is ${floor:.2f}).",
        )

    # --- First seller response ---
    if rounds_done <= 0:
        if offer_price >= step1 - 0.01:
            return (
                "Accept",
                None,
                "We can accept that — please complete checkout to finalize.",
            )
        return (
            "Counter",
            step1,
            f"We can do ${step1:.2f} on this one — let us know if that works.",
        )

    # --- After we already countered at 90% ---
    if rounds_done == 1:
        if offer_price >= step1 - 0.01:
            return (
                "Accept",
                None,
                "We can accept that — please complete checkout to finalize.",
            )
        # Still below 90% → final offer at 85%
        return (
            "Counter",
            step2,
            f"${step2:.2f} is as low as we're going on this unit. "
            f"If that works, send/accept at that price.",
        )

    # --- After final 85% counter ---
    if offer_price >= step2 - 0.01:
        return (
            "Accept",
            None,
            "We can accept that — please complete checkout to finalize.",
        )
    return (
        "Decline",
        None,
        f"${step2:.2f} was as low as we could go on this one.",
    )


def listed_item_targets(root: Path) -> list[dict[str, str]]:
    """Unique live listings (item_id) with a known list price."""
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for _, row in load_all_rows(root):
        st = (row.get("status") or "").strip().lower()
        if st != "listed":
            continue
        item_id = (row.get("ebay_item_id") or "").strip()
        if not item_id or item_id in seen:
            continue
        price_raw = (row.get("list_price") or "").strip()
        if not price_raw:
            continue
        try:
            list_price = float(price_raw)
        except ValueError:
            continue
        if list_price <= 0:
            continue
        seen.add(item_id)
        out.append(
            {
                "unit_id": row.get("unit_id") or "",
                "item_id": item_id,
                "list_price": f"{list_price:.2f}",
                "sku": row.get("ebay_sku") or "",
            }
        )
    return out


def process_best_offers(root: Path, *, dry_run: bool = False) -> dict[str, Any]:
    if not _env_bool("EBAY_BEST_OFFER_POLL", True):
        return {"ok": True, "skipped": "EBAY_BEST_OFFER_POLL disabled"}
    if not _env_bool("EBAY_BEST_OFFER_ENABLED", True):
        return {"ok": True, "skipped": "EBAY_BEST_OFFER_ENABLED disabled"}

    token = get_user_access_token()
    state = load_state(root)
    offers_state: dict[str, Any] = state.setdefault("offers", {})
    actions: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for target in listed_item_targets(root):
        item_id = target["item_id"]
        list_price = float(target["list_price"])
        try:
            bos = get_best_offers_for_item(item_id, token=token)
        except Exception as exc:  # noqa: BLE001
            errors.append({"item_id": item_id, "error": str(exc)})
            continue
        for bo in bos:
            status = (bo.get("status") or "").lower()
            if status and status not in {"active", "pending", "countered", ""}:
                # Skip already accepted/declined/expired
                if status in {"accepted", "declined", "expired", "retracted"}:
                    continue
            oid = bo["best_offer_id"]
            offer_price = _money(bo.get("price") or "")
            if offer_price is None:
                continue
            prev = offers_state.get(oid) or {}
            rounds_done = int(prev.get("rounds") or 0)
            # If we already Accepted/Declined this id, skip
            if (prev.get("last_action") or "") in {"Accept", "Decline"}:
                continue

            action, counter, note = decide_action(
                list_price=list_price,
                offer_price=offer_price,
                rounds_done=rounds_done,
            )
            qty = int(float(bo.get("quantity") or 1))
            record = {
                "item_id": item_id,
                "unit_id": target.get("unit_id"),
                "best_offer_id": oid,
                "buyer": bo.get("buyer"),
                "offer_price": offer_price,
                "list_price": list_price,
                "action": action,
                "counter_price": counter,
                "rounds_done": rounds_done,
                "dry_run": dry_run,
            }
            if dry_run:
                actions.append(record)
                continue
            try:
                result = respond_to_best_offer(
                    item_id=item_id,
                    best_offer_id=oid,
                    action=action,
                    token=token,
                    counter_price=counter,
                    counter_qty=max(1, qty),
                    seller_response=note,
                )
                record["result"] = result
                if result.get("ok"):
                    offers_state[oid] = {
                        "rounds": rounds_done + (1 if action == "Counter" else 0),
                        "last_action": action,
                        "last_price": counter if action == "Counter" else offer_price,
                        "list_price": list_price,
                        "item_id": item_id,
                    }
                    if action != "Counter":
                        offers_state[oid]["rounds"] = rounds_done
                else:
                    errors.append(
                        {
                            "best_offer_id": oid,
                            "error": str(result.get("error") or "respond_failed"),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                errors.append({"best_offer_id": oid, "error": str(exc)})
            actions.append(record)

    save_state(root, state)
    return {
        "ok": not errors,
        "actions": actions,
        "errors": errors,
        "listings_checked": len(listed_item_targets(root)),
    }
