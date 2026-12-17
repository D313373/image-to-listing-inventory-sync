#!/usr/bin/env python3
"""Hostinger Mail API → S-Mart inventory intake poller.

Default: DRY-RUN only (list attachment meta + Discord notify). Never invents
inventory units until MAIL_INTAKE_DRY_RUN=0 and MAIL_INTAKE_WRITE_UNITS=1 after
POST /v1/units is verified. Media multipart upload is a separate gate:
MAIL_INTAKE_UPLOAD_MEDIA=1 (after successful unit create).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import uuid
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

import agent_vl
import ops_alerts
from email_state import EmailState, ProcessedEntry, message_key, utc_now
from intake_filter import (
    IntakeFilterConfig,
    evaluate_intake,
    filter_status_dict,
)
from lot_rules import (
    DEFAULT_DELIMITER,
    AttachmentMeta,
    LotParseResult,
    LotPlan,
    MediaBlob,
    expand_unit_with_vl_crops,
    is_image_attachment,
    plan_lots,
    summarize_attachments,
)
from envelope_core import coverage as envelope_coverage
from intake_shared import build_unit_payload, expand_plan_with_vl, unit_item_type
from envelope_core import (
    RawBody,
    ResolveError,
    UnitResolver,
    normalize_json_columns,
    numeric_id_in,
    reconcile_patch,
    unit_rows,
    with_unit_identity,
)
from unit_envelope import build_unit_fields
from vl_crop import (
    describe_item,
    detect_and_crop_multi,
    vl_enabled,
    vl_status,
)

MAIL_API_BASE = "https://api.mail.hostinger.com/api/v1"
INV_API_DEFAULT = "https://api.example.com/v1"
# Discord notify goes through local discord-gateway (/v1/notify) — not discord.com.
# Hostinger egress hits Cloudflare 403/1010 on bot REST + webhooks from Python.
GATEWAY_NOTIFY_DEFAULT = "http://127.0.0.1:8787/v1/notify"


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


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        if s.startswith("export "):
            s = s[7:].lstrip()
        k, _, val = s.partition("=")
        k = k.strip()
        val = val.strip()
        if val[:1] in ("'", '"') and val.endswith(val[:1]) and len(val) >= 2:
            val = val[1:-1]
        else:
            val = re.sub(r"\s+#.*$", "", val).strip()
        if k and k not in os.environ:
            os.environ[k] = val


_UNITS_WRITE_PATH = re.compile(r"/units(?:/[^/?#]+)?/?(?:\?.*)?$")


def sanitize_units_body(method: str, url: str, body: Optional[dict]) -> Optional[dict]:
    """POST/PATCH /v1/units[/id] bodies: JSON columns can never be '' (CHECK json_valid)."""
    if not isinstance(body, dict) or method.upper() not in ("POST", "PATCH", "PUT"):
        return body
    path = urllib.parse.urlparse(url).path
    if not _UNITS_WRITE_PATH.search(path):
        return body
    create = method.upper() == "POST"
    return normalize_json_columns(with_unit_identity(body) if create else body, create=create)


def http_json(
    method: str,
    url: str,
    *,
    token: str,
    body: Optional[dict] = None,
    timeout: int = 60,
) -> Tuple[int, Any]:
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "s-mart-mail-intake/1.0",
    }
    body = sanitize_units_body(method, url, body)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return resp.status, None
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {e.code} {method} {url}: {err_body}") from e


def http_bytes(url: str, *, token: str, timeout: int = 120) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/octet-stream",
            "User-Agent": "s-mart-mail-intake/1.0",
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _safe_upload_filename(name: Optional[str], *, attachment_id: str, content_type: str) -> str:
    """Basename-only filename for multipart upload (no path segments)."""
    raw = (name or "").strip().replace("\\", "/").split("/")[-1]
    if raw and raw not in (".", ".."):
        return raw
    ct = (content_type or "").lower()
    ext = {
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "image/heic": ".heic",
        "image/tiff": ".tif",
    }.get(ct, ".bin")
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", attachment_id)[:48] or "att"
    return f"{safe_id}{ext}"


def build_multipart_file_body(
    *,
    field_name: str,
    filename: str,
    content_type: str,
    file_bytes: bytes,
    boundary: Optional[str] = None,
) -> Tuple[bytes, str]:
    """Build multipart/form-data body for a single file field (inventory media)."""
    bnd = boundary or f"----SMartMail{uuid.uuid4().hex}"
    # RFC-ish disposition; keep filename simple (no quotes inside).
    safe_name = filename.replace('"', "_")
    header = (
        f"--{bnd}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; '
        f'filename="{safe_name}"\r\n'
        f"Content-Type: {content_type or 'application/octet-stream'}\r\n"
        f"\r\n"
    ).encode("utf-8")
    footer = f"\r\n--{bnd}--\r\n".encode("utf-8")
    return header + file_bytes + footer, bnd


def http_multipart_file(
    url: str,
    *,
    token: str,
    field_name: str,
    filename: str,
    content_type: str,
    file_bytes: bytes,
    timeout: int = 120,
) -> Tuple[int, Any]:
    """POST multipart file (field name typically ``file``) with Bearer auth."""
    body, boundary = build_multipart_file_body(
        field_name=field_name,
        filename=filename,
        content_type=content_type,
        file_bytes=file_bytes,
    )
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "s-mart-mail-intake/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return resp.status, None
            try:
                return resp.status, json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return resp.status, {"raw": raw.decode("utf-8", errors="replace")[:500]}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"HTTP {e.code} POST {url}: {err_body}") from e


def _is_numeric_unit_id(val: Any) -> bool:
    """True for int ids or digit-only strings (media path requires this)."""
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return val >= 0
    if isinstance(val, str):
        s = val.strip()
        return bool(s) and s.isdigit()
    return False


def extract_numeric_unit_id(payload: Any) -> Optional[str]:
    """Pull a numeric unit ``id`` from a create/GET body (nested-safe).

    Live create may return ``{"ok": true, "written": 1}`` with no id: None, so callers resolve it
    through :class:`envelope_core.UnitResolver`. A string ``unit_id`` / ``LOT_MAIL_*`` is never a path key.
    """
    return numeric_id_in(payload) or None


def extract_media_unit_ref(unit_payload: Any, fallback_unit_id: str = "") -> str:
    """Compat wrapper: numeric id from payload only (no string unit_id fallback).

    ``fallback_unit_id`` is ignored for the media path — string LOT_MAIL ids
    404 on POST /media. Use :func:`resolve_media_unit_id` for full lookup.
    """
    nid = extract_numeric_unit_id(unit_payload)
    if nid:
        return nid
    # Legacy tests / callers may still pass a numeric fallback string.
    if _is_numeric_unit_id(fallback_unit_id):
        return str(fallback_unit_id).strip()
    raise RuntimeError(
        "create/GET payload has no numeric unit id for media "
        f"(payload={unit_payload!r}; refuse string unit_id={fallback_unit_id!r})"
    )


def _iter_unit_rows(payload: Any) -> List[dict]:
    """Normalize list/detail unit payloads into row dicts."""
    if payload is None:
        return []
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("items", "units", "data", "results"):
        val = payload.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
        if isinstance(val, dict):
            # single wrapped unit
            return [val]
    # Single unit object (has id / unit_id / source_item_id)
    if any(k in payload for k in ("id", "unit_id", "source_item_id")):
        return [payload]
    return []


def _row_matches_unit(
    row: dict, *, source_item_id: str = "", unit_id: str = ""
) -> bool:
    if not source_item_id and not unit_id:
        return False
    sid = str(row.get("source_item_id") or "").strip()
    uid = str(row.get("unit_id") or "").strip()
    sku = str(row.get("sku") or "").strip()
    # media-upload-report mapped source_item_id → numeric id; some rows use
    # source_item_id for the business key we store as unit_id.
    if source_item_id and sid == source_item_id:
        return True
    # Live rows may have unit_id NULL: fall back to sku / source_item_id.
    if unit_id and unit_id in (uid, sid, sku):
        return True
    return False


def units_resolver(inv_base: str, inv_token: str) -> UnitResolver:
    """The shared units resolver over ``http_json`` (looked up at call time so tests can patch it)."""
    base = inv_base.rstrip("/")

    def transport(method: str, path: str, body: Optional[Mapping[str, Any]] = None) -> Tuple[int, Any]:
        try:
            return http_json(method, f"{base}{path}", token=inv_token, body=(body if isinstance(body, RawBody) else dict(body)) if body is not None else None, timeout=60)
        except RuntimeError as e:
            m = re.match(r"HTTP (\d{3})", str(e))
            if m:
                return int(m.group(1)), {"error": str(e)[:300]}
            raise

    return UnitResolver(transport, log=lambda m: print(f"[units-api] {m}", file=sys.stderr, flush=True), on_failure=ops_alerts.units_failure_hook("mail-intake"))


def lookup_numeric_unit_id(
    *,
    inv_token: str,
    inv_base: str,
    source_item_id: str = "",
    unit_id: str = "",
) -> Optional[str]:
    """Resolve the numeric inventory id after create returns {ok, written} (shared resolver: direct GET,
    source_item_id / unit_id / sku filters, then a paged scan, matching any identifier of the row)."""
    refs = [x for x in (unit_id, source_item_id) if x]
    if not refs:
        return None
    try:
        row = units_resolver(inv_base, inv_token).lookup(refs[0], hints=refs[1:])
    except ResolveError:
        return None
    nid = str((row or {}).get("id") or "").strip()
    return nid if nid.isdigit() else None


def resolve_media_unit_id(
    *,
    create_payload: Any,
    inv_token: str,
    inv_base: str,
    source_item_id: str,
    unit_id: str,
) -> str:
    """Numeric id for POST /v1/units/{id}/media — never string LOT_MAIL_*.

    1. Parse create body for numeric ``id``
    2. Else GET by ``source_item_id`` / ``unit_id``
    """
    nid = extract_numeric_unit_id(create_payload)
    if nid:
        return nid
    looked = lookup_numeric_unit_id(
        inv_token=inv_token,
        inv_base=inv_base,
        source_item_id=source_item_id,
        unit_id=unit_id,
    )
    if looked:
        return looked
    raise RuntimeError(
        "cannot resolve numeric unit id for media upload "
        f"(source_item_id={source_item_id!r} unit_id={unit_id!r} "
        f"create={create_payload!r})"
    )


def mail_token() -> str:
    tok = env("HOSTINGER_MAIL_API_TOKEN") or env("EMAIL_API_TOKEN")
    if not tok:
        raise SystemExit(
            "missing HOSTINGER_MAIL_API_TOKEN or EMAIL_API_TOKEN in env"
        )
    return tok


def mailbox_id() -> str:
    mid = env("HOSTINGER_MAIL_MAILBOX_RESOURCE_ID")
    if not mid:
        raise SystemExit("missing HOSTINGER_MAIL_MAILBOX_RESOURCE_ID")
    return mid


class MailClient:
    def __init__(self, token: str, mailbox: str, base: str = MAIL_API_BASE):
        self.token = token
        self.mailbox = mailbox
        self.base = base.rstrip("/")

    def me(self) -> Any:
        _, data = http_json("GET", f"{self.base}/me", token=self.token)
        return data

    def list_messages(
        self, folder: str = "INBOX", page: int = 1, per_page: int = 25
    ) -> Any:
        q = urllib.parse.urlencode({"page": page, "perPage": per_page, "sort": "-uid"})
        folder_enc = urllib.parse.quote(folder, safe="")
        url = f"{self.base}/mailboxes/{self.mailbox}/folders/{folder_enc}/messages?{q}"
        _, data = http_json("GET", url, token=self.token)
        return data

    def get_message(self, folder: str, uid: int) -> dict:
        folder_enc = urllib.parse.quote(folder, safe="")
        url = (
            f"{self.base}/mailboxes/{self.mailbox}/folders/{folder_enc}/messages/{uid}"
        )
        _, data = http_json("GET", url, token=self.token)
        return (data or {}).get("data") or data

    def get_text(self, folder: str, uid: int) -> dict:
        folder_enc = urllib.parse.quote(folder, safe="")
        url = (
            f"{self.base}/mailboxes/{self.mailbox}/folders/{folder_enc}/messages/{uid}/text"
        )
        _, data = http_json("GET", url, token=self.token)
        return (data or {}).get("data") or {}

    def download_attachment(
        self, folder: str, uid: int, attachment_id: str
    ) -> bytes:
        folder_enc = urllib.parse.quote(folder, safe="")
        att_enc = urllib.parse.quote(attachment_id, safe="")
        url = (
            f"{self.base}/mailboxes/{self.mailbox}/folders/{folder_enc}/messages/"
            f"{uid}/attachments/{att_enc}"
        )
        return http_bytes(url, token=self.token)


def parse_attachments(msg: dict) -> List[AttachmentMeta]:
    out: List[AttachmentMeta] = []
    for a in msg.get("attachments") or []:
        out.append(
            AttachmentMeta(
                id=str(a.get("id") or ""),
                filename=a.get("filename"),
                content_type=str(a.get("contentType") or "application/octet-stream"),
                size_bytes=int(a.get("sizeBytes") or 0),
                inline=bool(a.get("inline")),
                content_id=a.get("contentId"),
            )
        )
    return out


def discord_notify(content: str) -> Dict[str, Any]:
    """Post to #inventory via local discord-gateway /v1/notify (not discord.com).

    Gateway uses Bot REST already proven for slash replies. Auth:
    Authorization: Bearer DISCORD_CHANNEL_BEARER (same as agent channel).
    """
    notify_url = (
        env("DISCORD_GATEWAY_NOTIFY_URL")
        or env("MAIL_INTAKE_DISCORD_NOTIFY_URL")
        or GATEWAY_NOTIFY_DEFAULT
    )
    bearer = env("DISCORD_CHANNEL_BEARER")
    channel = env("DISCORD_CHANNEL_INVENTORY", "1000000000000000103")
    if not bearer:
        return {
            "ok": False,
            "status": 0,
            "via": "gateway",
            "error": "DISCORD_CHANNEL_BEARER unset",
        }
    payload = {
        "channelId": channel,
        "content": content[:1900],
    }
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        notify_url,
        data=body,
        headers={
            "Authorization": f"Bearer {bearer}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "s-mart-mail-intake/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            parsed: Dict[str, Any] = {"ok": True, "status": resp.status, "via": "gateway"}
            if raw:
                try:
                    data = json.loads(raw.decode("utf-8"))
                    if isinstance(data, dict):
                        parsed.update(
                            {
                                "ok": bool(data.get("ok", True)),
                                "messageId": data.get("messageId"),
                                "error": data.get("error"),
                            }
                        )
                except json.JSONDecodeError:
                    pass
            return parsed
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")[:200]
        return {
            "ok": False,
            "status": e.code,
            "via": "gateway",
            "url": notify_url,
            "error": err,
        }
    except urllib.error.URLError as e:
        return {
            "ok": False,
            "status": 0,
            "via": "gateway",
            "url": notify_url,
            "error": f"gateway unreachable: {e.reason}",
        }


def format_discord_report(
    *,
    subject: str,
    from_addr: str,
    uid: int,
    key: str,
    dry_run: bool,
    plan: LotParseResult,
    attachments: List[AttachmentMeta],
    intake_address: str,
) -> str:
    mode = "DRY-RUN" if dry_run else "WRITE"
    vl = vl_status()
    vl_bit = (
        f"VL={'on' if vl.get('active') else 'off'}"
        f"/{vl.get('provider') or '?'}"
    )
    n_lot = sum(1 for u in plan.lots if u.is_lot)
    n_item = len(plan.lots) - n_lot
    lines = [
        f"**Mail intake** ({mode}) `{intake_address}`",
        f"uid={uid} · {subject or '(no subject)'}",
        f"from={from_addr or '?'} · key=`{key[:80]}`",
        f"plan={plan.mode} · units={len(plan.lots)} "
        f"(lots={n_lot} items={n_item}) · {vl_bit} · images="
        f"{sum(1 for a in attachments if a.content_type.startswith('image/') or (a.filename or '').lower().endswith(('.jpg','.jpeg','.png','.gif','.webp')))}",
    ]
    for lot in plan.lots:
        n_att = len(lot.attachment_ids)
        n_crop = len(lot.media_blobs)
        media_bit = (
            f"{n_crop} crop(s)" if n_crop else f"{n_att} image(s)"
        )
        price_bit = ""
        if lot.list_price is not None:
            price_bit = f" · list=${lot.list_price:.2f}"
        type_bit = f" · {lot.item_type}/{getattr(lot, 'listing_policy', '?')}"
        lines.append(
            f"• {lot.label}: {media_bit}{price_bit}{type_bit} — {lot.reason}"
        )
    if plan.unassigned_attachment_ids:
        lines.append(f"• unassigned images: {len(plan.unassigned_attachment_ids)}")
    for n in plan.notes[:5]:
        lines.append(f"• note: {n}")
    # Attachment meta only (no binary)
    meta = summarize_attachments(attachments)
    if meta:
        lines.append("attachments:")
        for m in meta[:12]:
            flag = "img" if m["isImage"] else "."
            lines.append(
                f"  {flag} {m.get('filename') or m['id'][:16]} "
                f"({m['contentType']}, {m['sizeBytes']}b)"
            )
        if len(meta) > 12:
            lines.append(f"  … +{len(meta) - 12} more")
    if dry_run:
        lines.append("_No inventory write (dry-run)._")
    else:
        lines.append("_WRITE path — media only if MAIL_INTAKE_UPLOAD_MEDIA=1._")
    return "\n".join(lines)


def agent_gate_for_plan(
    client: MailClient,
    folder: str,
    uid: int,
    plan: LotParseResult,
    att_by_id: Dict[str, AttachmentMeta],
    *,
    queue: "agent_vl.AgentQueue",
    owner: Dict[str, Any],
) -> str:
    """Queue one cursor_agent job per unit of the plan. ready | pending | failed.

    Deterministic qualification (subject keyword / hex token / image count) already happened;
    the agent is only asked to read photos. Idempotent: re-polling reuses the same jobs.
    """
    worst = "ready"
    for lot in plan.lots:
        photos = []
        for blob in lot.media_blobs or []:
            photos.append({"name": blob.filename or "crop.jpg", "content_type": blob.content_type or "image/jpeg", "data": blob.data})
        for att_id in lot.attachment_ids or []:
            meta = att_by_id.get(att_id)
            if meta is None or not is_image_attachment(meta):
                continue
            photos.append(
                {
                    "name": meta.filename or att_id,
                    "content_type": meta.content_type or "image/jpeg",
                    "data": client.download_attachment(folder, uid, att_id),
                }
            )
        if not photos:
            continue
        job = agent_vl.enqueue_block(
            queue,
            photos=photos,
            context_text=lot.section_text or "",
            item_type=lot.item_type or "",
            is_lot=bool(lot.is_lot),
            source="mail",
            owner=owner,
        )
        status = agent_vl.block_status(queue, job)
        if status == "pending":
            worst = "pending"
        elif status == "failed" and worst != "pending":
            worst = "failed"
    return worst


def apply_vl_expansion(
    plan: LotParseResult,
    *,
    mail_client: MailClient,
    folder: str,
    uid: int,
    attachments_by_id: Dict[str, AttachmentMeta],
) -> LotParseResult:
    """For non-lot single-photo units, VL-detect multi components -> crop units.

    No-op when VL gated off / unkeyed. Failures leave the original unit and
    append notes (never invent crops). Logic lives in ``intake_shared`` so the
    discord intake runs the identical expansion.
    """
    return expand_plan_with_vl(
        plan,
        fetch_bytes=lambda att_id: mail_client.download_attachment(folder, uid, att_id),
        attachments_by_id=attachments_by_id,
    )


def inventory_health(token: str, base: str) -> dict:
    _, data = http_json("GET", f"{base.rstrip('/')}/health", token=token)
    return data if isinstance(data, dict) else {"raw": data}


_FORBIDDEN_SOURCE_ITEM_IDS = frozenset({"", "ebay", "ebay-"})


def make_source_item_id(
    *,
    uid: int,
    message_id: str = "",
    lot_index: int,
    kind: str = "lot",
) -> str:
    """Stable unique source_item_id per mail draft unit.

    Inventory unique key uq_inventory_source_item collapses missing/empty ids to
    ``ebay-`` (HTTP 500 Duplicate entry). Always emit a non-empty mail-* id —
    never bare ``ebay`` / ``ebay-``.

    Prefer readable ``mail-{uid}-lot-{n}`` / ``mail-{uid}-item-{n}``; when
    Message-Id is present, also fold a short hash so the id stays unique if
    IMAP uid renumbers.
    """
    kind_s = (kind or "lot").strip().lower()
    if kind_s not in ("lot", "item"):
        kind_s = "item"
    mid = (message_id or "").strip()
    if mid:
        digest = hashlib.sha256(
            f"{mid}|{kind_s}|{lot_index}".encode("utf-8")
        ).hexdigest()[:12]
        sid = f"mail-{uid}-{kind_s}-{lot_index}-{digest}"
    else:
        sid = f"mail-{uid}-{kind_s}-{lot_index}"
    if (
        not sid
        or sid in _FORBIDDEN_SOURCE_ITEM_IDS
        or re.fullmatch(r"ebay-?", sid, flags=re.I)
        or not sid.startswith("mail-")
    ):
        raise RuntimeError(f"refusing unsafe source_item_id={sid!r}")
    return sid


def make_unit_id(*, key: str, lot_index: int, kind: str = "lot") -> str:
    """Deterministic draft unit_id (sha256 — not Python's salted hash())."""
    kind_s = (kind or "lot").strip().lower()
    prefix = "LOT_MAIL" if kind_s == "lot" else "ITEM_MAIL"
    digest = hashlib.sha256(
        f"{key}:{kind_s}:{lot_index}".encode("utf-8")
    ).hexdigest()[:6].upper()
    return f"{prefix}_{digest}_{lot_index}"


def _post_one_media(
    *,
    url: str,
    inv_token: str,
    filename: str,
    content_type: str,
    file_bytes: bytes,
    attachment_id: str = "",
    source: str = "attachment",
) -> dict:
    try:
        if not file_bytes:
            return {
                "attachment_id": attachment_id,
                "filename": filename,
                "ok": False,
                "source": source,
                "error": "empty media body",
            }
        status, data = http_multipart_file(
            url,
            token=inv_token,
            field_name="file",
            filename=filename,
            content_type=content_type,
            file_bytes=file_bytes,
        )
        entry: Dict[str, Any] = {
            "attachment_id": attachment_id,
            "filename": filename,
            "bytes": len(file_bytes),
            "ok": 200 <= int(status) < 300,
            "status": status,
            "source": source,
        }
        if isinstance(data, dict):
            if data.get("url") is not None:
                entry["url"] = data.get("url")
            if data.get("id") is not None:
                entry["media_id"] = data.get("id")
        return entry
    except Exception as e:  # noqa: BLE001
        return {
            "attachment_id": attachment_id,
            "filename": filename,
            "ok": False,
            "source": source,
            "error": str(e)[:400],
        }


def upload_lot_media(
    *,
    mail_client: Optional[MailClient],
    folder: str,
    uid: int,
    inv_token: str,
    inv_base: str,
    media_unit_ref: str,
    attachment_ids: List[str],
    attachments_by_id: Dict[str, AttachmentMeta],
    media_blobs: Optional[List[MediaBlob]] = None,
) -> List[dict]:
    """Upload unit media: VL crop blobs and/or Hostinger Mail attachments.

    Uses multipart field ``file`` (docs/media-upload-report.md). Auth:
    S_MART_API_TOKEN. Per-file errors are collected — unit create already
    succeeded, so we do not raise (avoids re-create on reprocess).
    """
    media_results: List[dict] = []
    base = inv_base.rstrip("/")
    url = f"{base}/units/{urllib.parse.quote(str(media_unit_ref), safe='')}/media"

    for blob in media_blobs or []:
        media_results.append(
            _post_one_media(
                url=url,
                inv_token=inv_token,
                filename=_safe_upload_filename(
                    blob.filename,
                    attachment_id=blob.source_attachment_id or "crop",
                    content_type=blob.content_type or "image/jpeg",
                ),
                content_type=blob.content_type or "image/jpeg",
                file_bytes=blob.data,
                attachment_id=blob.source_attachment_id,
                source="vl_crop",
            )
        )

    for att_id in attachment_ids:
        meta = attachments_by_id.get(att_id)
        filename = _safe_upload_filename(
            meta.filename if meta else None,
            attachment_id=att_id,
            content_type=(meta.content_type if meta else "") or "application/octet-stream",
        )
        content_type = (
            (meta.content_type if meta else None) or "application/octet-stream"
        )
        if mail_client is None:
            media_results.append(
                {
                    "attachment_id": att_id,
                    "filename": filename,
                    "ok": False,
                    "source": "attachment",
                    "error": "mail_client missing for attachment download",
                }
            )
            continue
        try:
            raw = mail_client.download_attachment(folder, uid, att_id)
        except Exception as e:  # noqa: BLE001
            media_results.append(
                {
                    "attachment_id": att_id,
                    "filename": filename,
                    "ok": False,
                    "source": "attachment",
                    "error": str(e)[:400],
                }
            )
            continue
        media_results.append(
            _post_one_media(
                url=url,
                inv_token=inv_token,
                filename=filename,
                content_type=content_type,
                file_bytes=raw,
                attachment_id=att_id,
                source="attachment",
            )
        )
    return media_results


def _enrich_lot(
    lot: LotPlan,
    *,
    mail_client: Optional[MailClient],
    folder: str,
    uid: int,
    att_map: Dict[str, AttachmentMeta],
    subject: str,
    item_type: str,
) -> Dict[str, Any]:
    """VL listing-field extraction from the unit's first photo. {} on any failure."""
    try:
        if lot.media_blobs:
            blob = lot.media_blobs[0]
            raw, name, ctype = blob.data, blob.filename, blob.content_type
        elif lot.attachment_ids and mail_client is not None:
            att_id = lot.attachment_ids[0]
            meta = att_map.get(att_id)
            raw = mail_client.download_attachment(folder, uid, att_id)
            name = (meta.filename if meta else "") or ""
            ctype = (meta.content_type if meta else "") or ""
        else:
            return {}
        return describe_item(
            raw,
            context_text=f"{subject}\n{lot.section_text}",
            item_type=item_type,
            filename=name,
            content_type=ctype,
        )
    except Exception:  # noqa: BLE001
        return {}


def _finalize_unit_ref(
    create_payload: Any,
    media_ref: Any,
    *,
    inv_token: str,
    inv_base: str,
    source_item_id: str,
    unit_id: str,
) -> str:
    """Path key for GET/PATCH /units/{ref}: numeric id first.

    The live API may store unit_id as NULL, so the string unit_id can 404; resolve the numeric id
    from the create response, the media step, or a lookup by source_item_id / sku / unit_id.
    """
    nid = extract_numeric_unit_id(create_payload) or (
        str(media_ref).strip() if _is_numeric_unit_id(media_ref) else None
    )
    if nid:
        return nid
    try:
        nid = lookup_numeric_unit_id(
            inv_token=inv_token, inv_base=inv_base, source_item_id=source_item_id, unit_id=unit_id
        )
    except Exception:  # noqa: BLE001
        nid = None
    return nid or unit_id or source_item_id


def finalize_unit_fields(
    *,
    inv_token: str,
    inv_base: str,
    unit_ref: str,
    desired: Dict[str, Any],
    use_media_urls: bool,
) -> Dict[str, Any]:
    """After POST (+ media): GET the unit and PATCH whatever the API left blank.

    Fill-only (stored values win, unknown envelope / sync_meta keys kept), via the
    units HTTP API. Never raises: failures are reported in the result row.
    """
    res = units_resolver(inv_base, inv_token)
    try:
        row = res.lookup(unit_ref)
        if not isinstance(row, dict):
            return {"ok": False, "error": "unit GET returned no object"}
        urls: List[str] = []
        if use_media_urls and isinstance(row.get("media"), list):
            media = [m for m in row["media"] if isinstance(m, dict) and m.get("url")]
            media.sort(key=lambda m: (m.get("sort_order") is None, m.get("sort_order") or 0))
            urls = [str(m["url"]) for m in media if str(m.get("media_type") or "image").startswith("image")]
        patch = reconcile_patch(row, desired, image_urls=urls or None)
        out: Dict[str, Any] = {"ok": True, "filled": sorted(patch)}
        if patch:
            status, data = res.request("PATCH", unit_ref, normalize_json_columns(patch))
            if status >= 400:
                raise RuntimeError(f"HTTP {status} PATCH /units/{unit_ref}: {str(data)[:200]}")
            row = {**row, **patch}
        cov = envelope_coverage(row)
        out["coverage_missing"] = sorted(k for k, ok in cov.items() if not ok)
        return out
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:300]}


