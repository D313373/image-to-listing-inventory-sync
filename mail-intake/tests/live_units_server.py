"""In-memory fake of the LIVE /v1/units API quirks (shared by the mail-intake and ebay tests).

* numeric auto-increment ``id`` is the PK; the item routes (GET/PATCH/DELETE /units/{key}) accept ONLY the numeric id
  (anything else -> 404 {"error":"not_found"}, same for /units/{id}/media);
* ``unit_id`` is stored NULL (and, with ``drop_cols``, ``sku`` / ``config_key`` are dropped too);
* POST answers ``{"ok": true, "written": 1}`` (no id);
* list answers ``{"items": [...], "total": n}`` with the page size capped at ``page_cap`` and ``ignore_filters`` makes
  the filter query params no-ops (only ``source`` is honored);
* JSON columns keep the MariaDB CHECK json_valid semantics (omitted columns bind '' -> HTTP 500).
* more quirks: ``meta_4025`` (ANY PATCH body carrying ebay_sync_meta -> 4025, as seen live), ``json_objects_4025`` (JSON columns sent as
  objects are bound badly; JSON text is fine), ``hide_media_in_list`` (list rows carry no nested media).
* optional server quirks: ``patch_binds_omitted`` (a PATCH that leaves any JSON column out binds it as '' -> 4025),
  ``json_patch_breaks`` (any PATCH carrying a JSON column -> 4025), ``blank_on_create`` (columns stored as '' on POST, no
  CHECK on insert) and ``corrupt()`` (a stored ''; every UPDATE re-validates the whole row, as MariaDB does).
"""

from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from envelope_core import JSON_COLUMNS, JSON_NOT_NULL_COLUMNS, deep_merge  # noqa: E402


class HttpError(RuntimeError):
    pass


