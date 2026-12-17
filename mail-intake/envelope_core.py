"""Units <-> eBay Sell Inventory envelope helpers (stdlib only, no network).

Contract: docs/contracts/units-full-schema-contract.md

* envelopes (``ebay_inventory_item``, ``ebay_offer``, ...) are JSON documents that
  mirror eBay payloads 1:1 and must keep unknown / future keys;
* promoted columns are projections of the envelopes (never a second SoR);
* ops columns (``title``, ``qty_on_hand``, ``list_price``, ``status``) belong to the
  S-Mart SoR: eBay values only fill blanks, conflicts are reported as drift.

This file is vendored byte-for-byte into ``mail-intake/envelope_core.py``
(``mail-intake/tests/test_envelope_core.py`` fails if the copies diverge).
The TypeScript port is ``discord-ops/gateway/envelope-core.ts``; both are run
against ``fixtures/envelope/*.json``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
import urllib.parse
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

ENVELOPE_COLUMNS = (
    "ebay_inventory_item",
    "ebay_offer",
    "ebay_offer_listing",
    "ebay_product_compatibility",
    "ebay_sync_meta",
)

PROMOTED_COLUMNS = (
    "title",
    "description_html",
    "item_specifics",
    "condition_id",
    "condition_normalized",
    "condition_description",
    "category_id",
    "secondary_category_id",
    "brand",
    "mpn",
    "upc",
    "epid",
    "fulfillment_policy_id",
    "payment_policy_id",
    "return_policy_id",
    "merchant_location_key",
    "marketplace_id",
    "package_weight_oz",
    "package_length_in",
    "package_width_in",
    "package_height_in",
    "ebay_inventory_item_group_key",
)

IDENTITY_COLUMNS = ("ebay_sku", "ebay_offer_id", "ebay_item_id")
OPS_COLUMNS = ("qty_on_hand", "list_price")

# The 9 promoted columns + 5 envelopes the live /v1/units rows were missing.
COVERAGE_FIELDS = (
    "qty_on_hand",
    "list_price",
    "ebay_sku",
    "ebay_offer_id",
    "ebay_item_id",
    "description_html",
    "item_specifics",
    "category_id",
) + ENVELOPE_COLUMNS

# Keys of GET offer that are read-only mirrors, not part of the writable offer.
OFFER_READ_ONLY_KEYS = ("offerId", "status", "listing")

# Envelope paths owned by ops columns (overlay map in the contract).
OPS_OVERLAY_PATHS = {
    "title": ("ebay_inventory_item", ("product", "title")),
    "qty_on_hand": ("ebay_inventory_item", ("availability", "shipToLocationAvailability", "quantity")),
    "list_price": ("ebay_offer", ("pricingSummary", "price", "value")),
}

_WEIGHT_TO_OZ = {"OUNCE": 1.0, "POUND": 16.0, "GRAM": 1 / 28.349523125, "KILOGRAM": 1000 / 28.349523125}
_LENGTH_TO_IN = {"INCH": 1.0, "FEET": 12.0, "CENTIMETER": 1 / 2.54, "MILLIMETER": 1 / 25.4, "METER": 100 / 2.54}


def is_blank(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, str):
        return v.strip() == ""
    if isinstance(v, (dict, list, tuple)):
        return len(v) == 0
    return False


def dig(obj: Any, path: Iterable[str]) -> Any:
    cur = obj
    for k in path:
        if not isinstance(cur, Mapping):
            return None
        cur = cur.get(k)
    return cur


def set_path(obj: Dict[str, Any], path: Tuple[str, ...], value: Any) -> None:
    cur = obj
    for k in path[:-1]:
        nxt = cur.get(k)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[k] = nxt
        cur = nxt
    cur[path[-1]] = value


def deep_merge(base: Any, overlay: Any, *, skip_none: bool = True) -> Any:
    """Object-merge ``overlay`` into ``base``; arrays and scalars are replaced.

    Unknown keys on either side survive. ``None`` in the overlay never wipes
    existing data unless ``skip_none=False``.
    """
    if isinstance(base, Mapping) and isinstance(overlay, Mapping):
        out = copy.deepcopy(dict(base))
        for k, v in overlay.items():
            if v is None and skip_none:
                continue
            if k in out:
                out[k] = deep_merge(out[k], v, skip_none=skip_none)
            else:
                out[k] = copy.deepcopy(v)
        return out
    return copy.deepcopy(overlay)


# A live unit may have unit_id / sku / ebay_* all NULL; only the numeric ``id`` is guaranteed.
# Identifier precedence for display and matching: unit_id, sku, source_item_id, id.
UNIT_IDENTIFIER_FIELDS = ("unit_id", "sku", "source_item_id", "id")
UNIT_MATCH_FIELDS = UNIT_IDENTIFIER_FIELDS + ("ebay_sku", "ebay_offer_id", "ebay_item_id")


def _ident(v: Any) -> str:
    if v is None or isinstance(v, (dict, list, bool)):
        return ""
    s = str(v).strip()
    return s


def unit_ref(row: Mapping[str, Any]) -> str:
    """Usable identifier: unit_id, else sku, else source_item_id, else numeric id ('' if none)."""
    for f in UNIT_IDENTIFIER_FIELDS:
        s = _ident(row.get(f))
        if s:
            return s
    return ""


def unit_ref_field(row: Mapping[str, Any]) -> str:
    """Which field :func:`unit_ref` used ('' if none)."""
    for f in UNIT_IDENTIFIER_FIELDS:
        if _ident(row.get(f)):
            return f
    return ""


def unit_aliases(row: Mapping[str, Any]) -> List[str]:
    """Every non-blank identifier a user may type for this unit (deduped, precedence order).

    Includes the unit_id tail of ``config_key`` ("<prefix>|<source>|<unit_id>") for rows whose unit_id is NULL."""
    out: List[str] = []
    for f in UNIT_MATCH_FIELDS:
        s = _ident(row.get(f))
        if s and s not in out:
            out.append(s)
    # intake mints config_key = "<prefix>|<source>|<unit_id>"; the tail is the unit_id the API may not have stored
    ck = _ident(row.get("config_key")).split("|")
    if len(ck) >= 3 and ck[-1].strip() and ck[-1].strip() not in out:
        out.append(ck[-1].strip())
    # intake also records the id it minted inside ebay_sync_meta.intake, which survives even if the API drops unit_id/config_key
    intake = as_obj(as_obj(row.get("ebay_sync_meta")).get("intake"))
    for k in ("unit_key", "minted_id"):
        s = _ident(intake.get(k))
        if s and s not in out:
            out.append(s)
    return out


def unit_matches(row: Mapping[str, Any], key: Any) -> bool:
    k = _ident(key)
    return bool(k) and k in unit_aliases(row)


def unit_path_key(row: Mapping[str, Any]) -> str:
    """Key for /v1/units/{key} writes: numeric id when present (always unique), else unit_id."""
    return _ident(row.get("id")) or _ident(row.get("unit_id"))


def with_unit_identity(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """POST body with ``unit_id``, ``sku`` and ``source_item_id`` all present (first non-blank of unit_id, sku,
    source_item_id fills the others), so every later lookup (GET filters, list scan) can find the row."""
    out = dict(payload)
    uid, sku, sid = _ident(out.get("unit_id")), _ident(out.get("sku")), _ident(out.get("source_item_id"))
    base = uid or sku or sid
    if not base:
        return out
    out["unit_id"] = uid or base
    out["sku"] = sku or out["unit_id"]
    out["source_item_id"] = sid or out["unit_id"]
    return out


def numeric_id_of(row: Any) -> str:
    """Numeric primary key of a unit row/response ('' when absent). Never a string unit_id."""
    if isinstance(row, Mapping):
        for k in ("id", "unitId", "inventory_unit_id"):
            s = _ident(row.get(k))
            if s.isdigit():
                return s
    return ""


def numeric_id_in(payload: Any) -> str:
    """Numeric id anywhere in a create/GET body (top level, data/unit/item/result wrappers, lists)."""
    if isinstance(payload, Mapping):
        nid = numeric_id_of(payload)
        if nid:
            return nid
        for wrap in ("data", "unit", "item", "result"):
            nested = payload.get(wrap)
            if isinstance(nested, (Mapping, list)):
                nid = numeric_id_in(nested)
                if nid:
                    return nid
    elif isinstance(payload, list):
        for el in payload:
            nid = numeric_id_in(el)
            if nid:
                return nid
    return ""


def unit_rows(data: Any) -> List[Dict[str, Any]]:
    """Rows of a list / detail response (list, {items|units|data|results: [...]|{...}}, {item}, or a bare row)."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, Mapping):
        return []
    for key in ("items", "units", "data", "results", "item"):
        val = data.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
        if isinstance(val, Mapping):
            return [dict(val)]
    if any(k in data for k in ("id", "unit_id", "source_item_id", "sku")):
        return [dict(data)]
    return []


