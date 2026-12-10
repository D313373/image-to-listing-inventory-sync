"""Leave positive seller feedback on completed/fulfilled orders (once each).

Uses Trading LeaveFeedback (same IAF OAuth as thank-you / ASQ).
Does NOT change catalog qty/status — sold/shipped state stays owned by
orders.apply_sold_from_order + fulfillment_sync.

Default OFF (EBAY_FEEDBACK_ENABLED=false) until a live smoke succeeds.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from .auth import get_user_access_token
from .catalog_io import load_all_rows
from .trading import leave_feedback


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
    return d / "feedback_left.json"


def load_state(root: Path) -> dict[str, Any]:
    path = state_path(root)
    if not path.is_file():
        return {"orders": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"orders": {}}
    if not isinstance(data, dict):
        return {"orders": {}}
    if not isinstance(data.get("orders"), dict):
        data["orders"] = {}
    return data


def save_state(root: Path, state: dict[str, Any]) -> None:
    state_path(root).write_text(json.dumps(state, indent=2), encoding="utf-8")


def default_comment() -> str:
    return _env(
        "EBAY_FEEDBACK_COMMENT",
        "Great buyer — thank you for your purchase from S-Mart!",
    )[:500]


def _row_ready_for_feedback(row: dict[str, str]) -> bool:
    """Only completed sales already reflected in catalog (no phantom stock)."""
    if (row.get("status") or "").strip().lower() != "sold":
        return False
    fulf = (row.get("ebay_order_fulfillment_status") or "").strip().upper()
    label = (row.get("shipping_label_status") or "").strip().lower()
    if fulf == "FULFILLED":
        return True
    if label in {"shipped", "printed", "purchased"} and (
        row.get("tracking_number") or ""
    ).strip():
        return True
    return False


def process_feedback(root: Path, *, dry_run: bool = False) -> dict[str, Any]:
    if not _env_bool("EBAY_FEEDBACK_ENABLED", False):
        return {"ok": True, "skipped": "EBAY_FEEDBACK_ENABLED disabled"}
    if not _env_bool("EBAY_FEEDBACK_POLL", True):
        return {"ok": True, "skipped": "EBAY_FEEDBACK_POLL disabled"}

    token = get_user_access_token()
    state = load_state(root)
    done: dict[str, Any] = state.setdefault("orders", {})
    left: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    comment = default_comment()

    seen: set[str] = set()
    for _, row in load_all_rows(root):
        if not _row_ready_for_feedback(row):
            continue
        order_id = (row.get("ebay_order_id") or "").strip()
        item_id = (row.get("ebay_item_id") or "").strip()
        buyer = (row.get("ebay_buyer_username") or "").strip()
        txn = (row.get("ebay_line_item_id") or "").strip()
        unit_id = (row.get("unit_id") or "").strip()
        if not order_id or not item_id or not buyer:
            skipped.append(
                {
                    "unit_id": unit_id,
                    "order_id": order_id,
                    "skipped": "missing_order_item_or_buyer",
                }
            )
            continue
        # Dedup by order (+ line when present) so multi-line orders don't double-hit.
        key = f"{order_id}:{txn}" if txn else order_id
        if key in seen:
            continue
        seen.add(key)
        if key in done or order_id in done:
            skipped.append({"order_id": order_id, "skipped": "already_left"})
            continue

        record: dict[str, Any] = {
            "order_id": order_id,
            "unit_id": unit_id,
            "item_id": item_id,
            "buyer": buyer,
            "transaction_id": txn,
            "dry_run": dry_run,
        }
        if dry_run:
            left.append(record)
            continue
        try:
            result = leave_feedback(
                item_id=item_id,
                target_user=buyer,
                comment_text=comment,
                token=token,
                transaction_id=txn,
                comment_type=_env("EBAY_FEEDBACK_COMMENT_TYPE", "Positive") or "Positive",
            )
            record["result"] = result
            if result.get("ok"):
                done[key] = {
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "item_id": item_id,
                    "buyer": buyer,
                    "unit_id": unit_id,
                    "feedback_id": result.get("feedback_id") or "",
                }
                save_state(root, state)
                left.append(record)
            else:
                err = str(result.get("error") or "leave_feedback_failed")
                # Already left / not eligible — mark done so we don't spam.
                low = err.lower()
                if any(
                    tip in low
                    for tip in (
                        "already left",
                        "feedback already",
                        "cannot leave feedback",
                        "feedback not allowed",
                        "period has expired",
                    )
                ):
                    done[key] = {
                        "at": datetime.now().isoformat(timespec="seconds"),
                        "item_id": item_id,
                        "buyer": buyer,
                        "skipped_error": err[:200],
                    }
                    save_state(root, state)
                    skipped.append({"order_id": order_id, "skipped": err[:200]})
                else:
                    errors.append({"order_id": order_id, "error": err})
        except Exception as exc:  # noqa: BLE001
            errors.append({"order_id": order_id, "error": str(exc)})

    if not dry_run:
        save_state(root, state)
    return {
        "ok": not errors,
        "left": left,
        "skipped": skipped,
        "errors": errors,
        "dry_run": dry_run,
        "state_path": str(state_path(root)),
    }
