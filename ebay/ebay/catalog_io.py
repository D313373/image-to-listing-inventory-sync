from __future__ import annotations

import csv
import re
from collections import defaultdict
from pathlib import Path

FIELDNAMES = [
    "unit_id",
    "item_type",
    "config_key",
    "ebay_sku",
    "ebay_offer_id",
    "serial_number",
    "service_tag",
    "asset_tag",
    "brand",
    "model_name",
    "model_number",
    "cpu",
    "cpu_cores",
    "cpu_base_ghz",
    "cpu_max_ghz",
    "ram_gb",
    "ram_type",
    "ram_speed_mhz",
    "storage_gb",
    "storage_type",
    "gpu",
    "display_size_in",
    "display_resolution",
    "display_refresh_hz",
    "touchscreen",
    "battery_health",
    "mfg_date",
    "condition",
    "os",
    "wifi",
    "component_spec",
    "qty_on_hand",
    # Lot: email section contained the word "lot" → all photos = one sellable unit
    "is_lot",  # true|false — when true, qty_on_hand must be 1 and one list_price
    "lot_piece_count",  # how many pieces/photos in the lot (informational)
    "photo_dir",
    "received_date",
    "bin_location",
    "acquisition_cost",
    "list_price",
    "sold_price",
    "sold_date",
    "ebay_item_id",
    "status",
    # eBay order / shipping (buyer PII — purge on marketplace account deletion)
    "ebay_order_id",
    "ebay_line_item_id",
    "ebay_buyer_user_id",
    "ebay_buyer_username",
    "ship_to_name",
    "ship_to_phone",
    "ship_to_address1",
    "ship_to_address2",
    "ship_to_city",
    "ship_to_state",
    "ship_to_postal",
    "ship_to_country",
    "ship_carrier",
    "ship_service",
    "tracking_number",
    "ebay_shipment_id",
    "ebay_shipping_quote_id",
    "shipping_label_status",  # none|pending|quoted|purchased|printed|shipped|failed|purged
    "shipping_label_error",
    "label_printed_at",
    # Fulfillment / Post-Order mirrors (from eBay APIs — not invented)
    "ebay_order_fulfillment_status",  # NOT_STARTED|IN_PROGRESS|FULFILLED|...
    "ebay_order_payment_status",  # PAID|PENDING|... (thank-you gate)
    "shipped_date",  # YYYY-MM-DD from shipping fulfillment creationDate
    "delivered_date",  # if API provides; else blank
    "return_status",  # Post-Order return state when accessible
    "ebay_return_id",
    "package_weight_oz",
    "package_length_in",
    "package_width_in",
    "package_height_in",
    "notes",
]

# Cleared when eBay sends MARKETPLACE_ACCOUNT_DELETION for this buyer.
BUYER_PII_FIELDS = [
    "ebay_buyer_user_id",
    "ebay_buyer_username",
    "ship_to_name",
    "ship_to_phone",
    "ship_to_address1",
    "ship_to_address2",
    "ship_to_city",
    "ship_to_state",
    "ship_to_postal",
    "ship_to_country",
]

LISTABLE_STATUSES = {"photographed", "listed", "ready"}


def _norm(value: str) -> str:
    v = (value or "").strip().lower()
    v = re.sub(r"[^a-z0-9]+", "-", v)
    return v.strip("-")