def _row_key(row: Mapping[str, Any]) -> str:
    return numeric_id_of(row) or "|".join(unit_aliases(row)) or json.dumps(row, sort_keys=True, default=str)


class ResolveError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


# transport(method, path, body) -> (status, data); path is relative to the API base ("/units/24").
# It must return (not raise) for HTTP error statuses; it may raise for network failures.
UnitTransport = Callable[[str, str, Optional[Mapping[str, Any]]], Tuple[int, Any]]


class UnitResolver:
    """The ONE way to address ``/v1/units/{key}`` (Python twin of ``unit-resolver.ts``).

    Live rows have a numeric auto-increment ``id`` and often ``unit_id`` NULL; the item routes accept only the
    numeric id. Identifier precedence: unit_id -> sku -> source_item_id -> numeric id (aliases of one row). Lookup:
    direct GET, filtered list (source_item_id / unit_id / sku), then a paged full scan. Resolved keys are cached;
    a 404 on a write re-resolves once and retries every candidate key (numeric id first).
    """

    def __init__(self, transport: UnitTransport, *, page: int = 200, max_pages: int = 25, sleep: Callable[[float], None] = time.sleep,
                 log: Optional[Callable[[str], None]] = None, drop_first: Iterable[str] = ("ebay_sync_meta",),
                 fill_exclude: Iterable[str] = ("ebay_sync_meta",),
                 on_failure: Optional[Callable[[str, str, str, int, str], None]] = None):
        """``ebay_sync_meta`` is bookkeeping (the live API 4025s on it): dropped first and never filled by default.

        ``on_failure(kind, method, path, status, detail)`` is called for real failures only: ``5xx`` (not a recovered
        json_valid 4025), unrecoverable ``4025``, and ``network`` (transport raised). It must never raise into the caller.
        """
        self._t = self._watched(transport)
        self.drop_first = tuple(drop_first)
        self.fill_exclude = frozenset(fill_exclude)
        self.on_failure = on_failure
        self.log = log or (lambda _m: None)
        self.degraded: List[str] = []
        self.page = page
        self.max_pages = max_pages
        self._sleep = sleep
        self._cands: Dict[str, List[str]] = {}

    def _report(self, kind: str, method: str, path: str, status: int, detail: Any) -> None:
        if self.on_failure is None:
            return
        try:
            self.on_failure(kind, method, str(path).split("?")[0], status, str(detail)[:120])
        except Exception:  # noqa: BLE001 - alerting must never break a write
            pass

    def _watched(self, transport: UnitTransport) -> UnitTransport:
        def call(method: str, path: str, body: Any) -> Tuple[int, Any]:
            try:
                st, data = transport(method, path, body)
            except Exception as e:  # noqa: BLE001
                self._report("network", method, path, 0, f"{type(e).__name__}: {e}")
                raise
            if st >= 500 and not is_json_check_error(st, data):
                self._report("5xx", method, path, st, data)
            return st, data

        return call

    @staticmethod
    def candidates_of(row: Mapping[str, Any]) -> List[str]:
        out: List[str] = []
        for k in (numeric_id_of(row), _ident(row.get("unit_id")), _ident(row.get("sku")), _ident(row.get("source_item_id"))):
            if k and k not in out:
                out.append(k)
        return out

    def remember(self, row: Optional[Mapping[str, Any]], extra: Iterable[str] = ()) -> Optional[Mapping[str, Any]]:
        if not row:
            return row
        cands = self.candidates_of(row)
        if cands:
            for a in list(unit_aliases(row)) + [_ident(x) for x in extra if _ident(x)]:
                self._cands[a] = cands
        return row

    def forget(self, ref: Any) -> None:
        cands = self._cands.pop(_ident(ref), None)
        if cands:
            for a in [a for a, c in self._cands.items() if c == cands]:
                self._cands.pop(a, None)

    def adopt_created(self, payload: Mapping[str, Any], nid: str) -> None:
        """Seed the cache after a POST: every identifier in the body -> the numeric id first."""
        aliases = unit_aliases(payload)
        for a in aliases:
            self._cands[a] = [nid] + [x for x in aliases if x != nid][:3]

    def _get(self, path: str) -> Tuple[int, Any]:
        st, data = self._t("GET", path, None)
        if st >= 400 and st != 404:
            raise ResolveError(f"HTTP {st} GET {path}: {str(data)[:200]}", st)
        return st, data

    def lookup(self, ref: Any, hints: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
        ref = _ident(ref)
        if not ref:
            return None
        wants: List[str] = [ref] + [h for h in (_ident(x) for x in hints) if h and h != ref]

        def hit(row: Mapping[str, Any]) -> bool:
            have = unit_aliases(row)
            return any(w in have for w in wants)

        st, data = self._get(f"/units/{urllib.parse.quote(ref, safe='')}")
        if st == 200:
            rows = unit_rows(data)
            if rows and (numeric_id_of(rows[0]) or hit(rows[0])):
                self.remember(rows[0], extra=[ref])
                return rows[0]
        seen: set = set()
        for w in wants:
            for field in ("source_item_id", "unit_id", "sku"):
                q = urllib.parse.urlencode({field: w, "limit": 50, "offset": 0})
                if q in seen:
                    continue
                seen.add(q)
                st, data = self._get(f"/units?{q}")
                for row in unit_rows(data) if st == 200 else []:
                    if hit(row):
                        self.remember(row, extra=[ref])
                        return row
        offset = 0
        seen_rows: set = set()
        for _ in range(self.max_pages):
            st, data = self._get(f"/units?{urllib.parse.urlencode({'limit': self.page, 'offset': offset})}")
            rows = unit_rows(data) if st == 200 else []
            if not [r for r in rows if _row_key(r) not in seen_rows]:
                break
            seen_rows.update(_row_key(r) for r in rows)
            for row in rows:
                if hit(row):
                    self.remember(row, extra=[ref])
                    return row
            offset += len(rows)
            total = data.get("total") if isinstance(data, Mapping) else None
            if isinstance(total, int) and offset >= total:
                break
        return None

    def list_rows(self, query: Optional[Mapping[str, Any]] = None, *, limit: int = 200, max_pages: int = 10) -> List[Dict[str, Any]]:
        """Paged list (follows the server's real page size, which may be below ``limit``); remembers every row."""
        out: List[Dict[str, Any]] = []
        seen: set = set()
        offset = 0
        for _ in range(max_pages):
            st, data = self._get(f"/units?{urllib.parse.urlencode({**(query or {}), 'limit': limit, 'offset': offset})}")
            rows = unit_rows(data) if st == 200 else []
            fresh = [r for r in rows if _row_key(r) not in seen]
            if not fresh:
                break  # empty page, or a server that ignores offset and repeats itself
            seen.update(_row_key(r) for r in fresh)
            out.extend(fresh)
            offset += len(rows)
            total = data.get("total") if isinstance(data, Mapping) else None
            if isinstance(total, int) and offset >= total:
                break
        for r in out:
            self.remember(r)
        return out

    def key(self, ref: Any, hints: Iterable[str] = ()) -> str:
        """Best path key (numeric id when known); the given ref when unresolvable."""
        ref = _ident(ref)
        if ref.isdigit():
            return ref
        cands = self._cands.get(ref)
        if cands:
            return cands[0]
        row = self.lookup(ref, hints)
        cands = self.candidates_of(row) if row else []
        return cands[0] if cands else ref

    def send(self, method: str, key: str, body: Optional[Mapping[str, Any]] = None) -> Tuple[int, Any]:
        """One write to ``/units/{key}`` with the json_valid ladder.

        A 4025 on PATCH/PUT means the server rejected a JSON column (an omitted column bound as '', or a value it stores badly).
        Retry, in order: (no-<col>) the patch without ``drop_first`` columns (intake: ebay_sync_meta); (fill) the patch plus every
        JSON column of the stored row (minus ``fill_exclude``, then with them) as explicit valid JSON; (string) the same with the patch's own JSON
        columns sent as JSON *text*; (scalar+fill) the same without the patch's own JSON columns; (scalar) scalar columns only, so
        photos/status can still land. Rungs used are recorded in ``degraded`` and logged.
        """
        path = f"/units/{key}"
        st, data = self._t(method, path, body)
        if method not in ("PATCH", "PUT") or not body or not is_json_check_error(st, data):
            return st, data
        first = (st, data)
        gst, gdata = self._t("GET", path, None)
        rows = unit_rows(gdata) if gst == 200 else []
        fill_all = json_fill_from_row(rows[0]) if rows else {}
        fill = {k: v for k, v in fill_all.items() if k not in self.fill_exclude}
        is_json = lambda k: k in fill or k in JSON_COLUMNS  # noqa: E731
        scalar = {k: v for k, v in body.items() if not is_json(k)}
        mine = {k: v for k, v in body.items() if is_json(k)}
        as_text = {k: (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)) for k, v in mine.items()}
        rungs: List[Tuple[str, Dict[str, Any]]] = []  # RawBody: explicit '{}' fills must survive normalization
        dropped_first = [c for c in self.drop_first if c in body]
        if dropped_first:
            rungs.append((f"no-{'+'.join(dropped_first)}", RawBody({k: v for k, v in body.items() if k not in dropped_first})))
        if fill:
            rungs.append(("fill", RawBody({**fill, **body})))
        if fill_all and fill != fill_all:
            rungs.append(("fill+all", RawBody({**fill_all, **body})))
        if mine and any(not isinstance(v, str) for v in mine.values()):
            rungs.append(("string", RawBody({**{k: (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)) for k, v in fill.items()}, **scalar, **as_text})))
        if fill and scalar:
            rungs.append(("scalar+fill", RawBody({**fill, **scalar})))
        if scalar:
            rungs.append(("scalar", RawBody(scalar)))
        seen: List[Dict[str, Any]] = []
        for name, b in rungs:
            if not b or b in seen:
                continue
            seen.append(b)
            st, data = self._t(method, path, b)
            if not is_json_check_error(st, data):
                if st < 400:
                    dropped = sorted(k for k in body if k not in b)
                    note = f"{method} {path} json_valid 4025: landed via '{name}'" + (f" (dropped {','.join(dropped)})" if dropped else "")
                    self.degraded.append(note)
                    self.log(note)
                return st, data
        self.log(f"{method} {path} json_valid 4025 not recoverable: {str(first[1])[:160]}")
        self._report("4025", method, path, first[0], first[1])
        return first

    def request(self, method: str, ref: Any, body: Optional[Mapping[str, Any]] = None, hints: Iterable[str] = ()) -> Tuple[int, Any]:
        """``method /units/{key}`` with resolution, caching and one re-resolve on 404. A 400 ``no_editable_fields`` on a write is a no-op."""
        st, data = self._request(method, ref, body, hints)
        if is_no_editable_fields(method, st, data):
            return 200, {"ok": True, "noop": "no_editable_fields"}
        return st, data

    def _request(self, method: str, ref: Any, body: Optional[Mapping[str, Any]] = None, hints: Iterable[str] = ()) -> Tuple[int, Any]:
        ref = _ident(ref)
        if ref.isdigit():
            return self.send(method, ref, body)
        tried: set = set()
        last: Tuple[int, Any] = (404, {"error": "not_found"})
        for attempt in (0, 1):
            cands = self._cands.get(ref)
            if cands is None:
                row = self.lookup(ref, hints)
                cands = self.candidates_of(row) if row else []
                if not cands and attempt == 0:
                    cands = [ref]
            for k in cands:
                if k in tried:
                    continue
                tried.add(k)
                st, data = self.send(method, urllib.parse.quote(k, safe=""), body)
                if st != 404:
                    if st < 400 and (self._cands.get(ref) or [None])[0] != k:
                        self._cands[ref] = [k] + [c for c in cands if c != k]
                    return st, data
                last = (st, data)
            self.forget(ref)
        return last

    def resolve_created(self, payload: Mapping[str, Any], resp: Any, *, attempts: int = 3, delay: float = 0.4) -> str:
        """Numeric id of a just-POSTed unit: from the response, else by looking the body's identifiers up ('' if none)."""
        nid = numeric_id_in(resp)
        if nid:
            self.adopt_created(payload, nid)
            return nid
        ids = unit_aliases(payload)
        for i in range(max(1, attempts)):
            row = self.lookup(ids[0], hints=ids[1:]) if ids else None
            nid = numeric_id_of(row) if row else ""
            if nid:
                self.adopt_created(payload, nid)
                return nid
            if i + 1 < attempts:
                self._sleep(delay)
        return ""


