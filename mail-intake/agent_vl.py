"""``MAIL_INTAKE_VL_PROVIDER=cursor_agent``: vision/crop/field prep by a Cursor Cloud Agent.

Used by both mail intake and Discord ``#intake`` (and enrichment). Agent runs take minutes, so nothing blocks:

1. A caller *enqueues* one analysis job per photo block (``AgentQueue``, durable JSON files in a spool dir).
2. ``AgentRunner`` drains the queue (small concurrency cap, Discord before mail): one cloud agent per job,
   launched with a client-supplied ``agentId`` (a retried launch never creates a second agent), polled until the run
   ends, the final reply validated against a strict schema, retried with exponential backoff, and failed visibly.
3. The pipelines are re-entrant: ``AgentVl`` (the ``vl.detect_and_crop`` / ``vl.describe`` adapter) only *reads* finished
   results from the queue, so the existing synchronous code runs unchanged once a result exists.

Cloud Agents API (https://cursor.com/docs/cloud-agent/api/endpoints, v1): ``POST /v1/agents`` with ``prompt.text`` +
``prompt.images[{data,mimeType}]`` (max 5, 15 MB each); omitting ``repos``/``env`` starts a no-repo agent; the run is
read with ``GET /v1/agents/{id}/runs/{runId}`` (``status`` CREATING/RUNNING/WAITING_FOR_BACKGROUND_WORK, then
FINISHED/ERROR/CANCELLED/EXPIRED; ``result`` = final reply text). Auth: ``CURSOR_API_KEY`` from the VPS ``.env``
(HTTP Basic, empty password). The key is never logged, printed or stored in a job file.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from vl_crop import DetectedComponent, VlDetectResult, crop_components

try:  # Pillow is only needed to downscale before upload and to crop.
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

SCHEMA_VERSION = 1
PROVIDER = "cursor_agent"
DEVIN_PROVIDER = "devin_agent"
CODEX_PROVIDER = "codex_cli"
AGENT_PROVIDERS = (PROVIDER, DEVIN_PROVIDER, CODEX_PROVIDER)
DEFAULT_API_BASE = "https://api.cursor.com"
DEFAULT_DEVIN_API_BASE = "https://api.devin.ai"
MAX_IMAGES = 5
MAX_IMAGE_SIDE = 1600

ITEM_TYPES = ("laptop", "desktop", "ram", "ssd", "cpu", "gpu", "wifi", "charger", "other")
CONDITIONS = (
    "NEW",
    "NEW_OTHER",
    "USED_EXCELLENT",
    "USED_GOOD",
    "USED_ACCEPTABLE",
    "SELLER_REFURBISHED",
    "FOR_PARTS_OR_NOT_WORKING",
)
PHOTO_QUALITY = ("ok", "blurry", "dark", "no_item", "other")
WEIGHT_UNITS = ("OUNCE", "POUND", "GRAM", "KILOGRAM")
LENGTH_UNITS = ("INCH", "FEET", "CENTIMETER", "MILLIMETER", "METER")

QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
PRIORITY_DISCORD, PRIORITY_MAIL = 0, 1


def env(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    return v.strip() if v is not None and v.strip() else default


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(env(name, str(default)))))
    except ValueError:
        return default


def sha_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---- schema ---------------------------------------------------------------------------


class SchemaError(ValueError):
    def __init__(self, problems: Sequence[str]):
        self.problems = list(problems)[:12]
        super().__init__("; ".join(self.problems))


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _opt_str(v: Any, limit: int, path: str, problems: List[str]) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str):
        problems.append(f"{path}: expected string or null")
        return None
    s = " ".join(v.split())
    if path.endswith(".title"):
        # Preserve identifiers for staff review instead of cutting at eBay's title limit.
        if len(s) > 500:
            problems.append(f"{path}: title exceeds inventory storage limit; staff review required")
            return None
        return s or None
    return s[:limit] or None


def _package(v: Any, path: str, problems: List[str]) -> Optional[Dict[str, Any]]:
    if v is None:
        return None
    if not isinstance(v, dict):
        problems.append(f"{path}: expected object or null")
        return None
    out: Dict[str, Any] = {}
    w = v.get("weight")
    if w is not None:
        if isinstance(w, dict) and _is_num(w.get("value")) and float(w["value"]) > 0 and w.get("unit") in WEIGHT_UNITS:
            out["weight"] = {"value": float(w["value"]), "unit": w["unit"]}
        else:
            problems.append(f"{path}.weight: need {{value>0, unit in {'/'.join(WEIGHT_UNITS)}}} or null")
    d = v.get("dimensions")
    if d is not None:
        if (
            isinstance(d, dict)
            and all(_is_num(d.get(k)) and float(d[k]) > 0 for k in ("length", "width", "height"))
            and d.get("unit") in LENGTH_UNITS
        ):
            out["dimensions"] = {
                "length": float(d["length"]),
                "width": float(d["width"]),
                "height": float(d["height"]),
                "unit": d["unit"],
            }
        else:
            problems.append(f"{path}.dimensions: need positive length/width/height and unit in {'/'.join(LENGTH_UNITS)} or null")
    return out or None


def _box(v: Any, path: str, problems: List[str]) -> Optional[List[float]]:
    if v is None:
        return None
    ok = isinstance(v, list) and len(v) == 4 and all(_is_num(x) for x in v)
    if not ok:
        problems.append(f"{path}: expected [x0,y0,x1,y1] numbers or null")
        return None
    x0, y0, x1, y1 = (float(x) for x in v)
    if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
        problems.append(f"{path}: need 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1 (normalized, origin top-left)")
        return None
    return [x0, y0, x1, y1]


def validate_result(obj: Any, *, n_photos: int, is_lot: bool = False) -> Dict[str, Any]:
    """Strict check of the agent's JSON; returns the normalized analysis or raises ``SchemaError``.

    Unknown keys are dropped (not trusted); wrong types / enums / ranges are errors, never coerced.
    """
    problems: List[str] = []
    if not isinstance(obj, dict):
        raise SchemaError(["top level must be a JSON object"])
    if obj.get("version") != SCHEMA_VERSION:
        problems.append(f"version must be {SCHEMA_VERSION}")

    photos_out: List[Dict[str, Any]] = []
    raw_photos = obj.get("photos")
    if not isinstance(raw_photos, list) or not raw_photos:
        problems.append("photos: non-empty array required (one entry per photo)")
    else:
        seen = set()
        for i, p in enumerate(raw_photos):
            if not isinstance(p, dict):
                problems.append(f"photos[{i}]: expected object")
                continue
            n = p.get("n")
            q = p.get("quality")
            if not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= max(n_photos, 1):
                problems.append(f"photos[{i}].n: integer 1..{n_photos}")
                continue
            if q not in PHOTO_QUALITY:
                problems.append(f"photos[{i}].quality: one of {'/'.join(PHOTO_QUALITY)}")
                continue
            seen.add(n)
            photos_out.append({"n": n, "quality": q, "note": _opt_str(p.get("note"), 200, f"photos[{i}].note", problems)})
        missing = [n for n in range(1, n_photos + 1) if n not in seen]
        if raw_photos and missing:
            problems.append(f"photos: missing entries for photo(s) {missing}")

    items_out: List[Dict[str, Any]] = []
    raw_items = obj.get("items")
    if not isinstance(raw_items, list):
        problems.append("items: array required (empty only when no sellable item is visible)")
        raw_items = []
    if not raw_items and not any(p["quality"] in ("no_item", "blurry", "dark") for p in photos_out):
        problems.append("items: empty, so at least one photo must be flagged no_item / blurry / dark")
    for i, it in enumerate(raw_items):
        path = f"items[{i}]"
        if not isinstance(it, dict):
            problems.append(f"{path}: expected object")
            continue
        itype = it.get("item_type")
        if itype not in ITEM_TYPES:
            problems.append(f"{path}.item_type: one of {'/'.join(ITEM_TYPES)}")
        nums = it.get("photo_numbers")
        if not (isinstance(nums, list) and nums and all(isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= n_photos for n in nums)):
            problems.append(f"{path}.photo_numbers: non-empty list of integers 1..{n_photos}")
            nums = []
        lot_flag = it.get("is_lot")
        if not isinstance(lot_flag, bool):
            problems.append(f"{path}.is_lot: boolean")
        title = _opt_str(it.get("title"), 80, f"{path}.title", problems)
        if title is None:
            problems.append(f"{path}.title: required product name (estimate from the photo; never null)")
        cond = it.get("condition_id")
        if cond is None:
            problems.append(f"{path}.condition_id: required eBay condition estimated from the photo (never null)")
        elif cond not in CONDITIONS:
            problems.append(f"{path}.condition_id: one of {'/'.join(CONDITIONS)} (never null)")
            cond = None
        condition_description = _opt_str(it.get("condition_description"), 1000, f"{path}.condition_description", problems)
        if condition_description is None:
            problems.append(f"{path}.condition_description: required (visible wear/defects and what could not be verified; never null)")
        aspects: Dict[str, List[str]] = {}
        raw_aspects = it.get("aspects")
        if raw_aspects is not None:
            if not isinstance(raw_aspects, dict):
                problems.append(f"{path}.aspects: object of name -> [values] or null")
            else:
                for k, v in raw_aspects.items():
                    vals = v if isinstance(v, list) else [v]
                    if not all(isinstance(x, (str, int, float)) and not isinstance(x, bool) for x in vals):
                        problems.append(f"{path}.aspects[{k}]: strings only")
                        continue
                    clean = [str(x).strip()[:65] for x in vals if str(x).strip()]
                    if clean and str(k).strip():
                        aspects[str(k).strip()[:65]] = clean
        count = it.get("count")
        if count is None:
            count = 1
        elif not (isinstance(count, int) and not isinstance(count, bool) and 1 <= count <= MAX_COUNT):
            problems.append(f"{path}.count: integer 1..{MAX_COUNT} (physical units of this exact item, not photos)")
            count = 1
        conf = it.get("confidence")
        if conf is not None and not (_is_num(conf) and 0 <= float(conf) <= 1):
            problems.append(f"{path}.confidence: number 0..1 or null")
            conf = None
        items_out.append(
            {
                "label": _opt_str(it.get("label"), 80, f"{path}.label", problems) or (itype or "item"),
                "photo_numbers": sorted(set(nums)),
                "crop_box": _box(it.get("crop_box"), f"{path}.crop_box", problems),
                "item_type": itype if itype in ITEM_TYPES else "other",
                "is_lot": bool(lot_flag) if isinstance(lot_flag, bool) else False,
                "title": title,
                "brand": _opt_str(it.get("brand"), 128, f"{path}.brand", problems),
                "mpn": _opt_str(it.get("mpn"), 128, f"{path}.mpn", problems),
                "upc": _opt_str(it.get("upc"), 32, f"{path}.upc", problems),
                "aspects": aspects,
                "condition_id": cond,
                "condition_description": condition_description,
                "description_text": _opt_str(it.get("description_text"), 2000, f"{path}.description_text", problems),
                "package": _package(it.get("package"), f"{path}.package", problems),
                "count": count,
                "count_note": _opt_str(it.get("count_note"), 200, f"{path}.count_note", problems),
                "confidence": float(conf) if conf is not None else None,
            }
        )

    items_out = normalize_counts(items_out, n_photos=n_photos, is_lot=is_lot)
    if len(items_out) > 1 and n_photos == 1 and not is_lot:
        for i, it in enumerate(items_out):
            if it["crop_box"] is None:
                problems.append(f"items[{i}].crop_box: required when one photo holds several separate items")
    if is_lot and len(items_out) != 1 and raw_items:
        problems.append("items: a lot is exactly one item (is_lot=true)")
    if problems:
        raise SchemaError(problems)
    return {
        "version": SCHEMA_VERSION,
        "photos": photos_out,
        "items": items_out,
        "notes": _opt_str(obj.get("notes"), 500, "notes", []),
    }


MAX_COUNT = 50
PROMPT_REV = 3  # bump when the prompt changes meaning, so a finished analysis from the old prompt is not reused
MACHINE_TYPES = ("laptop", "desktop")


def _same_part(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """Identical part: same type and the same printed part number (never merge on a guess)."""
    mpn = lambda it: re.sub(r"[^a-z0-9]", "", str(it.get("mpn") or "").lower())  # noqa: E731
    return bool(mpn(a)) and mpn(a) == mpn(b) and a["item_type"] == b["item_type"] and not a["is_lot"] and not b["is_lot"]


def normalize_counts(items: List[Dict[str, Any]], *, n_photos: int, is_lot: bool) -> List[Dict[str, Any]]:
    """Post-processing of the agent's counts (deterministic; the agent only reports what it sees).

    - A lot is one listing and a machine is an individual SKU: count is always 1.
    - Items that are the SAME part (same type + same printed MPN) become one item whose count is the sum, so two identical
      sticks the agent listed twice still bump qty on one listing instead of drafting duplicates.
    - Several photos of one block: the first item keeps ``also_seen`` = the other distinct parts (they are not drafted
      from a multi-photo block; the card says so).
    """
    merged: List[Dict[str, Any]] = []
    for it in items:
        if is_lot or it["is_lot"] or it["item_type"] in MACHINE_TYPES:
            it["count"] = 1
        for m in merged:
            if _same_part(m, it):
                m["count"] = min(MAX_COUNT, m["count"] + it["count"])
                m["photo_numbers"] = sorted(set(m["photo_numbers"]) | set(it["photo_numbers"]))
                # Preserve every merged physical observation/crop instead of discarding it.
                if "observations" not in m:
                    m["observations"] = [{
                        "component_id": m.get("component_id") or m.get("label"),
                        "photo_numbers": list(m.get("photo_numbers") or []),
                        "object_box": m.get("crop_box"),
                        "label_box": None,
                    }]
                m["observations"].append({
                    "component_id": it.get("component_id") or it.get("label"),
                    "photo_numbers": list(it.get("photo_numbers") or []),
                    "object_box": it.get("crop_box"),
                    "label_box": None,
                })
                m["crop_box"] = None
                note = "; ".join(x for x in (m.get("count_note"), it.get("count_note")) if x)
                m["count_note"] = note[:200] or None
                break
        else:
            merged.append(it)
    if n_photos > 1 and not is_lot and len(merged) > 1:
        merged[0]["also_seen"] = [f"{o['label']}{' x' + str(o['count']) if o['count'] > 1 else ''}" for o in merged[1:]][:6]
    return merged


def parse_result_text(text: str, *, n_photos: int, is_lot: bool = False) -> Dict[str, Any]:
    """Pull the JSON object out of the agent's final reply (tolerates a fenced block) and validate it."""
    raw = (text or "").strip()
    if not raw:
        raise SchemaError(["empty reply"])
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, re.DOTALL | re.IGNORECASE)
    if fence:
        raw = fence.group(1)
    else:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise SchemaError(["no JSON object in the reply"])
        raw = raw[start : end + 1]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise SchemaError([f"invalid JSON: {e.msg} at char {e.pos}"]) from e
    return validate_result(data, n_photos=n_photos, is_lot=is_lot)