def maybe_write_units(
    *,
    inv_token: str,
    inv_base: str,
    plan: LotParseResult,
    subject: str,
    key: str,
    uid: int,
    message_id: str = "",
    upload_media: bool = False,
    mail_client: Optional[MailClient] = None,
    folder: str = "INBOX",
    attachments_by_id: Optional[Dict[str, AttachmentMeta]] = None,
) -> List[dict]:
    """Gated write path. Creates draft units (lot or individual) — does not invent
    catalog SKUs beyond draft API creates.

    When ``upload_media`` (MAIL_INTAKE_UPLOAD_MEDIA=1), after each successful
    POST /v1/units upload VL crop blobs and/or Hostinger attachment bytes via
    multipart POST to /v1/units/{id}/media (field ``file``).

    Always sets source=mail + unique source_item_id so POST /v1/units never
    hits Duplicate entry 'ebay-' on uq_inventory_source_item.
    """
    results = []
    att_map = attachments_by_id or {}
    for lot in plan.lots:
        has_media = bool(lot.attachment_ids) or bool(lot.media_blobs)
        if not has_media and plan.unassigned_attachment_ids:
            results.append({"lot": lot.label, "skipped": "no mapped attachments"})
            continue
        kind = getattr(lot, "kind", None) or ("lot" if lot.is_lot else "item")
        source_item_id = make_source_item_id(
            uid=uid, message_id=message_id, lot_index=lot.index, kind=kind
        )
        unit_id = make_unit_id(key=key, lot_index=lot.index, kind=kind)
        enrichment: Dict[str, Any] = {}
        if env_bool("MAIL_INTAKE_ENRICH", False):
            enrichment = _enrich_lot(
                lot,
                mail_client=mail_client,
                folder=folder,
                uid=uid,
                att_map=att_map,
                subject=subject,
                item_type=unit_item_type(lot),
            )
        payload = build_unit_payload(
            lot=lot,
            source="mail",
            source_item_id=source_item_id,
            unit_id=unit_id,
            specs_extra={
                "mail_intake_key": key,
                "mail_uid": uid,
                "mail_message_id": (message_id or "")[:200],
                "mail_subject": subject[:200],
                "mail_source_item_id": source_item_id,
            },
            enrichment=enrichment,
        )
        # Belt-and-suspenders: never POST a collapsed ebay- id.
        if not payload["source_item_id"] or payload["source_item_id"] in _FORBIDDEN_SOURCE_ITEM_IDS:
            raise RuntimeError(
                f"refusing POST /units with source_item_id={payload['source_item_id']!r}"
            )
        if re.fullmatch(r"ebay-?", str(payload["source_item_id"]), flags=re.I):
            raise RuntimeError(
                f"refusing POST /units with ebay-collapsed source_item_id="
                f"{payload['source_item_id']!r}"
            )
        _, data = http_json(
            "POST",
            f"{inv_base.rstrip('/')}/units",
            token=inv_token,
            body=payload,
        )
        row: Dict[str, Any] = {
            "lot": lot.label,
            "kind": kind,
            "is_lot": bool(lot.is_lot),
            "list_price": lot.list_price,
            "source_item_id": source_item_id,
            "unit_id": unit_id,
            "unit": data,
        }
        if upload_media:
            if not has_media:
                row["media"] = {"ok": True, "uploaded": [], "note": "no media"}
            elif mail_client is None and lot.attachment_ids and not lot.media_blobs:
                row["media"] = {
                    "ok": False,
                    "error": "upload_media set but mail_client missing",
                }
            else:
                try:
                    media_ref = resolve_media_unit_id(
                        create_payload=data,
                        inv_token=inv_token,
                        inv_base=inv_base,
                        source_item_id=source_item_id,
                        unit_id=unit_id,
                    )
                except Exception as e:  # noqa: BLE001
                    row["media"] = {
                        "ok": False,
                        "error": f"resolve numeric unit id failed: {e}"[:400],
                    }
                    results.append(row)
                    continue
                row["media_unit_ref"] = media_ref
                uploaded = upload_lot_media(
                    mail_client=mail_client,
                    folder=folder,
                    uid=uid,
                    inv_token=inv_token,
                    inv_base=inv_base,
                    media_unit_ref=media_ref,
                    attachment_ids=list(lot.attachment_ids),
                    attachments_by_id=att_map,
                    media_blobs=list(lot.media_blobs) if lot.media_blobs else None,
                )
                ok_n = sum(1 for m in uploaded if m.get("ok"))
                row["media"] = {
                    "ok": ok_n == len(uploaded) and len(uploaded) > 0,
                    "uploaded_ok": ok_n,
                    "uploaded_total": len(uploaded),
                    "items": uploaded,
                }
        if env_bool("MAIL_INTAKE_VERIFY_FILL", True):
            row["fields"] = finalize_unit_fields(
                inv_token=inv_token,
                inv_base=inv_base,
                unit_ref=_finalize_unit_ref(
                    data,
                    row.get("media_unit_ref"),
                    inv_token=inv_token,
                    inv_base=inv_base,
                    source_item_id=source_item_id,
                    unit_id=unit_id,
                ),
                desired={k: v for k, v in payload.items() if k not in ("specs_json",)},
                use_media_urls=upload_media,
            )
        results.append(row)
    return results


