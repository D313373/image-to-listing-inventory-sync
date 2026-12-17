"""Offline fakes for discord-intake tests: units API, VL, images, spool files."""

from __future__ import annotations

import copy
import functools
import hashlib
import io
import random
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from envelope_core import deep_merge, unit_matches  # noqa: E402
from units_api import ApiError  # noqa: E402
from vl_crop import CropResult, DetectedComponent, VlDetectResult  # noqa: E402

ENV = {
    "EBAY_FULFILLMENT_POLICY_ID": "F1",
    "EBAY_PAYMENT_POLICY_ID": "P1",
    "EBAY_RETURN_POLICY_ID": "R1",
    "EBAY_MERCHANT_LOCATION_KEY": "LOC1",
    "INTAKE_BLUR_MIN": "40",
    # Most pipeline fixtures intentionally reuse the same tiny generated JPEG across
    # independent units; dedicated duplicate-guard tests turn this back on.
    "INTAKE_DUPLICATE_GUARD_ENABLED": "0",
}

FULL_VL = {
    "item_type": "ram",
    "title": "Crucial 16GB DDR4-3200 SODIMM CT16G4SFRA32A",
    "brand": "Crucial",
    "mpn": "CT16G4SFRA32A",
    "aspects": {"Type": ["DDR4 SDRAM"], "Capacity": ["16 GB"]},
    "condition_id": "NEW_OTHER",
    "condition_description": "Pulled from new system; tested.",
    "package": {
        "weight": {"value": 1, "unit": "OUNCE"},
        "dimensions": {"length": 6, "width": 3, "height": 1, "unit": "INCH"},
    },
}


@functools.lru_cache(maxsize=None)
def sharp_jpeg(seed: int = 1, size: int = 320) -> bytes:
    from PIL import Image

    rnd = random.Random(seed)
    im = Image.new("RGB", (size, size))
    px = im.load()
    for x in range(size):
        for y in range(size):
            px[x, y] = (rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def blurry_jpeg(size: int = 320) -> bytes:
    from PIL import Image

    im = Image.new("RGB", (size, size), (120, 120, 120))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class FakeUnitsApi:
    """In-memory /v1/units with the documented semantics (upsert POST, deep-merge PATCH)."""

    base = "https://api.test/v1"
    token = "t"

    def __init__(self, *, supports_media_delete: bool = True, reject_patch_keys: Tuple[str, ...] = (), null_unit_id: bool = False):
        # null_unit_id mimics live: unit_id is never stored, POST answers {"id": n}, and the
        # item routes (GET/PATCH /units/{key}) resolve only the numeric id.
        self.null_unit_id = null_unit_id
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.blobs: Dict[str, bytes] = {}
        self.calls: List[Tuple[str, str, Any]] = []
        self.supports_media_delete = supports_media_delete
        self.reject_patch_keys = reject_patch_keys
        self._next_id = 100
        self._next_media = 500
        self.media_deleted: List[Tuple[str, Any]] = []

    # --- transport-shaped helpers -------------------------------------------
    def _find(self, ref: str) -> Optional[Dict[str, Any]]:
        if self.null_unit_id:
            for r in self.rows.values():
                if str(r.get("id")) == str(ref):
                    return r
            return None
        if ref in self.rows:
            return self.rows[ref]
        for r in self.rows.values():
            if str(r.get("id")) == str(ref):
                return r
        return None

    def _alias_find(self, ref: str) -> Optional[Dict[str, Any]]:
        for r in self.rows.values():
            if str(r.get("id")) == str(ref) or unit_matches(r, ref):
                return r
        return None

    def get_unit(self, ref: str):
        self.calls.append(("GET", str(ref), None))
        r = self._find(ref)
        if r is None and self.null_unit_id:
            r = self._alias_find(ref)  # UnitsApi falls back to the list API + alias match
        return copy.deepcopy(r) if r else None

    def list_units(self, *, source: str = "", limit: int = 200, max_pages: int = 10):
        self.calls.append(("LIST", source, None))
        return [copy.deepcopy(r) for r in self.rows.values() if not source or r.get("source") == source]

    def post_unit(self, payload: Dict[str, Any]):
        self.calls.append(("POST", payload.get("unit_id", ""), copy.deepcopy(payload)))
        uid = payload["unit_id"]
        old = self.rows.get(uid)
        row = copy.deepcopy(old) if old else {"id": self._next_id, "media": [], "ebay_inventory_item": {}, "ebay_offer": {}}
        if not old:
            self._next_id += 1
        row = deep_merge(row, copy.deepcopy(payload))
        self.rows[uid] = row
        if self.null_unit_id:
            row["unit_id"] = None
            return {"id": str(row["id"])}
        return {"ok": True, "written": 1}

    def created_key(self, payload: Dict[str, Any], resp: Any) -> str:
        r = self._alias_find(payload["unit_id"])
        return str(r["id"]) if r else ""

    def patch_unit(self, ref: str, body: Dict[str, Any]):
        self.calls.append(("PATCH", str(ref), copy.deepcopy(body)))
        for k in self.reject_patch_keys:
            if k in body:
                raise ApiError(f"HTTP 400 PATCH /units/{ref}: unknown column {k}", 400)
        r = self._find(ref)
        if r is None:
            raise ApiError("HTTP 404", 404)
        for k, v in body.items():
            if k in ("ebay_inventory_item", "ebay_offer", "ebay_sync_meta", "specs_json") and isinstance(v, dict):
                r[k] = deep_merge(r.get(k) or {}, copy.deepcopy(v))
            elif k == "item_specifics" and isinstance(v, dict):
                r[k] = deep_merge(r.get(k) or {}, copy.deepcopy(v))
            else:
                r[k] = copy.deepcopy(v)
        return copy.deepcopy(r)

    def upload_media(self, numeric_id: str, *, filename: str, content_type: str, data: bytes):
        self.calls.append(("MEDIA", str(numeric_id), filename))
        r = self._find(str(numeric_id))
        if r is None:
            raise ApiError("HTTP 404", 404)
        sha = hashlib.sha256(data).hexdigest()[:16]
        mid = self._next_media
        self._next_media += 1
        url = f"/uploads/inventory/{numeric_id}/{sha}-{mid}.jpg"
        r["media"].append(
            {"id": mid, "filename": filename, "url": url, "sort_order": len(r["media"]), "media_type": "image"}
        )
        self.blobs[url] = data
        return {"status": 201, "url": url, "id": mid}

    def delete_media(self, numeric_id: str, media_id: Any) -> bool:
        self.calls.append(("DELETE_MEDIA", str(numeric_id), media_id))
        if not self.supports_media_delete:
            return False
        r = self._find(str(numeric_id))
        r["media"] = [m for m in r["media"] if str(m["id"]) != str(media_id)]
        self.media_deleted.append((str(numeric_id), media_id))
        return True

    def fetch_media(self, url: str) -> bytes:
        self.calls.append(("FETCH", url, None))
        return self.blobs[url]

    def absolute_url(self, url: str) -> str:
        return url if url.startswith("http") else f"https://api.test{url}"

    def numeric_id(self, row: Dict[str, Any], create_payload: Any = None) -> str:
        return str(row["id"])

    # --- assertions ---------------------------------------------------------
    def methods(self, method: str) -> List[Tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] == method]

    def reset_calls(self) -> None:
        self.calls.clear()


