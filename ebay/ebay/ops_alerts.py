"""One short line to #agent-alerts for real infrastructure failures (stdlib only, never raises).

Canonical copy: ``ebay/ebay/ops_alerts.py``; ``mail-intake/ops_alerts.py`` is a byte-identical vendored copy
(``scripts/test-all.sh`` fails when they differ).

The Discord gateway does the real de-duplication and rate limiting (``POST /v1/alert``, loopback + bearer); this
module only keeps a small in-process dedupe so a tight retry loop does not hammer it. When the gateway predates
``/v1/alert`` (404), the line goes to ``/v1/notify`` for the #agent-alerts channel instead.

Environment (names only): ``OPS_ALERTS`` (``0`` disables), ``OPS_ALERTS_URL`` / ``DISCORD_GATEWAY_NOTIFY_URL``,
``DISCORD_CHANNEL_BEARER``, ``DISCORD_CHANNEL_AGENT_ALERTS``, ``OPS_ALERTS_LOCAL_DEDUPE_SEC``.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

DEFAULT_URL = "http://127.0.0.1:8787/v1/alert"
DEFAULT_ALERTS_CHANNEL = "1000000000000000005"
CHANNELS = {
    "inventory": ("DISCORD_CHANNEL_INVENTORY", "1000000000000000003"),
    "listings": ("DISCORD_CHANNEL_LISTINGS", "1000000000000000002"),
    "orders-cs": ("DISCORD_CHANNEL_ORDERS_CS", "1000000000000000004"),
    "agent-alerts": ("DISCORD_CHANNEL_AGENT_ALERTS", DEFAULT_ALERTS_CHANNEL),
    "approvals": ("DISCORD_CHANNEL_APPROVALS", "1000000000000000006"),
}
MAX_LINE = 240

Transport = Callable[[str, Dict[str, str], bytes, float], Tuple[int, str]]

_SECRET_RES = (
    re.compile(r"(?i)(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b(token|secret|password|api[_-]?key|authorization)\b\s*[=:]\s*\S+"),
    re.compile(r"\b[A-Za-z0-9_-]{32,}\b"),
)
_last_sent: Dict[str, float] = {}


def _http(url: str, headers: Dict[str, str], body: bytes, timeout: float) -> Tuple[int, str]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (loopback by default)
            return r.status, r.read(2000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(500).decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 0, f"{type(e).__name__}: {str(e)[:120]}"


def one_line(text: Any, limit: int = MAX_LINE) -> str:
    """Collapse to a single line, strip anything that looks like a credential, cap the length."""
    s = re.sub(r"\s+", " ", str(text if text is not None else "")).strip()
    for rx in _SECRET_RES:
        s = rx.sub(lambda m: (m.group(1) + " [redacted]") if m.lastindex and m.group(1).lower() in {"bearer", "basic"} else "[redacted]", s)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _alert_url(environ: Mapping[str, str]) -> str:
    explicit = (environ.get("OPS_ALERTS_URL") or "").strip()
    if explicit:
        return explicit
    notify = (environ.get("DISCORD_GATEWAY_NOTIFY_URL") or environ.get("MAIL_INTAKE_DISCORD_NOTIFY_URL") or "").strip()
    if notify:
        return re.sub(r"/v1/notify/?$", "/v1/alert", notify)
    return DEFAULT_URL


def enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = environ if environ is not None else os.environ
    return (env.get("OPS_ALERTS") or "1").strip().lower() not in {"0", "false", "no", "off"}


def alert(
    source: str,
    message: Any,
    *,
    kind: str = "error",
    key: str = "",
    level: str = "error",
    environ: Optional[Mapping[str, str]] = None,
    transport: Optional[Transport] = None,
    now: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Send one line. ``key`` groups repeats (same key = same incident). Returns ``{sent, why}``; never raises."""
    env = environ if environ is not None else os.environ
    try:
        if not enabled(env):
            return {"sent": False, "why": "disabled"}
        bearer = (env.get("DISCORD_CHANNEL_BEARER") or "").strip()
        if not bearer:
            return {"sent": False, "why": "DISCORD_CHANNEL_BEARER unset"}
        text = one_line(message)
        src = re.sub(r"[^a-z0-9_.-]", "", str(source).lower())[:24] or "app"
        incident = key or f"{src}:{kind}:{text[:60]}"
        window = float(env.get("OPS_ALERTS_LOCAL_DEDUPE_SEC") or 120)
        t = now()
        prev = _last_sent.get(incident)
        if prev is not None and t - prev < window:
            return {"sent": False, "why": "local_dedupe"}
        _last_sent[incident] = t
        if len(_last_sent) > 500:
            for k in sorted(_last_sent, key=lambda x: _last_sent[x])[:250]:
                _last_sent.pop(k, None)
        send = transport or _http
        headers = {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"}
        payload = {"source": src, "kind": kind, "key": incident, "level": level, "text": text}
        status, body = send(_alert_url(env), headers, json.dumps(payload).encode("utf-8"), 3.0)
        if status == 404:
            channel = (env.get("DISCORD_CHANNEL_AGENT_ALERTS") or DEFAULT_ALERTS_CHANNEL).strip()
            line = f"[{src}] {text}"
            fallback = re.sub(r"/v1/alert/?$", "/v1/notify", _alert_url(env))
            status, body = send(fallback, headers, json.dumps({"channel_id": channel, "content": line}).encode("utf-8"), 3.0)
        return {"sent": 200 <= status < 300, "why": "" if 200 <= status < 300 else f"http {status}: {body[:80]}"}
    except Exception as e:  # noqa: BLE001 - alerting must never break the caller
        return {"sent": False, "why": f"{type(e).__name__}: {str(e)[:80]}"}


def reset_local_state() -> None:
    _last_sent.clear()


def units_failure_hook(source: str = "units-api", **kw: Any) -> Callable[[str, str, str, int, str], None]:
    """``UnitResolver(on_failure=...)`` callback: one line per distinct failure kind/status (the gateway dedupes the rest)."""

    def hook(kind: str, method: str, path: str, status: int, detail: str) -> None:
        path_short = re.sub(r"/units/[^/]+", "/units/{id}", path)
        what = {"5xx": f"HTTP {status}", "4025": f"json_valid 4025 not recoverable (HTTP {status})", "network": "unreachable"}.get(kind, kind)
        alert(source, f"{method} {path_short} {what}: {detail}", kind=kind, key=f"units:{kind}:{status}:{method}", **kw)

    return hook


def channel_post(
    channel: str,
    content: Any,
    *,
    environ: Optional[Mapping[str, str]] = None,
    transport: Optional[Transport] = None,
    now: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Post one line to a named channel (``orders-cs``, ``inventory``, ...) through the gateway's loopback ``/v1/notify``.

    For business notices (new order, buyer question needing a human), not for failures: failures go through ``alert``.
    The same text inside the local dedupe window is not sent twice. Never raises.
    """
    env = environ if environ is not None else os.environ
    try:
        if not enabled(env):
            return {"sent": False, "why": "disabled"}
        bearer = (env.get("DISCORD_CHANNEL_BEARER") or "").strip()
        if not bearer:
            return {"sent": False, "why": "DISCORD_CHANNEL_BEARER unset"}
        env_name, default_id = CHANNELS.get(channel, ("", ""))
        channel_id = ((env.get(env_name) if env_name else "") or default_id or channel).strip()
        text = one_line(content, 600)
        incident = f"post:{channel}:{text}"
        t = now()
        prev = _last_sent.get(incident)
        if prev is not None and t - prev < float(env.get("OPS_ALERTS_LOCAL_DEDUPE_SEC") or 120):
            return {"sent": False, "why": "local_dedupe"}
        _last_sent[incident] = t
        send = transport or _http
        notify = re.sub(r"/v1/alert/?$", "/v1/notify", _alert_url(env))
        headers = {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"}
        status, body = send(notify, headers, json.dumps({"channel_id": channel_id, "content": text}).encode("utf-8"), 5.0)
        return {"sent": 200 <= status < 300, "why": "" if 200 <= status < 300 else f"http {status}: {body[:80]}"}
    except Exception as e:  # noqa: BLE001
        return {"sent": False, "why": f"{type(e).__name__}: {str(e)[:80]}"}
