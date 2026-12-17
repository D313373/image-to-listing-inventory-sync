"""Duplicate-photo detection for intake.

Exact SHA-256 catches byte-identical re-uploads. A small perceptual difference hash
catches the same photo after Discord/image recompression without doing any item-level
AI inference.
"""

from __future__ import annotations

import hashlib
import io
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

try:  # optional at runtime; Pillow is already an intake dependency
    from PIL import Image
except Exception:  # pragma: no cover
    Image = None  # type: ignore[assignment]


def dhash_hex(raw: bytes) -> str:
    """64-bit difference hash as hex, or '' when Pillow cannot decode the image."""
    if Image is None:
        return ""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            im = im.convert("L").resize((9, 8))
            px = list(im.getdata())
        bits = 0
        for y in range(8):
            row = px[y * 9 : (y + 1) * 9]
            for x in range(8):
                bits = (bits << 1) | int(row[x] > row[x + 1])
        return f"{bits:016x}"
    except Exception:  # noqa: BLE001
        return ""


def photo_signature(raw: bytes) -> Dict[str, str]:
    return {"sha256": hashlib.sha256(raw).hexdigest(), "dhash": dhash_hex(raw)}


def signature_set(photos: Iterable[bytes]) -> Dict[str, Any]:
    sigs = [photo_signature(p) for p in photos]
    sha = [s["sha256"] for s in sigs if s.get("sha256")]
    dh = [s["dhash"] for s in sigs if s.get("dhash")]
    return {
        "version": 1,
        "count": len(sha),
        "sha256": sha,
        "dhash": dh,
        "cover_sha256": sha[0] if sha else "",
        "cover_dhash": dh[0] if dh else "",
    }


def merge_signature_sets(*parts: Mapping[str, Any]) -> Dict[str, Any]:
    sha: List[str] = []
    dh: List[str] = []
    cover_sha = ""
    cover_dh = ""
    for part in parts:
        if not part:
            continue
        if not cover_sha and part.get("cover_sha256"):
            cover_sha = str(part.get("cover_sha256") or "")
            cover_dh = str(part.get("cover_dhash") or "")
        sha.extend(str(x) for x in part.get("sha256") or [] if x)
        dh.extend(str(x) for x in part.get("dhash") or [] if x)
    return {
        "version": 1,
        "count": len(sha),
        "sha256": sha,
        "dhash": dh,
        "cover_sha256": cover_sha or (sha[0] if sha else ""),
        "cover_dhash": cover_dh or (dh[0] if dh else ""),
    }


def hamming_hex(a: str, b: str) -> int:
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except (TypeError, ValueError):
        return 64


def duplicate_match(new: Mapping[str, Any], old: Mapping[str, Any], *, max_cover_distance: int = 2) -> Tuple[bool, str]:
    """Conservative duplicate verdict plus a short machine-readable reason."""
    if not new or not old:
        return False, ""
    nsha = [str(x) for x in new.get("sha256") or [] if x]
    osha = {str(x) for x in old.get("sha256") or [] if x}
    overlap = [x for x in nsha if x in osha]

    if str(new.get("cover_sha256") or "") and str(new.get("cover_sha256")) == str(old.get("cover_sha256") or ""):
        return True, "same_cover_photo"
    ndh, odh = str(new.get("cover_dhash") or ""), str(old.get("cover_dhash") or "")
    if ndh and odh and hamming_hex(ndh, odh) <= max_cover_distance:
        return True, "visually_same_cover_photo"
    smaller = min(len(nsha), len(osha))
    if smaller and len(overlap) >= 2 and len(overlap) / smaller >= 0.5:
        return True, "shared_photo_set"
    return False, ""


def active_for_duplicate_guard(row: Mapping[str, Any], intake: Mapping[str, Any]) -> bool:
    """Rejected/deleted/sold/empty units should not prevent a legitimate restock post."""
    status = str(row.get("status") or "").strip().lower()
    state = str(intake.get("state") or "").strip().lower()
    if status.startswith("sold") or status in {"held", "skipped", "rejected", "deleted", "ended"}:
        return False
    if state in {"skipped", "held", "rejected"}:
        return False
    try:
        if float(row.get("qty_on_hand") or 0) <= 0:
            return False
    except (TypeError, ValueError):
        pass
    return True
