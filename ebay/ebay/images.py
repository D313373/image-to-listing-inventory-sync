from __future__ import annotations

import json
import os
import uuid
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterable


IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".tif", ".tiff", ".heic", ".avif"}


def _listing_photo_sort_key(path: Path) -> tuple:
    """Prefer stick listing/crop/label shots; put shared pile photos last."""
    name = path.name.lower()
    if name.startswith("listing_"):
        return (0, name)
    if name.startswith("crop_") or name.startswith("label_"):
        return (1, name)
    if "pile" in name:
        return (3, name)
    return (2, name)


def list_local_photos(photo_dir: Path, limit: int = 12) -> list[Path]:
    if not photo_dir.is_dir():
        return []
    files = [
        p
        for p in photo_dir.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS and not p.name.startswith(".")
    ]
    files.sort(key=_listing_photo_sort_key)
    return files[:limit]


def _media_create_endpoint() -> str:
    """Media API createImageFromFile (replaces retired UploadSiteHostedPictures)."""
    env = os.environ.get("EBAY_ENV", "production").strip().lower()
    mock = os.environ.get("EBAY_MOCK_URL", "").strip().rstrip("/")
    if env == "mock":
        return f"{mock or 'http://127.0.0.1:8765'}/commerce/media/v1_beta/image/create_image_from_file"
    if env == "sandbox":
        return "https://apim.sandbox.ebay.com/commerce/media/v1_beta/image/create_image_from_file"
    return "https://apim.ebay.com/commerce/media/v1_beta/image/create_image_from_file"


def _mime_for(path: Path) -> str:
    ext = path.suffix.lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
        ".heic": "image/heic",
        ".avif": "image/avif",
    }.get(ext, "application/octet-stream")


def _prepare_upload_bytes(path: Path) -> tuple[bytes, str]:
    """
    Read image bytes for Media API upload.
    Upscale so the longest side is at least 500px (eBay Picture Policy).
    Returns (bytes, mime).
    """
    min_side = 500
    try:
        from PIL import Image
        import io

        with Image.open(path) as im:
            im = im.convert("RGB") if im.mode not in {"RGB", "L"} else im
            if im.mode == "L":
                im = im.convert("RGB")
            w, h = im.size
            longest = max(w, h)
            if longest < min_side and longest > 0:
                scale = min_side / float(longest)
                im = im.resize(
                    (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                    Image.Resampling.LANCZOS,
                )
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=92, optimize=True)
                return buf.getvalue(), "image/jpeg"
    except Exception:
        pass
    return path.read_bytes(), _mime_for(path)


def upload_site_hosted_picture(path: Path, oauth_token: str) -> str | None:
    """
    Upload a local image via Commerce Media API createImageFromFile.
    Returns the EPS imageUrl, or None on failure.
    """
    boundary = f"----S-Mart{uuid.uuid4().hex}"
    file_bytes, mime = _prepare_upload_bytes(path)
    # Force .jpg filename when we re-encoded for size.
    upload_name = path.name if mime == _mime_for(path) else f"{path.stem}.jpg"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{upload_name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode() + file_bytes + f"\r\n--{boundary}--\r\n".encode()

    headers = {
        "Authorization": f"Bearer {oauth_token}",
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Accept": "application/json",
        "Content-Language": "en-US",
    }
    req = urllib.request.Request(
        _media_create_endpoint(), data=body, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode(errors="replace")
    except urllib.error.HTTPError as err:
        # Best-effort per image; host_photos aggregates and can raise if all fail.
        try:
            detail = err.read().decode(errors="replace")[:300]
        except Exception:
            detail = str(err)
        print(f"[ebay.images] upload failed {path.name}: HTTP {err.code} {detail}")
        return None
    except Exception as exc:
        print(f"[ebay.images] upload failed {path.name}: {exc}")
        return None

    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return None
    url = (payload.get("imageUrl") or payload.get("maxDimensionImageUrl") or "").strip()
    return url or None


def host_photos(photo_dirs: Iterable[Path], oauth_token: str, *, per_dir_limit: int = 8) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    attempted = 0
    for folder in photo_dirs:
        for path in list_local_photos(folder, limit=per_dir_limit):
            attempted += 1
            url = upload_site_hosted_picture(path, oauth_token)
            if url and url not in seen:
                seen.add(url)
                urls.append(url)
            if len(urls) >= 12:
                return urls
    if attempted and not urls:
        raise RuntimeError(
            "All eBay Media API image uploads failed (0 URLs). "
            "Check network/OAuth; UploadSiteHostedPictures is retired."
        )
    return urls