def backfill_media_for_message(
    client: MailClient,
    *,
    folder: str,
    uid: int,
    inv_token: str,
    inv_base: str,
    delimiter: str,
    notify: bool,
    intake_address: str,
    unit_id_override: Optional[str] = None,
    source_item_id_override: Optional[str] = None,
) -> dict:
    """Upload media for an existing draft unit — no POST /v1/units.

    Resolves numeric id via source_item_id / unit_id GET, then multipart
    POST /units/{id}/media. Safe for LOT_MAIL_* rows that already exist
    (e.g. mail uid 18 / LOT_MAIL_0ABFE2_1) without double-creating.
    """
    msg = client.get_message(folder, uid)
    text_parts = client.get_text(folder, uid)
    subject = str(msg.get("subject") or "")
    message_id = str(msg.get("messageId") or "")
    attachments = parse_attachments(msg)
    key = message_key(client.mailbox, folder, uid, message_id)
    plan = plan_lots(
        subject=subject,
        plain=text_parts.get("text"),
        html=text_parts.get("html"),
        attachments=attachments,
        delimiter=delimiter,
    )
    att_map = {a.id: a for a in attachments if a.id}
    plan = apply_vl_expansion(
        plan,
        mail_client=client,
        folder=folder,
        uid=uid,
        attachments_by_id=att_map,
    )
    results: List[dict] = []
    for lot in plan.lots:
        kind = getattr(lot, "kind", None) or ("lot" if lot.is_lot else "item")
        source_item_id = (
            (source_item_id_override or "").strip()
            or make_source_item_id(
                uid=uid, message_id=message_id, lot_index=lot.index, kind=kind
            )
        )
        unit_id = (
            (unit_id_override or "").strip()
            or make_unit_id(key=key, lot_index=lot.index, kind=kind)
        )
        row: Dict[str, Any] = {
            "lot": lot.label,
            "kind": kind,
            "source_item_id": source_item_id,
            "unit_id": unit_id,
            "backfill": True,
        }
        has_media = bool(lot.attachment_ids) or bool(lot.media_blobs)
        if not has_media:
            row["media"] = {"ok": True, "uploaded": [], "note": "no attachments"}
            results.append(row)
            continue
        try:
            media_ref = resolve_media_unit_id(
                create_payload=None,
                inv_token=inv_token,
                inv_base=inv_base,
                source_item_id=source_item_id,
                unit_id=unit_id,
            )
        except Exception as e:  # noqa: BLE001
            row["media"] = {
                "ok": False,
                "error": f"resolve numeric unit id failed: {e}"[:400],
            }
            results.append(row)
            continue
        row["media_unit_ref"] = media_ref
        uploaded = upload_lot_media(
            mail_client=client,
            folder=folder,
            uid=uid,
            inv_token=inv_token,
            inv_base=inv_base,
            media_unit_ref=media_ref,
            attachment_ids=list(lot.attachment_ids),
            attachments_by_id=att_map,
            media_blobs=list(lot.media_blobs) if lot.media_blobs else None,
        )
        ok_n = sum(1 for m in uploaded if m.get("ok"))
        row["media"] = {
            "ok": ok_n == len(uploaded) and len(uploaded) > 0,
            "uploaded_ok": ok_n,
            "uploaded_total": len(uploaded),
            "items": uploaded,
        }
        results.append(row)

    report = {
        "uid": uid,
        "key": key,
        "subject": subject,
        "messageId": message_id,
        "mode": "backfill_media",
        "write": results,
        "at": utc_now(),
    }
    if notify:
        bits = []
        for row in results:
            m = row.get("media") if isinstance(row, dict) else None
            if not isinstance(m, dict):
                continue
            ref = row.get("media_unit_ref") or "?"
            if "uploaded_ok" in m:
                bits.append(
                    f"{row.get('unit_id')} → id={ref}: "
                    f"{m.get('uploaded_ok')}/{m.get('uploaded_total')} ok"
                )
            elif m.get("error"):
                bits.append(f"{row.get('unit_id')}: {m.get('error')}")
        if bits:
            discord_notify(
                f"**Mail intake media backfill** `{intake_address}` uid={uid}\n"
                + "\n".join(f"• {b}" for b in bits[:12])
            )
            report["discord"] = {"ok": True, "via": "gateway"}
    return report


