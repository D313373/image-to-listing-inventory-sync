from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .auth import EbayAuthError, credentials_present, get_user_access_token
from .catalog_io import (
    config_key_to_sku,
    group_listable,
    load_all_rows,
    rewrite_group_fields,
)
from .http_util import request_json
from .images import host_photos
from .pricing import competitive_price as heuristic_price


def ebay_credentials_ready() -> bool:
    return credentials_present() and bool(
        os.environ.get("EBAY_FULFILLMENT_POLICY_ID", "").strip()
        and os.environ.get("EBAY_PAYMENT_POLICY_ID", "").strip()
        and os.environ.get("EBAY_RETURN_POLICY_ID", "").strip()
        and os.environ.get("EBAY_MERCHANT_LOCATION_KEY", "").strip()
    )


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _auto_publish_enabled() -> bool:
    return _env("EBAY_AUTO_PUBLISH", "true").lower() in {"1", "true", "yes", "on"}


# Mail-intake vocabulary (lot|component|machine) says nothing about the eBay
# category; those rows must carry an explicit category_id (set by intake/VL or
# staff) or the sync refuses to guess (it used to fall through to 162 "other").
INTAKE_ITEM_TYPES = frozenset({"lot", "component", "machine"})


class CategoryUnresolved(RuntimeError):
    pass


def _category_for(row: dict[str, str]) -> str:
    explicit = (row.get("category_id") or "").strip()
    if explicit:
        return explicit
    item_type = (row.get("item_type") or "laptop").lower()
    if item_type in INTAKE_ITEM_TYPES:
        raise CategoryUnresolved(
            f"item_type={item_type!r} has no eBay category; set category_id on the unit "
            "(intake VL describe_item or Discord listing-edit) before syncing"
        )
    if item_type == "laptop":
        return _env("EBAY_CATEGORY_LAPTOP", "177")
    if item_type == "ram":
        return _env("EBAY_CATEGORY_RAM", "170083")
    if item_type == "ssd":
        return _env("EBAY_CATEGORY_SSD", "175669")
    return _env("EBAY_CATEGORY_OTHER", "162")


def _title(row: dict[str, str]) -> str:
    item_type = (row.get("item_type") or "laptop").lower()
    if item_type == "laptop":
        parts = [
            row.get("brand", ""),
            row.get("model_name", "") or row.get("model_number", ""),
            row.get("cpu", ""),
            f"{row.get('ram_gb', '')}GB RAM" if row.get("ram_gb") else "",
            f"{row.get('storage_gb', '')}GB {row.get('storage_type', '')}".strip()
            if row.get("storage_gb")
            else "",
        ]
        title = " ".join(p for p in parts if p)
    else:
        parts = [
            row.get("brand", ""),
            row.get("component_spec", "") or row.get("model_name", ""),
            row.get("ram_type", ""),
            f"{row.get('ram_gb', '')}GB" if row.get("ram_gb") else "",
            row.get("ram_speed_mhz", ""),
        ]
        title = " ".join(p for p in parts if p)
    from .listing_compliance import sanitize_listing_title

    clean = sanitize_listing_title(
        title, identifiers=(row.get('mpn'), row.get('model_number'), row.get('model_name')),
    )
    if not clean:
        raise ValueError('Listing title needs staff review before publishing.')
    return clean


def _description(row: dict[str, str], qty: int, price_reason: str) -> str:
    from .listing_compliance import ensure_resale_disclaimer

    existing = row.get("description_html") or row.get("listingDescription") or ""
    if existing.strip():
        return ensure_resale_disclaimer(existing)
    return ensure_resale_disclaimer(_generated_description(row, qty, price_reason))


def _generated_description(row: dict[str, str], qty: int, price_reason: str) -> str:
    lines = [
        f"<h2>{_title(row)}</h2>",
        "<p>S-Mart refurbished / surplus inventory.</p>",
        "<ul>",
    ]
    fields = [
        ("Type", row.get("item_type")),
        ("Brand", row.get("brand")),
        ("Model", row.get("model_name")),
        ("CPU", row.get("cpu")),
        ("RAM", f"{row.get('ram_gb', '')} GB {row.get('ram_type', '')} {row.get('ram_speed_mhz', '')}".strip()),
        ("Storage", f"{row.get('storage_gb', '')} GB {row.get('storage_type', '')}".strip()),
        ("GPU", row.get("gpu")),
        ("Display", f"{row.get('display_size_in', '')}\" {row.get('display_resolution', '')}".strip()),
        ("Battery", row.get("battery_health")),
        ("Condition", row.get("condition")),
        ("Component", row.get("component_spec")),
        ("Qty available in this listing", str(qty)),
    ]
    for label, value in fields:
        if value and str(value).strip():
            lines.append(f"<li><b>{label}:</b> {value}</li>")
    lines.append("</ul>")
    lines.append(f"<p><i>Pricing note: {price_reason}</i></p>")
    return "\n".join(lines)


