from __future__ import annotations

import base64
import os
import time
from typing import Any

import urllib.error
import urllib.parse
import urllib.request
import json


class EbayAuthError(RuntimeError):
    pass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _alert_auth(detail: str) -> None:
    try:
        from . import ops_alerts

        ops_alerts.alert("ebay", f"OAuth {detail}", key="ebay:oauth")
    except Exception:  # noqa: BLE001 - alerting never changes the auth error
        pass


def credentials_present() -> bool:
    return bool(
        _env("EBAY_CLIENT_ID")
        and _env("EBAY_CLIENT_SECRET")
        and _env("EBAY_REFRESH_TOKEN")
    )


def _token_url() -> str:
    env = _env("EBAY_ENV", "production").lower()
    mock = _env("EBAY_MOCK_URL").rstrip("/")
    if env == "mock":
        return f"{mock or 'http://127.0.0.1:8765'}/identity/v1/oauth2/token"
    if env == "sandbox":
        return "https://api.sandbox.ebay.com/identity/v1/oauth2/token"
    return "https://api.ebay.com/identity/v1/oauth2/token"


_cache: dict[str, Any] = {"access_token": "", "expires_at": 0.0}


def get_user_access_token(force: bool = False) -> str:
    if not credentials_present():
        raise EbayAuthError(
            "eBay credentials missing. After developer account approval, set "
            "EBAY_CLIENT_ID, EBAY_CLIENT_SECRET, and EBAY_REFRESH_TOKEN in tools/.env "
            "(see tools/EBAY_SETUP.txt)."
        )

    now = time.time()
    if not force and _cache["access_token"] and now < float(_cache["expires_at"]) - 60:
        return str(_cache["access_token"])

    client_id = _env("EBAY_CLIENT_ID")
    client_secret = _env("EBAY_CLIENT_SECRET")
    refresh = _env("EBAY_REFRESH_TOKEN")
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            # Omit sell.logistics unless EBAY_INCLUDE_LOGISTICS_SCOPE=true —
            # that scope is limited-release and causes invalid_scope on refresh
            # when the app is not enabled for Logistics API.
            "scope": " ".join(
                [
                    "https://api.ebay.com/oauth/api_scope/sell.inventory",
                    "https://api.ebay.com/oauth/api_scope/sell.account",
                    "https://api.ebay.com/oauth/api_scope/sell.fulfillment",
                    "https://api.ebay.com/oauth/api_scope/sell.marketing",
                    *(
                        ["https://api.ebay.com/oauth/api_scope/sell.logistics"]
                        if _env("EBAY_INCLUDE_LOGISTICS_SCOPE").lower()
                        in {"1", "true", "yes", "on"}
                        else []
                    ),
                    "https://api.ebay.com/oauth/api_scope",
                ]
            ),
        }
    ).encode()

    req = urllib.request.Request(
        _token_url(),
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {basic}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")
        _alert_auth(f"token refresh failed HTTP {err.code}: {detail}")
        raise EbayAuthError(f"eBay token refresh failed HTTP {err.code}: {detail}") from err

    token = payload.get("access_token")
    if not token:
        raise EbayAuthError(f"eBay token response missing access_token: {payload}")
    _cache["access_token"] = token
    _cache["expires_at"] = now + float(payload.get("expires_in", 7200))
    return str(token)


def get_app_token() -> str:
    """Client-credentials token for Browse/search (competitive pricing)."""
    if not (_env("EBAY_CLIENT_ID") and _env("EBAY_CLIENT_SECRET")):
        raise EbayAuthError("EBAY_CLIENT_ID / EBAY_CLIENT_SECRET required for Browse pricing")

    client_id = _env("EBAY_CLIENT_ID")
    client_secret = _env("EBAY_CLIENT_SECRET")
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "scope": "https://api.ebay.com/oauth/api_scope",
        }
    ).encode()
    req = urllib.request.Request(
        _token_url(),
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {basic}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode())
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")
        _alert_auth(f"app token failed HTTP {err.code}: {detail}")
        raise EbayAuthError(f"eBay app token failed HTTP {err.code}: {detail}") from err
    token = payload.get("access_token")
    if not token:
        raise EbayAuthError(f"eBay app token missing: {payload}")
    return str(token)
