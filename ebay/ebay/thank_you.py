"""Post-sale thank-you via Trading AddMemberMessageAAQToPartner (once per order)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

from .auth import get_user_access_token
from .trading import send_member_message_to_partner


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_bool(name: str, default: bool = True) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def state_path(root: Path) -> Path:
    from ms_paths import buyer_state

    d = buyer_state(root)
    d.mkdir(parents=True, exist_ok=True)
    return d / "thank_you_sent.json"


def load_sent(root: Path) -> set[str]:
    path = state_path(root)
    if not path.is_file():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return set()
    return {str(x) for x in (data.get("orders") or [])}


def mark_sent(root: Path, order_id: str) -> None:
    path = state_path(root)
    sent = load_sent(root)
    sent.add(order_id)
    path.write_text(
        json.dumps({"orders": sorted(sent)}, indent=2),
        encoding="utf-8",
    )


def default_template(unit_id: str, buyer: str) -> tuple[str, str]:
    subject = _env(
        "EBAY_THANK_YOU_SUBJECT",
        "Thank you for your purchase from S-Mart",
    )
    body = _env(
        "EBAY_THANK_YOU_BODY",
        "",
    )
    if not body:
        name = buyer or "there"
        body = (
            f"Hi {name},\n\n"
            f"Thank you for buying from S-Mart"
            f"{f' (order item {unit_id})' if unit_id else ''}!\n\n"
            "We appreciate your business. We'll pack carefully and ship as soon "
            "as we can. If you have any questions about the item, just reply here.\n\n"
            "— S-Mart"
        )
    return subject, body


DEFAULT_DB_STATE = "/opt/s-mart-discord-ops/state/customer-events/thank-you.json"


def _load_order_state(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"orders": {}}
    if not isinstance(data.get("orders"), dict):
        data["orders"] = {}
    return data


def _save_order_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def send_thank_you_for_order(
    *,
    order_id: str,
    item_id: str,
    buyer_username: str,
    unit_id: str = "",
    payment_status: str = "",
    state_path: Path,
    environ: Mapping[str, str] | None = None,
    sender=send_member_message_to_partner,
    token_fn=get_user_access_token,
    clock=lambda: __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime()),
) -> dict[str, Any]:
    """Send one DB-native post-sale thank-you per paid eBay order.

    Independent of the legacy CSV catalog. A failed send is not marked, so the next
    sold-sync run retries it; only a successful eBay response is recorded.
    """
    env = environ if environ is not None else os.environ
    enabled = (env.get("EBAY_THANK_YOU_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return {"ok": True, "skipped": "EBAY_THANK_YOU_ENABLED disabled"}
    oid = (order_id or "").strip()
    iid = (item_id or "").strip()
    buyer = (buyer_username or "").strip()
    pay = (payment_status or "").strip().upper()
    if not oid:
        return {"ok": False, "error": "missing_order_id"}
    state = _load_order_state(state_path)
    if oid in state["orders"]:
        return {"ok": True, "skipped": "already_sent", "order_id": oid}
    if pay != "PAID":
        return {"ok": True, "skipped": "payment_not_complete", "order_id": oid, "payment_status": pay}
    if not iid or not buyer:
        return {"ok": False, "error": "missing_item_id_or_buyer", "order_id": oid, "item_id": iid, "buyer": bool(buyer)}

    subject = (env.get("EBAY_THANK_YOU_SUBJECT") or "Thank you for your purchase from S-Mart").strip()
    body = (env.get("EBAY_THANK_YOU_BODY") or "").strip()
    if not body:
        body = (
            f"Hi {buyer or 'there'},\n\n"
            f"Thank you for buying from S-Mart{f' (order item {unit_id})' if unit_id else ''}!\n\n"
            "We appreciate your business. We'll pack carefully and ship as soon as we can. "
            "If you have any questions about the item, just reply here.\n\n"
            "— S-Mart"
        )
    result = sender(item_id=iid, recipient_id=buyer, subject=subject, body=body, token=token_fn())
    if result.get("ok"):
        state["orders"][oid] = {"at": clock(), "item_id": iid, "unit_id": unit_id}
        _save_order_state(state_path, state)
    return {"order_id": oid, "unit_id": unit_id, **result}


def _payment_ok(hit: dict[str, Any]) -> bool:
    """Thank-you only after checkout looks paid/complete — not pending offers."""
    pay = (
        hit.get("ebay_order_payment_status")
        or hit.get("orderPaymentStatus")
        or hit.get("payment_status")
        or ""
    ).strip().upper()
    # Missing payment field: allow if this is a real sold order hit (legacy rows).
    if not pay:
        return True
    if pay in {"PAID", "FULLY_REFUNDED", "PARTIALLY_REFUNDED"}:
        # FULLY_REFUNDED still had a completed sale at some point; skip thank-you
        # for refunds — only PAID.
        return pay == "PAID"
    # PENDING, FAILED, etc. — wait
    return False


def send_thank_you_for_sale(
    root: Path,
    *,
    order_id: str,
    item_id: str,
    buyer_username: str,
    unit_id: str = "",
    dry_run: bool = False,
    payment_status: str = "",
) -> dict[str, Any]:
    """Post-sale thank-you only. Never call for Best Offer / ASQ accept/counter."""
    if not _env_bool("EBAY_THANK_YOU_ENABLED", True):
        return {"ok": True, "skipped": "EBAY_THANK_YOU_ENABLED disabled"}
    order_id = (order_id or "").strip()
    item_id = (item_id or "").strip()
    buyer = (buyer_username or "").strip()
    if not order_id:
        return {"ok": False, "error": "missing_order_id"}
    if order_id in load_sent(root):
        return {"ok": True, "skipped": "already_sent", "order_id": order_id}
    if not item_id or not buyer:
        return {
            "ok": False,
            "error": "missing_item_id_or_buyer",
            "order_id": order_id,
            "item_id": item_id,
            "buyer": buyer,
        }
    if payment_status and not _payment_ok({"ebay_order_payment_status": payment_status}):
        return {
            "ok": True,
            "skipped": "payment_not_complete",
            "order_id": order_id,
            "payment_status": payment_status,
        }

    subject, body = default_template(unit_id, buyer)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "order_id": order_id,
            "item_id": item_id,
            "buyer": buyer,
            "subject": subject,
        }

    token = get_user_access_token()
    result = send_member_message_to_partner(
        item_id=item_id,
        recipient_id=buyer,
        subject=subject,
        body=body,
        token=token,
    )
    if result.get("ok"):
        mark_sent(root, order_id)
    return {"order_id": order_id, "unit_id": unit_id, **result}


def send_thank_yous_for_applied(
    root: Path, applied: list[dict[str, Any]], *, dry_run: bool = False
) -> dict[str, Any]:
    """Thank-you only for newly completed sold checkouts (not offer Accept/Counter)."""
    sent: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen_orders: set[str] = set()
    for hit in applied or []:
        order_id = (hit.get("ebay_order_id") or hit.get("order_id") or "").strip()
        if not order_id or order_id in seen_orders:
            continue
        seen_orders.add(order_id)

        # Address-only re-sync of an already-sold unit — do not re-thank.
        if hit.get("newly_sold") is False:
            skipped.append({"order_id": order_id, "skipped": "not_newly_sold"})
            continue
        # Must look like a catalog sold row with a real order id.
        if (hit.get("status") or "").strip().lower() not in {"sold", ""}:
            skipped.append({"order_id": order_id, "skipped": "not_sold_status"})
            continue
        if not _payment_ok(hit):
            skipped.append(
                {
                    "order_id": order_id,
                    "skipped": "payment_not_complete",
                    "payment_status": hit.get("ebay_order_payment_status")
                    or hit.get("orderPaymentStatus")
                    or "",
                }
            )
            continue

        item_id = (hit.get("ebay_item_id") or "").strip()
        if not item_id:
            from .catalog_io import load_all_rows

            uid = (hit.get("unit_id") or "").strip()
            for _, row in load_all_rows(root):
                if row.get("unit_id") == uid:
                    item_id = (row.get("ebay_item_id") or "").strip()
                    break
        buyer = (hit.get("ebay_buyer_username") or "").strip()
        try:
            result = send_thank_you_for_sale(
                root,
                order_id=order_id,
                item_id=item_id,
                buyer_username=buyer,
                unit_id=(hit.get("unit_id") or ""),
                dry_run=dry_run,
                payment_status=(
                    hit.get("ebay_order_payment_status")
                    or hit.get("orderPaymentStatus")
                    or ""
                ),
            )
            if result.get("skipped"):
                skipped.append(result)
            elif result.get("ok"):
                sent.append(result)
            else:
                errors.append(result)
        except Exception as exc:  # noqa: BLE001
            errors.append({"order_id": order_id, "error": str(exc)})
    return {"ok": not errors, "sent": sent, "skipped": skipped, "errors": errors}