def _group_quantity(group: list[tuple[Path, dict[str, str]]]) -> int:
    total = 0
    for _, row in group:
        raw = (row.get("qty_on_hand") or "1").strip() or "1"
        try:
            total += max(int(float(raw)), 0)
        except ValueError:
            total += 1
    return max(total, 0)


def _condition_for(row: dict[str, str]) -> str:
    """Map catalog condition text to Inventory API enums valid per category."""
    raw = (row.get("condition") or "").strip().upper()
    item_type = (row.get("item_type") or "laptop").lower()
    # Memory/SSD categories typically only allow NEW / NEW_OTHER — not USED_*.
    if item_type in {"ram", "ssd", "other"}:
        if "USED" in raw or "GOOD" in raw or "FAIR" in raw:
            return "NEW_OTHER"
        return "NEW"
    if raw in {"NEW", "BRAND NEW"}:
        return "NEW"
    if "REFURB" in raw:
        return "SELLER_REFURBISHED"
    if raw.startswith("A") or "EXCELLENT" in raw or "LIKE NEW" in raw:
        return "USED_EXCELLENT"
    if "ACCEPTABLE" in raw or "FAIR" in raw or "POOR" in raw:
        return "USED_ACCEPTABLE"
    if "GOOD" in raw:
        return "USED_GOOD"
    # Default: laptops category rejects USED_VERY_GOOD
    return "USED_EXCELLENT"


def _screen_size(row: dict[str, str]) -> str:
    raw = (row.get("display_size_in") or "").strip()
    if raw:
        return raw if "in" in raw.lower() else f"{raw} in"
    # Infer common Dell/HP "15" / "14" class names when BIOS omitted panel size.
    blob = f"{row.get('model_name', '')} {row.get('model_number', '')}".lower()
    for inches in ("17.3", "16", "15.6", "15", "14", "13.3", "13"):
        if inches in blob:
            # Prefer 15.6 when model is just "15" (Inspiron 15, Vostro 15, …)
            if inches == "15":
                return "15.6 in"
            return f"{inches} in"
    return "15.6 in" if (row.get("item_type") or "").lower() == "laptop" else ""


def _type_aspect(row: dict[str, str]) -> str:
    item_type = (row.get("item_type") or "").lower()
    if item_type == "laptop":
        return "Laptop"
    return "" if item_type in INTAKE_ITEM_TYPES else (row.get("item_type") or "")


def _aspects(row: dict[str, str]) -> list[dict[str, Any]]:
    aspects = []
    mapping = [
        ("Brand", row.get("brand")),
        ("Model", row.get("model_name") or row.get("model_number")),
        ("Processor", row.get("cpu")),
        ("RAM Size", f"{row.get('ram_gb')} GB" if row.get("ram_gb") else ""),
        ("SSD Capacity", f"{row.get('storage_gb')} GB" if row.get("storage_gb") else ""),
        ("Hard Drive Capacity", f"{row.get('storage_gb')} GB" if row.get("storage_gb") else ""),
        ("Screen Size", _screen_size(row)),
        ("Operating System", row.get("os")),
        ("GPU", row.get("gpu")),
        ("Type", _type_aspect(row)),
    ]
    for name, value in mapping:
        if value and str(value).strip():
            aspects.append({"name": name, "values": [str(value).strip()[:65]]})
    return aspects


def _put_inventory_item(
    token: str,
    sku: str,
    row: dict[str, str],
    qty: int,
    image_urls: list[str],
) -> tuple[int, Any]:
    body = {
        "availability": {
            "shipToLocationAvailability": {
                "quantity": qty,
            }
        },
        # Category 177 (PC Laptops) rejects USED_VERY_GOOD (4000); use EXCELLENT/GOOD.
        "condition": _condition_for(row),
        "product": {
            "title": _title(row),
            "description": _description(row, qty, "see offer"),
            "aspects": {
                a["name"]: a["values"] for a in _aspects(row)
            },
            "imageUrls": image_urls[:12],
        },
    }
    # Inventory item aspects want map of name -> [values]
    return request_json(
        "PUT",
        f"/sell/inventory/v1/inventory_item/{sku}",
        token=token,
        body=body,
        content_language="en-US",
    )