def item_to_enrichment(item: Mapping[str, Any]) -> Dict[str, Any]:
    """The ``describe_item`` dict shape ``unit_envelope.build_unit_fields`` consumes (nulls dropped)."""
    out: Dict[str, Any] = {}
    for k in ("item_type", "title", "brand", "mpn", "upc", "condition_id", "condition_description", "description_text"):
        if item.get(k):
            out[k] = item[k]
    if item.get("aspects"):
        out["aspects"] = {k: list(v) for k, v in item["aspects"].items()}
    if item.get("package"):
        out["package"] = item["package"]
    count = int(item.get("count") or 1)
    out["qty_count"] = count
    bits = []
    if count > 1:
        bits.append(f"agent counted {count} x {item.get('label') or 'item'}" + (f" ({item['count_note']})" if item.get("count_note") else ""))
    if item.get("also_seen"):
        bits.append("also in the photos, NOT drafted (post separately): " + ", ".join(item["also_seen"]))
    if bits:
        out["qty_note"] = "; ".join(bits)[:480]
    return out


# ---- prompt ---------------------------------------------------------------------------

_SCHEMA_TEXT = """{
  "version": 1,
  "photos": [{"n": 1, "quality": "ok|blurry|dark|no_item|other", "note": "string or null"}],
  "items": [{
    "label": "short name, e.g. 'DDR4 stick'",
    "photo_numbers": [1],
    "crop_box": [x0, y0, x1, y1] or null,
    "item_type": "laptop|desktop|ram|ssd|cpu|gpu|wifi|charger|other",
    "is_lot": false,
    "count": "integer >=1: how many physical units of this exact item are in the photos (see counting rules)",
    "count_note": "one short phrase on how you counted, e.g. 'photo 1 and 2 both show the same 2 sticks', or null",
    "title": "<=80 chars, brand + model/spec + key attributes, no hype (required; never null)",
    "brand": null, "mpn": null, "upc": null,
    "aspects": {"<eBay item specific name>": ["value"]},
    "condition_id": "NEW|NEW_OTHER|USED_EXCELLENT|USED_GOOD|USED_ACCEPTABLE|SELLER_REFURBISHED|FOR_PARTS_OR_NOT_WORKING (required)",
    "condition_description": "visible wear/defects, what you could not verify, 1-2 sentences (required)",
    "description_text": "2-4 factual sentences, no marketing, or null",
    "package": {"weight": {"value": 0, "unit": "OUNCE|POUND|GRAM|KILOGRAM"},
                "dimensions": {"length": 0, "width": 0, "height": 0, "unit": "INCH|CENTIMETER|..."}} or null (null unless printed/stated),
    "confidence": "0..1, how sure you are of the identification and the condition"
  }],
  "notes": "string or null"
}"""