def process_message(
    client: MailClient,
    state: EmailState,
    *,
    folder: str,
    uid: int,
    dry_run: bool,
    write_units: bool,
    upload_media: bool,
    notify: bool,
    intake_address: str,
    delimiter: str,
) -> dict:
    msg = client.get_message(folder, uid)
    text_parts = client.get_text(folder, uid)
    subject = str(msg.get("subject") or "")
    message_id = str(msg.get("messageId") or "")
    frm = msg.get("from") or {}
    from_addr = ""
    if isinstance(frm, dict):
        from_addr = str(frm.get("address") or frm.get("name") or "")
    attachments = parse_attachments(msg)
    key = message_key(client.mailbox, folder, uid, message_id)

    if state.has(key):
        return {"uid": uid, "key": key, "skipped": "already_processed"}

    # Strict intake gate (default ON): subject marker (fuckshit|hex|keywords) + ≥1 image.
    # Skipped messages are marked silently (no Discord / no WRITE).
    filt_cfg = IntakeFilterConfig.from_env()
    filt = evaluate_intake(
        subject=subject,
        from_addr=from_addr,
        attachments=attachments,
        config=filt_cfg,
    )
    if not filt.ok:
        status = "skipped_not_intake"
        report = {
            "uid": uid,
            "key": key,
            "subject": subject,
            "from": from_addr,
            "messageId": message_id,
            "dry_run": dry_run,
            "skipped": "not_intake",
            "filter": {
                "ok": False,
                "reasons": filt.reasons,
                "image_count": filt.image_count,
                "subject_sha256": filt.subject_sha256,
                "subject_marker_hit": filt.subject_marker_hit,
                **filter_status_dict(filt_cfg),
            },
            "status": status,
            "at": utc_now(),
        }
        if filt_cfg.mark_non_intake:
            state.mark(
                key,
                ProcessedEntry(
                    status=status,
                    subject=subject[:200],
                    message_id=message_id,
                    notes=filt.skip_reason[:300],
                    uid=uid,
                ),
            )
        # No Discord / no inventory for non-intake mail (avoids spam + false units).
        return report

    plan = plan_lots(
        subject=subject,
        plain=text_parts.get("text"),
        html=text_parts.get("html"),
        attachments=attachments,
        delimiter=delimiter,
    )
    # Belt-and-suspenders: never Discord/WRITE empty plans (Stripe/PayPal/etc).
    # Prefer ≥1 image; plan.mode=="empty" or zero units → silent mark + return.
    if (
        plan.mode == "empty"
        or not plan.lots
        or filt.image_count < 1
    ):
        status = "skipped_not_intake"
        reason = (
            f"empty plan (mode={plan.mode}, units={len(plan.lots)}, "
            f"images={filt.image_count})"
        )
        report = {
            "uid": uid,
            "key": key,
            "subject": subject,
            "from": from_addr,
            "messageId": message_id,
            "dry_run": dry_run,
            "skipped": "not_intake",
            "filter": {
                "ok": False,
                "reasons": [reason],
                "image_count": filt.image_count,
                "subject_sha256": filt.subject_sha256,
                **filter_status_dict(filt_cfg),
            },
            "plan": {"mode": plan.mode, "lots": [], "notes": plan.notes},
            "status": status,
            "at": utc_now(),
        }
        if filt_cfg.mark_non_intake:
            state.mark(
                key,
                ProcessedEntry(
                    status=status,
                    subject=subject[:200],
                    message_id=message_id,
                    notes=reason[:300],
                    uid=uid,
                ),
            )
        return report

    att_by_id = {a.id: a for a in attachments if a.id}
    if not dry_run and write_units and agent_vl.agent_mode():
        gate = agent_gate_for_plan(
            client, folder, uid, plan, att_by_id, queue=agent_vl.default_queue(), owner={"kind": "mail", "key": key}
        )
        if gate == "pending":
            return {"uid": uid, "key": key, "subject": subject, "pending": "vision_agent", "status": "pending_agent", "at": utc_now()}
        if gate == "failed":
            plan.notes.append("vision agent failed for this message: continuing without crops/enrichment")
    # VL multi-item crop (env-gated). Downloads candidate photos when active.
    plan = apply_vl_expansion(
        plan,
        mail_client=client,
        folder=folder,
        uid=uid,
        attachments_by_id=att_by_id,
    )

    report = {
        "uid": uid,
        "key": key,
        "subject": subject,
        "from": from_addr,
        "messageId": message_id,
        "dry_run": dry_run,
        "vl": vl_status(),
        "filter": {
            "ok": True,
            "image_count": filt.image_count,
            "subject_sha256": filt.subject_sha256,
            "subject_marker_hit": filt.subject_marker_hit,
            **filter_status_dict(filt_cfg),
        },
        "plan": {
            "mode": plan.mode,
            "lots": [
                {
                    "label": l.label,
                    "kind": l.kind,
                    "is_lot": l.is_lot,
                    "item_type": l.item_type,
                    "listing_policy": getattr(l, "listing_policy", None),
                    "list_price": l.list_price,
                    "stated_lot_value": l.stated_lot_value,
                    "attachment_ids": l.attachment_ids,
                    "vl_crops": [
                        {"filename": b.filename, "label": b.label, "bytes": len(b.data)}
                        for b in (l.media_blobs or [])
                    ],
                    "reason": l.reason,
                    "section_preview": l.section_text,
                }
                for l in plan.lots
            ],
            "unassigned_attachment_ids": plan.unassigned_attachment_ids,
            "notes": plan.notes,
        },
        "attachments": summarize_attachments(attachments),
        "at": utc_now(),
    }

    if notify:
        content = format_discord_report(
            subject=subject,
            from_addr=from_addr,
            uid=uid,
            key=key,
            dry_run=dry_run,
            plan=plan,
            attachments=attachments,
            intake_address=intake_address,
        )
        report["discord"] = discord_notify(content)

    write_result = None
    status = "dry_run_reported"
    if not dry_run and write_units:
        # Never invent inventory from empty / zero-image plans.
        if not plan.lots or filt.image_count < 1:
            status = "skipped_not_intake"
            report["skipped"] = "not_intake"
            report["notes"] = "refusing WRITE: empty plan or zero images"
        else:
            inv_token = env("S_MART_API_TOKEN")
            if not inv_token:
                raise RuntimeError("MAIL_INTAKE_WRITE_UNITS=1 requires S_MART_API_TOKEN")
            inv_base = env("S_MART_API_BASE", INV_API_DEFAULT) or INV_API_DEFAULT
            write_result = maybe_write_units(
                inv_token=inv_token,
                inv_base=inv_base,
                plan=plan,
                subject=subject,
                key=key,
                uid=uid,
                message_id=message_id,
                upload_media=upload_media,
                mail_client=client if (upload_media or env_bool("MAIL_INTAKE_ENRICH", False)) else None,
                folder=folder,
                attachments_by_id=att_by_id if (upload_media or env_bool("MAIL_INTAKE_ENRICH", False)) else None,
            )
            report["write"] = write_result
            report["upload_media"] = upload_media
            status = "written"
        if upload_media and notify:
            media_bits = []
            for row in write_result or []:
                m = row.get("media") if isinstance(row, dict) else None
                if not isinstance(m, dict):
                    continue
                if "uploaded_ok" in m:
                    media_bits.append(
                        f"{row.get('unit_id') or row.get('lot')}: "
                        f"{m.get('uploaded_ok')}/{m.get('uploaded_total')} ok"
                    )
                elif m.get("error"):
                    media_bits.append(f"{row.get('lot')}: {m.get('error')}")
            if media_bits:
                discord_notify(
                    "**Mail intake media**\n" + "\n".join(f"• {b}" for b in media_bits[:12])
                )
    elif not dry_run and not write_units:
        status = "skipped"
        report["notes"] = "dry_run off but WRITE_UNITS not enabled — no inventory POST"

    # Mark processed so dry-run does not spam every poll.
    state.mark(
        key,
        ProcessedEntry(
            status=status,
            subject=subject[:200],
            message_id=message_id,
            notes=plan.mode,
            uid=uid,
        ),
    )
    report["status"] = status
    return report


