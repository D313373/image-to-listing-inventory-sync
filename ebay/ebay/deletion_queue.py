"""Durable marketplace-deletion queue + drain (deterministic, no Cursor agent).

Desktop layout:
  tools/runtime/ebay-marketplace-deletion/
    pending/<id>.json     full eBay notification (PII — local disk only)
    done/<id>.json        processed record (redacted summary + purge result)
    drain_state.json      last host drain timestamp

Host (api.example.com) MUST persist notifications and ACK eBay even when
this PC is off. Desktop drains via EBAY_DELETION_QUEUE_PULL_URL when set.
See host_deletion_queue/ for a drop-in PHP queue for Hostinger.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import sys

_TOOLS = Path(__file__).resolve().parents[1]
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))

from ebay_pii_purge import extract_deletion_identity, purge_buyer_pii  # noqa: E402


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def queue_root(merchant: Path) -> Path:
    from ms_paths import marketplace_deletion

    d = marketplace_deletion(merchant)
    (d / "pending").mkdir(parents=True, exist_ok=True)
    (d / "done").mkdir(parents=True, exist_ok=True)
    return d


def _job_id(payload: dict[str, Any]) -> str:
    meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
    note = payload.get("notification") if isinstance(payload.get("notification"), dict) else {}
    nid = (
        str(meta.get("notificationId") or meta.get("eventId") or "")
        or str(note.get("notificationId") or "")
        or ""
    ).strip()
    if nid:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in nid)[:80]
        return safe or datetime.now().strftime("%Y%m%d%H%M%S%f")
    user_id, username, _ = extract_deletion_identity(payload)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
    tip = (user_id or username or "unknown")[:24]
    tip = "".join(c if c.isalnum() or c in "-_" else "_" for c in tip)
    return f"{stamp}_{tip}"


def enqueue(merchant: Path, payload: dict[str, Any], *, source: str = "local") -> Path:
    """Write full notification to pending/ (idempotent by job id)."""
    root = queue_root(merchant)
    jid = _job_id(payload if isinstance(payload, dict) else {})
    pending = root / "pending" / f"{jid}.json"
    done = root / "done" / f"{jid}.json"
    if done.is_file():
        return done
    if pending.is_file():
        return pending
    record = {
        "enqueued_at": datetime.now().isoformat(timespec="seconds"),
        "source": source,
        "payload": payload,
    }
    pending.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return pending


def process_pending(merchant: Path) -> dict[str, Any]:
    """Purge PII for every pending job; move to done/."""
    root = queue_root(merchant)
    processed: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for path in sorted(root.joinpath("pending").glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            payload = record.get("payload") if isinstance(record, dict) else {}
            if not isinstance(payload, dict):
                payload = {}
            user_id, username, eias = extract_deletion_identity(payload)
            purge = purge_buyer_pii(
                merchant, user_id=user_id, username=username, eias_token=eias
            )
            # Also scrub buyer-alert files mentioning this buyer
            _scrub_buyer_alerts(merchant, username=username, user_id=user_id)
            done = {
                "processed_at": datetime.now().isoformat(timespec="seconds"),
                "source": record.get("source"),
                "job": path.name,
                "purge": {
                    "ok": purge.get("ok"),
                    "units": purge.get("units"),
                    "rows_changed": purge.get("rows_changed"),
                    "error": purge.get("error"),
                },
                "matched_user_id_set": bool(user_id),
                "matched_username_set": bool(username),
            }
            dest = root / "done" / path.name
            dest.write_text(json.dumps(done, indent=2), encoding="utf-8")
            path.unlink(missing_ok=True)
            processed.append({"job": path.name, "units": purge.get("units") or []})
        except Exception as exc:
            errors.append({"job": path.name, "error": str(exc)})
    return {
        "ok": not errors,
        "processed": processed,
        "errors": errors,
        "pending_left": len(list(root.joinpath("pending").glob("*.json"))),
    }


def _scrub_buyer_alerts(merchant: Path, *, username: str, user_id: str) -> None:
    from ms_paths import buyer_alerts

    uname = (username or "").strip().lower()
    uid = (user_id or "").strip()
    if not uname and not uid:
        return
    alerts = buyer_alerts(merchant)
    if not alerts.is_dir():
        return
    for path in alerts.glob("*.txt"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        if (uname and uname in text) or (uid and uid.lower() in text):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def pull_host_queue(merchant: Path) -> dict[str, Any]:
    """Pull queued deletions from api host (if EBAY_DELETION_QUEUE_PULL_URL set)."""
    url = _env("EBAY_DELETION_QUEUE_PULL_URL")
    token = _env("EBAY_DELETION_FORWARD_TOKEN") or _env("EBAY_DELETION_QUEUE_TOKEN")
    if not url:
        return {"ok": True, "skipped": "no_EBAY_DELETION_QUEUE_PULL_URL", "pulled": 0}
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-S-Mart-Forward-Token"] = token
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            payload = json.loads(raw.decode("utf-8") if raw else "{}")
    except urllib.error.HTTPError as err:
        detail = err.read()[:500]
        return {"ok": False, "error": f"HTTP {err.code}: {detail!r}", "pulled": 0}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "pulled": 0}

    items = []
    if isinstance(payload, dict):
        items = payload.get("items") or payload.get("notifications") or []
    elif isinstance(payload, list):
        items = payload
    enqueued = 0
    acked_ids: list[str] = []
    for item in items:
        body = item
        job_host_id = ""
        if isinstance(item, dict) and "payload" in item:
            body = item.get("payload")
            job_host_id = str(item.get("id") or item.get("job_id") or "")
        if not isinstance(body, dict):
            continue
        enqueue(merchant, body, source="host_pull")
        enqueued += 1
        if job_host_id:
            acked_ids.append(job_host_id)

    # ACK host so it can delete drained jobs
    ack_url = _env("EBAY_DELETION_QUEUE_ACK_URL")
    if ack_url and acked_ids:
        try:
            data = json.dumps({"ids": acked_ids}).encode("utf-8")
            req = urllib.request.Request(
                ack_url,
                data=data,
                headers={**headers, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                resp.read()
        except Exception as exc:
            return {
                "ok": False,
                "pulled": enqueued,
                "error": f"ack_failed: {exc}",
                "acked_ids": acked_ids,
            }

    state_path = queue_root(merchant) / "drain_state.json"
    state_path.write_text(
        json.dumps(
            {
                "last_pull_at": datetime.now().isoformat(timespec="seconds"),
                "pulled": enqueued,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return {"ok": True, "pulled": enqueued, "acked_ids": acked_ids}


def drain_all(merchant: Path) -> dict[str, Any]:
    """Pull from host (if configured) then process local pending."""
    pull = pull_host_queue(merchant)
    local = process_pending(merchant)
    return {"ok": pull.get("ok", True) and local.get("ok", True), "pull": pull, "local": local}


def main() -> int:
    import argparse
    import sys

    tools = Path(__file__).resolve().parents[1]
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    from dotenv import load_dotenv

    load_dotenv(tools / ".env")
    merchant = tools.parent
    p = argparse.ArgumentParser(description="Drain marketplace deletion queue")
    p.add_argument("--once", action="store_true", help="Pull+process once and exit")
    args = p.parse_args()
    result = drain_all(merchant)
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