def build_prompt(job: Mapping[str, Any]) -> str:
    n = int(job.get("n_photos") or len(job.get("files") or []))
    total = int(job.get("total_photos") or n)
    is_lot = bool(job.get("is_lot"))
    parts = [
        "You are a data-extraction function for an eBay seller of used PC hardware. "
        "Do not use tools, do not open files or repositories, do not browse. "
        "Look at the attached photos and reply with ONE JSON object and nothing else (no markdown, no prose).",
        "",
        f"Photos attached: {n}" + (f" (the seller sent {total}; these are a representative sample, cover first)" if total > n else "") + ". "
        "Number them 1..N in the order attached.",
        f"Seller context (may be empty): {(job.get('context_text') or '').strip()[:1500] or '(none)'}",
        f"Item type hint: {job.get('item_type') or 'unknown'}",
        f"Block kind: {'LOT: all photos are ONE lot, return exactly one item with is_lot=true' if is_lot else 'NOT a lot'}",
        "",
        "Rules:",
        "- Complete machines (laptops, desktops) are individual items: one item per machine, never merged.",
        "- Several separate sellable parts in ONE photo of a non-lot block: one item per part, each with crop_box "
        "(normalized 0..1 of that photo, origin top-left). Several photos of the same non-lot item: ONE item, "
        "photo_numbers lists them all, crop_box null.",
        "- If the photo shows a single item, return one item with crop_box null.",
        "- COUNT PHYSICAL UNITS. For a non-lot block, set count on every item to the number of physical units of that "
        "exact item (same part) you can see: RAM sticks, SSDs, CPUs, chargers, cards. Two identical sticks in a photo = "
        "ONE item with count 2 (not two items, not count 1). Photos of the same block usually show the SAME units "
        "again: never add the counts of different photos together. Use the highest number of that item visible in any "
        "single photo, unless the photos clearly show different physical units (different serial/label or a different "
        "part) in which case count the union. A unit partly hidden or only its edge visible still counts if it is "
        "clearly another unit. If unsure between two numbers use the lower one and say so in count_note. Different "
        "parts (different model/capacity/speed/part number) are separate items, each with its own count; list the main "
        "(most photographed) item first. Complete machines and lots: count is 1.",
        "- Aspects describe ONE unit as sold: for RAM 'Number of Modules' is 1 for a single stick even when count is 2.",
        "- ALWAYS judge condition from the photo(s) as best you can: title, condition_id and condition_description are REQUIRED "
        "for every item, never null. Say what is visible (wear, scratches, labels, missing parts) and what you cannot "
        "tell (testing status is unknown unless the seller says). If the photo is unclear use USED_GOOD and say so. "
        "Every required field must have a value; do not leave title or condition empty.",
        "- NEVER estimate package weight or dimensions (they are unknown until the item is packed): package must be "
        "null unless a weight/size is printed on the item or stated by the seller. Do not suggest a price.",
        "- Fill a field only from a printed label, visible marking, or the seller context. NEVER guess a part number, "
        "capacity, speed, weight, size or UPC; use null instead. Aspects: include every eBay item specific the "
        "evidence supports (RAM: Brand, Type, Capacity, Speed, Form Factor, Number of Modules; SSD: Brand, Storage "
        "Capacity, Form Factor, Interface; Laptop: Brand, Model, Processor, RAM Size, SSD Capacity, Screen Size, OS).",
        "- Rate every photo in photos[]: ok, blurry, dark, no_item (no sellable item visible) or other, with a note.",
        "- If no item is visible, return items: [] and flag the photo(s) no_item.",
        "- Fields the seller already fixed are listed here; leave them null and do not contradict them: "
        f"{(job.get('skip_fields') or 'none')}.",
        "",
        "Reply schema (all keys required; use null where unknown):",
        _SCHEMA_TEXT,
    ]
    fb = str(job.get("feedback") or "").strip()
    if fb:
        parts += ["", f"Your previous reply was rejected: {fb[:600]}. Return the corrected JSON only."]
    return "\n".join(parts)