def _run_once(args: argparse.Namespace) -> int:
    # Prefer Discord ops shared .env
    for candidate in (
        Path(args.env_file) if args.env_file else None,
        Path("/opt/s-mart-discord-ops/.env"),
        Path(__file__).resolve().parent.parent / ".env",
        Path(__file__).resolve().parent / ".env",
    ):
        if candidate:
            load_dotenv(candidate)

    token = mail_token()
    mailbox = mailbox_id()
    folder = env("HOSTINGER_MAIL_FOLDER", "INBOX") or "INBOX"
    intake_address = (
        env("HOSTINGER_MAIL_INTAKE_ADDRESS", "ops@example.com")
        or "ops@example.com"
    )
    delimiter = env("EMAIL_UNIT_DELIMITER", DEFAULT_DELIMITER) or DEFAULT_DELIMITER
    dry_run = not args.write and env_bool("MAIL_INTAKE_DRY_RUN", True)
    if args.dry_run:
        dry_run = True
    write_units = args.write or env_bool("MAIL_INTAKE_WRITE_UNITS", False)
    if dry_run:
        write_units = False
    # Media upload only after unit create; requires WRITE path + explicit gate.
    upload_media = (args.upload_media or env_bool("MAIL_INTAKE_UPLOAD_MEDIA", False)) and write_units
    notify = not args.no_notify and env_bool("MAIL_INTAKE_DISCORD_NOTIFY", True)

    state_path = Path(
        args.state_file
        or env(
            "MAIL_INTAKE_STATE_PATH",
            "/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json",
        )
        or "state/processed_ids.json"
    )
    state = EmailState(state_path)
    client = MailClient(token, mailbox)

    if args.probe:
        me = client.me()
        print(json.dumps({"me": me, "mailbox": mailbox, "folder": folder}, indent=2))
        return 0

    if args.health_inventory:
        inv_token = env("S_MART_API_TOKEN")
        if not inv_token:
            print("S_MART_API_TOKEN unset", file=sys.stderr)
            return 2
        inv_base = env("S_MART_API_BASE", INV_API_DEFAULT) or INV_API_DEFAULT
        print(json.dumps(inventory_health(inv_token, inv_base), indent=2))
        return 0

    if getattr(args, "backfill_media", False):
        backfill_uid = getattr(args, "uid", None)
        if backfill_uid is None:
            print("--backfill-media requires --uid <mail_uid>", file=sys.stderr)
            return 2
        inv_token = env("S_MART_API_TOKEN")
        if not inv_token:
            print("S_MART_API_TOKEN unset", file=sys.stderr)
            return 2
        inv_base = env("S_MART_API_BASE", INV_API_DEFAULT) or INV_API_DEFAULT
        try:
            report = backfill_media_for_message(
                client,
                folder=folder,
                uid=int(backfill_uid),
                inv_token=inv_token,
                inv_base=inv_base,
                delimiter=delimiter,
                notify=notify,
                intake_address=intake_address,
                unit_id_override=getattr(args, "unit_id", None),
                source_item_id_override=getattr(args, "source_item_id", None),
            )
        except Exception as e:  # noqa: BLE001
            report = {
                "uid": int(backfill_uid),
                "mode": "backfill_media",
                "error": str(e),
                "at": utc_now(),
            }
            if notify:
                discord_notify(
                    f"**Mail intake media backfill ERROR** uid={backfill_uid} "
                    f"`{intake_address}`\n```{str(e)[:500]}```"
                )
            print(json.dumps(report, indent=2))
            return 1
        print(json.dumps(report, indent=2))
        return 0

    data = client.list_messages(folder=folder, page=1, per_page=args.per_page)
    messages = data.get("data") if isinstance(data, dict) else data
    if not isinstance(messages, list):
        messages = []

    results = []
    for m in messages:
        uid = int(m.get("uid"))
        mid = str(m.get("messageId") or "")
        key = message_key(mailbox, folder, uid, mid)
        if state.has(key) and not args.reprocess:
            continue
        # Optional: only process unseen if flag present
        if args.unseen_only and m.get("unseen") is False:
            continue
        try:
            results.append(
                process_message(
                    client,
                    state,
                    folder=folder,
                    uid=uid,
                    dry_run=dry_run,
                    write_units=write_units,
                    upload_media=upload_media,
                    notify=notify,
                    intake_address=intake_address,
                    delimiter=delimiter,
                )
            )
        except Exception as e:  # noqa: BLE001 — one message must not kill the poll
            err = {"uid": uid, "error": str(e), "at": utc_now()}
            results.append(err)
            ops_alerts.alert("mail-poll", f"message uid {uid} failed: {e}", key="mail-poll:message")
            if notify:
                discord_notify(
                    f"**Mail intake ERROR** uid={uid} `{intake_address}`\n```{str(e)[:500]}```"
                )
            # Route infra failures also hint agent-alerts if configured separately — inventory channel gets summary.

    skipped_not_intake = sum(
        1
        for r in results
        if isinstance(r, dict) and r.get("skipped") == "not_intake"
    )
    summary = {
        "at": utc_now(),
        "mailbox": mailbox,
        "intake_address": intake_address,
        "folder": folder,
        "dry_run": dry_run,
        "write_units": write_units,
        "upload_media": upload_media,
        "filter": filter_status_dict(),
        "listed": len(messages),
        "processed": len(results),
        "skipped_not_intake": skipped_not_intake,
        "state_count": state.count(),
        "results": results,
    }
    _LAST_RUN.update(listed=len(messages), processed=len(results), errors=sum(1 for r in results if isinstance(r, dict) and r.get("error")))
    print(json.dumps(summary, indent=2))
    return 0


