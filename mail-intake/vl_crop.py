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
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


# Soft dependency — Pillow required only when actually cropping.
try:
    from PIL import Image, ImageOps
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
    group_key: str = ""
    component_id: str = ""
    object_box: Tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    label_box: Optional[Tuple[float, float, float, float]] = None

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
            group_key=self.group_key,
            component_id=self.component_id,
            object_box=self.object_box,
            label_box=self.label_box,
        )


@dataclass
class CropResult:
    filename: str
    content_type: str
    data: bytes
    label: str
    bbox_norm: Tuple[float, float, float, float]
    source_attachment_id: str = ""
    group_key: str = ""
    component_id: str = ""
    object_box: Optional[Tuple[float, float, float, float]] = None
    label_box: Optional[Tuple[float, float, float, float]] = None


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
    groups: List[Dict[str, Any]] = field(default_factory=list)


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


def codex_cli_path() -> Optional[str]:
    return shutil.which(env("CODEX_CLI_BIN", "codex") or "codex")


def cline_cli_path() -> Optional[str]:
    return shutil.which(env("CLINE_CLI_BIN", "cline") or "cline")


def _cline_cli_child_env() -> Dict[str, str]:
    """Minimal child env; never leak S-Mart/eBay/Discord/database secrets to the CLI."""
    allow = {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME"}
    child = {k: v for k, v in os.environ.items() if k in allow and v}
    child.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    child["NO_COLOR"] = "1"
    child["CI"] = "1"
    child["TERM"] = "dumb"
    # Cline CLI refuses non-interactive runs in a folder that is not on its trusted list.
    child["CLINE_TRUST_WORKSPACE"] = "1"
    return child


def _parse_cline_json_output(text: str) -> str:
    """Pull the final assistant text out of `cline --json` NDJSON (run_result preferred)."""
    final = ""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        typ = obj.get("type")
        if typ == "run_result":
            reason = str(obj.get("finishReason") or "")
            answer = str(obj.get("text") or "").strip()
            if answer:
                final = answer
                if reason not in ("aborted", "error", "stopped"):
                    break
        elif typ == "agent_event":
            event = obj.get("event")
            if isinstance(event, dict) and event.get("type") == "done":
                answer = str(event.get("text") or "").strip()
                if answer and not final:
                    final = answer
    final = final or (text or "").strip()
    return re.sub(r"^\s*Submission recorded\s*(?:\([^)]*\))?\s*:?\s*", "", final, flags=re.IGNORECASE).strip()


def _cline_cli_model() -> str:
    return (env("CLINE_VISION_MODEL") or env("CLINE_CLI_MODEL") or "").strip()


def _run_cline_cli(
    prompt: str,
    *,
    system: str = "",
    model: str = "",
    provider: str = "",
    timeout_s: float = 300.0,
) -> str:
    """One `cline --json` agent turn; returns the final assistant text (argument array, no shell)."""
    binary = env("CLINE_CLI_BIN", "cline") or "cline"
    if not shutil.which(binary):
        raise RuntimeError(f"Cline CLI not found: {binary}")
    tmp = Path(tempfile.mkdtemp(prefix="s-mart-cline-"))
    argv = [binary, "--json", "--auto-approve", "true", "--retries", "1", "-t", str(int(timeout_s))]
    if env("CLINE_CLI_CONFIG"):
        argv += ["--config", env("CLINE_CLI_CONFIG")]
    if provider:
        argv += ["-P", provider]
    if model and model.lower() != "default":
        argv += ["-m", model]
    argv += ["--cwd", str(tmp)]
    if system:
        argv += ["-s", system]
    argv.append(prompt)
    try:
        try:
            p = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, cwd=str(tmp), env=_cline_cli_child_env(), start_new_session=True,
            )
        except OSError as e:
            raise RuntimeError(f"could not start Cline CLI: {type(e).__name__}") from e
        try:
            stdout, stderr = p.communicate(timeout=timeout_s + 30)
        except subprocess.TimeoutExpired:
            _kill_cline_process(p)
            raise RuntimeError(f"Cline CLI timed out after {int(timeout_s)}s")
        if p.returncode != 0:
            detail = (stderr or stdout or "").strip().splitlines() or ["no output"]
            raise RuntimeError(f"Cline CLI exit {p.returncode}: {detail[-1][:240]}")
        answer = _parse_cline_json_output(stdout)
        if answer:
            return answer
        detail = ((stderr or stdout or "").strip().splitlines() or ["no output"])[-1]
        raise RuntimeError(f"Cline CLI returned no answer: {detail[:240]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _kill_cline_process(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except OSError:
            pass


AI_GATEWAY_BASE_URL = "https://ai-gateway.vercel.sh/v1"
AI_GATEWAY_DEFAULT_VISION_MODEL = "meituan/longcat-2.5"


def resolve_vl_api_key() -> Optional[str]:
    """Prefer provider-native credentials. codex_cli uses the Codex login, not an API token."""
    provider = resolve_vl_provider()
    try:
        from role_settings import api_key_for as _stored_api_key
    except Exception:  # noqa: BLE001  (standalone/tests without role_settings)
        _stored_api_key = None

    if _stored_api_key is not None:
        stored = _stored_api_key(provider, os.environ)
        if stored:
            return stored
    if provider == "cursor_agent":
        return env("CURSOR_API_KEY")
    if provider == "cline":
        return env("CLINE_API_KEY")
    if provider == "ai_gateway":
        return env("AI_GATEWAY_API_KEY")
    if provider == "devin_agent":
        return env("DEVIN_API_KEY")
    if provider == "gemini":
        return env("GEMINI_API_KEY")
    if provider == "codex_cli":
        return "codex-cli" if codex_cli_path() else None
    if provider == "cline_cli":
        return "cline-cli" if cline_cli_path() else None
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
    if provider == "gemini":
        return env("GEMINI_MODEL") or "gemini-2.5-flash"
    if provider == "cline":
        return env("CLINE_MODEL") or "anthropic/claude-sonnet-4-6"
    if provider == "ai_gateway":
        return env("AI_GATEWAY_VISION_MODEL") or AI_GATEWAY_DEFAULT_VISION_MODEL
    if provider == "stub":
        return "stub"
    if provider == "cursor_agent":
        return env("CURSOR_AGENT_MODEL") or "cursor-default"
    if provider == "devin_agent":
        return env("DEVIN_AGENT_MODE") or "devin"
    if provider == "codex_cli":
        return env("CODEX_VISION_MODEL") or "codex-default"
    if provider == "cline_cli":
        return env("CLINE_VISION_MODEL") or env("CLINE_CLI_MODEL") or "cline-pass/glm-5.3-flash"
    return "gpt-4o-mini"


def resolve_vl_base_url() -> str:
    if resolve_vl_provider() == "ai_gateway":
        return (env("AI_GATEWAY_BASE_URL") or AI_GATEWAY_BASE_URL).rstrip("/")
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
        "codex_cli": codex_cli_path(),
        "codex_available": bool(codex_cli_path()),
        "cline_cli": cline_cli_path(),
        "cline_cli_available": bool(cline_cli_path()),
    }