# ---- cloud agents client ----------------------------------------------------------------


class AgentApiError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code = status, code
        super().__init__(f"HTTP {status} {code}: {message}"[:300])

    @property
    def transient(self) -> bool:
        return self.status in (0, 408, 409, 425, 429) or self.status >= 500


HttpFn = Callable[[str, str, Dict[str, str], Optional[bytes], int], Tuple[int, bytes]]


def _urllib_http(method: str, url: str, headers: Dict[str, str], body: Optional[bytes], timeout: int) -> Tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise AgentApiError(0, "network", type(e).__name__) from e


class CursorAgentsClient:
    def __init__(self, api_key: str, base: str = DEFAULT_API_BASE, *, http: HttpFn = _urllib_http, timeout: int = 60):
        if not api_key:
            raise AgentApiError(0, "no_key", "CURSOR_API_KEY is not set")
        self._auth = "Basic " + base64.b64encode(f"{api_key}:".encode()).decode()
        self.base = base.rstrip("/")
        self._http = http
        self.timeout = timeout

    @classmethod
    def from_env(cls, **kw: Any) -> "CursorAgentsClient":
        return cls(env("CURSOR_API_KEY"), env("CURSOR_API_BASE", DEFAULT_API_BASE), **kw)

    def _call(self, method: str, path: str, body: Optional[dict] = None) -> Any:
        headers = {"Authorization": self._auth, "Accept": "application/json", "User-Agent": "s-mart-intake-agent/1.0"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, raw = self._http(method, f"{self.base}{path}", headers, data, self.timeout)
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            parsed = {}
        if status >= 300:
            err = parsed.get("error") if isinstance(parsed, dict) else None
            code = str(err.get("code")) if isinstance(err, dict) and err.get("code") else "error"
            msg = str(err.get("message")) if isinstance(err, dict) and err.get("message") else (raw[:160].decode("utf-8", "replace") if raw else "")
            raise AgentApiError(status, code, msg)
        return parsed

    def create_agent(
        self, *, prompt: str, images: Sequence[Mapping[str, Any]], agent_id: str, name: str, model: str = ""
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "prompt": {
                "text": prompt,
                "images": [{"data": i["data"], "mimeType": i["mimeType"]} for i in images],
            },
            "name": name[:100],
            "agentId": agent_id,
        }
        if model:
            body["model"] = {"id": model}
        return self._call("POST", "/v1/agents", body)

    def get_agent(self, agent_id: str) -> Dict[str, Any]:
        return self._call("GET", f"/v1/agents/{agent_id}")

    def get_run(self, agent_id: str, run_id: str) -> Dict[str, Any]:
        return self._call("GET", f"/v1/agents/{agent_id}/runs/{run_id}")

    def cancel_run(self, agent_id: str, run_id: str) -> None:
        self._call("POST", f"/v1/agents/{agent_id}/runs/{run_id}/cancel")

    def delete_agent(self, agent_id: str, run_id: str = "") -> None:
        self._call("DELETE", f"/v1/agents/{agent_id}")

    def agent_url(self, agent_id: str, run_id: str) -> str:
        return f"https://cursor.com/agents/{agent_id}"


DEVIN_PROMPT_SUFFIX = (
    "\n\nHow to run this task in Devin: the photos are attached to this message as files, numbered in the order "
    "listed. Viewing those attached images is the only tool use allowed: do not browse, clone repositories, write "
    "files, open pull requests or ask questions. Deliver the JSON object above through the structured output tool "
    "(final) and then stop."
)
DEVIN_OUTPUT_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["version", "photos", "items"],
    "properties": {
        "version": {"type": "integer"},
        "photos": {"type": "array", "items": {"type": "object"}},
        "items": {"type": "array", "items": {"type": "object"}},
    },
}


def _multipart(field: str, filename: str, content_type: str, data: bytes) -> Tuple[str, bytes]:
    boundary = "----s-mart" + uuid.uuid4().hex
    head = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{filename}\"\r\n"
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode()
    return f"multipart/form-data; boundary={boundary}", head + data + f"\r\n--{boundary}--\r\n".encode()