def build_config_key(row: dict[str, str]) -> str:
    item_type = (row.get("item_type") or "laptop").strip().lower()
    if item_type == "laptop":
        parts = [
            "laptop",
            _norm(row.get("brand", "")),
            _norm(row.get("model_number", "") or row.get("model_name", "")),
            _norm(row.get("cpu", "")),
            _norm(row.get("ram_gb", "")),
            _norm(row.get("ram_type", "")),
            _norm(row.get("ram_speed_mhz", "")),
            _norm(row.get("storage_gb", "")),
            _norm(row.get("storage_type", "")),
            _norm(row.get("gpu", "")),
        ]
        return "|".join(p for p in parts if p)
    # Components: identical brand + component_spec (+ size/speed fields when present)
    parts = [
        item_type,
        _norm(row.get("brand", "")),
        _norm(row.get("component_spec", "")),
        _norm(row.get("ram_gb", "")),
        _norm(row.get("ram_type", "")),
        _norm(row.get("ram_speed_mhz", "")),
        _norm(row.get("storage_gb", "")),
        _norm(row.get("storage_type", "")),
        _norm(row.get("model_number", "")),
    ]
    return "|".join(p for p in parts if p)


def config_key_to_sku(config_key: str) -> str:
    """eBay inventory SKUs: alphanumeric only, max 50 chars."""
    import hashlib

    raw = re.sub(r"[^A-Za-z0-9]+", "", config_key or "").upper()
    if not raw:
        return "ITEM"
    if len(raw) <= 50:
        return raw
    # Keep a readable prefix + short hash so truncations stay unique.
    digest = hashlib.sha1((config_key or "").encode("utf-8")).hexdigest()[:8].upper()
    return f"{raw[:42]}{digest}"[:50]


def iter_catalog_paths(root: Path) -> list[Path]:
    """SoR catalog CSV(s). Prefer flat inventory/catalog.csv; legacy Catalog/** fallback."""
    from ms_paths import inventory_catalog_csv

    paths: list[Path] = []
    modern = inventory_catalog_csv(root)
    if modern.is_file():
        paths.append(modern)
        return paths
    for p in root.glob("Catalog/**/catalog.csv"):
        paths.append(p)
    return sorted(paths)


def read_csv(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = []
        for raw in reader:
            row = {k: (raw.get(k) or "") for k in FIELDNAMES}
            rows.append(row)
        return rows


def write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in FIELDNAMES})


def normalize_row(row: dict[str, str]) -> dict[str, str]:
    return {k: (row.get(k) or "") for k in FIELDNAMES}


def master_rollup_paths(root: Path) -> list[Path]:
    """Excel rollup only — one file at repo root."""
    return [root / "master_catalog.csv"]


