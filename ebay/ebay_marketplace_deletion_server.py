#!/usr/bin/env python3
"""eBay Marketplace Account Deletion notification endpoint (challenge + ACK).

Production App IDs stay disabled until this compliance endpoint is verified
(or you formally opt out). S-Mart runs it locally and exposes HTTPS via
cloudflared (already installed on this machine).

Quick start:
  py -3.11 tools\\ebay_marketplace_deletion_server.py --tunnel

Then paste the printed Endpoint URL + Verification Token into:
  developer.ebay.com → Application Keys → Notifications (next to Production App ID)
  → Marketplace Account Deletion → Save

Env (tools/.env):
  EBAY_MARKETPLACE_DELETION_VERIFICATION_TOKEN=...
  EBAY_MARKETPLACE_DELETION_ENDPOINT=https://..../ebay/marketplace-deletion
  EBAY_MARKETPLACE_DELETION_PORT=8766
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from dotenv import load_dotenv

PATH = "/ebay/marketplace-deletion"
# Separate agent webhook: api.example.com (eBay-facing) forwards POSTs here.
AGENT_PATH = "/ebay/agent/marketplace-deletion"
# OAuth callback agent: api.example.com/oauth/ebay/callback forwards here.
OAUTH_AGENT_PATH = "/oauth/ebay/agent/callback"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,80}$")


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
    """Create/update a KEY=value line in tools/.env."""
    path = tools_dir() / ".env"
    lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()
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
        out.append(f"# eBay marketplace account deletion compliance")
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.environ[key] = value


def ensure_verification_token() -> str:
    token = _env("EBAY_MARKETPLACE_DELETION_VERIFICATION_TOKEN")
    if token and TOKEN_RE.fullmatch(token):
        return token
    token = secrets.token_hex(24)  # 48 chars, alphanumeric
    upsert_env("EBAY_MARKETPLACE_DELETION_VERIFICATION_TOKEN", token)
    return token


def ensure_forward_token() -> str:
    """Shared secret for api.example.com → desktop agent forward."""
    token = _env("EBAY_DELETION_FORWARD_TOKEN")
    if token and len(token) >= 24:
        return token
    token = secrets.token_urlsafe(32)
    upsert_env("EBAY_DELETION_FORWARD_TOKEN", token)
    return token


def _run_purge(payload: object, *, source: str = "local") -> dict:
    """Enqueue full notification, then deterministically purge (no Cursor agent)."""
    tools = Path(__file__).resolve().parent
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    from ebay.deletion_queue import enqueue, process_pending

    body = payload if isinstance(payload, dict) else {"raw": payload}
    enqueue(merchant_root(), body, source=source)
    # Process this job (and any backlog) immediately while we're up.
    local = process_pending(merchant_root())
    units: list = []
    for item in local.get("processed") or []:
        units.extend(item.get("units") or [])
    return {
        "ok": bool(local.get("ok")),
        "units": units,
        "rows_changed": sum(
            1 for _ in (local.get("processed") or [])
        ),  # coarse; detailed in done/
        "pending_left": local.get("pending_left"),
        "errors": local.get("errors"),
        "drain_hint": "run_intake also drains host queue on start",
    }


def _authorized_forward(handler: BaseHTTPRequestHandler) -> bool:
    expected = ensure_forward_token()
    auth = (handler.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer ") and auth[7:].strip() == expected:
        return True
    alt = (handler.headers.get("X-S-Mart-Forward-Token") or "").strip()
    return alt == expected


# Mutable public endpoint used in challenge hash (must match portal exactly).
PUBLIC_ENDPOINT = ""


def challenge_response(challenge_code: str, verification_token: str, endpoint: str) -> str:
    payload = f"{challenge_code}{verification_token}{endpoint}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _redact_deletion_payload(payload: object) -> object:
    """Keep topic/metadata; strip username/userId/eiasToken from notification data."""
    if not isinstance(payload, dict):
        return {"type": type(payload).__name__}
    out: dict = {}
    meta = payload.get("metadata")
    if isinstance(meta, dict):
        out["metadata"] = {
            k: meta.get(k)
            for k in ("topic", "schemaVersion", "deprecated")
            if k in meta
        }
    note = payload.get("notification")
    if isinstance(note, dict):
        data = note.get("data") if isinstance(note.get("data"), dict) else {}
        out["notification"] = {
            "data_keys": sorted(data.keys()) if data else [],
            "pii_redacted": True,
        }
    elif "raw" in payload:
        out["raw_bytes"] = len(str(payload.get("raw") or ""))
    else:
        out["keys"] = sorted(payload.keys())
    return out


def notifications_log() -> Path:
    from ms_paths import marketplace_deletion

    d = marketplace_deletion(merchant_root())
    d.mkdir(parents=True, exist_ok=True)
    return d / "notifications.jsonl"


class Handler(BaseHTTPRequestHandler):
    server_version = "SMartEbayDeletion/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sys.stderr.write(f"[{ts}] [ebay-deletion] {self.address_string()} {fmt % args}\n")

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        # Agent health (no eBay challenge — challenge stays on api.example.com)
        if path == AGENT_PATH:
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "s-mart-deletion-agent",
                    "accepts": "POST JSON eBay MARKETPLACE_ACCOUNT_DELETION body",
                    "auth": "Authorization: Bearer <EBAY_DELETION_FORWARD_TOKEN>",
                },
            )
            return

        if path == OAUTH_AGENT_PATH:
            # Optional: Hostinger may GET-proxy with query; prefer POST with Bearer.
            qs = urllib.parse.parse_qs(parsed.query)
            if not (qs.get("code") or [""])[0]:
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "s-mart-oauth-agent",
                        "accepts": "POST JSON {code,state} with Bearer token",
                        "path": OAUTH_AGENT_PATH,
                    },
                )
                return
            if not _authorized_forward(self):
                self._send_json(401, {"error": "unauthorized"})
                return
            from ebay_oauth_exchange import complete_with_code

            result = complete_with_code(
                (qs.get("code") or [""])[0],
                (qs.get("state") or [""])[0],
            )
            if result.get("ok"):
                self._send_html(200, result.get("html") or "<h1>OK</h1>")
            else:
                self._send_json(400, result)
            return

        if path != PATH:
            self._send_json(404, {"error": "not_found"})
            return
        qs = urllib.parse.parse_qs(parsed.query)
        challenge = (qs.get("challenge_code") or [""])[0]
        if not challenge:
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "s-mart-ebay-marketplace-deletion",
                    "endpoint": PUBLIC_ENDPOINT or "(set EBAY_MARKETPLACE_DELETION_ENDPOINT)",
                    "hint": "eBay GET ?challenge_code=... expected for verification",
                    "agent_path": AGENT_PATH,
                },
            )
            return
        token = ensure_verification_token()
        endpoint = PUBLIC_ENDPOINT or _env("EBAY_MARKETPLACE_DELETION_ENDPOINT")
        if not endpoint:
            self._send_json(
                500,
                {
                    "error": "endpoint_not_configured",
                    "hint": "Set EBAY_MARKETPLACE_DELETION_ENDPOINT to the public HTTPS URL",
                },
            )
            return
        resp = challenge_response(challenge, token, endpoint)
        print(
            f"[ebay-deletion] challenge ok endpoint={endpoint!r} "
            f"hash={resp[:12]}…"
        )
        self._send_json(200, {"challengeResponse": resp})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            payload = {"raw": raw.decode("utf-8", errors="replace")}

        # OAuth code forward from api.example.com (HTTPS RuName callback).
        if path == OAUTH_AGENT_PATH:
            if not _authorized_forward(self):
                self._send_json(401, {"error": "unauthorized"})
                return
            from ebay_oauth_exchange import complete_with_code

            code = ""
            got_state = ""
            if isinstance(payload, dict):
                code = str(payload.get("code") or "")
                got_state = str(payload.get("state") or "")
            result = complete_with_code(code, got_state)
            status = 200 if result.get("ok") else 400
            # Prefer HTML for browser display when Hostinger relays it
            if result.get("html") and result.get("ok"):
                self._send_html(status, result["html"])
            else:
                self._send_json(status, result)
            return

        # Forwarded from api.example.com — requires shared secret (not eBay challenge).
        if path == AGENT_PATH:
            if not _authorized_forward(self):
                self._send_json(401, {"error": "unauthorized"})
                return
            source = "api_forward"
        elif path == PATH:
            source = "direct_ebay_or_local"
        else:
            self._send_json(404, {"error": "not_found"})
            return

        purge_result: dict = {}
        try:
            purge_result = _run_purge(payload, source=source)
            print(
                f"[ebay-deletion] queued+purge source={source} units={purge_result.get('units')} "
                f"pending_left={purge_result.get('pending_left')}"
            )
        except Exception as exc:
            purge_result = {"ok": False, "error": str(exc)}
            print(f"[ebay-deletion] purge failed: {exc}", file=sys.stderr)

        safe = _redact_deletion_payload(payload)
        record = {
            "received_at": datetime.now().isoformat(timespec="seconds"),
            "source": source,
            "headers": {
                k: v
                for k, v in self.headers.items()
                if k.lower()
                in {"content-type", "user-agent", "x-ebay-signature"}
            },
            "notification": safe,
            "action": "purged_buyer_pii_and_ack",
            "purge": {
                "ok": purge_result.get("ok"),
                "units": purge_result.get("units"),
                "rows_changed": purge_result.get("rows_changed"),
                "label_files_removed_count": len(
                    purge_result.get("label_files_removed") or []
                ),
                "error": purge_result.get("error"),
            },
        }
        with notifications_log().open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        print("[ebay-deletion] notification ACK + purge logged")
        self._send_json(
            200,
            {
                "status": "accepted",
                "purged": bool(purge_result.get("ok")),
                "units": purge_result.get("units") or [],
            },
        )


def find_cloudflared() -> str | None:
    candidates = [
        r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
        r"C:\Program Files\cloudflared\cloudflared.exe",
        "cloudflared",
    ]
    for c in candidates:
        p = Path(c) if c.endswith(".exe") else None
        if p and p.is_file():
            return str(p)
        # PATH lookup
        from shutil import which

        hit = which(c)
        if hit:
            return hit
    return None


def start_cloudflared(local_port: int) -> tuple[subprocess.Popen[str], str]:
    exe = find_cloudflared()
    if not exe:
        raise RuntimeError(
            "cloudflared not found. Install from https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/install-and-setup/installation/ "
            "or run without --tunnel and provide your own HTTPS URL."
        )
    proc = subprocess.Popen(
        [exe, "tunnel", "--url", f"http://127.0.0.1:{local_port}", "--no-autoupdate"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    url_re = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
    public = ""
    assert proc.stdout is not None
    deadline = time.time() + 45
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line and proc.poll() is not None:
            break
        if line:
            sys.stderr.write(f"[cloudflared] {line}")
            m = url_re.search(line)
            if m:
                public = m.group(0)
                break
    if not public:
        proc.terminate()
        raise RuntimeError("Timed out waiting for cloudflared trycloudflare.com URL")

    def _pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stderr.write(f"[cloudflared] {line}")

    threading.Thread(target=_pump, daemon=True).start()
    return proc, public


def self_test(token: str, endpoint: str) -> None:
    code = "testChallenge123"
    expected = challenge_response(code, token, endpoint)
    print(f"[ebay-deletion] self-test challengeResponse={expected}")


def main() -> int:
    global PUBLIC_ENDPOINT
    try:
        from logutil import enable_timestamps

        enable_timestamps()
    except Exception:
        pass

    load_env()
    parser = argparse.ArgumentParser(
        description="eBay marketplace account deletion compliance endpoint"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(_env("EBAY_MARKETPLACE_DELETION_PORT", "8766") or "8766"),
    )
    parser.add_argument(
        "--tunnel",
        action="store_true",
        help="Start cloudflared quick tunnel and print portal values",
    )
    parser.add_argument(
        "--endpoint",
        default="",
        help="Public HTTPS endpoint URL (must match portal exactly)",
    )
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    token = ensure_verification_token()
    tunnel_proc: subprocess.Popen[str] | None = None

    if args.endpoint:
        PUBLIC_ENDPOINT = args.endpoint.rstrip("/")
        upsert_env("EBAY_MARKETPLACE_DELETION_ENDPOINT", PUBLIC_ENDPOINT)
    elif _env("EBAY_MARKETPLACE_DELETION_ENDPOINT"):
        PUBLIC_ENDPOINT = _env("EBAY_MARKETPLACE_DELETION_ENDPOINT").rstrip("/")

    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)

    forward = ensure_forward_token()

    if args.tunnel:
        print(f"[ebay-deletion] starting local server on 127.0.0.1:{args.port}")
        # Serve in background while we wait for tunnel URL
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        tunnel_proc, public_base = start_cloudflared(args.port)
        # Architecture (A): eBay hits api.example.com; that host FORWARDS to agent URL.
        agent_url = f"{public_base.rstrip('/')}{AGENT_PATH}"
        upsert_env("EBAY_DELETION_AGENT_WEBHOOK_URL", agent_url)
        # Keep portal/eBay-facing URL as api.example.com (do not overwrite with trycloudflare)
        if not _env("EBAY_MARKETPLACE_DELETION_ENDPOINT") or "trycloudflare" in _env(
            "EBAY_MARKETPLACE_DELETION_ENDPOINT"
        ):
            PUBLIC_ENDPOINT = (
                "https://api.example.com/ebay/marketplace-deletion"
            )
            upsert_env("EBAY_MARKETPLACE_DELETION_ENDPOINT", PUBLIC_ENDPOINT)
        print("")
        print("=" * 72)
        print("GIVE TO api.example.com OPERATOR (agent forward target)")
        print("=" * 72)
        print(f"  Agent webhook URL : {agent_url}")
        print("  Method            : POST (JSON body = original eBay notification)")
        print("  Auth              : Authorization: Bearer <token>")
        print(f"  Bearer token      : {forward}")
        print("  Alt header        : X-S-Mart-Forward-Token: <same token>")
        print("  Success           : HTTP 200 {\"status\":\"accepted\",...}")
        print("=" * 72)
        print("eBay-facing URL (stays on their host — do NOT paste trycloudflare to eBay):")
        print(f"  {_env('EBAY_MARKETPLACE_DELETION_ENDPOINT')}")
        print(f"  eBay verification token: {token}")
        print("Keep this window OPEN while forwards should reach the desktop purge.")
        print(f"Audit log: {notifications_log()}")
        print("")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            print("\n[ebay-deletion] stopped")
            httpd.shutdown()
            if tunnel_proc:
                tunnel_proc.terminate()
            return 0

    if args.self_test:
        if not PUBLIC_ENDPOINT:
            print("Set --endpoint or EBAY_MARKETPLACE_DELETION_ENDPOINT first", file=sys.stderr)
            return 1
        self_test(token, PUBLIC_ENDPOINT)
        return 0

    if not PUBLIC_ENDPOINT:
        print(
            "[ebay-deletion] WARNING: EBAY_MARKETPLACE_DELETION_ENDPOINT not set. "
            "Challenge responses will fail until you set the public HTTPS URL "
            "(use --tunnel for the easy path)."
        )
    print(f"[ebay-deletion] listening http://127.0.0.1:{args.port}{PATH}")
    print(f"[ebay-deletion] public endpoint for hash: {PUBLIC_ENDPOINT or '(unset)'}")
    print(f"[ebay-deletion] verification token: {token}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[ebay-deletion] stopped")
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
