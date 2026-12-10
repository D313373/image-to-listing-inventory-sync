"""eBay -> units backfill (read-only on eBay, writes only via the units HTTP API).

For every unit with an eBay identity (``ebay_sku`` / ``ebay_offer_id``) this
GETs the Sell Inventory item, offer (incl. its ``listing`` slice) and product
compatibility, deep-merges them into the unit envelopes (unknown keys kept), and
fills the promoted columns (qty_on_hand, list_price, ebay_sku, ebay_offer_id,
ebay_item_id, description_html, item_specifics, category_id, ...).

* Dry-run is the default. ``--apply`` is required to PATCH ``/v1/units/{id}``.
* eBay is only ever read: ``EbayReader`` has no write method and refuses non-GET.
* Idempotent: a second run against already-synced rows produces an empty patch.
* Ops-owned columns (title, qty_on_hand, list_price, status) are never overwritten
  with eBay values unless ``--adopt-ebay-ops``; differences are reported as drift.
  ``status`` is never touched.

    python3 -m ebay.units_sync                    # dry-run, all units; matches units to eBay SKUs automatically
    python3 -m ebay.units_sync --unit-id U1 --report /tmp/sync.json
    python3 -m ebay.units_sync --apply --limit 5  # real PATCHes (units API only)
"""

from __future__ import annotations

import argparse
import copy
import datetime as _dt
import html
import json
import re
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from . import envelope_core as core
from . import ops_alerts
from . import unit_matcher

Transport = Callable[[str, str, Optional[Mapping[str, str]], Optional[bytes]], Tuple[int, Any]]

DEFAULT_UNITS_BASE = "https://api.example.com/v1"


