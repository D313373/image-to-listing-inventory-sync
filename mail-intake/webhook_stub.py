#!/usr/bin/env python3
"""Optional later: Hostinger Mail webhook receiver (not enabled by default).

Prefer the systemd poller first. This stub verifies HMAC (if secret set) and
enqueues a one-shot poll. Bind behind HTTPS (nginx) before creating a Mail API
webhook.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


def secret() -> str:
    return os.environ.get("HOSTINGER_MAIL_WEBHOOK_SECRET") or ""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:  # quieter
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        sec = secret()
        if sec:
            sig = self.headers.get("X-Hostinger-Signature") or self.headers.get(
                "X-Signature"
            )
            # Exact header name may vary — verify when webhook is created.
            if not sig:
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"missing signature"}')
                return
            digest = hmac.new(sec.encode(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(digest, sig.replace("sha256=", "")):
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"bad signature"}')
                return

        # Fire-and-forget poll (poller is idempotent via email_state)
        poller = os.environ.get(
            "MAIL_INTAKE_POLLER",
            "/opt/s-mart-discord-ops/mail-intake/mail_intake_poller.py",
        )
        try:
            subprocess.Popen(  # noqa: S603
                [sys.executable, poller],
                cwd=os.path.dirname(poller),
                env=os.environ.copy(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as e:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(json.dumps({"error": str(e)}).encode())
            return

        self.send_response(202)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"accepted":true}')

    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"mail-intake webhook stub ok\n")


def main() -> int:
    host = os.environ.get("MAIL_INTAKE_WEBHOOK_HOST", "127.0.0.1")
    port = int(os.environ.get("MAIL_INTAKE_WEBHOOK_PORT", "8791"))
    HTTPServer((host, port), Handler).serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
