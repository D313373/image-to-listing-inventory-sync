#!/usr/bin/env python3
"""Purge eBay buyer PII from S-Mart catalogs + label files.

Called by the Marketplace Account Deletion endpoint when eBay notifies us that
a user deleted their account. Matches ebay_buyer_user_id and/or ebay_buyer_username.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

# Allow `import ebay.*` when run as a script
_TOOLS = Path(__file__).resolve().parent
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

from ebay.catalog_io import (  # noqa: E402
    BUYER_PII_FIELDS,
    iter_catalog_paths,
    normalize_row,
    read_csv,
    write_csv,
)


def merchant_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _purge_log_path(root: Path) -> Path:
    from ms_paths import marketplace_deletion

    d = marketplace_deletion(root)
    d.mkdir(parents=True, exist_ok=True)
    return d / "purges.jsonl"


def _delete_label_files(root: Path, unit_id: str) -> list[str]:
    from ms_paths import find_unit_folder, order_labels

    removed: list[str] = []
    folders = []
    uf = find_unit_folder(root, unit_id)
    if uf is not None:
        folders.append(uf)
    folders.append(order_labels(root) / unit_id)
    paths: list[Path] = []
    for folder in folders:
        if folder.is_dir():
            paths.extend(folder.glob("SHIPPING_LABEL.*"))
    paths.extend(root.glob(f"Catalog/**/units/{unit_id}/SHIPPING_LABEL.*"))
    paths.extend(root.glob(f"Inventory/shipping_labels/{unit_id}/SHIPPING_LABEL.*"))
    for path in paths:
        try:
            path.unlink(missing_ok=True)
            removed.append(str(path))
        except OSError:
            continue
    return removed


def purge_buyer_pii(
    root: Path,
    *,
    user_id: str = "",
    username: str = "",
    eias_token: str = "",  # reserved; eBay sends it — we do not index by it today
) -> dict[str, Any]:
    """Clear buyer PII columns for matching units; delete shipping label artifacts."""
    uid = (user_id or "").strip()
    uname = (username or "").strip().lower()
    if not uid and not uname:
        return {"ok": False, "error": "user_id or username required", "units": []}

    touched_units: list[str] = []
    files_removed: list[str] = []
    rows_changed = 0

    paths = list(iter_catalog_paths(root))
    for extra in (root / "master_catalog.csv",):
        if extra.is_file() and extra not in paths:
            paths.append(extra)

    seen_paths: set[Path] = set()
    for path in paths:
        if path in seen_paths:
            continue
        seen_paths.add(path)
        rows = read_csv(path)
        changed = False
        for i, row in enumerate(rows):
            row_uid = (row.get("ebay_buyer_user_id") or "").strip()
            row_user = (row.get("ebay_buyer_username") or "").strip().lower()
            match = (uid and row_uid == uid) or (uname and row_user == uname)
            if not match:
                continue
            unit_id = (row.get("unit_id") or "").strip()
            for field in BUYER_PII_FIELDS:
                row[field] = ""
            row["shipping_label_status"] = "purged"
            row["shipping_label_error"] = ""
            # Keep sold/order/tracking for ops, but scrub identity
            rows[i] = normalize_row(row)
            changed = True
            rows_changed += 1
            if unit_id and unit_id not in touched_units:
                touched_units.append(unit_id)
                files_removed.extend(_delete_label_files(root, unit_id))
        if changed:
            write_csv(path, rows)

    # Keep Excel rollup in sync
    try:
        from ebay.catalog_io import refresh_master_rollups

        refresh_master_rollups(root)
    except Exception:
        pass

    # Scrub buyer alert txts that mention this buyer
    try:
        from ms_paths import buyer_alerts

        alerts = buyer_alerts(root)
        if alerts.is_dir():
            for ap in alerts.glob("*.txt"):
                try:
                    text = ap.read_text(encoding="utf-8", errors="replace").lower()
                except OSError:
                    continue
                if (uname and uname in text) or (uid and uid.lower() in text):
                    ap.unlink(missing_ok=True)
    except Exception:
        pass

    result = {
        "ok": True,
        "purged_at": datetime.now().isoformat(timespec="seconds"),
        "matched_on_user_id": uid or None,
        "matched_on_username": uname or None,
        "eias_token_present": bool(eias_token),
        "units": touched_units,
        "rows_changed": rows_changed,
        "label_files_removed": files_removed,
        "note": "Buyer identity + ship-to cleared; sold/tracking/order ids retained for ops",
    }
    with _purge_log_path(root).open("a", encoding="utf-8") as f:
        # Never write raw username/userId into a second store beyond match keys used
        safe = {
            **result,
            "matched_on_user_id": ("set" if uid else None),
            "matched_on_username": ("set" if uname else None),
        }
        f.write(json.dumps(safe) + "\n")
    return result


def extract_deletion_identity(payload: dict[str, Any]) -> tuple[str, str, str]:
    """Parse eBay MARKETPLACE_ACCOUNT_DELETION notification body."""
    data: dict[str, Any] = {}
    note = payload.get("notification")
    if isinstance(note, dict) and isinstance(note.get("data"), dict):
        data = note["data"]
    elif isinstance(payload.get("data"), dict):
        data = payload["data"]
    return (
        str(data.get("userId") or "").strip(),
        str(data.get("username") or "").strip(),
        str(data.get("eiasToken") or "").strip(),
    )


def main() -> int:
    import argparse

    p = argparse.ArgumentParser(description="Purge eBay buyer PII from S-Mart")
    p.add_argument("--root", default=None)
    p.add_argument("--user-id", default="")
    p.add_argument("--username", default="")
    args = p.parse_args()
    root = Path(args.root).resolve() if args.root else merchant_root()
    print(json.dumps(purge_buyer_pii(root, user_id=args.user_id, username=args.username), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