def _http_transport(method: str, url: str, headers: Optional[Mapping[str, str]], body: Optional[bytes]) -> Tuple[int, Any]:
    req = urllib.request.Request(url, data=body, headers=dict(headers or {}), method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, (json.loads(raw) if raw.strip() else {})
        except json.JSONDecodeError:
            return err.code, {"raw": raw[:500]}


class UnitsApi:
    """Bearer client for the S-Mart units HTTP API (the only write target).

    Every ``/units/{key}`` access goes through :class:`envelope_core.UnitResolver` (numeric id first, re-resolved on 404)."""

    def __init__(self, base: str, token: str, transport: Transport = _http_transport):
        self.base = base.rstrip("/")
        self.token = token
        self._t = transport
        self.resolver = core.UnitResolver(self._rt, log=lambda m: print(f"[units-sync] {m}", file=sys.stderr, flush=True), on_failure=ops_alerts.units_failure_hook("units-sync"))

    def _headers(self, body: bool = False) -> Dict[str, str]:
        h = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "User-Agent": "s-mart-units-sync/1.0",
        }
        if body:
            h["Content-Type"] = "application/json"
        return h

    def _rt(self, method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> Tuple[int, Any]:
        return self._t(
            method,
            f"{self.base}{path}",
            self._headers(body is not None),
            json.dumps(core.normalize_json_columns(body)).encode("utf-8") if body is not None else None,
        )

    def list_units(self, *, limit: int = 200, offset: int = 0) -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode({"limit": limit, "offset": offset})
        status, data = self._t("GET", f"{self.base}/units?{q}", self._headers(), None)
        if status != 200:
            raise RuntimeError(f"GET /units failed HTTP {status}: {str(data)[:200]}")
        rows = core.unit_rows(data)
        for r in rows:
            self.resolver.remember(r)
        return rows

    def iter_units(self, *, page: int = 200, max_units: Optional[int] = None) -> Iterable[Dict[str, Any]]:
        offset, seen = 0, 0
        while True:
            rows = self.list_units(limit=page, offset=offset)
            if not rows:
                return
            for r in rows:
                yield r
                seen += 1
                if max_units is not None and seen >= max_units:
                    return
            if len(rows) < page:
                return
            offset += page

    def get_unit(self, unit_key: str) -> Optional[Dict[str, Any]]:
        try:
            return self.resolver.lookup(unit_key)
        except core.ResolveError as e:
            raise RuntimeError(f"GET /units/{unit_key} failed HTTP {e.status}") from e

    def patch_unit(self, unit_key: str, body: Mapping[str, Any]) -> Tuple[int, Any]:
        return self.resolver.request("PATCH", unit_key, body)

    def delete_unit(self, unit_key: str) -> Tuple[int, Any]:
        return self.resolver.request("DELETE", unit_key)

    def create_unit(self, body: Mapping[str, Any]) -> Tuple[int, Any]:
        full = core.normalize_json_columns(core.with_unit_identity(body), create=True)
        status, data = self._t("POST", f"{self.base}/units", self._headers(True), json.dumps(full).encode("utf-8"))
        if 200 <= status < 300:
            nid = core.numeric_id_in(data)
            if nid:
                self.resolver.adopt_created(full, nid)
        return status, data


class ReadOnlyViolation(RuntimeError):
    pass


class EbayReader:
    """GET-only eBay Sell Inventory client. There is deliberately no write method."""

    def __init__(
        self,
        token_fn: Callable[[], str],
        request: Optional[Callable[..., Tuple[int, Any]]] = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._token_fn = token_fn
        self._request = request
        self._sleep = sleep

    def get(self, path: str) -> Tuple[int, Any]:
        return self._call("GET", path)

    def _call(self, method: str, path: str) -> Tuple[int, Any]:
        if method.upper() != "GET":
            raise ReadOnlyViolation(f"units_sync is read-only on eBay; refused {method} {path}")
        request = self._request
        if request is None:
            from .http_util import request_json as request  # type: ignore[assignment]
        status, payload = 0, {}
        for attempt in range(4):
            status, payload = request("GET", path, token=self._token_fn())
            if status != 429 and status < 500:
                break
            self._sleep(1.5 * (attempt + 1))
        return status, payload


def _sku_path(sku: str) -> str:
    return urllib.parse.quote(sku, safe="")


def pull_from_ebay(row: Mapping[str, Any], ebay: EbayReader) -> Dict[str, Any]:
    """GET item / offer / compatibility for one unit. Returns pulled docs + notes."""
    out: Dict[str, Any] = {"item": None, "offer": None, "compat": None, "notes": []}
    item_env = core.as_obj(row.get("ebay_inventory_item"))
    offer_env = core.as_obj(row.get("ebay_offer"))
    sku = str(row.get("ebay_sku") or offer_env.get("sku") or item_env.get("sku") or "").strip()
    offer_id = str(row.get("ebay_offer_id") or "").strip()
    marketplace = str(row.get("marketplace_id") or offer_env.get("marketplaceId") or "EBAY_US")

    offer: Optional[Dict[str, Any]] = None
    if offer_id:
        status, payload = ebay.get(f"/sell/inventory/v1/offer/{urllib.parse.quote(offer_id, safe='')}")
        if status == 200 and isinstance(payload, dict):
            offer = payload
        elif status == 404:
            out["notes"].append("offer_id_not_found")
        else:
            raise RuntimeError(f"GET offer/{offer_id} HTTP {status}")
    if offer is None and sku:
        status, payload = ebay.get(f"/sell/inventory/v1/offer?sku={_sku_path(sku)}")
        if status == 200 and isinstance(payload, dict):
            offers = [o for o in (payload.get("offers") or []) if isinstance(o, dict)]
            offers.sort(key=lambda o: (o.get("marketplaceId") != marketplace, o.get("status") != "PUBLISHED"))
            offer = offers[0] if offers else None
        elif status != 404:
            raise RuntimeError(f"GET offer?sku={sku} HTTP {status}")
    if offer is not None:
        out["offer"] = offer
        sku = sku or str(offer.get("sku") or "").strip()

    if sku:
        status, payload = ebay.get(f"/sell/inventory/v1/inventory_item/{_sku_path(sku)}")
        if status == 200 and isinstance(payload, dict):
            out["item"] = payload
        elif status == 404:
            out["notes"].append("inventory_item_not_found")
        else:
            raise RuntimeError(f"GET inventory_item/{sku} HTTP {status}")
        status, payload = ebay.get(f"/sell/inventory/v1/inventory_item/{_sku_path(sku)}/product_compatibility")
        if status == 200 and isinstance(payload, dict) and payload:
            out["compat"] = payload
        elif status not in (200, 404):
            out["notes"].append(f"product_compatibility_http_{status}")
    out["sku"] = sku
    return out


def sync_unit(
    row: Mapping[str, Any],
    ebay: EbayReader,
    *,
    now: str,
    adopt_ebay_ops: bool = False,
) -> Dict[str, Any]:
    """Pure-ish: GET from eBay, compute the PATCH body. Does not write anything."""
    res: Dict[str, Any] = core.unit_head(row)
    has_identity = any(
        str(row.get(k) or "").strip() for k in ("ebay_sku", "ebay_offer_id")
    ) or str(core.as_obj(row.get("ebay_offer")).get("sku") or "").strip()
    if not has_identity:
        res.update(
            outcome="skipped",
            reason="no_ebay_identity",
            hint=(
                "unit has no ebay_sku / ebay_offer_id; add it to --sku-map as "
                f'{json.dumps(core.unit_ref(row) or str(row.get("id")))}: "<ebay sku>" '
                "(any of unit_id, sku, source_item_id or id works as the key)"
            ),
        )
        return res
    try:
        pulled = pull_from_ebay(row, ebay)
    except Exception as err:  # noqa: BLE001
        res.update(outcome="error", error=str(err)[:300])
        return res
    if pulled["item"] is None and pulled["offer"] is None:
        res.update(outcome="skipped", reason="not_on_ebay", notes=pulled["notes"])
        return res
    patch, drift = core.merge_ebay_pull(
        row,
        ebay_item=pulled["item"],
        ebay_offer=pulled["offer"],
        ebay_compat=pulled["compat"],
        now=now,
        adopt_ebay_ops=adopt_ebay_ops,
    )
    if "status" in patch:  # defensive: ops status is never written by sync
        patch.pop("status")
    res.update(
        outcome="would_patch" if patch else "unchanged",
        patch=patch,
        patch_fields=sorted(patch),
        drift=drift,
        notes=pulled["notes"],
    )
    return res


def apply_patch_locally(row: Mapping[str, Any], patch: Mapping[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(dict(row))
    out.update(copy.deepcopy(dict(patch)))
    return out


def _with_identity(
    row: Dict[str, Any],
    identity_map: Optional[Mapping[str, str]],
    sku_from_unit_sku: bool = False,
) -> Tuple[Dict[str, Any], str]:
    """Seed ebay_sku / ebay_offer_id (in memory) for units that have none yet.

    ``identity_map`` keys may be any of the unit's identifiers (unit_id, sku, source_item_id, id);
    values are ``"<ebay sku>"`` or ``"offer:<offerId>"``. A value already on the row always wins.
    Returns (row, source) where source is '', 'sku-map' or 'unit.sku'.
    """
    if str(row.get("ebay_sku") or "").strip() or str(row.get("ebay_offer_id") or "").strip():
        return row, ""
    ident = ""
    if identity_map:
        for alias in core.unit_aliases(row):
            ident = str(identity_map.get(alias) or "").strip()
            if ident:
                break
    source = "sku-map" if ident else ""
    if not ident and sku_from_unit_sku and str(row.get("sku") or "").strip():
        ident, source = str(row["sku"]).strip(), "unit.sku"
    if not ident:
        return row, ""
    seeded = dict(row)
    if ident.startswith("offer:"):
        seeded["ebay_offer_id"] = ident[len("offer:"):].strip()
    else:
        seeded["ebay_sku"] = ident
    return seeded, source


PRUNE_DELETE_FALLBACK_STATUS = "retired"


def _snapshot_path(snapshot_dir: Optional[str], now: str) -> str:
    stamp = re.sub(r"[^0-9A-Za-z]", "", now)
    return os.path.join(snapshot_dir or os.getcwd(), f"units-prune-snapshot-{stamp}.json")


def _prune_pass(
    units: UnitsApi,
    results: List[Dict[str, Any]],
    row_by_key: Mapping[str, Dict[str, Any]],
    *,
    apply: bool,
    include_sold: bool,
    limit: Optional[int],
    catalog_ok: bool,
    snapshot_dir: Optional[str],
    now: str,
    warnings: List[str],
) -> Dict[str, Any]:
    """Delete units that have no eBay match. Ambiguous units are never pruned."""
    rep: Dict[str, Any] = {"targets": [], "kept_sold": [], "deleted": 0, "retired": 0, "mode": "delete", "snapshot": None}
    if not catalog_ok:
        rep["refused"] = "no eBay inventory items were read (auto-match off or catalog empty); refusing to prune"
        warnings.append("prune refused: " + rep["refused"])
        return rep
    targets: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for res in results:
        gone = (res.get("outcome") == "skipped" and res.get("reason") in ("no_ebay_identity", "no_match", "not_on_ebay"))
        if not gone:
            continue
        row = row_by_key.get(unit_matcher.unit_key(res)) or row_by_key.get(str(res.get("id")))
        if row is None:
            continue
        entry = {"id": res.get("id"), "ref": res.get("ref"), "title": res.get("title"), "status": row.get("status"), "reason": res.get("reason")}
        if str(row.get("status") or "").strip().lower() == "sold" and not include_sold:
            rep["kept_sold"].append(entry)
            continue
        targets.append((res, row))
        if limit is not None and len(targets) >= limit:
            break
    rep["targets"] = [
        {"id": r.get("id"), "ref": r.get("ref"), "title": r.get("title"), "status": row.get("status"), "reason": r.get("reason")}
        for r, row in targets
    ]
    path = _snapshot_path(snapshot_dir, now)
    rep["snapshot_path"] = path
    if not apply:
        for res, _ in targets:
            res["outcome"] = "would_prune"
        return rep
    if not targets:
        return rep
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"generated_at": now, "rows": [row for _, row in targets]}, fh, indent=2, default=str)
        fh.write("\n")
    rep["snapshot"] = path
    print(f"[units_sync] prune snapshot written: {path} ({len(targets)} rows)", file=sys.stderr)
    for res, row in targets:
        key = core.unit_path_key(row)
        if rep["mode"] == "delete":
            status, payload = units.delete_unit(key)
            if 200 <= status < 300:
                res["outcome"] = "pruned"
                rep["deleted"] += 1
                continue
            if status in (404, 405, 501) and rep["deleted"] == 0:
                rep["mode"] = "retire"
                warnings.append(
                    f"units API has no working DELETE /units/<id> (HTTP {status}); "
                    f"retiring instead via PATCH status={PRUNE_DELETE_FALLBACK_STATUS!r}"
                )
            else:
                res["outcome"] = "error"
                res["error"] = f"DELETE /units/{key} HTTP {status}: {str(payload)[:200]}"
                continue
        status, payload = units.patch_unit(key, {
            "status": PRUNE_DELETE_FALLBACK_STATUS,
            "ebay_sync_meta": {"pruned_at": now, "pruned_reason": res.get("reason")},
        })
        if 200 <= status < 300:
            res["outcome"] = "retired"
            rep["retired"] += 1
        else:
            res["outcome"] = "error"
            res["error"] = f"PATCH /units/{key} HTTP {status}: {str(payload)[:200]}"
    return rep


def _norm_ident(value: Any) -> str:
    return str(value or "").strip().casefold()


def _unit_claim_keys(row: Mapping[str, Any]) -> set[str]:
    return {_norm_ident(v) for v in core.unit_aliases(row) if _norm_ident(v)}


def _listing_claim_keys(listing: Mapping[str, Any]) -> set[str]:
    return {
        _norm_ident(listing.get("item_id")),
        _norm_ident(listing.get("sku")),
    } - {""}


def _off_shelf_unit(row: Mapping[str, Any]) -> bool:
    status = str(row.get("status") or "").strip().casefold()
    return any(status == prefix or status.startswith(prefix + ":") for prefix in ("sold", "held", "archived", "deleted", "skipped", "retired", "returned"))


def _trading_row_for_listing(rows: Iterable[Mapping[str, Any]], listing: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """Best unit claiming a Trading listing.

    Exact item-id links win even when the row is off-shelf. SKU fallback ignores off-shelf rows: a new active listing
    using the same SKU as an old sold unit is new sellable stock and must be imported instead of being hidden by the
    sold provenance row.
    """
    keys = _listing_claim_keys(listing)
    if not keys:
        return None
    item_key = _norm_ident(listing.get("item_id"))
    sku_key = _norm_ident(listing.get("sku"))
    if item_key:
        for row in rows:
            exact = {
                _norm_ident(row.get("ebay_item_id")),
                _norm_ident(row.get("source_item_id")),
                _norm_ident(row.get("unit_id")),
            }
            if item_key in exact:
                return row
    if sku_key:
        for row in rows:
            if not _off_shelf_unit(row) and sku_key in _unit_claim_keys(row):
                return row
    return None


def _description_html(text: Any) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    if re.search(r"</?[A-Za-z][^>]*>", raw):
        return raw
    return "<p>" + html.escape(raw).replace("\n", "<br>") + "</p>"


def _clean_create_body(body: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in body.items() if v is not None and v != ""}


def trading_unit_body(listing: Mapping[str, Any], *, now: str) -> Dict[str, Any]:
    """Create body for an active eBay listing that exists only in Trading/GetSellerList."""
    item_id = str(listing.get("item_id") or "").strip()
    sku = str(listing.get("sku") or "").strip()
    unit_id = f"EBAY{item_id}"
    price = listing.get("price")
    try:
        price_minor = int(round(float(price) * 100)) if price is not None else None
    except (TypeError, ValueError):
        price_minor = None
    list_price = f"{float(price):.2f}" if price is not None else None
    digest = core.digest(listing)
    mirror = {"trading_listing": copy.deepcopy(dict(listing))}
    body = {
        "unit_id": unit_id,
        "sku": sku or unit_id,
        "source": "ebay",
        "source_item_id": item_id,
        "title": listing.get("title"),
        "status": "active",
        "qty_on_hand": int(listing.get("qty_available") or 0),
        "list_price": list_price,
        "price_minor": price_minor,
        "currency": listing.get("currency") or "USD",
        "category": listing.get("category_name"),
        "category_id": listing.get("category_id"),
        "condition_raw": listing.get("condition_display_name"),
        "condition_normalized": core.normalize_condition(str(listing.get("condition_display_name") or ""), None),
        "description_html": _description_html(listing.get("description")),
        "item_specifics": copy.deepcopy(listing.get("item_specifics") or {}),
        "ebay_item_id": item_id,
        "ebay_offer_listing": mirror,
        "ebay_sync_meta": {
            "trading_listing_digest": digest,
            "last_trading_pull_at": now,
            "imported_from": "trading_getsellerlist",
        },
        "source_payload": {
            "kind": "ebay_trading_listing",
            "imported_at": now,
            "item_id": item_id,
            "view_item_url": listing.get("view_item_url"),
            "image_urls": list(listing.get("image_urls") or []),
        },
    }
    return _clean_create_body(body)


def trading_mirror_patch(row: Mapping[str, Any], listing: Mapping[str, Any], *, now: str) -> Dict[str, Any]:
    """Metadata-only PATCH for a unit already linked to a Trading listing.

    This refreshes eBay's mirror/envelope data without overwriting ops-owned title,
    quantity, or price in the S-Mart DB; blank legacy status is filled as active.
    """
    digest = core.digest(listing)
    meta = core.as_obj(row.get("ebay_sync_meta"))
    existing_mirror = core.as_obj(row.get("ebay_offer_listing"))
    patch: Dict[str, Any] = {}
    if not (meta.get("trading_listing_digest") == digest and isinstance(existing_mirror.get("trading_listing"), Mapping)):
        patch = {
            "ebay_offer_listing": core.deep_merge(existing_mirror, {"trading_listing": copy.deepcopy(dict(listing))}),
            "ebay_sync_meta": core.deep_merge(meta, {
                "trading_listing_digest": digest,
                "last_trading_pull_at": now,
                "imported_from": "trading_getsellerlist",
            }),
        }
    if not str(row.get("status") or "").strip():
        patch["status"] = "active"
    return patch


def trading_drift(row: Mapping[str, Any], listing: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Ops-field differences for reporting only; never written by the trading import."""
    out: Dict[str, Dict[str, Any]] = {}

    def differ(field: str, current: Any, ebay_value: Any) -> None:
        if ebay_value in (None, "") or current in (None, ""):
            return
        if str(current) != str(ebay_value):
            out[field] = {"units": current, "ebay": ebay_value}

    differ("title", row.get("title"), listing.get("title"))
    if listing.get("price") is not None and row.get("list_price") not in (None, ""):
        try:
            differ("list_price", f"{float(row.get('list_price')):.2f}", f"{float(listing.get('price')):.2f}")
        except (TypeError, ValueError):
            pass
    if row.get("qty_on_hand") not in (None, ""):
        try:
            differ("qty_on_hand", int(float(row.get("qty_on_hand"))), int(listing.get("qty_available") or 0))
        except (TypeError, ValueError):
            pass
    return out


def _trading_import_pass(
    units: UnitsApi,
    all_rows: List[Dict[str, Any]],
    listings: List[Dict[str, Any]],
    *,
    apply: bool,
    limit: Optional[int],
    now: str,
) -> Dict[str, Any]:
    """Import/link active Trading listings that Sell Inventory cannot see.

    Creation adopts eBay's current title/price/qty once. Existing rows only receive
    envelope/bookkeeping refreshes; DB ops fields stay authoritative.
    """
    rep: Dict[str, Any] = {
        "active_listings": len(listings),
        "planned": 0,
        "created": 0,
        "linked": 0,
        "items": [],
        "outcomes": {},
    }

    def bump(key: str) -> None:
        rep["outcomes"][key] = rep["outcomes"].get(key, 0) + 1

    creates = 0
    for listing in listings:
        item_id = str(listing.get("item_id") or "").strip()
        if not item_id:
            continue
        row = _trading_row_for_listing(all_rows, listing)
        entry: Dict[str, Any] = {
            "ebay_item_id": item_id,
            "sku": listing.get("sku") or None,
            "title": listing.get("title"),
        }
        if row is not None:
            rep["linked"] += 1
            entry["id"] = row.get("id")
            entry["drift"] = trading_drift(row, listing)
            patch = trading_mirror_patch(row, listing, now=now)
            if not patch:
                entry["outcome"] = "unchanged"
                bump("unchanged")
            elif not apply:
                entry["outcome"] = "would_patch"
                entry["patch_fields"] = sorted(patch)
                bump("would_patch")
            else:
                status, payload = units.patch_unit(core.unit_path_key(row), patch)
                if 200 <= status < 300:
                    entry["outcome"] = "patched"
                    bump("patched")
                elif core.is_no_editable_fields("PATCH", status, payload):
                    entry["outcome"] = "unchanged"
                    bump("unchanged")
                else:
                    entry["outcome"] = "error"
                    entry["error"] = f"PATCH /units/{core.unit_path_key(row)} HTTP {status}: {str(payload)[:200]}"
                    bump("error")
            rep["items"].append(entry)
            continue

        rep["planned"] += 1
        if limit is not None and creates >= limit:
            entry["outcome"] = "skipped_limit"
            bump("skipped_limit")
            rep["items"].append(entry)
            continue
        creates += 1
        body = trading_unit_body(listing, now=now)
        entry["fields"] = sorted(body)
        entry["image_count"] = len(listing.get("image_urls") or [])
        if not apply:
            entry["outcome"] = "would_create"
            bump("would_create")
            rep["items"].append(entry)
            continue
        code, payload = units.create_unit(body)
        if 200 <= code < 300:
            entry["outcome"] = "created"
            rep["created"] += 1
            bump("created")
            all_rows.append(dict(body))
        else:
            entry["outcome"] = "error"
            entry["error"] = f"POST /units HTTP {code}: {str(payload)[:200]}"
            bump("error")
        rep["items"].append(entry)
    return rep


def infer_item_type(title: Any, category_id: Any = None, aspects: Optional[Mapping[str, Any]] = None) -> str:
    t = str(title or "").casefold()
    asp = {str(k).casefold() for k in (aspects or {})}
    if re.search(r"\blot\b", t):
        return "lot"
    if str(category_id or "") in ("177", "31530", "179", "171957") or {"processor", "screen size", "operating system"} & asp:
        return "machine"
    if re.search(r"laptop|notebook|desktop|macbook|thinkpad|optiplex|latitude|elitebook|probook|all-in-one", t):
        return "machine"
    return "component"


def _import_pass(
    units: UnitsApi,
    ebay: EbayReader,
    all_rows: List[Dict[str, Any]],
    seeded: Mapping[str, Tuple[Dict[str, Any], str]],
    matches: Mapping[str, Dict[str, Any]],
    catalog: List[Dict[str, Any]],
    offer_index: Callable[[], Dict[str, Tuple[str, str]]],
    *,
    apply: bool,
    limit: Optional[int],
    auto_match: bool,
    include_unpublished: bool,
    now: str,
    pause: float,
    sleep: Callable[[float], None],
    warnings: List[str],
) -> Dict[str, Any]:
    """Create one unit per eBay inventory item that no unit claims (eBay is the source of truth)."""
    rep: Dict[str, Any] = {"planned": 0, "created": 0, "items": [], "outcomes": {}}

    def bump(k: str) -> None:
        rep["outcomes"][k] = rep["outcomes"].get(k, 0) + 1

    if not auto_match or not catalog:
        rep["refused"] = "no eBay inventory items were read (auto-match off or catalog empty); nothing to import"
        warnings.append("import: " + rep["refused"])
        return rep
    claimed: set = set()
    offer_ids: set = set()
    listing_ids: set = set()
    for r in all_rows:
        row = seeded[unit_matcher.unit_key(r)][0]
        m = matches.get(unit_matcher.unit_key(r)) or {}
        sku = unit_matcher.row_ebay_sku(row) or str(m.get("ebay_sku") or "")
        if sku:
            claimed.add(unit_matcher.norm_key(sku))
        for c in (m.get("candidates") or []) if m.get("status") == "ambiguous" else []:
            claimed.add(unit_matcher.norm_key(c["sku"]))
        if row.get("ebay_offer_id"):
            offer_ids.add(str(row["ebay_offer_id"]))
        if row.get("ebay_item_id"):
            listing_ids.add(str(row["ebay_item_id"]))
    if offer_ids or listing_ids:
        for ident, (sku, _kind) in offer_index().items():
            if ident in offer_ids or ident in listing_ids:
                claimed.add(unit_matcher.norm_key(sku))
    free = [c for c in catalog if c.get("sku") and unit_matcher.norm_key(c["sku"]) not in claimed]
    if limit is not None:
        free = free[:limit]
    rep["planned"] = len(free)
    for c in free:
        sku = str(c["sku"])
        item: Dict[str, Any] = {"ebay_sku": sku, "title": c.get("title")}
        try:
            pulled = pull_from_ebay({"ebay_sku": sku}, ebay)
            offer = pulled["offer"] or {}
            ofr_status = str(offer.get("status") or "").upper()
            status = "listed" if ofr_status == "PUBLISHED" else ("held" if ofr_status == "ENDED" else "draft")
            item.update(status=status, ebay_item_id=core.dig(offer, ["listing", "listingId"]))
            if ofr_status != "PUBLISHED" and not include_unpublished:
                item["outcome"] = "skipped_unpublished"
                bump("skipped_unpublished")
                rep["items"].append(item)
                continue
            base: Dict[str, Any] = {
                "unit_id": sku,
                "source": "ebay",
                "source_item_id": sku,
                "config_key": f"imported|ebay|{sku}",
                "ebay_sku": sku,
                "status": status,
                "item_type": infer_item_type(
                    c.get("title"), offer.get("categoryId"), core.dig(pulled["item"] or {}, ["product", "aspects"])
                ),
            }
            patch, _drift = core.merge_ebay_pull(
                base, ebay_item=pulled["item"], ebay_offer=pulled["offer"], ebay_compat=pulled["compat"],
                now=now, adopt_ebay_ops=True,
            )
            body = {**base, **patch}
            item.update(
                title=body.get("title") or c.get("title"),
                status=status,
                item_type=base["item_type"],
                fields=sorted(body),
                ebay_item_id=core.dig(offer, ["listing", "listingId"]),
            )
            item["coverage_missing"] = [f for f, ok in core.coverage(body).items() if not ok]
            if pause:
                sleep(pause)
        except Exception as err:  # noqa: BLE001
            item.update(outcome="error", error=str(err)[:300])
            bump("error")
            rep["items"].append(item)
            continue
        if not apply:
            item["outcome"] = "would_create"
            bump("would_create")
            rep["items"].append(item)
            continue
        code, payload = units.create_unit(body)
        if not 200 <= code < 300:
            item.update(outcome="error", error=f"POST /units HTTP {code}: {str(payload)[:200]}")
            bump("error")
            rep["items"].append(item)
            continue
        created = payload.get("item") if isinstance(payload, dict) and isinstance(payload.get("item"), dict) else payload
        nid = str((created or {}).get("id") or "").strip() if isinstance(created, dict) else ""
        item.update(outcome="created", id=nid or None)
        rep["created"] += 1
        bump("created")
        if nid:
            stored = units.get_unit(nid) or {}
            fill, _ = core.merge_ebay_pull(
                stored, ebay_item=pulled["item"], ebay_offer=pulled["offer"], ebay_compat=pulled["compat"],
                now=now, adopt_ebay_ops=False,
            )
            fill.pop("status", None)
            if fill:
                code, payload = units.patch_unit(nid, fill)
                if not 200 <= code < 300:
                    item.update(outcome="error", error=f"PATCH /units/{nid} HTTP {code}: {str(payload)[:200]}")
                    rep["created"] -= 1
                    rep["outcomes"]["created"] -= 1
                    bump("error")
                else:
                    item["read_back_fill"] = sorted(fill)
        rep["items"].append(item)
    return rep


def _match_info(row: Mapping[str, Any], ident_source: str) -> Dict[str, Any]:
    sku = unit_matcher.row_ebay_sku(row)
    offer = str(row.get("ebay_offer_id") or "").strip()
    method = {"sku-map": "sku-map", "unit.sku": "unit-sku"}.get(ident_source) or "existing"
    return {"method": method, "confidence": 1.0, "ebay_sku": sku or (f"offer:{offer}" if offer else None)}


def run_sync(
    units: UnitsApi,
    ebay: EbayReader,
    *,
    apply: bool = False,
    unit_ids: Optional[List[str]] = None,
    limit: Optional[int] = None,
    only_incomplete: bool = False,
    adopt_ebay_ops: bool = False,
    identity_map: Optional[Mapping[str, str]] = None,
    sku_from_unit_sku: bool = False,
    auto_match: bool = False,
    title_threshold: float = unit_matcher.TITLE_THRESHOLD,
    catalog: Optional[List[Dict[str, Any]]] = None,
    prune_unmatched: bool = False,
    include_sold: bool = False,
    import_missing: bool = False,
    include_unpublished_imports: bool = False,
    import_trading: bool = False,
    sync_existing: bool = True,
    trading_listings: Optional[List[Dict[str, Any]]] = None,
    trading_token_fn: Optional[Callable[[], str]] = None,
    trading_lookback_days: int = 120,
    snapshot_dir: Optional[str] = None,
    pause: float = 0.0,
    now: Optional[str] = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """``unit_ids`` entries match ANY identifier of a unit (unit_id, sku, source_item_id, numeric id,
    ebay_sku, ebay_offer_id, ebay_item_id); unmatched entries are reported, never silently dropped.

    ``auto_match`` finds an eBay SKU for every unit that has none (see ``unit_matcher``): the match is
    computed over ALL units so an eBay SKU is never assigned to two of them, whatever ``--unit-id``/``--limit`` select.
    ``identity_map`` / ``sku_from_unit_sku`` stay as optional overrides and win over automatic matching.

    ``prune_unmatched``: units with no eBay match (after auto-matching) are deleted via the units API
    (snapshot written first; ``sold`` kept unless ``include_sold``). ``import_missing``: one new unit
    per eBay inventory item that no unit claims. ``limit`` caps each of sync / prune / import."""
    now = now or _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    wanted = [str(u).strip() for u in (unit_ids or []) if str(u).strip()]
    unmatched = set(wanted)
    used_map_keys: set = set()

    all_rows = list(units.iter_units())
    seeded: Dict[str, Tuple[Dict[str, Any], str]] = {}
    for r in all_rows:
        seeded[unit_matcher.unit_key(r)] = _with_identity(r, identity_map, sku_from_unit_sku)

    selected_rows: List[Dict[str, Any]] = []
    for r in all_rows:
        if wanted:
            hit = [k for k in wanted if core.unit_matches(r, k)]
            if not hit:
                continue
            unmatched.difference_update(hit)
        selected_rows.append(r)
        if limit is not None and len(selected_rows) >= limit:
            break

    matches: Dict[str, Dict[str, Any]] = {}
    catalog_size = None
    cat: List[Dict[str, Any]] = []
    index_cache: Dict[str, Dict[str, Tuple[str, str]]] = {}

    def offer_index() -> Dict[str, Tuple[str, str]]:
        if "v" not in index_cache:
            index_cache["v"] = build_offer_index(ebay, [c["sku"] for c in cat if c.get("sku")], pause=pause, sleep=sleep)
        return index_cache["v"]

    if auto_match:
        needs = [
            r for r in selected_rows
            if not unit_matcher.has_identity(seeded[unit_matcher.unit_key(r)][0])
        ]
        if needs or import_missing:
            cat = catalog if catalog is not None else fetch_catalog(ebay)
            catalog_size = len(cat)
            matches = unit_matcher.match_units(
                [seeded[unit_matcher.unit_key(r)][0] for r in all_rows],
                cat,
                offer_index_fn=offer_index,
                title_threshold=title_threshold,
            )

    results: List[Dict[str, Any]] = []
    before_cov: Dict[str, int] = {f: 0 for f in core.COVERAGE_FIELDS}
    after_cov: Dict[str, int] = {f: 0 for f in core.COVERAGE_FIELDS}
    counts: Dict[str, int] = {}
    method_counts: Dict[str, int] = {}
    total = 0
    for orig_row in (selected_rows if sync_existing else []):
        total += 1
        cov = core.coverage(orig_row)
        for f, ok in cov.items():
            before_cov[f] += int(ok)
        key = unit_matcher.unit_key(orig_row)
        row, ident_source = seeded[key]
        if ident_source == "sku-map":
            used_map_keys.update(a for a in core.unit_aliases(row) if identity_map and a in identity_map)
        match: Optional[Dict[str, Any]] = None
        m = matches.get(key)
        if unit_matcher.has_identity(row):
            match = _match_info(row, ident_source)
        elif m and m["status"] == "matched":
            row = dict(row, ebay_sku=m["ebay_sku"])
            ident_source = "auto:" + m["method"]
            match = {"method": m["method"], "confidence": m["confidence"], "ebay_sku": m["ebay_sku"], "ebay_title": m.get("ebay_title")}
        elif m and m["status"] == "ambiguous":
            res: Dict[str, Any] = {
                **core.unit_head(row),
                "outcome": "ambiguous",
                "reason": m.get("reason") or "multiple_candidates",
                "match": {"method": "ambiguous", "confidence": None, "ebay_sku": None},
                "candidates": m["candidates"],
                "patch_fields": [],
                "hint": "pick one candidate and add it to --sku-map as "
                + json.dumps(core.unit_ref(row) or str(row.get("id"))) + ": \"<ebay sku>\"",
            }
            for f, ok in cov.items():
                after_cov[f] += int(ok)
            results.append(res)
            counts["ambiguous"] = counts.get("ambiguous", 0) + 1
            method_counts["ambiguous"] = method_counts.get("ambiguous", 0) + 1
            continue
        if only_incomplete and all(cov.values()):
            res = {**core.unit_head(row), "outcome": "unchanged", "reason": "already_complete", "patch_fields": []}
            patched_row = row
        else:
            res = sync_unit(row, ebay, now=now, adopt_ebay_ops=adopt_ebay_ops)
            if ident_source:
                res["identity_source"] = ident_source
                if res.get("outcome") in ("would_patch", "unchanged"):
                    # persist the identity we used, so the next run needs no --sku-map
                    seed = {k: row[k] for k in ("ebay_sku", "ebay_offer_id") if row.get(k) and not orig_row.get(k)}
                    patch = {**seed, **(res.get("patch") or {})}
                    if patch != (res.get("patch") or {}):
                        res.update(outcome="would_patch", patch=patch, patch_fields=sorted(patch))
            patched_row = apply_patch_locally(row, res.get("patch") or {})
            if res.get("outcome") not in ("skipped",) and pause:
                sleep(pause)
        if match is None:
            match = {"method": None, "confidence": None, "ebay_sku": None}
            if m and m["status"] == "none":
                res.setdefault("reason", "no_match")
        res["match"] = match
        method_counts[match["method"] or "none"] = method_counts.get(match["method"] or "none", 0) + 1
        if apply and res.get("outcome") == "would_patch":
            key = core.unit_path_key(row)
            status, payload = units.patch_unit(key, res["patch"])
            if 200 <= status < 300:
                res["outcome"] = "patched"
            else:
                res["outcome"] = "error"
                res["error"] = f"PATCH /units/{key} HTTP {status}: {str(payload)[:200]}"
                patched_row = row
        for f, ok in core.coverage(patched_row).items():
            after_cov[f] += int(ok)
        if not res.get("patch_fields"):
            res.pop("patch", None)
        results.append(res)
        counts[res["outcome"]] = counts.get(res["outcome"], 0) + 1

    row_by_key = {unit_matcher.unit_key(r): r for r in selected_rows}
    warnings: List[str] = []
    prune_report: Optional[Dict[str, Any]] = None
    if prune_unmatched:
        prune_report = _prune_pass(
            units, results, row_by_key, apply=apply, include_sold=include_sold, limit=limit,
            catalog_ok=bool(auto_match and catalog_size), snapshot_dir=snapshot_dir, now=now, warnings=warnings,
        )
    import_report: Optional[Dict[str, Any]] = None
    if import_missing:
        import_report = _import_pass(
            units, ebay, all_rows, seeded, matches, cat, offer_index,
            apply=apply, limit=limit, auto_match=auto_match, include_unpublished=include_unpublished_imports,
            now=now, pause=pause, sleep=sleep, warnings=warnings,
        )
    trading_report: Optional[Dict[str, Any]] = None
    if import_trading:
        listings = trading_listings
        if listings is None:
            if trading_token_fn is None:
                raise RuntimeError("--import-trading needs a Trading API token")
            from .trading import fetch_seller_listings

            listings = fetch_seller_listings(
                token=trading_token_fn(),
                since_days=trading_lookback_days,
                active_only=True,
                pause=pause,
                sleep=sleep,
            )
        rows_for_trading = list(all_rows)
        if import_report:
            for item in import_report.get("items") or []:
                if item.get("outcome") not in ("would_create", "created"):
                    continue
                # Avoid double-importing a listing in the Trading pass when the Sell-inventory
                # pass just planned/created its unit in this same run.
                rows_for_trading.append({
                    "ebay_item_id": item.get("ebay_item_id"),
                    "ebay_sku": item.get("ebay_sku"),
                    "sku": item.get("ebay_sku"),
                    "source_item_id": item.get("ebay_sku"),
                    "unit_id": item.get("ebay_sku"),
                })
        trading_report = _trading_import_pass(
            units, rows_for_trading, list(listings), apply=apply, limit=limit, now=now
        )
    counts = {}
    for res in results:
        counts[res["outcome"]] = counts.get(res["outcome"], 0) + 1
    if import_report:
        for k, n in import_report["outcomes"].items():
            counts[f"import_{k}"] = n
    if trading_report:
        for k, n in trading_report["outcomes"].items():
            counts[f"trading_{k}"] = n

    if total == 0 and sync_existing:
        warnings.append(
            "units_seen=0: " + (
                f"no unit matched --unit-id {wanted} (matches unit_id, sku, source_item_id, numeric id, ebay_sku, ebay_offer_id, ebay_item_id)"
                if wanted else "GET /units returned no rows"
            )
        )
    if unmatched and total:
        warnings.append(f"--unit-id not matched: {sorted(unmatched)}")
    unused_map = sorted(set(identity_map or {}) - used_map_keys) if identity_map else []
    if unused_map:
        warnings.append(f"--sku-map keys matched no unit with a missing eBay identity: {unused_map}")
    if auto_match and catalog_size == 0:
        warnings.append("eBay inventory_item list is empty: nothing to match against (units listed via the legacy Trading API have no inventory item)")
    return {
        "mode": "apply" if apply else "dry-run",
        "generated_at": now,
        "units_seen": total,
        "sync_existing": sync_existing,
        "outcomes": counts,
        "match_methods": method_counts,
        "ebay_catalog_size": catalog_size,
        "prune": prune_report,
        "import": import_report,
        "trading_import": trading_report,
        "unit_id_unmatched": sorted(unmatched),
        "warnings": warnings,
        "coverage": {
            f: {"before": before_cov[f], "after_if_applied": after_cov[f], "of": total}
            for f in core.COVERAGE_FIELDS
        },
        "units": results,
    }


def format_summary(report: Mapping[str, Any]) -> str:
    """Plain-text summary (always printed): counts, warnings, one table row per unit."""
    lines = [
        f"[units_sync] mode={report.get('mode')} units_seen={report.get('units_seen')} "
        f"outcomes={json.dumps(report.get('outcomes') or {}, sort_keys=True)}"
    ]
    if report.get("match_methods"):
        lines.append(f"[units_sync] match methods={json.dumps(report['match_methods'], sort_keys=True)}")
    for w in report.get("warnings") or []:
        lines.append(f"[units_sync] WARNING {w}")
    units = report.get("units") or []
    if units:
        lines.append(f"  {'ID':<6} {'TITLE':<38} {'EBAY SKU':<30} {'METHOD':<10} {'CONF':<5} OUTCOME")
    for u in units:
        mt = u.get("match") or {}
        title = str(u.get("title") or "")[:38]
        sku = str(mt.get("ebay_sku") or "-")
        if len(sku) > 30:
            sku = sku[:29] + "~"
        conf = "-" if mt.get("confidence") is None else f"{float(mt['confidence']):.2f}"
        pf = u.get("patch_fields") or []
        detail = u.get("reason") or u.get("error") or (f"{len(pf)} fields" if pf else "")
        lines.append(
            f"  {str(u.get('id') if u.get('id') is not None else (u.get('ref') or '-')):<6} {title:<38} {sku:<30} "
            f"{str(mt.get('method') or '-'):<10} {conf:<5} {u.get('outcome')}" + (f" ({detail})" if detail else "")
        )
        for c in (u.get("candidates") or [])[:3]:
            lines.append(f"           candidate {c.get('score')} {c.get('sku')} | {str(c.get('title') or '')[:50]}")
    pr = report.get("prune")
    if pr:
        if pr.get("refused"):
            lines.append(f"[units_sync] PRUNE refused: {pr['refused']}")
        else:
            verb = "pruned" if report.get("mode") == "apply" else "would prune"
            lines.append(
                f"[units_sync] PRUNE {verb} {len(pr.get('targets') or [])} unit(s) with no eBay match "
                f"(delete mode={pr.get('mode')}; sold kept: {len(pr.get('kept_sold') or [])}); snapshot "
                f"{'written to' if pr.get('snapshot') else 'will be written to'} {pr.get('snapshot_path')}"
            )
            for x in pr.get("targets") or []:
                lines.append(f"  prune id={str(x.get('id')):<6} {str(x.get('status') or '-'):<10} {str(x.get('title') or '')[:60]}")
            for x in pr.get("kept_sold") or []:
                lines.append(f"  keep  id={str(x.get('id')):<6} sold       {str(x.get('title') or '')[:60]} (use --include-sold to prune)")
    im = report.get("import")
    if im:
        if im.get("refused"):
            lines.append(f"[units_sync] IMPORT refused: {im['refused']}")
        else:
            lines.append(f"[units_sync] IMPORT {im.get('planned')} eBay item(s) without a unit: {json.dumps(im.get('outcomes') or {}, sort_keys=True)}")
            for x in im.get("items") or []:
                miss = ",".join(x.get("coverage_missing") or [])
                lines.append(
                    f"  {str(x.get('outcome')):<12} {str(x.get('ebay_sku'))[:30]:<30} {str(x.get('status') or '-'):<7} "
                    f"{str(x.get('item_type') or '-'):<9} {str(x.get('title') or '')[:40]}"
                    + (f"  missing: {miss}" if miss else "") + (f"  ERROR {x['error']}" if x.get("error") else "")
                )
    tr = report.get("trading_import")
    if tr:
        lines.append(
            f"[units_sync] TRADING active={tr.get('active_listings')} linked={tr.get('linked')} "
            f"new={tr.get('planned')}: {json.dumps(tr.get('outcomes') or {}, sort_keys=True)}"
        )
        for x in tr.get("items") or []:
            drift = x.get("drift") or {}
            drift_text = f" drift:{','.join(sorted(drift))}" if drift else ""
            lines.append(
                f"  {str(x.get('outcome')):<12} {str(x.get('ebay_item_id'))[:16]:<16} "
                f"{str(x.get('sku') or '-'):<24.24} {str(x.get('title') or '')[:52]}"
                + drift_text + (f"  ERROR {x['error']}" if x.get("error") else "")
            )
    return "\n".join(lines)


def list_units_brief(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            **core.unit_head(r),
            "ebay_sku": r.get("ebay_sku"),
            "ebay_offer_id": r.get("ebay_offer_id"),
            "status": r.get("status"),
        }
        for r in rows
    ]


def _norm(s: Any) -> str:
    return " ".join(str(s or "").casefold().split())


def suggest_sku_map(units_brief: List[Dict[str, Any]], ebay_skus: List[Dict[str, Any]]) -> Dict[str, str]:
    """Exact-only matches: eBay SKU equals one of the unit's identifiers, or titles are equal."""
    by_sku = {_norm(e.get("sku")): e["sku"] for e in ebay_skus if e.get("sku")}
    by_title: Dict[str, List[str]] = {}
    for e in ebay_skus:
        if e.get("sku") and e.get("title"):
            by_title.setdefault(_norm(e["title"]), []).append(e["sku"])
    out: Dict[str, str] = {}
    for u in units_brief:
        if u.get("ebay_sku") or u.get("ebay_offer_id"):
            continue
        hit = next((by_sku[_norm(u[f])] for f in ("unit_id", "sku", "source_item_id") if u.get(f) and _norm(u[f]) in by_sku), None)
        if hit is None:
            cands = by_title.get(_norm(u.get("title")), [])
            hit = cands[0] if len(cands) == 1 else None
        if hit:
            out[u.get("ref") or str(u.get("id"))] = hit
    return out


def _load_env_file(path: str) -> None:
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, _, v = s.partition("=")
            k = k.strip()
            if k and k not in os.environ:
                os.environ[k] = v.strip().strip("'").strip('"')


def fetch_catalog(ebay: EbayReader, *, page: int = 100, max_items: int = 2000) -> List[Dict[str, Any]]:
    """Read-only: GET /sell/inventory/v1/inventory_item pages -> [{sku, title, brand, mpn, aspects, quantity}]."""
    out: List[Dict[str, Any]] = []
    offset = 0
    while offset < max_items:
        status, payload = ebay.get(f"/sell/inventory/v1/inventory_item?limit={page}&offset={offset}")
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"GET inventory_item list HTTP {status}")
        items = [i for i in (payload.get("inventoryItems") or []) if isinstance(i, dict)]
        for i in items:
            product = core.as_obj(i.get("product"))
            out.append({
                "sku": i.get("sku"),
                "title": product.get("title"),
                "brand": product.get("brand"),
                "mpn": product.get("mpn"),
                "aspects": core.as_obj(product.get("aspects")),
                "quantity": core.dig(i, ["availability", "shipToLocationAvailability", "quantity"]),
            })
        if len(items) < page:
            break
        offset += page
    return out


def list_ebay_skus(ebay: EbayReader, *, page: int = 100, max_items: int = 2000) -> List[Dict[str, Any]]:
    """Read-only: [{sku, title, quantity}] (see ``fetch_catalog`` for the full shape)."""
    return [
        {"sku": c["sku"], "title": c["title"], "quantity": c["quantity"]}
        for c in fetch_catalog(ebay, page=page, max_items=max_items)
    ]


def build_offer_index(
    ebay: EbayReader,
    skus: Iterable[str],
    *,
    pause: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> Dict[str, Tuple[str, str]]:
    """Read-only: {listingId | offerId: (sku, 'item_id' | 'offer_id')} via GET offer?sku= per SKU."""
    index: Dict[str, Tuple[str, str]] = {}
    for sku in skus:
        status, payload = ebay.get(f"/sell/inventory/v1/offer?sku={_sku_path(str(sku))}")
        if status == 200 and isinstance(payload, dict):
            for o in payload.get("offers") or []:
                if not isinstance(o, dict):
                    continue
                if o.get("offerId"):
                    index[str(o["offerId"])] = (str(sku), "offer_id")
                lid = core.dig(o, ["listing", "listingId"])
                if lid:
                    index[str(lid)] = (str(sku), "item_id")
        if pause:
            sleep(pause)
    return index


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python3 -m ebay.units_sync", description=__doc__.split("\n\n")[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="default: compute and print patches only")
    mode.add_argument("--apply", action="store_true", help="PATCH the computed fields to /v1/units/{id}")
    p.add_argument("--unit-id", action="append", default=[], help="limit to this unit; matches unit_id, sku, source_item_id, numeric id, ebay_sku, ebay_offer_id or ebay_item_id (repeatable)")
    p.add_argument("--limit", type=int, default=None, help="cap units synced, units pruned and eBay items imported (each) in this run")
    p.add_argument("--only-incomplete", action="store_true", help="skip units whose coverage fields are all filled")
    p.add_argument("--adopt-ebay-ops", action="store_true", help="let eBay overwrite title/qty/price when they differ (default: report drift)")
    p.add_argument("--list-skus", action="store_true", help="read-only: print eBay inventory SKUs and every unit (ref/id/unit_id/sku/source_item_id/title) to build --sku-map, then exit")
    p.add_argument("--sku-map", help='JSON file {"<unit_id | sku | source_item_id | id>": "<ebay sku>" | "offer:<offerId>"} for units that have no eBay identity yet')
    p.add_argument("--sku-from-unit-sku", action="store_true", help="treat a unit's own `sku` as its eBay SKU when ebay_sku is empty (read-only GET; 404 -> not_on_ebay)")
    p.add_argument("--no-auto-match", action="store_true", help="do not match units to eBay SKUs automatically (only existing identity, --sku-map, --sku-from-unit-sku)")
    p.add_argument("--match-threshold", type=float, default=unit_matcher.TITLE_THRESHOLD, help="minimum normalized-title similarity for the last-resort title match (default %(default)s)")
    p.add_argument("--prune-unmatched", action="store_true", help="DELETE (via the units API) every unit with no eBay match after auto-matching; writes a JSON snapshot first; ambiguous units and status=sold are kept")
    p.add_argument("--include-sold", action="store_true", help="with --prune-unmatched: also prune units whose status is sold")
    p.add_argument("--import-missing", action="store_true", help="create a unit for every published eBay inventory offer that no unit claims")
    p.add_argument("--import-unpublished", action="store_true", help="with --import-missing: also import unpublished/ended Sell inventory items")
    p.add_argument("--import-trading", action="store_true", help="create/link units for active listings visible through Trading GetSellerList but not Sell Inventory")
    p.add_argument("--only-trading-import", action="store_true", help="skip the existing-unit Sell envelope sync; implies --import-trading")
    p.add_argument("--trading-lookback-days", type=int, default=120, help="days of listing StartTime history to scan for Trading listings (default %(default)s; use a larger value for first backfill)")
    p.add_argument("--snapshot-dir", help="directory for the prune snapshot JSON (default: current directory)")
    p.add_argument("--pause", type=float, default=0.25, help="seconds between eBay pulls")
    p.add_argument("--report", help="write the JSON report here")
    p.add_argument("--env-file", help="KEY=VALUE file to load (values already in the environment win)")
    p.add_argument("--full", action="store_true", help="include full patch bodies in the printed report")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.env_file:
        _load_env_file(args.env_file)
    token = (os.environ.get("S_MART_API_TOKEN") or os.environ.get("S_MART_MCP_TOKEN") or "").strip()
    units = UnitsApi(os.environ.get("S_MART_API_BASE") or DEFAULT_UNITS_BASE, token) if token else None

    from .auth import EbayAuthError, get_user_access_token

    ebay = EbayReader(get_user_access_token)
    if args.list_skus:
        try:
            out: Dict[str, Any] = {"ebay_skus": list_ebay_skus(ebay)}
        except EbayAuthError as err:
            print(f"[units_sync] eBay auth error: {err}", file=sys.stderr)
            return 1
        except RuntimeError as err:
            print(f"[units_sync] eBay API error: {err}", file=sys.stderr)
            return 5
        if units is not None:
            brief = list_units_brief(units.iter_units())
            out["units"] = brief
            out["sku_map_suggested_exact_matches"] = suggest_sku_map(brief, out["ebay_skus"])
            out["sku_map_template"] = {
                (u["ref"] or str(u["id"])): "" for u in brief if not (u.get("ebay_sku") or u.get("ebay_offer_id"))
            }
            for u in brief:
                print(
                    f"  unit {str(u['ref'] or '-'):<28} id={str(u['id']):<6} unit_id={u['unit_id']} sku={u['sku']} "
                    f"source_item_id={u['source_item_id']} | {str(u['title'] or '')[:50]}",
                    file=sys.stderr,
                )
        else:
            out["warnings"] = ["S_MART_API_TOKEN unset: eBay SKUs only (no units list)"]
        for e in out["ebay_skus"]:
            print(f"  ebay {str(e['sku']):<50} qty={e.get('quantity')} | {str(e.get('title') or '')[:50]}", file=sys.stderr)
        print(json.dumps(out, indent=2, default=str))
        return 0
    if units is None:
        print("S_MART_API_TOKEN (or S_MART_MCP_TOKEN) is required", file=sys.stderr)
        return 2
    if args.prune_unmatched and args.no_auto_match:
        print("--prune-unmatched needs auto-matching (drop --no-auto-match)", file=sys.stderr)
        return 2
    identity_map = None
    if args.sku_map:
        with open(args.sku_map, encoding="utf-8") as fh:
            identity_map = {str(k): str(v) for k, v in json.load(fh).items() if str(v).strip()}
    try:
        report = run_sync(
            units,
            ebay,
            apply=args.apply,
            unit_ids=args.unit_id or None,
            limit=args.limit,
            only_incomplete=args.only_incomplete,
            adopt_ebay_ops=args.adopt_ebay_ops,
            identity_map=identity_map,
            sku_from_unit_sku=args.sku_from_unit_sku,
            auto_match=not args.no_auto_match,
            title_threshold=args.match_threshold,
            prune_unmatched=args.prune_unmatched,
            include_sold=args.include_sold,
            import_missing=args.import_missing,
            include_unpublished_imports=args.import_unpublished,
            import_trading=args.import_trading or args.only_trading_import,
            sync_existing=not args.only_trading_import,
            trading_token_fn=get_user_access_token,
            trading_lookback_days=args.trading_lookback_days,
            snapshot_dir=args.snapshot_dir,
            pause=args.pause,
        )
    except EbayAuthError as err:
        print(f"[units_sync] eBay auth error: {err}", file=sys.stderr)
        return 1
    except RuntimeError as err:
        print(f"[units_sync] units API error: {err}", file=sys.stderr)
        return 5
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(report, indent=2, default=str) + "\n")
    print(format_summary(report), file=sys.stderr)
    if not args.full:
        for u in report["units"]:
            u.pop("patch", None)
    print(json.dumps(report, indent=2, default=str))
    if report["units_seen"] == 0 and not report.get("trading_import"):
        return 4
    return 0 if not (report["outcomes"].get("error") or report["outcomes"].get("import_error") or report["outcomes"].get("trading_error")) else 3


if __name__ == "__main__":
    raise SystemExit(main())