_LAST_RUN: Dict[str, Any] = {}


def heartbeat_path() -> Path:
    explicit = env("MAIL_INTAKE_HEARTBEAT_FILE")
    if explicit:
        return Path(explicit)
    state = env("MAIL_INTAKE_STATE_PATH", "/opt/s-mart-discord-ops/mail-intake/state/processed_ids.json")
    return Path(state).parent / "heartbeat.json"


def write_heartbeat(ok: bool, error: str = "") -> None:
    """Last poll result for the gateway's stale-poller check (never raises)."""
    try:
        p = heartbeat_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"at": utc_now(), "ok": ok, "error": error[:200], **_LAST_RUN}), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def run_once(args: argparse.Namespace) -> int:
    """One poll. A crash alerts #agent-alerts (one line) and is recorded in the heartbeat; the exception still propagates."""
    _LAST_RUN.clear()
    try:
        rc = _run_once(args)
    except Exception as e:  # noqa: BLE001
        msg = f"{type(e).__name__}: {str(e)[:160]}"
        ops_alerts.alert("mail-poll", f"poll failed: {msg}", key="mail-poll:crash")
        if _is_poll(args):
            write_heartbeat(False, msg)
        raise
    if _is_poll(args):
        write_heartbeat(rc == 0, "" if rc == 0 else f"exit {rc}")
    return rc