class DevinSessionsClient:
    """Same surface as ``CursorAgentsClient``, backed by Devin API v3 sessions (one disposable session per job).

    create = upload photos (``POST /attachments``) + ``POST /sessions`` with a required structured-output schema;
    the session id is the run id. ``get_run`` maps the session onto the Cursor run vocabulary the runner expects.
    Sessions get no secrets, knowledge, repos or memory. Auth: ``DEVIN_API_KEY`` (Bearer) + ``DEVIN_ORG_ID``.
    """

    def __init__(
        self,
        api_key: str,
        org_id: str,
        base: str = DEFAULT_DEVIN_API_BASE,
        *,
        http: HttpFn = _urllib_http,
        timeout: int = 60,
        max_acu: int = 0,
        mode: str = "",
    ):
        if not api_key:
            raise AgentApiError(0, "no_key", "DEVIN_API_KEY is not set")
        if not org_id:
            raise AgentApiError(0, "no_org", "DEVIN_ORG_ID is not set")
        self._auth = f"Bearer {api_key}"
        self.org = org_id
        self.base = base.rstrip("/")
        self._http = http
        self.timeout = timeout
        self.max_acu = max_acu
        self.mode = mode

    @classmethod
    def from_env(cls, **kw: Any) -> "DevinSessionsClient":
        return cls(
            env("DEVIN_API_KEY"),
            env("DEVIN_ORG_ID"),
            env("DEVIN_API_BASE", DEFAULT_DEVIN_API_BASE),
            max_acu=_env_int("DEVIN_AGENT_MAX_ACU", 0, 0, 100),
            mode=env("DEVIN_AGENT_MODE"),
            **kw,
        )

    def _call(self, method: str, path: str, body: Optional[dict] = None, *, raw_body: Optional[bytes] = None, content_type: str = "") -> Any:
        headers = {"Authorization": self._auth, "Accept": "application/json", "User-Agent": "s-mart-intake-agent/1.0"}
        data = raw_body
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            content_type = "application/json"
        if content_type:
            headers["Content-Type"] = content_type
        status, raw = self._http(method, f"{self.base}/v3/organizations/{self.org}{path}", headers, data, self.timeout)
        try:
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except (ValueError, UnicodeDecodeError):
            parsed = {}
        if status >= 300:
            p = parsed if isinstance(parsed, dict) else {}
            code = str(p.get("error_code") or p.get("title") or "error")
            msg = str(p.get("detail") or (raw[:160].decode("utf-8", "replace") if raw else ""))
            raise AgentApiError(status, code, msg)
        return parsed

    def upload(self, data: bytes, filename: str, content_type: str) -> str:
        ctype, body = _multipart("file", filename, content_type, data)
        url = str(self._call("POST", "/attachments", raw_body=body, content_type=ctype).get("url") or "")
        if not url:
            raise AgentApiError(0, "no_url", "attachment upload returned no url")
        return url

    def create_agent(
        self, *, prompt: str, images: Sequence[Mapping[str, Any]], agent_id: str, name: str, model: str = ""
    ) -> Dict[str, Any]:
        urls = []
        for n, img in enumerate(images, 1):
            ext = {"image/png": "png", "image/webp": "webp"}.get(str(img["mimeType"]), "jpg")
            urls.append(self.upload(base64.b64decode(img["data"]), f"photo{n}.{ext}", str(img["mimeType"])))
        body: Dict[str, Any] = {
            "prompt": prompt + DEVIN_PROMPT_SUFFIX,
            "attachment_urls": urls,
            "structured_output_schema": DEVIN_OUTPUT_SCHEMA,
            "structured_output_required": True,
            "title": name[:100],
            "tags": ["s-mart-intake", agent_id],
            "resumable": False,
            "memory_enabled": False,
            "knowledge_ids": [],
            "secret_ids": [],
            "repos": [],
        }
        if self.max_acu:
            body["max_acu_limit"] = self.max_acu
        if self.mode or model:
            body["devin_mode"] = self.mode or model
        resp = self._call("POST", "/sessions", body)
        sid = str(resp.get("session_id") or "")
        return {"run": {"id": sid}, "agent": {"id": agent_id, "latestRunId": sid}, "url": resp.get("url")}

    def get_agent(self, agent_id: str) -> Dict[str, Any]:
        return {"id": agent_id, "latestRunId": ""}

    def get_run(self, agent_id: str, run_id: str) -> Dict[str, Any]:
        s = self._call("GET", f"/sessions/{run_id}")
        status = str(s.get("status") or "").lower()
        detail = str(s.get("status_detail") or "").lower()
        out = s.get("structured_output")
        settled = status in ("exit", "suspended", "error") or detail in ("finished", "waiting_for_user")
        if settled and isinstance(out, dict) and out:
            return {"status": "FINISHED", "result": json.dumps(out)}
        if status == "error":
            return {"status": "ERROR", "detail": detail}
        if settled:
            return {"status": "ERROR", "detail": f"session {status}/{detail or '-'} without structured output"}
        return {"status": "RUNNING", "detail": detail}

    def cancel_run(self, agent_id: str, run_id: str) -> None:
        self._call("DELETE", f"/sessions/{run_id}")

    def delete_agent(self, agent_id: str, run_id: str = "") -> None:
        if run_id:
            self._call("POST", f"/sessions/{run_id}/archive")

    def agent_url(self, agent_id: str, run_id: str) -> str:
        return f"https://app.devin.ai/sessions/{run_id.removeprefix('devin-')}"


def make_agent_client(provider: str = "", **kw: Any) -> Any:
    p = (provider or env("MAIL_INTAKE_VL_PROVIDER") or "").strip().lower()
    return DevinSessionsClient.from_env(**kw) if p == DEVIN_PROVIDER else CursorAgentsClient.from_env(**kw)


# ---- durable queue ------------------------------------------------------------------------


def job_key(shas: Sequence[str], context_text: str = "", item_type: str = "", is_lot: bool = False, nonce: int = 0) -> str:
    h = hashlib.sha256()
    h.update(json.dumps([list(shas), (context_text or "").strip(), item_type or "", bool(is_lot), int(nonce), SCHEMA_VERSION, PROMPT_REV]).encode())
    return h.hexdigest()


def prepare_image(raw: bytes, content_type: str = "") -> Tuple[bytes, str]:
    """Downscale big photos for upload (keeps payloads and agent latency small); falls back to the original."""
    if Image is None:
        return raw, (content_type if content_type.startswith("image/") else "image/jpeg")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            if max(im.size) > MAX_IMAGE_SIDE:
                im.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=85)
            return buf.getvalue(), "image/jpeg"
    except Exception:  # noqa: BLE001
        return raw, (content_type if content_type.startswith("image/") else "image/jpeg")


def sample_photos(items: Sequence[Any], limit: int = MAX_IMAGES) -> List[Any]:
    """Cover photo first, then evenly spaced others (an agent prompt takes at most 5 images)."""
    if len(items) <= limit:
        return list(items)
    step = (len(items) - 1) / (limit - 1)
    idx = sorted({round(i * step) for i in range(limit)})
    return [items[i] for i in idx]


