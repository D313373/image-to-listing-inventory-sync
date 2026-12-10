"""S-Mart folder map — one place for human-facing paths.

See S-Mart/LAYOUT.md and START_HERE.txt.
"""

from __future__ import annotations

from pathlib import Path


def merchant_root_from(tools_file: Path | None = None) -> Path:
    """tools/ → S-Mart root."""
    if tools_file is None:
        tools_file = Path(__file__).resolve()
    return tools_file.resolve().parent.parent


def inventory_dir(root: Path) -> Path:
    return root / "inventory"


def inventory_units(root: Path) -> Path:
    return inventory_dir(root) / "units"


def inventory_catalog_csv(root: Path) -> Path:
    """Row-level source of truth (code reads/writes this)."""
    return inventory_dir(root) / "catalog.csv"


def master_catalog_csv(root: Path) -> Path:
    """Excel rollup at repo root (rebuilt from inventory/catalog.csv)."""
    return root / "master_catalog.csv"


def unit_dir(root: Path, unit_id: str) -> Path:
    return inventory_units(root) / unit_id.strip()


def unit_photos(root: Path, unit_id: str) -> Path:
    return unit_dir(root, unit_id) / "photos"


def unit_specs(root: Path, unit_id: str) -> Path:
    return unit_dir(root, unit_id) / "specs.txt"


def shelves_dir(root: Path) -> Path:
    return inventory_dir(root) / "shelves"


def orders_dir(root: Path) -> Path:
    return root / "orders"


def need_to_ship(root: Path) -> Path:
    return orders_dir(root) / "need-to-ship"


def order_labels(root: Path) -> Path:
    return orders_dir(root) / "labels"


def buyers_dir(root: Path) -> Path:
    return root / "buyers"


def buyer_alerts(root: Path) -> Path:
    return buyers_dir(root) / "alerts"


def buyer_state(root: Path) -> Path:
    return buyers_dir(root) / "state"


def intake_dir(root: Path) -> Path:
    return root / "intake"


def intake_drop(root: Path) -> Path:
    return intake_dir(root) / "drop-photos-here"


def intake_working(root: Path) -> Path:
    return intake_dir(root) / "working"


def intake_done(root: Path) -> Path:
    return intake_dir(root) / "done"


def intake_failed(root: Path) -> Path:
    return intake_dir(root) / "failed"


def intake_logs(root: Path) -> Path:
    return intake_dir(root) / "logs"


def email_state(root: Path) -> Path:
    return intake_dir(root) / "email-state"


def needs_attention(root: Path) -> Path:
    return intake_dir(root) / "needs-attention"


def photo_hashes(root: Path) -> Path:
    return intake_dir(root) / "photo-hashes"


def runtime_dir(root: Path) -> Path:
    """OAuth tokens, marketplace-deletion inbox, mock state — not day-to-day browsing."""
    return root / "tools" / "runtime"


def ebay_oauth(root: Path) -> Path:
    return runtime_dir(root) / "ebay-oauth"


def marketplace_deletion(root: Path) -> Path:
    return runtime_dir(root) / "ebay-marketplace-deletion"


def ensure_layout(root: Path) -> None:
    """Create the shallow tree if missing."""
    for p in (
        inventory_units(root),
        shelves_dir(root),
        need_to_ship(root),
        order_labels(root),
        buyer_alerts(root),
        buyer_state(root),
        intake_drop(root),
        intake_working(root),
        intake_done(root),
        intake_failed(root),
        intake_logs(root),
        email_state(root),
        needs_attention(root),
        photo_hashes(root),
        ebay_oauth(root),
        marketplace_deletion(root),
        root / "docs",
        root / "brand",
        root / "templates",
    ):
        p.mkdir(parents=True, exist_ok=True)


def photo_dir_rel(unit_id: str) -> str:
    """Canonical relative photo_dir stored in catalog rows."""
    return f"inventory/units/{unit_id.strip()}/photos"


def find_unit_folder(root: Path, unit_id: str) -> Path | None:
    """Locate a unit folder (new layout, then legacy Catalog glob)."""
    uid = (unit_id or "").strip()
    if not uid:
        return None
    modern = unit_dir(root, uid)
    if (modern / "specs.txt").is_file() or modern.is_dir() and any(modern.iterdir()):
        return modern
    for specs in root.glob(f"Catalog/**/units/{uid}/specs.txt"):
        return specs.parent
    for specs in root.glob(f"inventory/**/units/{uid}/specs.txt"):
        return specs.parent
    if modern.is_dir():
        return modern
    return None
