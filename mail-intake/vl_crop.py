"""Vision-language multi-item crop for Mail intake (desktop-style).

Prefs (2026-12-04): multiple components in the SAME photo → sell individually
unless the photo block contains the word "lot". Crops are named crop_NN.jpg
(same convention desktop listing sort prefers).

Prod default: VL is **on** when a vision API key is present (or provider=stub).
Set ``MAIL_INTAKE_VL_ENABLED=0`` only to force off. Missing keys → skip crop,
keep the whole photo as one unit (no crash, no invented crops).
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


# Soft dependency — Pillow required only when actually cropping.
try:
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None  # type: ignore[misc, assignment]


@dataclass
class DetectedComponent:
    """One sellable component localized in a photo (normalized 0..1 bbox)."""

    label: str
    x0: float
    y0: float
    x1: float
    y1: float
    confidence: Optional[float] = None

    def clamped(self) -> "DetectedComponent":
        x0 = max(0.0, min(1.0, float(self.x0)))
        y0 = max(0.0, min(1.0, float(self.y0)))
        x1 = max(0.0, min(1.0, float(self.x1)))
        y1 = max(0.0, min(1.0, float(self.y1)))
        if x1 <= x0:
            x1 = min(1.0, x0 + 0.05)
        if y1 <= y0:
            y1 = min(1.0, y0 + 0.05)
        return DetectedComponent(
            label=self.label or "component",
            x0=x0,
            y0=y0,
            x1=x1,
            y1=y1,
            confidence=self.confidence,
        )


@dataclass
class CropResult:
    filename: str
    content_type: str
    data: bytes
    label: str
    bbox_norm: Tuple[float, float, float, float]
    source_attachment_id: str = ""


@dataclass
class VlDetectResult:
    ok: bool
    components: List[DetectedComponent] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    notes: List[str] = field(default_factory=list)
    raw_preview: str = ""
    skipped: bool = False
    skip_reason: str = ""


def env(name: str, default: Optional[str] = None) -> Optional[str]:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v


def env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def vl_explicitly_disabled() -> bool:
    """True only when MAIL_INTAKE_VL_ENABLED is an explicit off value.

    Unset / empty means default-on (when a key or stub provider is available).
    """
    v = os.environ.get("MAIL_INTAKE_VL_ENABLED")
    if v is None or v.strip() == "":
        return False
    return v.strip().lower() in ("0", "false", "no", "off")


def vl_enabled() -> bool:
    """True when VL can run: not explicitly off, and keyed (or stub).

    Prod preference: always-on once an API key exists — do not require flipping
    MAIL_INTAKE_VL_ENABLED=1 as busywork. Explicit ``=0`` still forces off.
    """
    if vl_explicitly_disabled():
        return False
    if resolve_vl_provider() == "stub":
        return True
    return bool(resolve_vl_api_key())


def resolve_vl_provider() -> str:
    return (env("MAIL_INTAKE_VL_PROVIDER", "openai") or "openai").strip().lower()


def resolve_vl_api_key() -> Optional[str]:
    """Prefer mail-intake-specific key, then provider-native names (cursor_agent: CURSOR_API_KEY only)."""
    if resolve_vl_provider() == "cursor_agent":
        return env("CURSOR_API_KEY")
    for name in (
        "MAIL_INTAKE_VL_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ):
        k = env(name)
        if k:
            return k
    return None


def resolve_vl_model() -> str:
    explicit = env("MAIL_INTAKE_VL_MODEL")
    if explicit:
        return explicit
    provider = resolve_vl_provider()
    if provider == "anthropic":
        return "claude-sonnet-4-20250514"
    if provider == "stub":
        return "stub"
    if provider == "cursor_agent":
        return env("CURSOR_AGENT_MODEL") or "cursor-default"
    return "gpt-4o-mini"


def resolve_vl_base_url() -> str:
    return (
        env("MAIL_INTAKE_VL_BASE_URL")
        or env("OPENAI_BASE_URL")
        or "https://api.openai.com/v1"
    ).rstrip("/")


def vl_status() -> Dict[str, Any]:
    """Diagnostics for Discord / dry-run (never includes secret values)."""
    key = resolve_vl_api_key()
    provider = resolve_vl_provider()
    flag_raw = os.environ.get("MAIL_INTAKE_VL_ENABLED")
    return {
        # True unless explicitly disabled (unset = default-on intent).
        "enabled_flag": not vl_explicitly_disabled(),
        "enabled_env": flag_raw,
        "keyed": bool(key) or provider == "stub",
        "active": vl_enabled(),
        "provider": provider,
        "model": resolve_vl_model(),
        "pillow": Image is not None,
        "base_url_set": bool(env("MAIL_INTAKE_VL_BASE_URL") or env("OPENAI_BASE_URL")),
    }


_DETECT_SYSTEM = (
    "You localize distinct sellable PC hardware items in one photo "
    "(RAM sticks, SSDs, CPUs, GPUs, WiFi cards, chargers, laptops, desktops, etc.). "
    "Return ONLY compact JSON (no markdown): "
    '{"components":[{"label":"string","bbox_norm":[x0,y0,x1,y1],"confidence":0.0}]}. '
    "bbox_norm is normalized 0..1 relative to image width/height, origin top-left. "
    "If the photo shows ONE item (or a single laptop/system), return exactly one "
    "entry covering that item. If several separate sellable parts OR several "
    "complete machines are clearly distinct, return one entry per item "
    "(each laptop/system is its own entry — never merge machines). "
    "Label whole systems with words like 'laptop' or 'desktop'. "
    "Do not invent parts that are not visible."
)


def _guess_mime(filename: str = "", content_type: str = "") -> str:
    ct = (content_type or "").lower().strip()
    if ct.startswith("image/"):
        return ct.split(";")[0].strip()
    name = (filename or "").lower()
    if name.endswith(".png"):
        return "image/png"
    if name.endswith(".webp"):
        return "image/webp"
    if name.endswith(".gif"):
        return "image/gif"
    return "image/jpeg"


def _data_url(image_bytes: bytes, mime: str) -> str:
    b64 = base64.standard_b64encode(image_bytes).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _extract_json_object(text: str) -> dict:
    """Parse model JSON; tolerate fenced markdown."""
    raw = (text or "").strip()
    if not raw:
        return {}
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL | re.IGNORECASE)
    if fence:
        raw = fence.group(1)
    else:
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            raw = raw[start : end + 1]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def parse_components_payload(payload: Any) -> List[DetectedComponent]:
    if not isinstance(payload, dict):
        return []
    items = payload.get("components")
    if not isinstance(items, list):
        return []
    out: List[DetectedComponent] = []
    for el in items:
        if not isinstance(el, dict):
            continue
        bbox = el.get("bbox_norm") or el.get("bbox") or el.get("box")
        if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
            continue
        try:
            x0, y0, x1, y1 = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
        except (TypeError, ValueError):
            continue
        conf = el.get("confidence")
        try:
            conf_f = float(conf) if conf is not None else None
        except (TypeError, ValueError):
            conf_f = None
        label = str(el.get("label") or el.get("name") or "component").strip()[:80]
        out.append(
            DetectedComponent(label=label, x0=x0, y0=y0, x1=x1, y1=y1, confidence=conf_f).clamped()
        )
    return out


def _http_json(
    method: str,
    url: str,
    *,
    token: str,
    body: dict,
    timeout: int = 120,
    anthropic: bool = False,
) -> Tuple[int, Any]:
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "s-mart-mail-intake-vl/1.0",
    }
    if anthropic:
        headers["x-api-key"] = token
        headers["anthropic-version"] = "2023-06-01"
    else:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8") if raw else "{}")
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {e.code} {method} {url}: {err_body}") from e


def detect_components_openai(
    image_bytes: bytes,
    *,
    mime: str,
    api_key: str,
    model: str,
    base_url: str,
) -> VlDetectResult:
    url = f"{base_url.rstrip('/')}/chat/completions"
    body = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _DETECT_SYSTEM},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Detect sellable components and return JSON.",
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": _data_url(image_bytes, mime)},
                    },
                ],
            },
        ],
    }
    _, data = _http_json("POST", url, token=api_key, body=body)
    choices = (data or {}).get("choices") or []
    content = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        content = str(msg.get("content") or "")
    parsed = _extract_json_object(content)
    comps = parse_components_payload(parsed)
    return VlDetectResult(
        ok=True,
        components=comps,
        provider="openai",
        model=model,
        notes=[f"detected={len(comps)}"],
        raw_preview=content[:400],
    )


def detect_components_anthropic(
    image_bytes: bytes,
    *,
    mime: str,
    api_key: str,
    model: str,
) -> VlDetectResult:
    url = "https://api.anthropic.com/v1/messages"
    media = mime if mime in ("image/jpeg", "image/png", "image/gif", "image/webp") else "image/jpeg"
    body = {
        "model": model,
        "max_tokens": 1024,
        "system": _DETECT_SYSTEM,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media,
                            "data": base64.standard_b64encode(image_bytes).decode("ascii"),
                        },
                    },
                    {
                        "type": "text",
                        "text": "Detect sellable components and return JSON only.",
                    },
                ],
            }
        ],
    }
    _, data = _http_json("POST", url, token=api_key, body=body, anthropic=True)
    content_blocks = (data or {}).get("content") or []
    text = ""
    for block in content_blocks:
        if isinstance(block, dict) and block.get("type") == "text":
            text += str(block.get("text") or "")
    parsed = _extract_json_object(text)
    comps = parse_components_payload(parsed)
    return VlDetectResult(
        ok=True,
        components=comps,
        provider="anthropic",
        model=model,
        notes=[f"detected={len(comps)}"],
        raw_preview=text[:400],
    )


def detect_components_stub(image_bytes: bytes) -> VlDetectResult:
    """Offline/dev: always one whole-image component (no multi crop)."""
    _ = image_bytes
    return VlDetectResult(
        ok=True,
        components=[
            DetectedComponent(label="stub-whole", x0=0.0, y0=0.0, x1=1.0, y1=1.0, confidence=1.0)
        ],
        provider="stub",
        model="stub",
        notes=["stub provider — single whole-image component"],
        skipped=False,
    )


def detect_components(
    image_bytes: bytes,
    *,
    filename: str = "",
    content_type: str = "",
) -> VlDetectResult:
    """Run VL detection. Returns skipped result when gated off / unkeyed."""
    if vl_explicitly_disabled():
        return VlDetectResult(
            ok=False,
            skipped=True,
            skip_reason="MAIL_INTAKE_VL_ENABLED off",
            provider=resolve_vl_provider(),
            model=resolve_vl_model(),
        )
    provider = resolve_vl_provider()
    if provider == "stub":
        return detect_components_stub(image_bytes)
    if provider == "cursor_agent":
        # Cloud agent results are queued, not awaited: this only reads a finished analysis (see agent_vl).
        from agent_vl import get_shared_vl

        detected, _ = get_shared_vl().detect_and_crop(
            image_bytes, filename=filename, content_type=content_type, source_attachment_id=""
        )
        return detected

    api_key = resolve_vl_api_key()
    if not api_key:
        return VlDetectResult(
            ok=False,
            skipped=True,
            skip_reason="no MAIL_INTAKE_VL_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY",
            provider=provider,
            model=resolve_vl_model(),
        )

    mime = _guess_mime(filename, content_type)
    model = resolve_vl_model()
    try:
        if provider == "anthropic":
            return detect_components_anthropic(
                image_bytes, mime=mime, api_key=api_key, model=model
            )
        # default openai-compatible
        return detect_components_openai(
            image_bytes,
            mime=mime,
            api_key=api_key,
            model=model,
            base_url=resolve_vl_base_url(),
        )
    except Exception as e:  # noqa: BLE001
        return VlDetectResult(
            ok=False,
            provider=provider,
            model=model,
            notes=[f"detect failed: {e}"[:300]],
            skip_reason=str(e)[:200],
        )


_DESCRIBE_SYSTEM = (
    "You fill eBay Sell Inventory listing fields for ONE used/surplus PC hardware item "
    "from its photo(s) and the seller's email text. Return ONLY compact JSON with these "
    "keys (use null when not determinable from a printed label, visible markings, or the "
    "email text; NEVER guess a part number, capacity, speed, weight or size; condition is the exception: always judge it from the photo):\n"
    '{"item_type": "laptop|ram|ssd|cpu|gpu|wifi|charger|other", '
    '"title": "<=80 chars, brand + model/spec + key attrs, no hype", '
    '"brand": null, "mpn": null, "upc": null, '
    '"aspects": {"<eBay item specific name>": ["value"]}, '
    '"condition_id": "one of NEW|NEW_OTHER|USED_EXCELLENT|USED_GOOD|USED_ACCEPTABLE|'
    'SELLER_REFURBISHED|FOR_PARTS_OR_NOT_WORKING (never null; USED_GOOD if unsure)", '
    '"condition_description": "visible wear/defects, what could not be verified, 1-2 sentences (never null)", '
    '"package": {"weight": {"value": 0, "unit": "OUNCE"}, '
    '"dimensions": {"length": 0, "width": 0, "height": 0, "unit": "INCH"}} '
    "or null unless weight/size is printed on the item or stated in the email; never estimate it}. "
    "Aspects: include every item specific eBay requires or recommends for the category "
    "(RAM: Brand, Type, Capacity, Speed, Form Factor, Number of Modules, Compatible "
    "Memory Type/Pins; SSD: Brand, Storage Capacity, Form Factor, Interface; Laptop: "
    "Brand, Model, Processor, RAM Size, SSD Capacity, Screen Size, Operating System ONLY if "
    "stated). Do not add an aspect without evidence."
)


def describe_item(
    image_bytes: bytes,
    *,
    context_text: str = "",
    item_type: str = "",
    filename: str = "",
    content_type: str = "",
) -> Dict[str, Any]:
    """One VL call -> listing-field JSON (see unit_envelope.build_unit_fields).

    Returns {} when VL is off / unkeyed / the call fails (never raises).
    """
    if not vl_enabled() or resolve_vl_provider() == "stub":
        return {}
    api_key = resolve_vl_api_key()
    if not api_key:
        return {}
    if resolve_vl_provider() == "cursor_agent":
        from agent_vl import get_shared_vl

        return get_shared_vl().describe(image_bytes, context_text=context_text, item_type=item_type)
    mime = _guess_mime(filename, content_type)
    model = resolve_vl_model()
    prompt = (
        f"item_type={item_type or 'unknown'}\nemail text:\n{(context_text or '')[:1500]}\n"
        "Return the JSON."
    )
    try:
        if resolve_vl_provider() == "anthropic":
            body = {
                "model": model,
                "max_tokens": 1024,
                "system": _DESCRIBE_SYSTEM,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": mime,
                                    "data": base64.standard_b64encode(image_bytes).decode("ascii"),
                                },
                            },
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            }
            _, data = _http_json(
                "POST", "https://api.anthropic.com/v1/messages",
                token=api_key, body=body, anthropic=True,
            )
            text = "".join(
                str(b.get("text") or "")
                for b in (data or {}).get("content") or []
                if isinstance(b, dict) and b.get("type") == "text"
            )
        else:
            body = {
                "model": model,
                "temperature": 0,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": _DESCRIBE_SYSTEM},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": _data_url(image_bytes, mime)}},
                        ],
                    },
                ],
            }
            _, data = _http_json(
                "POST", f"{resolve_vl_base_url()}/chat/completions",
                token=api_key, body=body,
            )
            choices = (data or {}).get("choices") or []
            text = str(((choices[0] or {}).get("message") or {}).get("content") or "") if choices else ""
        return _extract_json_object(text)
    except Exception:  # noqa: BLE001
        return {}


def crop_components(
    image_bytes: bytes,
    components: Sequence[DetectedComponent],
    *,
    source_attachment_id: str = "",
    padding: float = 0.03,
    min_side_px: int = 64,
) -> List[CropResult]:
    """Crop each component to JPEG bytes named crop_01.jpg … (desktop style)."""
    if Image is None:
        raise RuntimeError("Pillow (PIL) required for VL crop — pip install pillow")
    if not components:
        return []
    with Image.open(io.BytesIO(image_bytes)) as im:
        im = im.convert("RGB")
        w, h = im.size
        crops: List[CropResult] = []
        for i, raw in enumerate(components, start=1):
            c = raw.clamped()
            pad_x = padding * (c.x1 - c.x0)
            pad_y = padding * (c.y1 - c.y0)
            x0 = max(0, int((c.x0 - pad_x) * w))
            y0 = max(0, int((c.y0 - pad_y) * h))
            x1 = min(w, int((c.x1 + pad_x) * w))
            y1 = min(h, int((c.y1 + pad_y) * h))
            if x1 - x0 < min_side_px:
                mid = (x0 + x1) // 2
                x0 = max(0, mid - min_side_px // 2)
                x1 = min(w, x0 + min_side_px)
            if y1 - y0 < min_side_px:
                mid = (y0 + y1) // 2
                y0 = max(0, mid - min_side_px // 2)
                y1 = min(h, y0 + min_side_px)
            tile = im.crop((x0, y0, x1, y1))
            buf = io.BytesIO()
            tile.save(buf, format="JPEG", quality=92, optimize=True)
            crops.append(
                CropResult(
                    filename=f"crop_{i:02d}.jpg",
                    content_type="image/jpeg",
                    data=buf.getvalue(),
                    label=c.label,
                    bbox_norm=(c.x0, c.y0, c.x1, c.y1),
                    source_attachment_id=source_attachment_id,
                )
            )
        return crops


def detect_and_crop_multi(
    image_bytes: bytes,
    *,
    filename: str = "",
    content_type: str = "",
    source_attachment_id: str = "",
) -> Tuple[VlDetectResult, List[CropResult]]:
    """Detect; only return crops when ≥2 distinct components.

    One-or-zero detections → empty crop list (caller keeps original photo).
    """
    if resolve_vl_provider() == "cursor_agent" and not vl_explicitly_disabled():
        from agent_vl import get_shared_vl

        return get_shared_vl().detect_and_crop(
            image_bytes, filename=filename, content_type=content_type, source_attachment_id=source_attachment_id
        )
    detected = detect_components(
        image_bytes, filename=filename, content_type=content_type
    )
    if detected.skipped or not detected.ok:
        return detected, []
    if len(detected.components) < 2:
        detected.notes.append("single/no component — no multi crop")
        return detected, []
    try:
        crops = crop_components(
            image_bytes,
            detected.components,
            source_attachment_id=source_attachment_id,
        )
    except Exception as e:  # noqa: BLE001
        detected.ok = False
        detected.notes.append(f"crop failed: {e}"[:300])
        return detected, []
    detected.notes.append(f"cropped={len(crops)}")
    return detected, crops
