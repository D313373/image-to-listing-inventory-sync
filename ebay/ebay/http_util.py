from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


def api_base() -> str:
    import os

    env = os.environ.get("EBAY_ENV", "production").strip().lower()
    mock = os.environ.get("EBAY_MOCK_URL", "").strip().rstrip("/")
    if env == "mock":
        return mock or "http://127.0.0.1:8765"
    if env == "sandbox":
        return "https://api.sandbox.ebay.com"
    return "https://api.ebay.com"


ALERT_STATUSES = frozenset({401, 403, 429})


def alert_failure(method: str, url: str, status: int, payload: Any) -> None:
    """One short #agent-alerts line for an eBay outage-class response (5xx, 429, 401/403, network); never raises."""
    if not (status == 0 or status >= 500 or status in ALERT_STATUSES):
        return
    try:
        from . import ops_alerts
    except ImportError:
        return

    err_id, msg = "", ""
    errs = payload.get("errors") if isinstance(payload, dict) else None
    if isinstance(errs, list) and errs and isinstance(errs[0], dict):
        err_id = str(errs[0].get("errorId") or "")
        msg = str(errs[0].get("message") or errs[0].get("longMessage") or "")
    elif isinstance(payload, dict):
        msg = str(payload.get("raw") or payload.get("error") or "")
    path = url.split("?")[0].replace("https://", "").replace("http://", "")
    host, _, rest = path.partition("/")
    what = f"HTTP {status}" if status else "unreachable"
    ops_alerts.alert(
        "ebay",
        f"{method.upper()} /{rest[:70]} {what}" + (f" errorId {err_id}" if err_id else "") + (f": {msg[:100]}" if msg else ""),
        key=f"ebay:{status}:{err_id}:{'/'.join(rest.split('/')[:4])}",
    )


def request_json(
    method: str,
    path: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
    content_language: str = "en-US",
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    url = path if path.startswith("http") else f"{api_base()}{path}"
    data = None if body is None else json.dumps(body).encode()
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Content-Language": content_language,
    }
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = resp.read().decode()
            payload = json.loads(raw) if raw.strip() else {}
            return resp.status, payload
    except urllib.error.HTTPError as err:
        raw = err.read().decode(errors="replace")
        try:
            payload = json.loads(raw) if raw.strip() else {"raw": raw}
        except json.JSONDecodeError:
            payload = {"raw": raw}
        alert_failure(method, url, err.code, payload)
        return err.code, payload
    except (urllib.error.URLError, OSError) as err:
        alert_failure(method, url, 0, {"raw": f"{type(err).__name__}: {err}"})
        raise