def _find_offer_id_for_sku(token: str, sku: str) -> str:
    status, payload = request_json(
        "GET",
        f"/sell/inventory/v1/offer?sku={sku}",
        token=token,
    )
    if status >= 300 or not isinstance(payload, dict):
        return ""
    offers = payload.get("offers") or []
    if not offers:
        return ""
    return str(offers[0].get("offerId") or "")


def _create_or_update_offer(
    token: str,
    sku: str,
    row: dict[str, str],
    qty: int,
    price: float,
    existing_offer_id: str,
) -> tuple[str, dict[str, Any]]:
    marketplace = _env("EBAY_MARKETPLACE_ID", "EBAY_US") or "EBAY_US"
    currency = _env("EBAY_CURRENCY", "USD") or "USD"
    listing_policies: dict[str, Any] = {
        "fulfillmentPolicyId": _env("EBAY_FULFILLMENT_POLICY_ID"),
        "paymentPolicyId": _env("EBAY_PAYMENT_POLICY_ID"),
        "returnPolicyId": _env("EBAY_RETURN_POLICY_ID"),
    }
    # Best Offer on new/updated offers (haggling handled by ebay.best_offers poller).
    if _env("EBAY_BEST_OFFER_ENABLED", "true").lower() in {"1", "true", "yes", "on"}:
        try:
            max_disc = float(_env("EBAY_BEST_OFFER_MAX_DISCOUNT", "0.15") or "0.15")
        except ValueError:
            max_disc = 0.15
        try:
            auto_accept_pct = float(_env("EBAY_BEST_OFFER_AUTO_ACCEPT_PCT", "0.97") or "0.97")
        except ValueError:
            auto_accept_pct = 0.97
        max_disc = min(0.5, max(0.0, max_disc))
        auto_accept_pct = min(1.0, max(0.85, auto_accept_pct))
        decline_at = round(price * (1.0 - max_disc), 2)
        accept_at = round(price * auto_accept_pct, 2)
        if accept_at < decline_at:
            accept_at = decline_at
        listing_policies["bestOfferTerms"] = {
            "bestOfferEnabled": True,
            "autoAcceptPrice": {"value": f"{accept_at:.2f}", "currency": currency},
            "autoDeclinePrice": {"value": f"{decline_at:.2f}", "currency": currency},
        }

    offer_body = {
        "sku": sku,
        "marketplaceId": marketplace,
        "format": "FIXED_PRICE",
        "availableQuantity": qty,
        "categoryId": _category_for(row),
        "listingDescription": _description(row, qty, f"auto ${price:.2f}"),
        "listingPolicies": listing_policies,
        "merchantLocationKey": _env("EBAY_MERCHANT_LOCATION_KEY"),
        "pricingSummary": {
            "price": {"value": f"{price:.2f}", "currency": currency}
        },
        # Avoid publish 25604 "Product not found" when eBay catalog match fails.
        "includeCatalogProductDetails": False,
    }

    offer_id = (existing_offer_id or "").strip() or _find_offer_id_for_sku(token, sku)

    if offer_id:
        status, payload = request_json(
            "PUT",
            f"/sell/inventory/v1/offer/{offer_id}",
            token=token,
            body=offer_body,
        )
        if status < 300:
            return offer_id, payload if isinstance(payload, dict) else {}
        # Fall through to create if update failed hard.

    status, payload = request_json(
        "POST",
        "/sell/inventory/v1/offer",
        token=token,
        body=offer_body,
    )
    if status >= 300:
        # Race / prior failed publish left an offer — adopt it and update.
        err_text = str(payload)
        if "already exists" in err_text.lower():
            recovered = ""
            if isinstance(payload, dict):
                for err in payload.get("errors") or []:
                    for p in err.get("parameters") or []:
                        if p.get("name") == "offerId" and p.get("value"):
                            recovered = str(p["value"])
                            break
            recovered = recovered or _find_offer_id_for_sku(token, sku)
            if recovered:
                status2, payload2 = request_json(
                    "PUT",
                    f"/sell/inventory/v1/offer/{recovered}",
                    token=token,
                    body=offer_body,
                )
                if status2 < 300:
                    return recovered, payload2 if isinstance(payload2, dict) else {}
        raise RuntimeError(f"createOffer failed HTTP {status}: {payload}")
    offer_id = (payload or {}).get("offerId")
    if not offer_id:
        raise RuntimeError(f"createOffer missing offerId: {payload}")
    return str(offer_id), payload if isinstance(payload, dict) else {}