class FakeVl:
    def __init__(
        self,
        *,
        enabled: bool = True,
        describe: Optional[Dict[str, Any]] = None,
        detect: Optional[List[Tuple[VlDetectResult, List[CropResult]]]] = None,
    ):
        self._enabled = enabled
        self.describe_result = describe if describe is not None else dict(FULL_VL)
        self.detect_queue = list(detect or [])
        self.describe_calls: List[Dict[str, Any]] = []
        self.detect_calls = 0

    def enabled(self) -> bool:
        return self._enabled

    def status(self) -> Dict[str, Any]:
        return {"active": self._enabled}

    def detect_and_crop(self, raw: bytes, *, filename: str, content_type: str, source_attachment_id: str):
        self.detect_calls += 1
        if self.detect_queue:
            return self.detect_queue.pop(0)
        return (
            VlDetectResult(ok=True, components=[DetectedComponent("whole", 0, 0, 1, 1)], provider="fake", model="fake"),
            [],
        )

    def describe(self, raw: bytes, *, context_text: str, item_type: str, filename: str, content_type: str):
        self.describe_calls.append({"context_text": context_text, "item_type": item_type, "filename": filename})
        return copy.deepcopy(self.describe_result)


def two_crop_result(labels=("ddr4 stick", "ssd drive")) -> Tuple[VlDetectResult, List[CropResult]]:
    comps = [DetectedComponent(labels[0], 0, 0, 0.5, 1), DetectedComponent(labels[1], 0.5, 0, 1, 1)]
    crops = [
        CropResult("crop_01.jpg", "image/jpeg", sharp_jpeg(11), labels[0], (0, 0, 0.5, 1), "p1.jpg"),
        CropResult("crop_02.jpg", "image/jpeg", sharp_jpeg(12), labels[1], (0.5, 0, 1, 1), "p1.jpg"),
    ]
    return VlDetectResult(ok=True, components=comps, provider="fake", model="fake", notes=["cropped=2"]), crops


def make_upload(
    spool: Path,
    *,
    message_id: str = "9001",
    content: str = "",
    images: Optional[List[bytes]] = None,
    names: Optional[List[str]] = None,
) -> Dict[str, Any]:
    d = spool / message_id
    d.mkdir(parents=True, exist_ok=True)
    atts = []
    for i, data in enumerate(images or [], start=1):
        name = (names or [])[i - 1] if names and i - 1 < len(names) else f"p{i}.jpg"
        path = d / f"{i}-{name}"
        path.write_bytes(data)
        atts.append({"id": str(i), "filename": name, "content_type": "image/jpeg", "size": len(data), "path": str(path)})
    return {
        "message_id": message_id,
        "channel_id": "C1",
        "guild_id": "G1",
        "author": {"id": "U1", "username": "staff"},
        "content": content,
        "attachments": atts,
    }


def spool_files(spool: Path, name: str, images: List[bytes]) -> List[Dict[str, Any]]:
    d = spool / name
    d.mkdir(parents=True, exist_ok=True)
    out = []
    for i, data in enumerate(images, start=1):
        p = d / f"{i}.jpg"
        p.write_bytes(data)
        out.append({"filename": f"{i}.jpg", "content_type": "image/jpeg", "path": str(p)})
    return out
