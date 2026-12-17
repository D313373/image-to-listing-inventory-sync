"""Keep live eBay listing titles/descriptions legally compliant.

Deterministic maintenance, not agent inference: remove configured full company-name
phrases from titles (while preserving item numbers such as POA-...) and append the
resale disclaimer when missing. The units DB is updated to match successful eBay writes.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from . import envelope_core as core, ops_alerts, units_sync
from .listing_compliance import ensure_resale_disclaimer, sanitize_listing_title
from .sold_sync import is_off_shelf_status


INVENTORY_GET_ONLY_KEYS = {"sku", "locale", "groupIds", "inventoryItemGroupKeys"}
OFFER_UPDATE_KEYS = (
    "availableQuantity",
    "categoryId",
    "charity",
    "extendedProducerResponsibility",
    "hideBuyerDetails",
    "includeCatalogProductDetails",
    "listingDescription",
    "listingDuration",
    "listingPolicies",
    "listingStartDate",
    "lotSize",
    "merchantLocationKey",
    "pricingSummary",
    "quantityLimitPerBuyer",
    "regulatory",
    "secondaryCategoryId",
    "storeCategoryNames",
    "tax",
)


class SellComplianceClient:
    """Narrow Sell Inventory writer for Inventory-API-created listings."""

    def __init__(self, token_fn: Callable[[], str], *, request: Any = None):
        self.token_fn = token_fn
        self.request = request

    def _request(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> tuple[int, Any]:
        request = self.request
        if request is None:
            from .http_util import request_json as request  # type: ignore[assignment]
        return request(
            method,
            path,
            token=self.token_fn(),
            body=dict(body) if body is not None else None,
            extra_headers={"Accept-Language": "en-US"},
        )

    @staticmethod
    def _error(payload: Any) -> str:
        errs = payload.get("errors") if isinstance(payload, Mapping) else None
        if isinstance(errs, list) and errs:
            return " | ".join(str((e or {}).get("longMessage") or (e or {}).get("message") or (e or {}).get("errorId") or e) for e in errs[:2])[:240]
        return str(payload)[:240]

    def revise_details(self, *, sku: str, offer_id: str, title: str = "", description: str = "") -> Dict[str, Any]:
        import copy
        import urllib.parse

        sku_path = urllib.parse.quote(str(sku or ""), safe="")
        offer_path = urllib.parse.quote(str(offer_id or ""), safe="")
        if not sku_path or not offer_path:
            return {"ok": False, "error": "missing sell sku/offer id"}
        status, current = self._request("GET", f"/sell/inventory/v1/inventory_item/{sku_path}")
        if status >= 300 or not isinstance(current, Mapping):
            return {"ok": False, "error": f"GET inventory_item HTTP {status}: {self._error(current)}"}
        body = copy.deepcopy(dict(current))
        for key in INVENTORY_GET_ONLY_KEYS:
            body.pop(key, None)
        product = body.get("product") if isinstance(body.get("product"), dict) else {}
        if title:
            product["title"] = title
        if description:
            product["description"] = description
        body["product"] = product
        status, payload = self._request("PUT", f"/sell/inventory/v1/inventory_item/{sku_path}", body)
        if status >= 300:
            return {"ok": False, "error": f"PUT inventory_item HTTP {status}: {self._error(payload)}"}

        status, offer = self._request("GET", f"/sell/inventory/v1/offer/{offer_path}")
        if status >= 300 or not isinstance(offer, Mapping):
            return {"ok": False, "error": f"GET offer HTTP {status}: {self._error(offer)}"}
        offer_body = {key: copy.deepcopy(offer[key]) for key in OFFER_UPDATE_KEYS if key in offer}
        if description:
            offer_body["listingDescription"] = description
        status, payload = self._request("PUT", f"/sell/inventory/v1/offer/{offer_path}", offer_body)
        if status >= 300:
            return {"ok": False, "error": f"PUT offer HTTP {status}: {self._error(payload)}"}
        return {"ok": True}


def _ident(value: Any) -> str:
    return str(value or "").strip()


def _qty(value: Any) -> int:
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError):
        return 0


def compliant_fields(title: Any, description: Any, environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    clean_title = sanitize_listing_title(title, environ)
    clean_description = ensure_resale_disclaimer(description)
    return {"title": clean_title, "description_html": clean_description}


def compliance_changes(snapshot: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    desired = compliant_fields(snapshot.get("title"), snapshot.get("description"), environ)
    changes: Dict[str, str] = {}
    if desired["title"] and desired["title"] != _ident(snapshot.get("title")):
        changes["title"] = desired["title"]
    if desired["description_html"] != str(snapshot.get("description") or "").rstrip():
        changes["description"] = desired["description_html"]
    return changes


def active_targets(rows: Iterable[Mapping[str, Any]]) -> list[Dict[str, Any]]:
    out: list[Dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        item_id = _ident(row.get("ebay_item_id"))
        if not item_id or item_id in seen or is_off_shelf_status(row.get("status")) or _qty(row.get("qty_on_hand")) <= 0:
            continue
        seen.add(item_id)
        out.append(
            {
                "unit_ref": _ident(row.get("id")) or _ident(row.get("unit_id")),
                "item_id": item_id,
                "title": _ident(row.get("title")),
                "description_html": str(row.get("description_html") or ""),
                "ebay_sku": _ident(row.get("ebay_sku")),
                "ebay_offer_id": _ident(row.get("ebay_offer_id")),
                "ebay_inventory_item": row.get("ebay_inventory_item"),
                "ebay_offer": row.get("ebay_offer"),
            }
        )
    return out


def units_patch_for(target: Mapping[str, Any], snapshot: Mapping[str, Any], changes: Mapping[str, str], environ: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """DB bookkeeping after a successful eBay write, without enforcing unrelated drift.

    Descriptions keep the DB text when one exists; only the disclaimer is added. eBay's
    current description is adopted only for imported direct listings whose DB description is blank.
    Titles are written only when the DB title itself needs legal sanitization (or is blank).
    """
    ebay_description = changes.get("description") or str(snapshot.get("description") or "")
    db_description = str(target.get("description_html") or "").rstrip()
    if db_description:
        db_description = ensure_resale_disclaimer(db_description)
    else:
        db_description = ebay_description
    inventory = core.deep_merge(core.as_obj(target.get("ebay_inventory_item")), {"product": {"description": db_description}})
    offer = core.deep_merge(core.as_obj(target.get("ebay_offer")), {"listingDescription": db_description})
    patch: Dict[str, Any] = {
        "description_html": db_description,
        "ebay_inventory_item": inventory,
        "ebay_offer": offer,
    }
    db_title = _ident(target.get("title"))
    clean_db_title = sanitize_listing_title(db_title, environ)
    if clean_db_title and clean_db_title != db_title:
        patch["title"] = clean_db_title
        patch["ebay_inventory_item"]["product"]["title"] = clean_db_title
    elif not db_title and changes.get("title"):
        patch["title"] = changes["title"]
        patch["ebay_inventory_item"]["product"]["title"] = changes["title"]
    return patch


def run_compliance_sync(
    rows: Iterable[Mapping[str, Any]],
    *,
    trading_module: Any,
    token_fn: Callable[[], str],
    sell_client: Any = None,
    units: Any = None,
    apply: bool = False,
    pause: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
    environ: Optional[Mapping[str, str]] = None,
) -> Dict[str, Any]:
    report: Dict[str, Any] = {
        "apply": apply,
        "units": 0,
        "targets": 0,
        "checked": 0,
        "unchanged": 0,
        "would_update": 0,
        "updated": 0,
        "errors": [],
        "actions": [],
    }
    row_list = list(rows)
    targets = active_targets(row_list)
    report["units"] = len(row_list)
    report["targets"] = len(targets)
    token = ""
    for target in targets:
        item_id = target["item_id"]
        try:
            if not token:
                token = token_fn()
            snap = trading_module.get_item_listing_snapshot(item_id, token=token)
            if not snap.get("ok"):
                report["errors"].append(f"unit {target['unit_ref']}: GetItem failed: {str(snap.get('error'))[:140]}")
                continue
            report["checked"] += 1
            if not snap.get("active"):
                continue
            changes = compliance_changes(snap, environ)
            if not changes:
                report["unchanged"] += 1
                continue
            action = {
                **target,
                "fields": sorted(changes),
                "new_title": changes.get("title") or snap.get("title"),
                "disclaimer": "description" in changes,
            }
            report["actions"].append(action)
            if not apply:
                report["would_update"] += 1
                continue
            if target.get("ebay_sku") and target.get("ebay_offer_id") and sell_client is not None:
                result = sell_client.revise_details(
                    sku=target["ebay_sku"],
                    offer_id=target["ebay_offer_id"],
                    title=changes.get("title", ""),
                    description=changes.get("description", ""),
                )
            else:
                result = trading_module.revise_item_details(
                    item_id,
                    title=changes.get("title", ""),
                    description=changes.get("description", ""),
                    token=token,
                )
            if not result.get("ok"):
                detail = str(result.get("error") or result.get("http_status") or "unknown")
                report["errors"].append(f"unit {target['unit_ref']}: eBay revise failed: {detail[:160]}")
                ops_alerts.alert("listing-compliance", f"eBay revise failed for unit {target['unit_ref']}: {detail[:100]}", key="listing-compliance:write")
                continue
            if units is not None:
                patch = units_patch_for(target, snap, changes, environ)
                status, payload = units.patch_unit(target["unit_ref"], patch)
                if not 200 <= status < 300:
                    report["errors"].append(f"unit {target['unit_ref']}: units PATCH failed HTTP {status}: {str(payload)[:140]}")
                    continue
            report["updated"] += 1
        except Exception as e:  # noqa: BLE001 - one bad listing must not stop the pass
            report["errors"].append(f"unit {target['unit_ref']}: {type(e).__name__}: {str(e)[:140]}")
        if pause:
            sleep(pause)
    return report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Apply deterministic title/disclaimer compliance to live eBay listings")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true", help="write eBay/units (also needs EBAY_COMPLIANCE_APPLY=1)")
    p.add_argument("--pause", type=float, default=0.1)
    p.add_argument("--env-file")
    p.add_argument("--report")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    from .auth import get_user_access_token
    from . import trading

    if args.env_file:
        units_sync._load_env_file(args.env_file)
    else:
        units_sync._load_env_file("/opt/s-mart-discord-ops/.env")
    apply = bool(args.apply) and os.environ.get("EBAY_COMPLIANCE_APPLY") == "1"
    if args.apply and not apply:
        print("--apply ignored: EBAY_COMPLIANCE_APPLY is not 1 (dry run)", file=sys.stderr)
    token = os.environ.get("S_MART_API_TOKEN") or os.environ.get("S_MART_MCP_TOKEN") or ""
    if not token:
        print("S_MART_API_TOKEN unset", file=sys.stderr)
        return 2
    base = os.environ.get("S_MART_API_BASE") or "https://api.example.com/v1"
    api = units_sync.UnitsApi(base, token)
    try:
        rows = list(api.iter_units())
    except Exception as e:  # noqa: BLE001
        ops_alerts.alert("listing-compliance", f"could not load units: {str(e)[:140]}", key="listing-compliance:load")
        print(f"load failed: {e}", file=sys.stderr)
        return 1
    report = run_compliance_sync(
        rows,
        trading_module=trading,
        token_fn=get_user_access_token,
        sell_client=SellComplianceClient(get_user_access_token),
        units=api,
        apply=apply,
        pause=args.pause,
        environ=os.environ,
    )
    if args.report:
        path = Path(args.report)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "actions"}))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