def _publish_offer(token: str, offer_id: str) -> str:
    status, payload = request_json(
        "POST",
        f"/sell/inventory/v1/offer/{offer_id}/publish",
        token=token,
        body={},
    )
    if status >= 300:
        raise RuntimeError(f"publishOffer failed HTTP {status}: {payload}")
    listing_id = (payload or {}).get("listingId")
    if not listing_id:
        raise RuntimeError(f"publishOffer missing listingId: {payload}")
    return str(listing_id)


def sync_group(
    root: Path,
    config_key: str,
    group: list[tuple[Path, dict[str, str]]],
) -> dict[str, Any]:
    sample = group[0][1]
    sku = sample.get("ebay_sku") or config_key_to_sku(config_key)
    qty = _group_quantity(group)
    if qty <= 0:
        return {"config_key": config_key, "skipped": "qty_zero"}
    _category_for(sample)  # fail before any eBay write when the category is unknown

    # Prefer Sonnet pricing agent; fall back to heuristic inside that helper.
    try:
        import sys
        from pathlib import Path as _Path

        tools_dir = _Path(__file__).resolve().parent.parent
        if str(tools_dir) not in sys.path:
            sys.path.insert(0, str(tools_dir))
        from price_agent import sonnet_competitive_price

        price, price_reason = sonnet_competitive_price(sample, root=root)
    except Exception:
        price, price_reason = heuristic_price(sample)
    token = get_user_access_token()

    photo_dirs = []
    for _, row in group:
        rel = (row.get("photo_dir") or "").strip()
        if rel:
            photo_dirs.append((root / rel).resolve())
    image_urls = host_photos(photo_dirs, token)

    status, inv_payload = _put_inventory_item(token, sku, sample, qty, image_urls)
    if status >= 300:
        raise RuntimeError(f"inventory item upsert failed HTTP {status}: {inv_payload}")

    existing_offer = next(
        (r.get("ebay_offer_id") for _, r in group if r.get("ebay_offer_id")),
        "",
    )
    offer_id, _ = _create_or_update_offer(
        token, sku, sample, qty, price, existing_offer
    )

    listing_id = next((r.get("ebay_item_id") for _, r in group if r.get("ebay_item_id")), "")
    if _auto_publish_enabled():
        listing_id = _publish_offer(token, offer_id)

    rewrite_group_fields(
        group,
        ebay_sku=sku,
        ebay_offer_id=offer_id,
        ebay_item_id=listing_id or "",
        list_price=f"{price:.2f}",
        status="listed" if listing_id else "photographed",
        merchant_root=root,
    )
    return {
        "config_key": config_key,
        "sku": sku,
        "qty": qty,
        "price": price,
        "price_reason": price_reason,
        "offer_id": offer_id,
        "listing_id": listing_id,
        "images": len(image_urls),
    }


def sync_pending(root: Path) -> dict[str, Any]:
    """
    Group identical configs across catalogs and publish/update eBay offers.
    No-ops with a clear reason if credentials / business policies are not ready.
    """
    if not _auto_publish_enabled():
        return {"ok": True, "skipped": "EBAY_AUTO_PUBLISH disabled"}

    if not ebay_credentials_ready():
        return {
            "ok": True,
            "skipped": "ebay_credentials_incomplete",
            "hint": "See tools/EBAY_SETUP.txt — sync will auto-run once keys/policies are in .env",
        }

    rows = load_all_rows(root)
    groups = group_listable(rows)
    results = []
    errors = []
    for config_key, group in groups.items():
        try:
            results.append(sync_group(root, config_key, group))
        except Exception as exc:  # noqa: BLE001 - collect per-group failures
            errors.append({"config_key": config_key, "error": str(exc)})

    return {
        "ok": not errors,
        "synced": results,
        "errors": errors,
        "groups_seen": len(groups),
    }


def withdraw_offer(token: str, offer_id: str) -> tuple[int, Any]:
    """End a published offer (removes the eBay listing)."""
    return request_json(
        "POST",
        f"/sell/inventory/v1/offer/{offer_id}/withdraw",
        token=token,
        body={},
    )