def _is_poll(args: argparse.Namespace) -> bool:
    return not (getattr(args, "probe", False) or getattr(args, "health_inventory", False) or getattr(args, "backfill_media", False))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Hostinger Mail intake poller")
    p.add_argument("--env-file", help="Path to .env (default: discord-ops .env)")
    p.add_argument(
        "--state-file",
        help="processed_ids.json path",
    )
    p.add_argument("--per-page", type=int, default=25)
    p.add_argument("--probe", action="store_true", help="GET /me and exit")
    p.add_argument(
        "--health-inventory",
        action="store_true",
        help="GET inventory /health and exit",
    )
    p.add_argument("--dry-run", action="store_true", help="Force dry-run")
    p.add_argument(
        "--write",
        action="store_true",
        help="Enable inventory POST (requires MAIL_INTAKE_WRITE_UNITS semantics)",
    )
    p.add_argument(
        "--upload-media",
        action="store_true",
        help="After POST /units, download Mail attachments and POST /units/{id}/media "
        "(MAIL_INTAKE_UPLOAD_MEDIA=1; requires --write / WRITE_UNITS)",
    )
    p.add_argument(
        "--backfill-media",
        action="store_true",
        help="Upload media for an existing draft unit (no POST /units). Requires --uid.",
    )
    p.add_argument(
        "--uid",
        type=int,
        help="Mail IMAP uid (required with --backfill-media)",
    )
    p.add_argument(
        "--unit-id",
        help="Existing inventory unit_id override for --backfill-media "
        "(e.g. LOT_MAIL_0ABFE2_1)",
    )
    p.add_argument(
        "--source-item-id",
        help="Existing source_item_id override for --backfill-media "
        "(e.g. mail-18-lot-1 or mail-18-lot-1-<hash>)",
    )
    p.add_argument("--no-notify", action="store_true")
    p.add_argument("--reprocess", action="store_true", help="Ignore email_state")
    p.add_argument("--unseen-only", action="store_true")
    return p


def main() -> int:
    return run_once(build_parser().parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