_DETECT_SYSTEM = (
    "You localize distinct sellable PC hardware items in one photo "
    "(RAM sticks, SSDs, CPUs, GPUs, WiFi cards, chargers, laptops, desktops, etc.). "
    "Return ONLY compact JSON (no markdown): "
    '{"components":[{"label":"string","bbox_norm":[x0,y0,x1,y1],"confidence":0.0}]}. '
    "bbox_norm is normalized 0..1 relative to image width/height, origin top-left. "
    "Return ONE entry PER DISTINCT PHYSICAL ITEM: two separate RAM sticks are two "
    "entries with one box each, even if they look alike. Never merge several physical "
    "objects into a single entry, and never treat a 'pair', 'set', 'bunch', or 'lot' "
    "as one item. Return exactly one entry only when the photo shows literally one "
    "physical object (a single stick, or a single laptop/system); every whole machine "
    "(laptop/desktop) is always its own entry. Never invent parts that are not visible."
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


_RATE_LIMIT_RETRIES = 4
_sleep = time.sleep


def _http_json(
    method: str,
    url: str,
    *,
    token: str,
    body: dict,
    timeout: int = 0,
    anthropic: bool = False,
    gemini: bool = False,
    cline: bool = False,
) -> Tuple[int, Any]:
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "s-mart-mail-intake-vl/1.0",
    }
    if gemini:
        headers["x-goog-api-key"] = token
    elif cline:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-Response-Format"] = "openai"
    elif anthropic:
        headers["x-api-key"] = token
        headers["anthropic-version"] = "2023-06-01"
    else:
        headers["Authorization"] = f"Bearer {token}"
    timeout = timeout or int(env("MAIL_INTAKE_VL_HTTP_TIMEOUT") or 180)
    for attempt in range(_RATE_LIMIT_RETRIES + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8") if raw else "{}")
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")[:500]
            if e.code == 429 and attempt < _RATE_LIMIT_RETRIES:
                # Free AI Gateway models allow ~5 requests/minute; wait instead of dropping the photo.
                _sleep(15.0 * (attempt + 1))
                continue
            raise RuntimeError(f"HTTP {e.code} {method} {url}: {err_body}") from e
    raise RuntimeError(f"HTTP 429 {method} {url}: rate limited")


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


def detect_components_gemini(
    image_bytes: bytes,
    *,
    mime: str,
    api_key: str,
    model: str,
) -> VlDetectResult:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{urllib.parse.quote(model, safe='')}:generateContent"
    )
    media = mime if mime in ("image/jpeg", "image/png", "image/webp") else "image/jpeg"
    body = {
        "contents": [
            {
                "parts": [
                    {"text": _DETECT_SYSTEM + "\nReturn JSON only."},
                    {
                        "inlineData": {
                            "mimeType": media,
                            "data": base64.standard_b64encode(image_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    _, data = _http_json("POST", url, token=api_key, body=body, gemini=True)
    candidates = (data or {}).get("candidates") or []
    text = ""
    if candidates and isinstance(candidates[0], dict):
        content = candidates[0].get("content") or {}
        parts = content.get("parts") or []
        text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict))
    parsed = _extract_json_object(text)
    comps = parse_components_payload(parsed)
    return VlDetectResult(
        ok=True,
        components=comps,
        provider="gemini",
        model=model,
        notes=[f"detected={len(comps)}"],
        raw_preview=text[:400],
    )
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


def detect_components_cline(
    image_bytes: bytes,
    *,
    mime: str,
    api_key: str,
    model: str,
) -> VlDetectResult:
    url = "https://api.cline.bot/api/v1/chat/completions"
    body = {
        "model": model,
        "temperature": 0,
        "stream": False,
        "messages": [
            {"role": "system", "content": _DETECT_SYSTEM},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Detect sellable components and return JSON."},
                    {"type": "image_url", "image_url": {"url": _data_url(image_bytes, mime)}},
                ],
            },
        ],
    }
    _, data = _http_json("POST", url, token=api_key, body=body, cline=True)
    choices = (data or {}).get("choices") or []
    content = ""
    if choices and isinstance(choices[0], dict):
        content = str((choices[0].get("message") or {}).get("content") or "")
    parsed = _extract_json_object(content)
    comps = parse_components_payload(parsed)
    return VlDetectResult(
        ok=True,
        components=comps,
        provider="cline",
        model=model,
        notes=[f"detected={len(comps)}"],
        raw_preview=content[:400],
    )


def detect_components_cline_cli(
    image_bytes: bytes,
    *,
    mime: str = "",
    filename: str = "",
) -> VlDetectResult:
    """Detect components through the local Cline CLI (its own login, no Cline credits).

    Writes the photo into a temp cwd and asks the agent to read it and return JSON;
    the model must be vision-capable (e.g. a Claude/GPT model in the CLI's config).
    """
    model = resolve_vl_model()
    ext = _guess_mime(filename, mime).split("/")[-1] or "jpg"
    if ext == "jpeg":
        ext = "jpg"
    tmp = Path(tempfile.mkdtemp(prefix="s-mart-cline-vl-"))
    photo = tmp / f"photo.{ext}"
    photo.write_bytes(image_bytes)
    prompt = (
        "Read the image file at ./" + photo.name + " and localize distinct sellable PC hardware items.\n"
        "Return ONLY the compact JSON (no markdown, no extra explanation)."
    )
    try:
        text = _run_cline_cli(prompt, system=_DETECT_SYSTEM, model=model, provider=env("CLINE_CLI_PROVIDER", ""))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    comps = parse_components_payload(_extract_json_object(text))
    return VlDetectResult(
        ok=True,
        components=comps,
        provider="cline_cli",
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
    if provider in ("cursor_agent", "devin_agent"):
        # Cloud agent results are queued, not awaited: this only reads a finished analysis (see agent_vl).
        from agent_vl import get_shared_vl

        detected, _ = get_shared_vl().detect_and_crop(
            image_bytes, filename=filename, content_type=content_type, source_attachment_id=""
        )
        return detected
    if provider == "codex_cli":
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
            skip_reason="no MAIL_INTAKE_VL_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY / GEMINI_API_KEY / CLINE_API_KEY / AI_GATEWAY_API_KEY",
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
        if provider == "gemini":
            return detect_components_gemini(
                image_bytes, mime=mime, api_key=api_key, model=model
            )
        if provider == "cline":
            return detect_components_cline(
                image_bytes, mime=mime, api_key=api_key, model=model
            )
        if provider == "cline_cli":
            return detect_components_cline_cli(image_bytes, mime=mime, filename=filename)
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
    group_key: str = "",
) -> Dict[str, Any]:
    """One VL call -> listing-field JSON (see unit_envelope.build_unit_fields).

    Returns {} when VL is off / unkeyed / the call fails (never raises).
    """
    if not vl_enabled() or resolve_vl_provider() == "stub":
        return {}
    api_key = resolve_vl_api_key()
    if not api_key:
        return {}
    if resolve_vl_provider() in ("cursor_agent", "devin_agent", "codex_cli"):
        from agent_vl import get_shared_vl

        return get_shared_vl().describe(image_bytes, context_text=context_text, item_type=item_type, group_key=group_key)
    mime = _guess_mime(filename, content_type)
    model = resolve_vl_model()
    prompt = (
        f"item_type={item_type or 'unknown'}\nemail text:\n{(context_text or '')[:1500]}\n"
        "Return the JSON."
    )
    try:
        if resolve_vl_provider() == "cline_cli":
            return describe_item_cline_cli(
                image_bytes, mime=mime, context_text=context_text, item_type=item_type
            )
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


def describe_item_cline_cli(
    image_bytes: bytes,
    *,
    mime: str,
    context_text: str = "",
    item_type: str = "",
) -> Dict[str, Any]:
    """List-field JSON for one item through the local Cline CLI (vision-capable model needed)."""
    model = resolve_vl_model()
    ext = mime.split("/")[-1] or "jpg"
    if ext == "jpeg":
        ext = "jpg"
    tmp = Path(tempfile.mkdtemp(prefix="s-mart-cline-desc-"))
    photo = tmp / f"photo.{ext}"
    photo.write_bytes(image_bytes)
    prompt = (
        f"item_type={item_type or 'unknown'}\nemail text:\n{(context_text or '')[:1500]}\n"
        f"Read the image file at ./{photo.name} and fill the listing fields. Return ONLY the JSON."
    )
    try:
        text = _run_cline_cli(prompt, system=_DESCRIBE_SYSTEM, model=model, provider=env("CLINE_CLI_PROVIDER", ""))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return _extract_json_object(text)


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
        im = ImageOps.exif_transpose(im).convert("RGB")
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
                    group_key=c.group_key,
                    component_id=c.component_id,
                    object_box=c.object_box,
                    label_box=c.label_box,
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
    if resolve_vl_provider() in ("cursor_agent", "devin_agent", "codex_cli") and not vl_explicitly_disabled():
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
