"""Cheap photo problem checks for discord intake (no network, Pillow only).

``blurry``: variance of an edge-filtered grayscale thumbnail below a threshold
(env ``INTAKE_BLUR_MIN``, default 40). ``too_small``: shorter side under
``INTAKE_MIN_SIDE_PX`` (default 240). ``unreadable``: Pillow cannot decode it.
These are heuristics that decide whether to ask a human; they never change data.
"""

from __future__ import annotations

import io
import os
from typing import Any, Dict, Mapping, Optional

try:
    from PIL import Image, ImageFilter, ImageStat
except ImportError:  # pragma: no cover
    Image = ImageFilter = ImageStat = None  # type: ignore[assignment]


def _num(environ: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(environ.get(name) or default)
    except ValueError:
        return default


def check_photo(raw: bytes, *, environ: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """-> {ok, problem: None|blurry|too_small|unreadable, score, width, height}."""
    environ = environ if environ is not None else os.environ
    if Image is None:
        return {"ok": True, "problem": None, "score": None, "skipped": "Pillow missing"}
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            width, height = im.size
            gray = im.convert("L")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "problem": "unreadable", "detail": str(e)[:120], "score": None}
    min_side = _num(environ, "INTAKE_MIN_SIDE_PX", 240)
    if min(width, height) < min_side:
        return {"ok": False, "problem": "too_small", "score": None, "width": width, "height": height}
    gray.thumbnail((512, 512))
    edges = gray.filter(ImageFilter.FIND_EDGES)
    w, h = edges.size
    if w > 8 and h > 8:
        edges = edges.crop((2, 2, w - 2, h - 2))  # the kernel leaves a bright frame on the border
    score = float(ImageStat.Stat(edges).var[0])
    blur_min = _num(environ, "INTAKE_BLUR_MIN", 40.0)
    if score < blur_min:
        return {"ok": False, "problem": "blurry", "score": round(score, 2), "width": width, "height": height}
    return {"ok": True, "problem": None, "score": round(score, 2), "width": width, "height": height}