def withdraw_units(
    root: Path,
    *,
    item_type: str | None = "ram",
    only_statuses: set[str] | None = None,
    clear_listing_ids: bool = True,
    set_status: str | None = "photographed",
) -> dict[str, Any]:
    """
    Withdraw live eBay offers for matching catalog units.

    Default: all RAM rows with an ebay_offer_id. Sold units keep status=sold;
    others become photographed (ready to re-list after new photos).
    """
    from .catalog_io import update_row_fields

    token = get_user_access_token()
    want_type = (item_type or "").strip().lower()
    status_filter = {s.lower() for s in (only_statuses or set())}
    withdrawn: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []

    seen_offers: set[str] = set()
    for _, row in load_all_rows(root):
        uid = (row.get("unit_id") or "").strip()
        itype = (row.get("item_type") or "").strip().lower()
        if want_type and itype != want_type:
            continue
        st = (row.get("status") or "").strip().lower()
        if status_filter and st not in status_filter:
            continue
        offer_id = (row.get("ebay_offer_id") or "").strip()
        item_id = (row.get("ebay_item_id") or "").strip()
        if not offer_id and not item_id:
            skipped.append({"unit_id": uid, "reason": "no_offer_or_item"})
            continue
        if offer_id and offer_id in seen_offers:
            # Same offer shared across rows — already withdrawn this pass.
            if clear_listing_ids:
                fields: dict[str, str] = {
                    "ebay_offer_id": "",
                    "ebay_item_id": "",
                }
                if st != "sold" and set_status:
                    fields["status"] = set_status
                update_row_fields(root, uid, fields)
            continue

        if offer_id:
            code, payload = withdraw_offer(token, offer_id)
            seen_offers.add(offer_id)
            if code >= 300:
                # 257013 / already withdrawn — treat as ok-ish and still clear local ids
                msg = str(payload)
                if "already" not in msg.lower() and code not in {404}:
                    errors.append({"unit_id": uid, "offer_id": offer_id, "error": f"HTTP {code}: {payload}"})
                    continue
            withdrawn.append(
                {"unit_id": uid, "offer_id": offer_id, "item_id": item_id, "http": code}
            )
        else:
            skipped.append({"unit_id": uid, "reason": "no_offer_id"})
            continue

        if clear_listing_ids:
            fields = {"ebay_offer_id": "", "ebay_item_id": ""}
            # Keep sold status for fulfillment; unsold go back to photographed.
            if st != "sold" and set_status:
                fields["status"] = set_status
            update_row_fields(root, uid, fields)

    return {
        "ok": not errors,
        "item_type": want_type or "*",
        "withdrawn": withdrawn,
        "errors": errors,
        "skipped": skipped,
    }


def sync_cli(argv: list[str] | None = None) -> int:
    import argparse
    import json
    import os
    import sys
    from pathlib import Path

    try:
        from dotenv import load_dotenv
    except ImportError:
        def load_dotenv(path: Path) -> bool:
            if not path.is_file():
                return False
            for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))
            return True

    tools_dir = Path(__file__).resolve().parents[1]
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    try:
        from logutil import enable_timestamps
    except ImportError:
        def enable_timestamps() -> None:
            pass

    parser = argparse.ArgumentParser(prog="python3 -m ebay.sync")
    parser.add_argument("--prune", action="store_true", help="Prune DB units not found on eBay (dry-run by default).")
    parser.add_argument("--apply", action="store_true", help="Actually apply prune deletions (requires --prune).")
    parser.add_argument("--dry-run", action="store_true", help="Preview prune candidates without deleting (default).")
    args = parser.parse_args(argv)

    enable_timestamps()
    root = Path(__file__).resolve().parents[2]
    discord_ops_env = Path("/opt/s-mart-discord-ops/.env")
    load_dotenv(root / "tools" / ".env")
    load_dotenv(root / ".env")
    load_dotenv(discord_ops_env)

    if args.prune:
        from ebay import units_sync

        prune_args = ["--prune-unmatched"]
        if discord_ops_env.is_file():
            prune_args.extend(["--env-file", str(discord_ops_env)])
        if args.apply and not args.dry_run:
            prune_args.append("--apply")
        else:
            prune_args.append("--dry-run")
        return int(units_sync.main(prune_args))

    try:
        result = sync_pending(root)
    except EbayAuthError as err:
        print(f"[eBay] auth error: {err}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok", True) else 2


if __name__ == "__main__":
    raise SystemExit(sync_cli())