class AgentQueue:
    """Durable job store: ``<root>/jobs/<id>.json`` + ``<root>/files/<id>/NN``. Safe across processes (flock)."""

    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time):
        self.root = Path(root)
        self.clock = clock
        (self.root / "jobs").mkdir(parents=True, exist_ok=True)
        (self.root / "files").mkdir(parents=True, exist_ok=True)
        self._tl = threading.RLock()

    @classmethod
    def from_env(cls) -> "AgentQueue":
        default = Path(env("INTAKE_SPOOL_DIR", "/opt/s-mart-discord-ops/intake/spool")).parent / "agent-queue"
        return cls(Path(env("INTAKE_AGENT_QUEUE_DIR", str(default))))

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        with self._tl:
            try:
                import fcntl
            except ImportError:  # pragma: no cover (non-posix)
                yield
                return
            with open(self.root / ".lock", "a+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh, fcntl.LOCK_UN)

    def _path(self, job_id: str) -> Path:
        return self.root / "jobs" / f"{job_id}.json"

    def _write(self, job: Dict[str, Any]) -> None:
        job["updated_at"] = self.clock()
        p = self._path(job["id"])
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, sort_keys=True), encoding="utf-8")
        os.replace(tmp, p)

    def get(self, job_id: str) -> Optional[Dict[str, Any]]:
        try:
            return json.loads(self._path(job_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def all(self) -> List[Dict[str, Any]]:
        out = []
        for p in sorted((self.root / "jobs").glob("*.json")):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return out

    def by_key(self, key: str) -> Optional[Dict[str, Any]]:
        return self.get(f"j-{key[:20]}")

    def counts(self) -> Dict[str, int]:
        c = {QUEUED: 0, RUNNING: 0, DONE: 0, FAILED: 0}
        for j in self.all():
            c[j.get("state", QUEUED)] = c.get(j.get("state", QUEUED), 0) + 1
        return c

    def enqueue(
        self,
        *,
        key: str,
        priority: int,
        source: str,
        owner: Mapping[str, Any],
        files: Sequence[Mapping[str, Any]],
        context_text: str = "",
        item_type: str = "",
        is_lot: bool = False,
        skip_fields: str = "",
        max_attempts: int = 3,
    ) -> Dict[str, Any]:
        """Idempotent on ``key``: an existing queued/running/done/failed job is returned unchanged."""
        with self.locked():
            existing = self.by_key(key)
            if existing:
                owners = list(existing.get("owners") or [existing.get("owner")])
                if dict(owner) not in owners:
                    owners.append(dict(owner))
                    self._write({**existing, "owners": owners})
                    existing = self.get(existing["id"]) or existing
                return existing
            job_id = f"j-{key[:20]}"
            picked = sample_photos(list(files))
            fdir = self.root / "files" / job_id
            fdir.mkdir(parents=True, exist_ok=True)
            stored = []
            for i, f in enumerate(picked, start=1):
                data, ctype = prepare_image(bytes(f["data"]), str(f.get("content_type") or ""))
                p = fdir / f"{i:02d}.jpg"
                p.write_bytes(data)
                stored.append({"path": str(p), "content_type": ctype, "sha": sha_hex(bytes(f["data"])), "name": str(f.get("name") or p.name)})
            job = {
                "id": job_id,
                "key": key,
                "state": QUEUED,
                "priority": int(priority),
                "source": source,
                "owner": dict(owner),
                "owners": [dict(owner)],
                "files": stored,
                "n_photos": len(stored),
                "total_photos": len(files),
                "photo_shas": [s["sha"] for s in stored],
                "all_shas": [sha_hex(bytes(f["data"])) for f in files],
                "context_text": context_text[:2000],
                "item_type": item_type,
                "is_lot": bool(is_lot),
                "skip_fields": skip_fields,
                "attempts": 0,
                "max_attempts": int(max_attempts),
                "next_at": 0,
                "created_at": self.clock(),
                "events": [],
            }
            self._write(job)
            return job

    def update(self, job_id: str, **fields: Any) -> Dict[str, Any]:
        with self.locked():
            job = self.get(job_id)
            if job is None:
                raise KeyError(job_id)
            job.update(fields)
            self._write(job)
            return job

    def latest_done_for_first_sha(self, sha: str, *, single_only: bool = False) -> Optional[Dict[str, Any]]:
        best = None
        for j in self.all():
            if j.get("state") != DONE or not j.get("result"):
                continue
            shas = j.get("all_shas") or j.get("photo_shas") or []
            if not shas or shas[0] != sha:
                continue
            if single_only and len(shas) != 1:
                continue
            if best is None or j.get("finished_at", 0) >= best.get("finished_at", 0):
                best = j
        return best

    def forget(self, job_id: str) -> None:
        with self.locked():
            with contextlib.suppress(OSError):
                self._path(job_id).unlink()
            fdir = self.root / "files" / job_id
            if fdir.exists():
                for p in fdir.glob("*"):
                    with contextlib.suppress(OSError):
                        p.unlink()
                with contextlib.suppress(OSError):
                    fdir.rmdir()

    def prune(self, *, keep_days: float = 14.0) -> int:
        cutoff = self.clock() - keep_days * 86400
        n = 0
        for j in self.all():
            if j.get("state") in (DONE, FAILED) and j.get("finished_at", j.get("updated_at", 0)) < cutoff:
                self.forget(j["id"])
                n += 1
        return n


# ---- runner -----------------------------------------------------------------------------------

EventFn = Callable[[str, Dict[str, Any]], None]


def backoff_seconds(attempt: int, *, base: float = 15.0, cap: float = 600.0) -> float:
    return min(cap, base * (2 ** max(0, attempt - 1)))


class AgentRunner:
    """Drains the queue: launch (concurrency-capped, Discord first), poll, validate, retry, fail visibly."""

    def __init__(
        self,
        queue: AgentQueue,
        client: Any,
        *,
        concurrency: int = 3,
        timeout_s: float = 900.0,
        model: str = "",
        keep_agents: bool = False,
        on_event: Optional[EventFn] = None,
        clock: Callable[[], float] = time.time,
        backoff: Callable[[int], float] = backoff_seconds,
    ):
        self.queue = queue
        self.client = client
        self.concurrency = max(1, concurrency)
        self.timeout_s = timeout_s
        self.model = model
        self.keep_agents = keep_agents
        self.on_event = on_event or (lambda kind, job: None)
        self.clock = clock
        self.backoff = backoff
        self._stop = threading.Event()

    @classmethod
    def from_env(cls, queue: Optional[AgentQueue] = None, **kw: Any) -> "AgentRunner":
        return cls(
            queue or AgentQueue.from_env(),
            make_agent_client(),
            concurrency=_env_int("INTAKE_AGENT_CONCURRENCY", _env_int("CURSOR_AGENT_CONCURRENCY", 3, 1, 10), 1, 10),
            timeout_s=float(_env_int("INTAKE_AGENT_JOB_TIMEOUT_S", _env_int("CURSOR_AGENT_JOB_TIMEOUT_S", 900, 60, 7200), 60, 7200)),
            model=env("CURSOR_AGENT_MODEL") if selected_provider() == PROVIDER else "",
            keep_agents=(env("INTAKE_AGENT_KEEP") or env("CURSOR_AGENT_KEEP")) == "1",
            **kw,
        )

    # -- events -----------------------------------------------------------------------
    def _emit(self, kind: str, job: Dict[str, Any]) -> None:
        try:
            self.on_event(kind, job)
        except Exception:  # noqa: BLE001  (a bad callback must not stall the queue)
            pass

    def _agent_id(self, job: Mapping[str, Any], attempt: int) -> str:
        return "bc-" + str(uuid.uuid5(uuid.NAMESPACE_URL, f"s-mart-intake:{job['id']}:{attempt}"))

    # -- one pass ---------------------------------------------------------------------
    def tick(self) -> None:
        now = self.clock()
        running = [j for j in self.queue.all() if j.get("state") == RUNNING]
        for job in running:
            self._poll(job, now)
        running = [j for j in self.queue.all() if j.get("state") == RUNNING]
        free = self.concurrency - len(running)
        if free <= 0:
            return
        ready = [
            j for j in self.queue.all() if j.get("state") == QUEUED and float(j.get("next_at") or 0) <= now
        ]
        ready.sort(key=lambda j: (int(j.get("priority", 9)), float(j.get("created_at", 0))))
        for job in ready[:free]:
            self._launch(job, now)

    def _launch(self, job: Dict[str, Any], now: float) -> None:
        attempt = int(job.get("attempts") or 0) + 1
        agent_id = self._agent_id(job, attempt)
        images = []
        try:
            for f in job["files"]:
                images.append({"data": base64.b64encode(Path(f["path"]).read_bytes()).decode("ascii"), "mimeType": f["content_type"]})
        except OSError as e:
            self._finish_failed(job, f"queued photos missing on disk: {type(e).__name__}", now, permanent=True)
            return
        prompt = build_prompt(job)
        try:
            try:
                resp = self.client.create_agent(
                    prompt=prompt, images=images, agent_id=agent_id, name=f"intake {job['source']} {job['id'][2:10]}", model=self.model
                )
                run_id = str(((resp.get("run") or {}).get("id")) or (resp.get("agent") or {}).get("latestRunId") or "")
            except AgentApiError as e:
                if e.code != "agent_id_conflict":
                    raise
                run_id = str(self.client.get_agent(agent_id).get("latestRunId") or "")
            if not run_id:
                raise AgentApiError(0, "no_run", "create returned no run id")
        except AgentApiError as e:
            self._attempt_failed(job, attempt, f"launch failed: {e}", now, permanent=e.status in (400, 401, 403, 404))
            return
        job = self.queue.update(
            job["id"],
            state=RUNNING,
            attempts=attempt,
            agent_id=agent_id,
            run_id=run_id,
            started_at=now,
            error=None,
            agent_url=self._agent_url(agent_id, run_id),
        )
        self._emit("launched", job)

    def _agent_url(self, agent_id: str, run_id: str) -> str:
        fn = getattr(self.client, "agent_url", None)
        return fn(agent_id, run_id) if callable(fn) else f"https://cursor.com/agents/{agent_id}"

    def _poll(self, job: Dict[str, Any], now: float) -> None:
        try:
            run = self.client.get_run(job["agent_id"], job["run_id"])
        except AgentApiError as e:
            if e.status in (401, 403, 404):
                self._attempt_failed(job, int(job["attempts"]), f"poll failed: {e}", now, permanent=e.status != 404)
            elif now - float(job.get("started_at") or now) > self.timeout_s:
                self._timeout(job, now)
            return
        status = str(run.get("status") or "").upper()
        if status == "FINISHED":
            self._finished(job, str(run.get("result") or ""), now)
        elif status in ("ERROR", "CANCELLED", "EXPIRED"):
            why = f": {run['detail']}" if run.get("detail") else ""
            self._attempt_failed(job, int(job["attempts"]), f"agent run {status.lower()}{why}"[:300], now)
        elif now - float(job.get("started_at") or now) > self.timeout_s:
            self._timeout(job, now)

    def _timeout(self, job: Dict[str, Any], now: float) -> None:
        try:
            self.client.cancel_run(job["agent_id"], job["run_id"])
        except AgentApiError:
            pass
        self._attempt_failed(job, int(job["attempts"]), f"agent run timed out after {int(self.timeout_s)}s", now)

    def _finished(self, job: Dict[str, Any], text: str, now: float) -> None:
        try:
            result = parse_result_text(text, n_photos=int(job["n_photos"]), is_lot=bool(job.get("is_lot")))
        except SchemaError as e:
            self.queue.update(job["id"], feedback=str(e)[:600])
            self._attempt_failed(job, int(job["attempts"]), f"invalid result: {e}"[:300], now)
            return
        job = self.queue.update(job["id"], state=DONE, result=result, finished_at=now, error=None, feedback="")
        if not self.keep_agents:
            try:
                self.client.delete_agent(job["agent_id"], run_id=str(job.get("run_id") or ""))
            except AgentApiError:
                pass
        self._emit("done", job)

    def _attempt_failed(self, job: Dict[str, Any], attempt: int, error: str, now: float, *, permanent: bool = False) -> None:
        if permanent or attempt >= int(job.get("max_attempts") or 3):
            self._finish_failed(job, error, now, permanent=permanent)
            return
        wait = self.backoff(attempt)
        job = self.queue.update(job["id"], state=QUEUED, attempts=attempt, error=error[:300], next_at=now + wait)
        self._emit("retry", job)

    def _finish_failed(self, job: Dict[str, Any], error: str, now: float, *, permanent: bool = False) -> None:
        job = self.queue.update(job["id"], state=FAILED, error=error[:300], finished_at=now, attempts=int(job.get("attempts") or 0))
        self._emit("failed", job)

    def requeue(self, job_id: str) -> Dict[str, Any]:
        """Manual retry of a failed job (fresh attempt budget)."""
        return self.queue.update(job_id, state=QUEUED, attempts=0, next_at=0, error=None, finished_at=None)

    # -- thread -------------------------------------------------------------------------
    def run_forever(self, interval: float = 5.0, sleep: Callable[[float], None] = time.sleep) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                pass
            sleep(interval)

    def start(self, interval: float = 5.0) -> threading.Thread:
        t = threading.Thread(target=self.run_forever, args=(interval,), daemon=True, name="intake-agent-runner")
        t.start()
        return t

    def stop(self) -> None:
        self._stop.set()


# ---- the vl adapter (read-only view of finished results) ----------------------------------------


def selected_provider() -> str:
    return (env("MAIL_INTAKE_VL_PROVIDER") or "").strip().lower()


def provider_name() -> str:
    return selected_provider() or PROVIDER


def agent_provider_selected() -> bool:
    return selected_provider() in AGENT_PROVIDERS


def provider_key_missing(provider: str, environ: Mapping[str, str]) -> List[str]:
    """Names of the credentials an agent provider still needs (names only, never values)."""
    if provider == CODEX_PROVIDER:
        binary = (environ.get("CODEX_CLI_BIN") or "codex").strip() or "codex"
        return [] if shutil.which(binary) else ["CODEX_CLI_BIN (codex executable)"]
    need = ("DEVIN_API_KEY", "DEVIN_ORG_ID") if provider == DEVIN_PROVIDER else ("CURSOR_API_KEY",)
    return [k for k in need if not (environ.get(k) or "").strip()]


def agent_key_present() -> bool:
    return not provider_key_missing(selected_provider(), os.environ)


def agent_mode() -> bool:
    """Provider is cursor_agent/codex_cli, available, and VL is not explicitly off."""
    off = env("MAIL_INTAKE_VL_ENABLED").lower() in ("0", "false", "no", "off")
    return agent_provider_selected() and agent_key_present() and not off


_default_queue: Optional[AgentQueue] = None


def default_queue() -> AgentQueue:
    global _default_queue
    if _default_queue is None:
        _default_queue = AgentQueue.from_env()
    return _default_queue


def set_default_queue(q: Optional[AgentQueue]) -> None:
    global _default_queue
    _default_queue = q


class AgentVl:
    """``vl.detect_and_crop`` / ``vl.describe`` backed only by finished queue results (never blocks, never calls out)."""

    def __init__(self, queue: Optional[AgentQueue] = None):
        self._queue = queue
        self._crop_items: Dict[str, Dict[str, Any]] = {}
        self._crop_groups: Dict[str, Dict[str, Any]] = {}

    @property
    def provider(self) -> str:
        return provider_name()

    @property
    def queue(self) -> AgentQueue:
        return self._queue or default_queue()

    def enabled(self) -> bool:
        return agent_mode() if self._queue is None else True

    def status(self) -> Dict[str, Any]:
        provider = provider_name()
        if provider == CODEX_PROVIDER:
            model = env("CODEX_VISION_MODEL") or "default"
        elif provider == DEVIN_PROVIDER:
            model = env("DEVIN_AGENT_MODE") or "devin"
        else:
            model = env("CURSOR_AGENT_MODEL") or "default"
        return {
            "active": self.enabled(),
            "provider": provider,
            "keyed": agent_key_present(),
            "model": model,
            "queue": self.queue.counts() if self.enabled() else {},
        }

    def detect_and_crop(self, raw: bytes, *, filename: str, content_type: str, source_attachment_id: str):
        sha = sha_hex(raw)
        job = self.queue.latest_done_for_first_sha(sha, single_only=True)
        provider = provider_name()
        if job is None:
            return (
                VlDetectResult(ok=False, skipped=True, skip_reason="no finished agent analysis for this photo", provider=provider, model=provider),
                [],
            )
        result = job["result"]
        items = result.get("items") or []
        grouped: List[Tuple[Dict[str, Any], Dict[str, Any], Sequence[float]]] = []
        for it in items:
            observations = it.get("observations") or []
            if observations:
                for observation in observations:
                    box = observation.get("object_box") or it.get("crop_box") or [0.0, 0.0, 1.0, 1.0]
                    grouped.append((it, observation, box))
            else:
                grouped.append((it, {}, it.get("crop_box") or [0.0, 0.0, 1.0, 1.0]))
        comps = [
            DetectedComponent(
                it.get("label") or "component", *box, confidence=it.get("confidence"),
                group_key=str(it.get("group_id") or it.get("label") or ""),
                component_id=str(observation.get("component_id") or it.get("component_id") or ""),
                object_box=tuple(float(x) for x in box),
                label_box=tuple(float(x) for x in observation["label_box"]) if observation.get("label_box") else None,
            ).clamped()
            for it, observation, box in grouped
        ]
        res = VlDetectResult(
            ok=True, components=comps, provider=provider, model=provider,
            notes=[f"agent items={len(items)} components={len(comps)}"], groups=list(result.get("listing_groups") or []),
        )
        if len(comps) < 2:
            res.notes.append("single/no component: no multi crop")
            return res, []
        try:
            padding = max(0.0, min(0.2, float(env("CODEX_VISION_CROP_PADDING") or 0.03)))
            crops = crop_components(raw, comps, source_attachment_id=source_attachment_id, padding=padding)
        except Exception as e:  # noqa: BLE001
            res.ok = False
            res.notes.append(f"crop failed: {e}"[:300])
            return res, []
        by_group = {str(it.get("group_id") or it.get("label") or ""): it for it in items}
        for crop, (item, _observation, _box) in zip(crops, grouped):
            target = by_group.get(crop.group_key) or item
            self._crop_items[sha_hex(crop.data)] = target
            if crop.group_key:
                self._crop_groups[crop.group_key] = target
        res.notes.append(f"cropped={len(crops)} groups={len(by_group)}")
        return res, crops

    def item_for(self, raw: bytes, *, group_key: str = "") -> Optional[Dict[str, Any]]:
        if group_key and group_key in self._crop_groups:
            return self._crop_groups[group_key]
        sha = sha_hex(raw)
        if sha in self._crop_items:
            return self._crop_items[sha]
        job = self.queue.latest_done_for_first_sha(sha)
        if job is None:
            return None
        items = job["result"]["items"]
        return items[0] if items else None

    def photo_quality(self, raw: bytes) -> List[Dict[str, Any]]:
        job = self.queue.latest_done_for_first_sha(sha_hex(raw))
        return list((job or {}).get("result", {}).get("photos") or [])

    def describe(self, raw: bytes, *, context_text: str = "", item_type: str = "", filename: str = "", content_type: str = "", group_key: str = "") -> Dict[str, Any]:
        item = self.item_for(raw, group_key=group_key)
        return item_to_enrichment(item) if item else {}


_shared_vl: Optional[AgentVl] = None


def get_shared_vl() -> AgentVl:
    """Process-wide adapter (it remembers which crop belongs to which analysed item)."""
    global _shared_vl
    if _shared_vl is None:
        _shared_vl = AgentVl()
    return _shared_vl


# ---- enqueue helpers shared by the Discord engine and the mail poller ---------------------------


def enqueue_block(
    queue: AgentQueue,
    *,
    photos: Sequence[Mapping[str, Any]],
    context_text: str,
    item_type: str,
    is_lot: bool,
    source: str,
    owner: Mapping[str, Any],
    skip_fields: str = "",
    nonce: int = 0,
    max_attempts: Optional[int] = None,
) -> Dict[str, Any]:
    """Queue one analysis job for a photo block. ``photos`` = [{name, content_type, data}]. Idempotent."""
    shas = [sha_hex(bytes(p["data"])) for p in photos]
    key = job_key(shas, context_text + "\n" + skip_fields, item_type, is_lot, nonce)
    return queue.enqueue(
        key=key,
        priority=PRIORITY_DISCORD if source == "discord" else PRIORITY_MAIL,
        source=source,
        owner=owner,
        files=list(photos),
        context_text=context_text,
        item_type=item_type,
        is_lot=is_lot,
        skip_fields=skip_fields,
        max_attempts=max_attempts or _env_int("CURSOR_AGENT_MAX_ATTEMPTS", 3, 1, 6),
    )


def block_status(queue: AgentQueue, job: Mapping[str, Any]) -> str:
    """ready | pending | failed for an enqueued job (re-read from disk: the runner owns the state)."""
    cur = queue.get(str(job["id"])) or job
    st = cur.get("state")
    return "ready" if st == DONE else ("failed" if st == FAILED else "pending")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Standalone queue drain (mail-only deployments; the Discord worker already runs one)."""
    import argparse

    ap = argparse.ArgumentParser(description="drain the cursor_agent analysis queue")
    ap.add_argument("--once", action="store_true", help="one launch/poll pass, then exit")
    ap.add_argument("--status", action="store_true", help="print queue counts (no secrets) and exit")
    ap.add_argument("--requeue-failed", action="store_true", help="give failed jobs a fresh attempt budget")
    ap.add_argument("--env-file")
    args = ap.parse_args(argv)
    if args.env_file:
        from mail_intake_poller import load_dotenv

        load_dotenv(Path(args.env_file))
    q = AgentQueue.from_env()
    if args.status:
        print(json.dumps({"queue": q.counts(), "dir": str(q.root), "keyed": agent_key_present()}))
        return 0
    runner = AgentRunner.from_env(q)
    if args.requeue_failed:
        for j in q.all():
            if j.get("state") == FAILED:
                runner.requeue(j["id"])
    if args.once:
        runner.tick()
        print(json.dumps({"queue": q.counts()}))
        return 0
    runner.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