def unit_head(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Identifier block printed per unit in reports."""
    return {
        "ref": unit_ref(row),
        "ref_field": unit_ref_field(row),
        "id": row.get("id"),
        "unit_id": row.get("unit_id"),
        "sku": row.get("sku"),
        "source_item_id": row.get("source_item_id"),
        "title": row.get("title"),
    }


# Live MariaDB columns with CHECK (JSON_VALID(col)): '' fails them, NULL / '{}' pass.
# The first two are NOT NULL (use '{}'), the rest are nullable.
JSON_COLUMNS = (
    "item_specifics",
    "source_payload",
    "ebay_inventory_item",
    "ebay_offer",
    "ebay_offer_listing",
    "ebay_product_compatibility",
    "ebay_sync_meta",
)
JSON_NOT_NULL_COLUMNS = ("ebay_inventory_item", "ebay_offer")
EMPTY_JSON_TEXT = "{}"


def _parse_json_text(s: str) -> Tuple[bool, Any]:
    """(valid, value) with MariaDB JSON_VALID strictness (no NaN / Infinity)."""

    def _bad(_c: str) -> Any:
        raise ValueError("non-standard JSON constant")

    try:
        return True, json.loads(s, parse_constant=_bad)
    except (ValueError, RecursionError):
        return False, None


class RawBody(dict):
    """A write body the json_valid ladder built on purpose (explicit '{}' fills); normalization leaves it alone."""


def normalize_json_columns(body: Mapping[str, Any], *, create: bool = False) -> Dict[str, Any]:
    """Copy of a POST/PATCH ``/v1/units`` body that can never violate ``JSON_VALID``.

    * dict / list -> kept as JSON containers (the HTTP layer encodes them);
    * valid JSON text -> containers are parsed, valid scalars pass through;
    * ``''`` / ``None`` / invalid text -> POST: ``'{}'`` for every JSON column;
      PATCH: the key is dropped (no-op, stored data is never wiped by a blank);
    * empty ``{}`` / ``[]`` -> POST: ``'{}'`` text (an empty container reads as "no value"
      to PHP and can be bound as ''); PATCH: dropped (deep-merge no-op);
    * POST also fills every JSON column the caller left out with ``'{}'`` so the server
      can never default an omitted column to ''.
    Non-JSON columns are untouched.
    """
    if isinstance(body, RawBody):
        return body
    out: Dict[str, Any] = dict(body)
    for col in JSON_COLUMNS:
        if col not in out:
            if create:
                out[col] = EMPTY_JSON_TEXT
            continue
        v = out[col]
        if isinstance(v, str):
            ok, parsed = _parse_json_text(v) if v.strip() else (False, None)
            if not ok or parsed is None:
                v = None
            elif isinstance(parsed, (dict, list)):
                v = parsed
            else:
                out[col] = v
                continue
        elif isinstance(v, tuple):
            v = list(v)
        elif isinstance(v, (bool, int, float)):
            if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
                v = None
            else:
                out[col] = json.dumps(v)
                continue
        elif v is not None and not isinstance(v, (dict, list, Mapping)):
            v = None
        if v is None or (isinstance(v, (dict, list, Mapping)) and not v):
            if create:
                out[col] = EMPTY_JSON_TEXT
            else:
                out.pop(col, None)
            continue
        out[col] = dict(v) if isinstance(v, Mapping) else v
    return out


def is_json_check_error(status: int, data: Any) -> bool:
    """HTTP error that is MariaDB's json_valid CHECK (SQLSTATE 4025), whatever the server truncated."""
    if status < 400:
        return False
    text = json.dumps(data, default=str) if not isinstance(data, str) else data
    low = text.lower()
    return "4025" in low or "json_valid" in low or "check constraint" in low or ("sqlstate[23000]" in low and "constraint" in low)


def is_no_editable_fields(method: str, status: int, data: Any) -> bool:
    """HTTP 400 ``no_editable_fields`` on PATCH/PUT: nothing in the body is writable, so there was nothing to do (not an error)."""
    if status != 400 or method.upper() not in ("PATCH", "PUT"):
        return False
    text = json.dumps(data, default=str) if not isinstance(data, str) else data
    return "no_editable_fields" in text.lower()


def json_column_names(row: Mapping[str, Any]) -> List[str]:
    """JSON columns of a row: the known ones plus anything named ``*_json`` the API returned."""
    names = list(JSON_COLUMNS)
    for k in row:
        if isinstance(k, str) and k.endswith("_json") and k not in names:
            names.append(k)
    return names


def json_column_state(value: Any, col: str) -> str:
    """'ok' | 'empty' ('' / invalid text) | 'null' (NULL on a NOT NULL column) | 'scalar' (valid JSON but not an object)."""
    if value is None:
        return "null" if col in JSON_NOT_NULL_COLUMNS else "ok"
    if isinstance(value, (dict, list)):
        return "ok"
    if isinstance(value, str):
        if not value.strip():
            return "empty"
        ok, parsed = _parse_json_text(value)
        if not ok:
            return "empty"
        return "ok" if isinstance(parsed, (dict, list)) else "scalar"
    return "scalar"


def unhealthy_json_columns(row: Mapping[str, Any]) -> List[str]:
    """Columns of a GET row whose stored value is not a valid JSON object/array (needs a heal PATCH)."""
    return [c for c in json_column_names(row) if c in row and json_column_state(row.get(c), c) != "ok"]


def json_fill_from_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Every JSON column of a stored row as an explicit valid value ('{}' for blank/NULL).

    Sent with a PATCH when the server binds omitted JSON columns as '' (SQLSTATE 4025 on a row that is itself fine).
    """
    out: Dict[str, Any] = {}
    for col in json_column_names(row):
        v = row.get(col)
        if isinstance(v, str) and v.strip():
            ok, parsed = _parse_json_text(v)
            v = parsed if ok and isinstance(parsed, (dict, list)) else None
        out[col] = v if isinstance(v, (dict, list)) and v else EMPTY_JSON_TEXT
    return out


def as_obj(v: Any) -> Dict[str, Any]:
    """Envelope columns can arrive as dict or JSON text; ``{}`` when neither."""
    if isinstance(v, Mapping):
        return copy.deepcopy(dict(v))
    if isinstance(v, str) and v.strip():
        try:
            parsed = json.loads(v)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def digest(*docs: Any) -> str:
    raw = json.dumps(list(docs), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def normalize_condition(raw: Optional[str] = None, condition_id: Optional[str] = None) -> str:
    """Storefront slug. Prefers the ops text (``condition_raw``), else the eBay enum."""
    text = (raw or "").strip().lower()
    if text:
        if "refurb" in text:
            return "refurbished"
        if "part" in text:
            return "for_parts"
        if text in ("new", "brand new"):
            return "new"
        return "used" if "new" not in text else "new_other"
    cid = (condition_id or "").strip().upper()
    if not cid:
        return ""
    if cid == "NEW":
        return "new"
    if "REFURBISHED" in cid:
        return "refurbished"
    if cid == "FOR_PARTS_OR_NOT_WORKING":
        return "for_parts"
    # NEW_OTHER / LIKE_NEW / NEW_WITH_DEFECTS are what the Windows sync sends for
    # used RAM/SSD (category forbids USED_*), and the storefront slug stays "used".
    return "used"


def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _price_str(v: Any) -> Optional[str]:
    n = _num(v)
    return None if n is None else f"{n:.2f}"


def package_columns(pkg: Any) -> Dict[str, float]:
    """``packageWeightAndSize`` -> package_*_oz / _in columns."""
    out: Dict[str, float] = {}
    if not isinstance(pkg, Mapping):
        return out
    w = pkg.get("weight")
    if isinstance(w, Mapping):
        val, f = _num(w.get("value")), _WEIGHT_TO_OZ.get(str(w.get("unit") or "").upper())
        if val is not None and f is not None and val > 0:
            out["package_weight_oz"] = round(val * f, 3)
    d = pkg.get("dimensions")
    if isinstance(d, Mapping):
        f = _LENGTH_TO_IN.get(str(d.get("unit") or "").upper())
        if f is not None:
            for src, col in (("length", "package_length_in"), ("width", "package_width_in"), ("height", "package_height_in")):
                val = _num(d.get(src))
                if val is not None and val > 0:
                    out[col] = round(val * f, 3)
    return out


def promote_from_envelopes(
    item: Mapping[str, Any],
    offer: Mapping[str, Any],
    listing: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Project envelopes onto promoted + identity + ops columns (blank values omitted)."""
    item = item or {}
    offer = offer or {}
    listing = listing or {}
    product = item.get("product") if isinstance(item.get("product"), Mapping) else {}
    policies = offer.get("listingPolicies") if isinstance(offer.get("listingPolicies"), Mapping) else {}
    ship = dig(item, ("availability", "shipToLocationAvailability")) or {}
    upcs = product.get("upc")
    groups = item.get("inventoryItemGroupKeys") or item.get("groupIds")

    cand: Dict[str, Any] = {
        "title": product.get("title"),
        "description_html": product.get("description") or offer.get("listingDescription"),
        "item_specifics": product.get("aspects"),
        "condition_id": item.get("condition"),
        "condition_description": item.get("conditionDescription"),
        "category_id": offer.get("categoryId"),
        "secondary_category_id": offer.get("secondaryCategoryId"),
        "brand": product.get("brand"),
        "mpn": product.get("mpn"),
        "upc": upcs[0] if isinstance(upcs, list) and upcs else (upcs if isinstance(upcs, str) else None),
        "epid": product.get("epid"),
        "fulfillment_policy_id": policies.get("fulfillmentPolicyId"),
        "payment_policy_id": policies.get("paymentPolicyId"),
        "return_policy_id": policies.get("returnPolicyId"),
        "merchant_location_key": offer.get("merchantLocationKey"),
        "marketplace_id": offer.get("marketplaceId"),
        "ebay_inventory_item_group_key": groups[0] if isinstance(groups, list) and groups else None,
        "qty_on_hand": ship.get("quantity") if ship.get("quantity") is not None else offer.get("availableQuantity"),
        "list_price": _price_str(dig(offer, ("pricingSummary", "price", "value"))),
        "ebay_sku": offer.get("sku") or item.get("sku"),
        "ebay_offer_id": offer.get("offerId") or listing.get("offerId"),
        "ebay_item_id": (listing.get("listing") or {}).get("listingId") if isinstance(listing.get("listing"), Mapping) else listing.get("listingId"),
    }
    cand.update(package_columns(item.get("packageWeightAndSize")))
    if cand.get("condition_id"):
        cand["condition_normalized"] = normalize_condition(None, str(cand["condition_id"]))
    qty = cand.get("qty_on_hand")
    if qty is not None:
        n = _num(qty)
        cand["qty_on_hand"] = int(n) if n is not None else None
    return {k: v for k, v in cand.items() if not is_blank(v)}


def overlay_ops(item: Dict[str, Any], offer: Dict[str, Any], row: Mapping[str, Any]) -> None:
    """Write non-blank ops columns (title/qty/price) onto the envelopes in place."""
    docs = {"ebay_inventory_item": item, "ebay_offer": offer}
    for col, (env_name, path) in OPS_OVERLAY_PATHS.items():
        val = row.get(col)
        if is_blank(val):
            continue
        if col == "qty_on_hand":
            n = _num(val)
            if n is None:
                continue
            val = int(n)
            set_path(offer, ("availableQuantity",), val)
        elif col == "list_price":
            val = _price_str(val)
            if val is None:
                continue
            cur = dig(offer, ("pricingSummary", "price", "currency")) or "USD"
            set_path(offer, ("pricingSummary", "price", "currency"), cur)
        set_path(docs[env_name], path, val)


def split_offer(offer_get: Mapping[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """GET offer body -> (writable ``ebay_offer``, read-only ``ebay_offer_listing``)."""
    writable = {k: copy.deepcopy(v) for k, v in offer_get.items() if k not in OFFER_READ_ONLY_KEYS}
    listing: Dict[str, Any] = {}
    for k in OFFER_READ_ONLY_KEYS:
        if k in offer_get and offer_get[k] is not None:
            listing[k] = copy.deepcopy(offer_get[k])
    return writable, listing


def coverage(row: Mapping[str, Any]) -> Dict[str, bool]:
    """Which of COVERAGE_FIELDS are filled on a /v1/units row."""
    out: Dict[str, bool] = {}
    for f in COVERAGE_FIELDS:
        v = row.get(f)
        if f in ("ebay_inventory_item", "ebay_offer"):
            out[f] = bool(as_obj(v))
        elif f in ENVELOPE_COLUMNS:
            out[f] = bool(as_obj(v)) if isinstance(v, (Mapping, str)) else False
        elif f == "item_specifics":
            out[f] = bool(as_obj(v))
        elif f == "qty_on_hand":
            out[f] = v is not None and not (isinstance(v, str) and v.strip() == "")
        else:
            out[f] = not is_blank(v)
    return out


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a.strip() == b.strip()
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None and not isinstance(a, (dict, list)) and not isinstance(b, (dict, list)):
        return abs(na - nb) < 1e-9
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def merge_ebay_pull(
    row: Mapping[str, Any],
    *,
    ebay_item: Optional[Mapping[str, Any]],
    ebay_offer: Optional[Mapping[str, Any]],
    ebay_compat: Optional[Mapping[str, Any]] = None,
    now: str = "",
    adopt_ebay_ops: bool = False,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Compute the PATCH body that backfills ``row`` from an eBay GET pull.

    * envelopes: stored envelope deep-merged with the eBay body (unknown keys kept);
    * ops columns (title/qty_on_hand/list_price): filled only when blank; a differing
      non-blank SoR value wins (re-overlaid on the envelope) and is reported as drift,
      unless ``adopt_ebay_ops``;
    * promoted/identity columns: filled when blank, kept when set (drift reported);
    * ``status`` is never touched; the result is empty when nothing changed (idempotent).
    """
    drift: List[Dict[str, Any]] = []
    item = as_obj(row.get("ebay_inventory_item"))
    offer = as_obj(row.get("ebay_offer"))
    listing_env = as_obj(row.get("ebay_offer_listing"))
    compat = as_obj(row.get("ebay_product_compatibility"))
    meta = as_obj(row.get("ebay_sync_meta"))

    if ebay_item:
        item = deep_merge(item, ebay_item)
    if ebay_offer:
        writable, ro = split_offer(ebay_offer)
        offer = deep_merge(offer, writable)
        listing_env = deep_merge(listing_env, ro)
    if ebay_compat:
        compat = deep_merge(compat, ebay_compat)

    if not adopt_ebay_ops:
        before = promote_from_envelopes(item, offer, listing_env)
        for col in OPS_COLUMNS + ("title",):
            sor, pulled = row.get(col), before.get(col)
            if not is_blank(sor) and pulled is not None and not _same(sor, pulled):
                drift.append({"field": col, "units": sor, "ebay": pulled})
        overlay_ops(item, offer if offer else {}, row)  # no eBay offer yet: never invent an offer envelope

    promoted = promote_from_envelopes(item, offer, listing_env)
    patch: Dict[str, Any] = {}
    for col in PROMOTED_COLUMNS + IDENTITY_COLUMNS + OPS_COLUMNS:
        if col not in promoted:
            continue
        cur, new = row.get(col), promoted[col]
        if col == "item_specifics":
            cur_obj = as_obj(cur)
            merged = deep_merge(cur_obj, new) if cur_obj else new
            if not _same(cur_obj, merged):
                patch[col] = merged
            continue
        if is_blank(cur):
            patch[col] = new
        elif not _same(cur, new) and col not in ("title", "qty_on_hand", "list_price"):
            if adopt_ebay_ops:
                patch[col] = new
            else:
                drift.append({"field": col, "units": cur, "ebay": new})
        elif adopt_ebay_ops and not _same(cur, new):
            patch[col] = new

    for col, doc in (
        ("ebay_inventory_item", item),
        ("ebay_offer", offer),
        ("ebay_offer_listing", listing_env),
        ("ebay_product_compatibility", compat),
    ):
        if doc and not _same(as_obj(row.get(col)), doc):
            patch[col] = doc

    pull_digest = digest(ebay_item, ebay_offer, ebay_compat)
    if meta.get("last_pull_digest") != pull_digest:
        stamp = {"last_pull_digest": pull_digest}
        if now:
            stamp["last_pull_at"] = now
        patch["ebay_sync_meta"] = deep_merge(meta, stamp)
    return patch, drift


CONDITION_ENUM = frozenset(
    {
        "NEW", "LIKE_NEW", "NEW_OTHER", "NEW_WITH_DEFECTS", "MANUFACTURER_REFURBISHED",
        "CERTIFIED_REFURBISHED", "EXCELLENT_REFURBISHED", "VERY_GOOD_REFURBISHED",
        "GOOD_REFURBISHED", "SELLER_REFURBISHED", "USED_EXCELLENT", "USED_VERY_GOOD",
        "USED_GOOD", "USED_ACCEPTABLE", "FOR_PARTS_OR_NOT_WORKING",
    }
)

_RESALE_DISCLAIMER_TEXT = (
    "Any manufacturer, brand, or model names mentioned in the title or description are used strictly for identification and compatibility reference. "
    "This item is an independent resale and is not affiliated with, endorsed by, sponsored by, or sold on behalf of any named manufacturer or brand owner, "
    "nor does it include manufacturer warranty or support unless explicitly stated."
)
_RESALE_DISCLAIMER_HTML = "<p><strong>Disclaimer:</strong> " + _RESALE_DISCLAIMER_TEXT + "</p>"
def sanitize_listing_title_text(value: Any) -> str:
    if __package__:
        from .listing_compliance import sanitize_listing_title
    else:
        from listing_compliance import sanitize_listing_title
    return sanitize_listing_title(value)


def ensure_resale_disclaimer_html(value: Any) -> str:
    if __package__:
        from .listing_compliance import ensure_resale_disclaimer
    else:
        from listing_compliance import ensure_resale_disclaimer
    return ensure_resale_disclaimer(value)


_WEIGHT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(oz|ounces?|lbs?|pounds?)\b", re.I)
_DIMS_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[x\u00d7]\s*(\d+(?:\.\d+)?)\s*[x\u00d7]\s*(\d+(?:\.\d+)?)\s*(in|inch(?:es)?|cm)?\b", re.I
)


def _tidy(n: float) -> Any:
    return int(n) if float(n).is_integer() else n


def parse_specifics(text: str) -> Optional[Dict[str, List[str]]]:
    """``Name: v1, v2`` lines -> aspects map; None when any non-empty line lacks ``:``."""
    out: Dict[str, List[str]] = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        if ":" not in line:
            return None
        name, _, vals = line.partition(":")
        name = name.strip()[:65]
        values = [v.strip()[:65] for v in vals.split(",") if v.strip()]
        if not name or not values:
            return None
        out[name] = values
    return out or None


def parse_package(text: str) -> Optional[Dict[str, Any]]:
    """``8 oz 6x3x1 in`` -> packageWeightAndSize fragment (OUNCE/POUND, INCH/CENTIMETER)."""
    pkg: Dict[str, Any] = {}
    m = _WEIGHT_RE.search(text or "")
    if m:
        unit = "POUND" if m.group(2).lower().startswith(("lb", "pound")) else "OUNCE"
        pkg["weight"] = {"value": _tidy(float(m.group(1))), "unit": unit}
    d = _DIMS_RE.search(text or "")
    if d:
        unit = "CENTIMETER" if (d.group(4) or "").lower() == "cm" else "INCH"
        pkg["dimensions"] = {
            "length": _tidy(float(d.group(1))),
            "width": _tidy(float(d.group(2))),
            "height": _tidy(float(d.group(3))),
            "unit": unit,
        }
    return pkg or None


def patch_body_for_field(field: str, value: str) -> Optional[Dict[str, Any]]:
    """PATCH /v1/units body for one edited field: promoted column(s) plus the
    matching envelope fragment (the API deep-merges, so siblings survive).
    ``None`` = invalid input."""
    v = (value or "").strip()
    if field == "title":
        v = sanitize_listing_title_text(v)
        return {"title": v, "ebay_inventory_item": {"product": {"title": v}}} if v else None
    if field == "price":
        s = _price_str(v)
        if s is None or not re.fullmatch(r"\d+(?:\.\d{1,2})?", v):
            return None
        return {"list_price": s, "ebay_offer": {"pricingSummary": {"price": {"value": s}}}}
    if field == "qty":
        if not re.fullmatch(r"\d+", v):
            return None
        n = int(v)
        return {
            "qty_on_hand": n,
            "ebay_inventory_item": {"availability": {"shipToLocationAvailability": {"quantity": n}}},
            "ebay_offer": {"availableQuantity": n},
        }
    if field == "status":
        return {"status": v} if len(v) <= 40 else None
    if field == "description":
        if not v:
            return None
        description = ensure_resale_disclaimer_html(value)
        return {
            "description_html": description,
            "ebay_inventory_item": {"product": {"description": description}},
            "ebay_offer": {"listingDescription": description},
        }
    if field == "condition":
        cid = v.upper()
        if cid not in CONDITION_ENUM:
            return None
        return {
            "condition_id": cid,
            "condition_normalized": normalize_condition(None, cid),
            "ebay_inventory_item": {"condition": cid},
        }
    if field == "category":
        if not re.fullmatch(r"\d{1,12}", v):
            return None
        return {"category_id": v, "ebay_offer": {"categoryId": v}}
    if field == "specifics":
        aspects = parse_specifics(value)
        if not aspects:
            return None
        return {"item_specifics": aspects, "ebay_inventory_item": {"product": {"aspects": aspects}}}
    if field == "package":
        pkg = parse_package(v)
        if not pkg:
            return None
        body: Dict[str, Any] = {"ebay_inventory_item": {"packageWeightAndSize": pkg}}
        body.update(package_columns(pkg))
        return body
    return None


def _first(*vals: Any) -> Any:
    for v in vals:
        if not is_blank(v):
            return v
    return None


# Listing fields eBay/the system truly needs (column OR envelope path). Item specifics,
# package data, and free-text condition notes improve quality but are not blanket requirements.
READY_FIELDS = (
    "title", "description_html", "condition_id", "category_id", "fulfillment_policy_id",
    "payment_policy_id", "return_policy_id", "merchant_location_key", "qty_on_hand",
    "list_price", "photos",
)


def unit_missing_for_ready(row: Mapping[str, Any]) -> List[str]:
    inv, offer = as_obj(row.get("ebay_inventory_item")), as_obj(row.get("ebay_offer"))
    media = row.get("media")
    photos = _first(media, dig(inv, ("product", "imageUrls")), row.get("photo_count") or None)
    checks = {
        "title": _first(row.get("title"), dig(inv, ("product", "title"))),
        "description_html": _first(row.get("description_html"), dig(inv, ("product", "description"))),
        "condition_id": _first(row.get("condition_id"), inv.get("condition")),
        "category_id": _first(row.get("category_id"), offer.get("categoryId")),
        "fulfillment_policy_id": _first(row.get("fulfillment_policy_id"), dig(offer, ("listingPolicies", "fulfillmentPolicyId"))),
        "payment_policy_id": _first(row.get("payment_policy_id"), dig(offer, ("listingPolicies", "paymentPolicyId"))),
        "return_policy_id": _first(row.get("return_policy_id"), dig(offer, ("listingPolicies", "returnPolicyId"))),
        "merchant_location_key": _first(row.get("merchant_location_key"), offer.get("merchantLocationKey")),
        "qty_on_hand": row.get("qty_on_hand"),
        "list_price": _first(row.get("list_price"), dig(offer, ("pricingSummary", "price", "value"))),
        "photos": photos,
    }
    return [k for k in READY_FIELDS if is_blank(checks[k])]


def reconcile_patch(
    row: Mapping[str, Any],
    desired: Mapping[str, Any],
    *,
    image_urls: Optional[List[str]] = None,
    max_images: int = 24,
) -> Dict[str, Any]:
    """Fill-only PATCH after POST /v1/units: whatever the API dropped or ignored.

    Columns are written only when blank on ``row``; envelopes are the stored
    document deep-merged *over* ``desired`` (stored wins, unknown keys kept);
    ``ebay_sync_meta`` keeps unknown keys and refreshes ``intake_missing``.
    """
    patch: Dict[str, Any] = {}
    for col, val in desired.items():
        if col in ENVELOPE_COLUMNS or is_blank(val):
            continue
        if col in ("unit_id", "source", "source_item_id", "config_key", "specs_json", "status", "item_type"):
            continue
        cur = row.get(col)
        if col == "item_specifics":
            if not as_obj(cur):
                patch[col] = val
        elif is_blank(cur):
            patch[col] = val

    for col in ("ebay_inventory_item", "ebay_offer"):
        want = as_obj(desired.get(col))
        have = as_obj(row.get(col))
        merged = deep_merge(want, have)
        if col == "ebay_inventory_item" and image_urls:
            existing = dig(merged, ("product", "imageUrls")) or []
            ordered = list(image_urls) + [u for u in existing if u not in image_urls]
            set_path(merged, ("product", "imageUrls"), ordered[:max_images])
        if merged and not _same(have, merged):
            patch[col] = merged

    after = dict(row)
    after.update(patch)
    meta_have = as_obj(row.get("ebay_sync_meta"))
    meta_want = as_obj(desired.get("ebay_sync_meta"))
    merged_meta = deep_merge(meta_have, meta_want) if meta_want else meta_have
    if meta_want or meta_have:
        merged_meta["intake_missing"] = unit_missing_for_ready(after)
        if not _same(meta_have, merged_meta):
            patch["ebay_sync_meta"] = merged_meta
    return patch
