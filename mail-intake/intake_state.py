"""Discord intake bookkeeping lives beside the units API, not in it.

The live units API 4025s (json_valid) whenever ``ebay_sync_meta`` is in a PATCH body, so the intake never writes that column
(or any other JSON column) as part of its state machine. Everything it used to keep in ``ebay_sync_meta`` (the ``intake`` state,
photo list, agent job ids, VL result, overrides...) is stored in a sidecar JSON file per unit under the intake state dir, keyed by
the unit's ``source_item_id`` (a scalar column the API stores and the resolver can search by).

``SidecarApi`` wraps a :class:`units_api.UnitsApi` (same methods) so the engine does not change:

* reads overlay the sidecar meta onto the row's ``ebay_sync_meta`` (units that only have server-side meta, e.g. ones created before
  this change, keep working: their meta is migrated into the sidecar on the first write);
* a PATCH is split: scalar columns go to the API (and must succeed), ``ebay_sync_meta`` goes to the sidecar, other JSON columns
  (listing envelopes) are written best-effort in a second PATCH whose failure is recorded in the sidecar and never fails the unit.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from envelope_core import JSON_COLUMNS, as_obj, deep_merge
from units_api import ApiError

META_KEY = "ebay_sync_meta"


def _safe(name: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", name)[:80].strip("._") or "unit"
    return f"{stem}-{hashlib.sha1(name.encode('utf-8')).hexdigest()[:8]}"


class MetaStore:
    """One JSON file per unit key, written atomically."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def path(self, key: str) -> Path:
        return self.root / f"{_safe(key)}.json"

    def read(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            try:
                doc = json.loads(self.path(key).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
        meta = doc.get("meta") if isinstance(doc, dict) else None
        return meta if isinstance(meta, dict) else None

    def write(self, key: str, meta: Mapping[str, Any]) -> None:
        with self._lock:
            fd, tmp = tempfile.mkstemp(dir=str(self.root), prefix=".tmp-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump({"key": key, "meta": meta}, fh, ensure_ascii=False, default=str)
                os.replace(tmp, self.path(key))
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    def keys(self) -> List[str]:
        out: List[str] = []
        for p in self.root.glob("*.json"):
            try:
                k = json.loads(p.read_text(encoding="utf-8")).get("key")
            except (OSError, ValueError):
                continue
            if isinstance(k, str):
                out.append(k)
        return out


def sidecar_key(row: Mapping[str, Any]) -> str:
    """Scalar identity of a Discord unit: its source_item_id (else unit_id / sku). '' for rows that are not ours."""
    if str(row.get("source") or "") != "discord":
        return ""
    for f in ("source_item_id", "unit_id", "sku"):
        v = str(row.get(f) or "").strip()
        if v:
            return v
    return ""


class SidecarApi:
    def __init__(self, inner: Any, store: MetaStore, *, log: Optional[Callable[[str], None]] = None):
        self._inner = inner
        self.store = store
        self.log = log or (lambda m: print(f"[intake-state] {m}", file=sys.stderr, flush=True))
        self._keys: Dict[str, str] = {}
        self._guard = threading.RLock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    # -- overlay -------------------------------------------------------------
    def _remember(self, row: Mapping[str, Any], skey: str) -> None:
        refs = {str(row.get(f) or "").strip() for f in ("id", "unit_id", "sku", "source_item_id")}
        with self._guard:
            for r in refs:
                if r:
                    self._keys[r] = skey

    def overlay(self, row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not row:
            return row
        skey = sidecar_key(row)
        if not skey:
            return row
        self._remember(row, skey)
        side = self.store.read(skey)
        if side is None:
            return row
        server = as_obj(row.get(META_KEY))
        merged = deep_merge({k: v for k, v in server.items() if k != "intake"}, {k: v for k, v in side.items() if k != "intake"})
        merged["intake"] = copy.deepcopy(side.get("intake") if isinstance(side.get("intake"), dict) else server.get("intake") or {})
        out = dict(row)
        out[META_KEY] = merged
        return out

    def get_unit(self, ref: str) -> Optional[Dict[str, Any]]:
        return self.overlay(self._inner.get_unit(ref))

    def list_units(self, **kw: Any) -> List[Dict[str, Any]]:
        return [self.overlay(r) or r for r in self._inner.list_units(**kw)]

    # -- writes --------------------------------------------------------------
    def post_unit(self, payload: Dict[str, Any]) -> Any:
        body = dict(payload)
        meta = body.pop(META_KEY, None)
        resp = self._inner.post_unit(body)
        skey = str(body.get("source_item_id") or body.get("unit_id") or "").strip()
        if skey and str(body.get("source") or "") == "discord":
            if isinstance(meta, dict):
                self.store.write(skey, meta)
            for r in (body.get("unit_id"), body.get("sku"), body.get("source_item_id")):
                if r:
                    with self._guard:
                        self._keys[str(r)] = skey
        return resp

    def _skey_for(self, ref: str) -> str:
        with self._guard:
            hit = self._keys.get(str(ref).strip())
        if hit:
            return hit
        row = self._inner.get_unit(str(ref).strip())
        if not row:
            return ""
        skey = sidecar_key(row)
        if skey:
            self._remember(row, skey)
        return skey

    def patch_unit(self, ref: str, body: Dict[str, Any]) -> Any:
        meta_patch = body.get(META_KEY)
        rich = {k: v for k, v in body.items() if k in JSON_COLUMNS and k != META_KEY}
        if META_KEY not in body and not rich:
            return self._inner.patch_unit(ref, body)
        skey = self._skey_for(ref)
        if not skey:
            return self._inner.patch_unit(ref, body)
        scalars = {k: v for k, v in body.items() if k not in JSON_COLUMNS}
        result: Any = None
        if scalars:
            result = self._inner.patch_unit(ref, scalars)
        note: Optional[str] = None
        if rich:
            try:
                result = self._inner.patch_unit(ref, rich)
            except ApiError as e:
                note = f"{','.join(sorted(rich))}: {str(e)[:160]}"
                self.log(f"unit {skey}: best-effort JSON write failed ({note}); the unit keeps its scalar fields")
        if isinstance(meta_patch, Mapping) or note is not None:
            if isinstance(meta_patch, Mapping):
                nxt = copy.deepcopy(dict(meta_patch))  # the engine always sends the whole meta
            else:
                cur = self.store.read(skey)
                if cur is None:
                    row = self._inner.get_unit(str(ref).strip())
                    cur = as_obj(row.get(META_KEY)) if row else {}
                nxt = copy.deepcopy(cur)
            intake = dict(nxt.get("intake") or {})
            if note is not None:
                intake["envelope_error"] = note
            elif rich:
                intake.pop("envelope_error", None)
            nxt["intake"] = intake
            self.store.write(skey, nxt)
        return result