def _write_csv_atomic(path: Path, rows: list[dict[str, str]]) -> None:
    """Write CSV via .tmp replace. If Excel-locked, raise after leaving .tmp."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in FIELDNAMES})
    try:
        tmp.replace(path)
    except PermissionError:
        raise PermissionError(
            f"Could not write {path.name} (is it open in Excel?). "
            f"Close it and retry — update left at {tmp.name}."
        ) from None


def refresh_master_rollups(root: Path) -> dict[str, int]:
    """Sync inventory/catalog.csv ↔ master_catalog.csv (same rows).

    SoR is inventory/catalog.csv (+ inventory/units/). master_catalog.csv is the
    single Excel rollup — no catalogue/components/_updated siblings.
    """
    from ms_paths import inventory_catalog_csv, master_catalog_csv

    all_rows: list[dict[str, str]] = []
    for path in iter_catalog_paths(root):
        for row in read_csv(path):
            if not (row.get("unit_id") or "").strip():
                continue
            all_rows.append(normalize_row(row))

    # SoR always; Excel rollup best-effort (may be open/locked).
    sor = inventory_catalog_csv(root)
    write_csv(sor, all_rows)
    try:
        _write_csv_atomic(master_catalog_csv(root), all_rows)
    except PermissionError:
        # Leave .tmp for user to close Excel; SoR already updated.
        pass

    components = sum(
        1 for r in all_rows if (r.get("item_type") or "laptop").lower() != "laptop"
    )
    return {
        "all": len(all_rows),
        "components": components,
        "laptops": len(all_rows) - components,
    }


def migrate_catalog_headers(root: Path) -> list[str]:
    """Rewrite every catalog CSV to the current FIELDNAMES (additive migrate)."""
    touched: list[str] = []
    paths = list(iter_catalog_paths(root))
    for extra in master_rollup_paths(root):
        if extra.is_file():
            paths.append(extra)
    seen: set[Path] = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        rows = [normalize_row(r) for r in read_csv(path)]
        try:
            write_csv(path, rows)
            touched.append(str(path))
        except PermissionError:
            # Excel lock on master_catalog — SoR migrate still matters
            if path.name != "master_catalog.csv":
                raise
            touched.append(f"{path} (locked-skipped)")
    refresh_master_rollups(root)
    return touched


def update_row_fields(root: Path, unit_id: str, fields: dict[str, str]) -> bool:
    """Patch one unit across generation catalog + masters. Returns True if found."""
    found = False
    for path in iter_catalog_paths(root):
        rows = read_csv(path)
        changed = False
        for i, row in enumerate(rows):
            if (row.get("unit_id") or "").strip() != unit_id:
                continue
            merged = {**row, **fields}
            rows[i] = normalize_row(merged)
            changed = True
            found = True
        if changed:
            write_csv(path, rows)

    if not found:
        return False

    refresh_master_rollups(root)
    return True


def load_all_rows(root: Path) -> list[tuple[Path, dict[str, str]]]:
    out: list[tuple[Path, dict[str, str]]] = []
    for path in iter_catalog_paths(root):
        for row in read_csv(path):
            if not row.get("unit_id"):
                continue
            if not row.get("config_key"):
                row["config_key"] = build_config_key(row)
            out.append((path, row))
    return out


def group_listable(
    rows: list[tuple[Path, dict[str, str]]],
) -> dict[str, list[tuple[Path, dict[str, str]]]]:
    groups: dict[str, list[tuple[Path, dict[str, str]]]] = defaultdict(list)
    for path, row in rows:
        status = (row.get("status") or "").strip().lower()
        if status not in LISTABLE_STATUSES:
            continue
        if status == "sold":
            continue
        key = row.get("config_key") or build_config_key(row)
        row["config_key"] = key
        groups[key].append((path, row))
    return groups


def upsert_row(path: Path, row: dict[str, str]) -> None:
    rows = read_csv(path)
    found = False
    for i, existing in enumerate(rows):
        if existing.get("unit_id") == row.get("unit_id"):
            rows[i] = {**existing, **row}
            found = True
            break
    if not found:
        rows.append(row)
    write_csv(path, rows)


def rewrite_group_fields(
    group: list[tuple[Path, dict[str, str]]],
    *,
    ebay_sku: str,
    ebay_offer_id: str,
    ebay_item_id: str,
    list_price: str,
    status: str = "listed",
    merchant_root: Path | None = None,
) -> None:
    by_path: dict[Path, list[dict[str, str]]] = defaultdict(list)
    for path, row in group:
        row = dict(row)
        row["ebay_sku"] = ebay_sku
        row["ebay_offer_id"] = ebay_offer_id
        row["ebay_item_id"] = ebay_item_id
        row["list_price"] = list_price
        row["status"] = status
        by_path[path].append(row)

    for path, updated_rows in by_path.items():
        existing = read_csv(path)
        index = {r["unit_id"]: r for r in existing}
        for row in updated_rows:
            index[row["unit_id"]] = {**index.get(row["unit_id"], {}), **row}
        write_csv(path, list(index.values()))

    if merchant_root is None:
        sample = next(iter(by_path))
        # inventory/catalog.csv → parent.parent = merchant root
        # legacy Catalog/.../catalog.csv → walk up to Catalog then parent
        merchant = sample.parent
        if sample.name == "catalog.csv" and merchant.name == "inventory":
            merchant_root = merchant.parent
        else:
            walk = sample
            while walk.name != "Catalog" and walk.parent != walk:
                walk = walk.parent
            merchant_root = walk.parent if walk.name == "Catalog" else sample.parent

    refresh_master_rollups(merchant_root)