class LiveUnitsServer:
    def __init__(self, *, drop_cols: Tuple[str, ...] = ("unit_id",), page_cap: int = 200, ignore_filters: bool = False, first_id: int = 60,
                 patch_binds_omitted: bool = False, json_patch_breaks: bool = False, blank_on_create: Tuple[str, ...] = (),
                 meta_4025: bool = False, no_editable_fields: bool = False, json_objects_4025: bool = False, hide_media_in_list: bool = False):
        self.meta_4025 = meta_4025
        self.no_editable_fields = no_editable_fields
        self.json_objects_4025 = json_objects_4025
        self.hide_media_in_list = hide_media_in_list
        self.patch_binds_omitted = patch_binds_omitted
        self.json_patch_breaks = json_patch_breaks
        self.blank_on_create = blank_on_create
        self.rows: Dict[int, Dict[str, Any]] = {}
        self.next_id = first_id
        self.drop_cols = drop_cols
        self.page_cap = page_cap
        self.ignore_filters = ignore_filters
        self.log: List[Tuple[str, str]] = []
        self.patches: List[List[str]] = []
        self.blobs: Dict[str, bytes] = {}

    # -- storage --------------------------------------------------------------
    @staticmethod
    def _enc(v: Any) -> Any:
        return json.dumps(v) if isinstance(v, (dict, list)) else v

    @staticmethod
    def _check(col: str, text: Any) -> None:
        if text is None:
            if col in JSON_NOT_NULL_COLUMNS:
                raise HttpError("HTTP 500 SQLSTATE[23000]: not null")
            return
        try:
            json.loads(text)
        except (TypeError, ValueError):
            raise HttpError(f"HTTP 500 SQLSTATE[23000]: 4025 CONSTRAINT {col} failed") from None

    def _create(self, body: Dict[str, Any]) -> Dict[str, Any]:
        row: Dict[str, Any] = {"id": self.next_id, "unit_id": None, "sku": None, "media": []}
        self.next_id += 1
        for col in JSON_COLUMNS:
            text = self._enc(body[col]) if col in body else ""
            if col in self.blank_on_create:
                text = ""
            else:
                self._check(col, text)
            row[col] = text
        for k, v in body.items():
            if k in JSON_COLUMNS or k in self.drop_cols:
                continue
            row[k] = copy.deepcopy(v)
        for k in self.drop_cols:
            row[k] = None
        self.rows[row["id"]] = row
        return row

    def seed(self, **fields: Any) -> Dict[str, Any]:
        """A pre-existing row (other units already in the table)."""
        return self._create({**{c: "{}" for c in JSON_COLUMNS}, **fields})

    def corrupt(self, row_id: int, col: str) -> None:
        self.rows[row_id][col] = ""

    def view(self, row: Dict[str, Any]) -> Dict[str, Any]:
        out = copy.deepcopy(row)
        for col in JSON_COLUMNS:
            if isinstance(out.get(col), str) and out[col].strip():
                out[col] = json.loads(out[col])
        return out

    # -- routes ---------------------------------------------------------------
    def handle(self, method: str, url: str, body: Optional[Dict[str, Any]]) -> Tuple[int, Any]:
        u = urlparse(url)
        path = u.path.split("/v1", 1)[1]
        self.log.append((method, path + (("?" + u.query) if u.query else "")))
        if method == "POST" and path == "/units":
            self._create(body or {})
            return 201, {"ok": True, "written": 1}
        m = re.fullmatch(r"/units/([^/]+)(/media(?:/([^/]+))?)?", path)
        if m:
            key = unquote(m.group(1))
            row = self.rows.get(int(key)) if key.isdigit() else None
            if row is None:
                return 404, {"error": "not_found"}
            if m.group(2):
                return self._media(method, row, m.group(3), body)
            if method == "GET":
                return 200, self.view(row)
            if method == "PATCH":
                b = body or {}
                self.patches.append(sorted(b))
                if self.no_editable_fields:
                    return 400, {"error": "no_editable_fields"}
                if self.meta_4025 and "ebay_sync_meta" in b:
                    raise HttpError("HTTP 500 SQLSTATE[23000]: 4025 CONSTRAINT ebay_sync_meta failed")
                if self.json_objects_4025 and any(k in JSON_COLUMNS and isinstance(v, (dict, list)) for k, v in b.items()):
                    raise HttpError("HTTP 500 SQLSTATE[23000]: 4025 CONSTRAINT json_valid failed (object bound badly)")
                if self.json_patch_breaks and any(k in JSON_COLUMNS for k in b):
                    raise HttpError("HTTP 500 SQLSTATE[23000]: 4025 CONSTRAINT json_valid failed")
                if self.patch_binds_omitted and any(c not in b for c in JSON_COLUMNS):
                    raise HttpError("HTTP 500 SQLSTATE[23000]: 4025 CONSTRAINT json_valid failed (omitted column bound '')")
                stage = dict(row)
                for k, v in b.items():
                    if k in JSON_COLUMNS:
                        if isinstance(v, dict):
                            cur = json.loads(stage[k]) if str(stage.get(k) or "").strip() else {}
                            v = deep_merge(cur if isinstance(cur, dict) else {}, v)
                        stage[k] = self._enc(v)
                    elif k not in self.drop_cols:
                        stage[k] = copy.deepcopy(v)
                for col in JSON_COLUMNS:
                    self._check(col, stage.get(col))
                row.update(stage)
                return 200, {"ok": True}
            if method == "DELETE":
                del self.rows[row["id"]]
                return 200, {"ok": True}
            return 405, {}
        if method == "GET" and path == "/units":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            rows = sorted(self.rows.values(), key=lambda r: r["id"])
            if q.get("source"):
                rows = [r for r in rows if r.get("source") == q["source"]]
            if not self.ignore_filters:
                for f in ("source_item_id", "unit_id", "sku"):
                    if q.get(f):
                        rows = [r for r in rows if str(r.get(f) or "") == q[f]]
            lim = min(int(q.get("limit") or 50), self.page_cap)
            off = int(q.get("offset") or 0)
            items = [self.view(r) for r in rows[off : off + lim]]
            if self.hide_media_in_list:
                for it in items:
                    it.pop("media", None)
            return 200, {"items": items, "total": len(rows), "limit": lim, "offset": off}
        return 404, {"error": "not_found"}

    def _media(self, method: str, row: Dict[str, Any], media_id: Optional[str], body: Any) -> Tuple[int, Any]:
        if method == "DELETE":
            row["media"] = [m for m in row["media"] if str(m["id"]) != media_id]
            return 200, {"ok": True}
        return 405, {}

    # -- adapters ---------------------------------------------------------------
    def http(self, method, url, *, token="", body=None, timeout=60):
        """``mail_intake_poller.http_json`` shape: raises RuntimeError('HTTP n ...') on error statuses."""
        try:
            status, data = self.handle(method, url, json.loads(json.dumps(body)) if body is not None else None)
        except HttpError as e:
            raise RuntimeError(str(e)) from e
        if status >= 400:
            raise RuntimeError(f"HTTP {status} {method} {url}: {json.dumps(data)}")
        return status, data

    def transport(self, method, url, headers, body):
        """``ebay.units_sync`` transport shape: returns (status, data) for every status."""
        try:
            return self.handle(method, url, json.loads(body) if body else None)
        except HttpError as e:
            return 500, {"error": str(e)}

    def multipart(self, url, *, token, field_name, filename, content_type, file_bytes):
        m = re.search(r"/units/([^/]+)/media$", urlparse(url).path)
        row = self.rows.get(int(m.group(1))) if m and m.group(1).isdigit() else None
        if row is None:
            raise RuntimeError("HTTP 404 POST media: not_found")
        mid = len(row["media"]) + 500
        media_url = f"/uploads/inventory/{row['id']}/{mid}-{filename}"
        row["media"].append({"id": mid, "filename": filename, "url": media_url, "sort_order": len(row["media"]), "media_type": "image"})
        self.blobs[media_url] = file_bytes
        return 201, {"id": mid, "url": media_url}

    def fetch(self, url: str, headers: Dict[str, str]) -> bytes:
        return self.blobs[urlparse(url).path]

    def mutate_id(self, old_id: int) -> int:
        """Simulate the row being re-created with a new numeric id (a stale cached key then 404s)."""
        row = self.rows.pop(old_id)
        row["id"] = self.next_id
        self.next_id += 1
        self.rows[row["id"]] = row
        return row["id"]
