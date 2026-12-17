"""Shared eBay OAuth code exchange + pending-state helpers for hosted callback."""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from dotenv import load_dotenv

SCOPES = [
    "https://api.ebay.com/oauth/api_scope",
    "https://api.ebay.com/oauth/api_scope/sell.inventory",
    "https://api.ebay.com/oauth/api_scope/sell.account",
    "https://api.ebay.com/oauth/api_scope/sell.fulfillment",
    "https://api.ebay.com/oauth/api_scope/sell.logistics",
    "https://api.ebay.com/oauth/api_scope/sell.marketing",
]

PUBLIC_CALLBACK = "https://api.example.com/oauth/ebay/callback"
PUBLIC_DECLINED = "https://api.example.com/oauth/ebay/declined"
AGENT_CALLBACK_PATH = "/oauth/ebay/agent/callback"


def tools_dir() -> Path:
    return Path(__file__).resolve().parent


def merchant_root() -> Path:
    return tools_dir().parent


def load_env() -> None:
    load_dotenv(tools_dir() / ".env")
    load_dotenv(merchant_root() / ".env")


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def upsert_env(key: str, value: str) -> None:
    path = tools_dir() / ".env"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    out: list[str] = []
    found = False
    for line in lines:
        if line.startswith(f"{key}=") or line.startswith(f"#{key}="):
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.environ[key] = value


def oauth_dir() -> Path:
    from ms_paths import ebay_oauth

    d = ebay_oauth(merchant_root())
    d.mkdir(parents=True, exist_ok=True)
    return d


def pending_path() -> Path:
    return oauth_dir() / "pending.json"


def done_path() -> Path:
    return oauth_dir() / "done.json"


def begin_pending(runame: str) -> tuple[str, str]:
    """Create pending state; returns (state, consent_url)."""
    state = secrets.token_urlsafe(16)
    client_id = _env("EBAY_CLIENT_ID")
    q = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": runame,
            "scope": " ".join(SCOPES),
            "state": state,
            "prompt": "login",
        }
    )
    url = f"https://auth.ebay.com/oauth2/authorize?{q}"
    pending_path().write_text(
        json.dumps(
            {
                "state": state,
                "runame": runame,
                "created_at": time.time(),
                "consent_url": url,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    if done_path().is_file():
        done_path().unlink()
    return state, url


def read_pending() -> dict:
    if not pending_path().is_file():
        return {}
    try:
        return json.loads(pending_path().read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def exchange_code(*, client_id: str, client_secret: str, runame: str, code: str) -> dict:
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    code_decoded = urllib.parse.unquote(code)
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code_decoded,
            "redirect_uri": runame,
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.ebay.com/identity/v1/oauth2/token",
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {basic}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")
        raise RuntimeError(f"token exchange HTTP {err.code}: {detail}") from err


def complete_with_code(code: str, got_state: str = "") -> dict:
    """Validate pending state, exchange code, save refresh token. Returns result dict."""
    load_env()
    pending = read_pending()
    if not pending:
        return {
            "ok": False,
            "error": "no_pending_consent",
            "hint": "Run py -3.11 tools/ebay_oauth_consent.py on the warehouse PC first",
        }
    expect = pending.get("state") or ""
    if got_state and expect and got_state != expect:
        return {"ok": False, "error": "state_mismatch"}
    runame = (pending.get("runame") or _env("EBAY_RUNAME")).strip()
    client_id = _env("EBAY_CLIENT_ID")
    client_secret = _env("EBAY_CLIENT_SECRET")
    if not runame or not client_id or not client_secret:
        return {"ok": False, "error": "missing_credentials"}
    try:
        tokens = exchange_code(
            client_id=client_id,
            client_secret=client_secret,
            runame=runame,
            code=code,
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    refresh = tokens.get("refresh_token") or ""
    if not refresh:
        return {"ok": False, "error": f"no_refresh_token: {tokens}"}
    upsert_env("EBAY_REFRESH_TOKEN", refresh)
    upsert_env("EBAY_RUNAME", runame)
    result = {
        "ok": True,
        "refresh_token_len": len(refresh),
        "access_expires_in": tokens.get("expires_in"),
        "html": (
            "<h1>S-Mart: eBay connected</h1>"
            "<p>Refresh token saved on the warehouse PC. You can close this tab.</p>"
        ),
    }
    done_path().write_text(json.dumps(result, indent=2), encoding="utf-8")
    if pending_path().is_file():
        pending_path().unlink()
    return result
