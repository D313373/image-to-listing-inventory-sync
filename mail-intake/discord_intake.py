"""Discord #intake pipeline: the mail-intake pipeline behind a chat front door.

Same stages as ``mail_intake_poller`` and the same shared code:

    parse (grammar) -> plan blocks (lot_rules) -> VL multi-crop -> VL read
    -> unit envelope (unit_envelope) -> units HTTP API -> draft gate (gateway)

Differences are only at the edges: input is a Discord message, every stage
persists its state on the unit (``ebay_sync_meta.intake``) so the status board is
derived from the units API, and operator overrides replace agent values.

Hard rules kept: inventory only through ``UnitsApi`` (no Postgres); no eBay call
of any kind (Sell PATCH / list stay gated in the gateway); nothing is guessed.
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
import sys
import threading
import urllib.parse
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import agent_vl
import ops_alerts
from envelope_core import (
    as_obj,
    deep_merge,
    is_blank,
    reconcile_patch,
    unhealthy_json_columns,
    unit_missing_for_ready,
)
from intake_grammar import ParsedBlock, ParsedEdit, parse_message
from intake_overrides import (
    apply_overrides,
    describe_hint,
    merge_enrichment,
    overrides_meta,
    patch_for_overrides,
    read_needed,
    values_from_meta,
)
import intake_comps
from intake_duplicates import active_for_duplicate_guard, duplicate_match, merge_signature_sets, signature_set
from intake_photo import check_photo
from intake_render import render_understood
from intake_shared import agent_qty, build_unit_payload
from mail_intake_poller import extract_numeric_unit_id
from lot_rules import (
    DEFAULT_DELIMITER,
    LOT_HAGGLE_FACTOR,
    LotPlan,
    PhotoBlock,
    blocks_to_base_units,
    classify_sellable,
    lot_list_price,
)
from unit_envelope import DRAFT_REQUIRED_FIELDS, category_id_for
from units_api import ApiError, UnitsApi

# ---- states -----------------------------------------------------------------
RECEIVED = "received"
CROPPING = "cropping"
READING = "reading"
DRAFTED = "drafted"
AWAITING = "awaiting_thumbs_up"
NEEDS_ATTENTION = "needs_attention"
APPROVED = "approved"
LISTED = "listed"
HELD = "held"
SKIPPED = "skipped"

ACTIVE_STATES = frozenset({RECEIVED, CROPPING, READING})
STATE_ORDER = (NEEDS_ATTENTION, RECEIVED, CROPPING, READING, DRAFTED, AWAITING, APPROVED, HELD, LISTED, SKIPPED)
TERMINAL_STATES = frozenset({LISTED, SKIPPED, HELD, APPROVED})
PENDING_APPROVAL_STATUS = "pending_approval"
LOCKED_MSG = "already approved, edit via #listings"

BINDABLE_STATES = frozenset({AWAITING, DRAFTED})

PROBLEM_TEXT = {
    "blurry": "photo looks blurry",
    "too_small": "photo resolution is too small",
    "unreadable": "photo could not be decoded",
    "no_item": "no item found in the photo",
    "crop_failed": "multi-item crop failed",
    "no_photos": "no photos yet",
    "error": "pipeline error",
    "agent_failed": "the vision agent could not read this item (retried automatically)",
}


# Only these stop a unit at needs_attention (no usable photo, a failed agent, a pipeline/API error). Everything else
# (blurry, no item found, crop failed, missing fields) never blocks: the unit drafts and staff decide on the thumbs-up.
BLOCKING_CODES = frozenset({"no_photos", "unreadable", "error", "agent_failed"})
# The only missing fields worth a card warning. Item specifics, package data, policies,
# location and free-text condition notes are not blanket listing requirements.
FLAG_FIELDS = ("title", "list_price", "category_id", "condition_id")
FLAG_TEXT = {"title": "title", "list_price": "list price", "category_id": "category", "condition_id": "condition"}
DEFAULT_CONDITION_ID = "USED_GOOD"
DEFAULT_CONDITION_TEXT = "Pre-owned. Condition judged from the photos only; see photos for details."


class Aborted(Exception):
    """Unit was skipped while a background stage was running."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _env_bool(environ: Mapping[str, str], name: str, default: bool) -> bool:
    v = environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def group_crop_photos(crops: List["Photo"]) -> Tuple[List[List["Photo"]], str]:
    """Group crops by commercial listing key; legacy providers stay one crop per listing."""
    grouped: "OrderedDict[str, List[Photo]]" = OrderedDict()
    for i, crop in enumerate(crops):
        key = crop.group_key or crop.label or f"crop-{i + 1}"
        grouped.setdefault(key, []).append(crop)
    if not any(c.group_key for c in crops):
        return [[c] for c in crops], "crop"
    return list(grouped.values()), "group"


@dataclass
class Photo:
    filename: str
    content_type: str
    data: bytes
    media_id: Any = None
    url: str = ""
    label: str = ""
    source_attachment_id: str = ""
    group_key: str = ""
    component_id: str = ""


class VlAdapter:
    """The real VL stack (``vl_crop``). Tests inject a fake with the same methods."""

    def enabled(self) -> bool:
        from vl_crop import vl_enabled

        return vl_enabled()

    def status(self) -> Dict[str, Any]:
        from vl_crop import vl_status

        return vl_status()

    def detect_and_crop(self, raw: bytes, *, filename: str, content_type: str, source_attachment_id: str):
        from vl_crop import detect_and_crop_multi

        return detect_and_crop_multi(
            raw, filename=filename, content_type=content_type, source_attachment_id=source_attachment_id
        )

    def describe(self, raw: bytes, *, context_text: str, item_type: str, filename: str, content_type: str, group_key: str = "") -> Dict[str, Any]:
        from vl_crop import describe_item

        return describe_item(
            raw, context_text=context_text, item_type=item_type, filename=filename,
            content_type=content_type, group_key=group_key,
        )


# ---- ids --------------------------------------------------------------------
def message_key(guild_id: str, channel_id: str, message_id: str) -> str:
    return f"discord:{guild_id}:{channel_id}:{message_id}"


def make_discord_unit_id(*, key: str, block: int, kind: str, crop: int = 0, tag: str = "") -> str:
    kind_s = "lot" if kind == "lot" else "item"
    prefix = "LOT_DISC" if kind_s == "lot" else "ITEM_DISC"
    digest = hashlib.sha256(f"{key}:{kind_s}:{block}:{crop}:{tag}".encode("utf-8")).hexdigest()[:6].upper()
    suffix = f"c{crop}" if crop else ""
    suffix += tag
    return f"{prefix}_{digest}_{block}{suffix}"


def make_discord_source_item_id(*, message_id: str, block: int, kind: str, crop: int = 0, tag: str = "") -> str:
    kind_s = "lot" if kind == "lot" else "item"
    sid = f"discord-{message_id}-{kind_s}-{block}" + (f"c{crop}" if crop else "") + tag
    if not message_id or not sid.startswith("discord-"):
        raise RuntimeError(f"refusing unsafe source_item_id={sid!r}")
    return sid


# ---- row helpers --------------------------------------------------------------
def intake_meta(row: Mapping[str, Any]) -> Dict[str, Any]:
    meta = as_obj(row.get("ebay_sync_meta"))
    intake = meta.get("intake")
    return dict(intake) if isinstance(intake, dict) else {}


def active_media(row: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Unit photos in intended order, minus soft-removed rows."""
    intake = intake_meta(row)
    removed = {str(x) for x in intake.get("removed_media") or []}
    media = [
        m
        for m in (row.get("media") or [])
        if isinstance(m, dict) and str(m.get("id")) not in removed and str(m.get("media_type") or "image").startswith("image")
    ]
    media.sort(key=lambda m: (m.get("sort_order") is None, m.get("sort_order") or 0, _num_id(m.get("id"))))
    order = [str(x) for x in intake.get("photo_order") or []]
    if order:
        rank = {mid: i for i, mid in enumerate(order)}
        media.sort(key=lambda m: rank.get(str(m.get("id")), len(rank) + _num_id(m.get("id"))))
    return media


def _num_id(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def effective_state(row: Mapping[str, Any]) -> str:
    """Board state: persisted intake state, overridden by what the units SoR says."""
    intake = intake_meta(row)
    state = str(intake.get("state") or RECEIVED)
    status = str(row.get("status") or "").strip().lower()
    if state == SKIPPED:
        return SKIPPED
    if status in ("listed", "live") or not is_blank(row.get("ebay_item_id")):
        return LISTED
    if status == "ready_to_list":
        return APPROVED
    if status == "held" and state != SKIPPED:
        return HELD
    if status == PENDING_APPROVAL_STATUS and state in (DRAFTED, AWAITING):
        return AWAITING
    return state if state in STATE_ORDER else RECEIVED


def ref_of(row: Mapping[str, Any]) -> str:
    """Stable key for a unit: its ``unit_id`` when stored, else the numeric ``id`` (live rows have unit_id NULL)."""
    uid = str(row.get("unit_id") or "").strip()
    if uid:
        return uid
    return str(row.get("id") if row.get("id") is not None else "").strip()


def _agent_view(agent: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(agent, dict) or not agent.get("job_id"):
        return None
    return {k: agent.get(k) for k in ("state", "attempts", "error", "stage", "next_at", "url") if agent.get(k) is not None}


def open_problems(intake: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [p for p in intake.get("problems") or [] if isinstance(p, dict) and not p.get("acked")]


def blocking_problems(intake: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [p for p in open_problems(intake) if p.get("code") in BLOCKING_CODES]


@dataclass
class Result:
    ok: bool = True
    unit_id: str = ""
    state: str = ""
    steps: List[str] = field(default_factory=list)
    changed: Dict[str, Any] = field(default_factory=dict)
    messages: List[str] = field(default_factory=list)
    warnings: List[Dict[str, Any]] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    new_units: List[str] = field(default_factory=list)
    needs: str = ""  # busy | choice | ...
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "unit_id": self.unit_id,
            "state": self.state,
            "steps": self.steps,
            "changed": self.changed,
            "messages": self.messages,
            "warnings": self.warnings,
            "missing": self.missing,
            "new_units": self.new_units,
            "needs": self.needs,
            "error": self.error,
        }


class IntakeEngine:
    def __init__(
        self,
        api: UnitsApi,
        vl: Optional[Any] = None,
        *,
        environ: Optional[Mapping[str, str]] = None,
        spool_dir: Optional[Path] = None,
        clock: Callable[[], str] = utc_now,
        agents: Optional["agent_vl.AgentQueue"] = None,
        comps_fn: Optional[Callable[..., Any]] = None,
        alert_fn: Optional[Callable[..., Any]] = None,
    ):
        self.api = api
        self.agents = agents
        self.vl = vl or (agent_vl.AgentVl(agents) if agents is not None else VlAdapter())
        self.environ = environ if environ is not None else os.environ
        self.alert = alert_fn if alert_fn is not None else (lambda *a, **k: ops_alerts.alert(*a, environ=self.environ, **k))
        self.spool_dir = Path(spool_dir) if spool_dir else None
        self.clock = clock
        self.delimiter = self.environ.get("EMAIL_UNIT_DELIMITER") or DEFAULT_DELIMITER
        self.enrich = _env_bool(self.environ, "INTAKE_ENRICH", True)
        self.skip_status = (self.environ.get("INTAKE_SKIP_STATUS") or "held").strip() or "held"
        self.price_comps = comps_fn if comps_fn is not None else (intake_comps.comps_price if intake_comps.enabled(self.environ) else None)
        self.json_warnings: Dict[str, str] = {}
        self.config_errors: List[str] = []
        self._locks: Dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    # ---- plumbing ---------------------------------------------------------
    def _lock(self, unit_id: str) -> "threading.RLock":
        with self._locks_guard:
            return self._locks.setdefault(unit_id, threading.RLock())

    def _row(self, unit_id: str) -> Dict[str, Any]:
        row = self.api.get_unit(unit_id)
        if not row:
            raise ApiError(f"unit {unit_id} not found", 404)
        return row

    def _read_spool(self, path: str) -> bytes:
        if self.spool_dir is None:
            raise RuntimeError("spool dir not configured")
        root = self.spool_dir.resolve()
        p = Path(path).resolve()
        if root != p and root not in p.parents:
            raise RuntimeError("attachment path outside spool dir")
        return p.read_bytes()

    def _meta(
        self,
        row: Mapping[str, Any],
        *,
        state: Optional[str] = None,
        intake_update: Optional[Mapping[str, Any]] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Full merged ``ebay_sync_meta`` (always sent whole: the API may replace or merge)."""
        meta = as_obj(row.get("ebay_sync_meta"))
        intake = dict(meta.get("intake") or {})
        if state is not None:
            if state in ACTIVE_STATES and str(intake.get("state")) == SKIPPED:
                raise Aborted(ref_of(row))
            intake["state"] = state
            intake["state_at"] = self.clock()
        if intake_update:
            intake.update(copy.deepcopy(dict(intake_update)))
        meta["intake"] = intake
        if extra:
            meta = deep_merge(meta, extra)
            meta["intake"] = intake
        return meta

    def _patch(self, unit_id: str, body: Dict[str, Any]) -> None:
        """PATCH; on 400/422 retry once with ops-only columns dropped (listing-edit does the same)."""
        try:
            self.api.patch_unit(unit_id, body)
        except ApiError as e:
            if e.status in (400, 422):
                slim = {k: v for k, v in body.items() if k not in ("specs_json", "config_key", "photo_count", "item_type")}
                if slim != body:
                    self.api.patch_unit(unit_id, slim)
                    return
            raise

    def _post(self, payload: Dict[str, Any]) -> str:
        """POST a new unit and return the key every later GET/PATCH uses.

        The live API answers ``{"ok":true,"written":1}`` and may store unit_id NULL; the numeric id is resolved
        (and cached) right away, and an unaddressable unit is an error here instead of a card stuck at "received"."""
        minted = str(payload.get("unit_id") or "")
        resp = self.api.post_unit(payload)
        nid = self.api.created_key(payload, resp)
        row = self.api.get_unit(nid)
        key = (ref_of(row) if row else "") or nid or minted
        bad = unhealthy_json_columns(row) if row else []
        if bad:
            row, left = self.api.heal_json(nid, bad)
            if left:
                msg = f"JSON columns invalid after create ({', '.join(left)}); later PATCHes may 500 (SQLSTATE 4025)"
                self.json_warnings[key] = msg
                print(f"[intake-worker] unit {key} (id {nid}): {msg}", file=sys.stderr, flush=True)
            else:
                print(f"[intake-worker] unit {key} (id {nid}): healed JSON columns {', '.join(bad)}", file=sys.stderr, flush=True)
        return key

    def _set_state(self, unit_id: str, state: str, **intake_update: Any) -> Dict[str, Any]:
        row = self._row(unit_id)
        meta = self._meta(row, state=state, intake_update=intake_update)
        self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
        return row

    def _problem(self, intake: Dict[str, Any], code: str, detail: str = "", photo: Optional[int] = None) -> None:
        probs = [p for p in intake.get("problems") or [] if isinstance(p, dict)]
        if code == "no_item" and any(p.get("code") == "no_item" and not p.get("acked") for p in probs):
            return
        seq = int(intake.get("problem_seq") or 0) + 1
        probs.append(
            {
                "seq": seq,
                "code": code,
                "text": PROBLEM_TEXT.get(code, code),
                "detail": detail[:200],
                "photo": photo,
                "at": self.clock(),
                "acked": False,
            }
        )
        intake["problems"] = probs
        intake["problem_seq"] = seq

    # ---- duplicate-photo guard ---------------------------------------------------
    def _signature_for_file_records(self, files: List[Mapping[str, Any]]) -> Dict[str, Any]:
        raw: List[bytes] = []
        for f in files:
            try:
                raw.append(self._read_spool(str(f.get("path") or "")))
            except Exception:  # noqa: BLE001 - processing reports unreadable/missing photos later
                continue
        return signature_set(raw) if raw else {}

    def _find_photo_duplicate(
        self,
        sig: Mapping[str, Any],
        *,
        guild: str,
        channel: str,
        message_id: str,
        block: int,
    ) -> Optional[Tuple[Dict[str, Any], str]]:
        """First live/non-terminal discord unit reusing this upload's cover photo or photo set.

        Scan failure is deliberately non-blocking: intake availability is more important than
        the guard, and exact duplicates created after this change still carry signatures.
        """
        if not sig.get("count"):
            return None
        try:
            rows = self.api.list_units(source="discord")
        except Exception:  # noqa: BLE001
            return None
        try:
            max_dist = int(self.environ.get("INTAKE_DUPLICATE_DHASH_DISTANCE") or 2)
        except (TypeError, ValueError):
            max_dist = 2
        for row in rows:
            intake = intake_meta(row)
            if not active_for_duplicate_guard(row, intake):
                continue
            if (
                str(intake.get("guild_id") or "") == guild
                and str(intake.get("channel_id") or "") == channel
                and str(intake.get("upload_message_id") or "") == message_id
            ):
                continue
            old = intake.get("photo_signatures") if isinstance(intake.get("photo_signatures"), Mapping) else None
            if not old or not old.get("count"):
                files = (intake.get("job") or {}).get("files") or []
                if files:
                    old = self._signature_for_file_records(files)
                    if old and intake:
                        try:
                            meta = self._meta(row, intake_update={"photo_signatures": old})
                            self.api.patch_unit(ref_of(row), {"ebay_sync_meta": meta})
                        except Exception:  # noqa: BLE001 - best-effort cache fill only
                            pass
            matched, why = duplicate_match(sig, old or {}, max_cover_distance=max_dist)
            if matched:
                return dict(row), why
        return None

    # ---- accept (sync, fast) ----------------------------------------------------
    def accept(self, up: Mapping[str, Any]) -> Dict[str, Any]:
        """Parse an upload, create one ``received`` unit per block, return the reply."""
        guild, channel, mid = str(up.get("guild_id") or ""), str(up.get("channel_id") or ""), str(up.get("message_id") or "")
        author = up.get("author") or {}
        attachments = list(up.get("attachments") or [])
        parsed = parse_message(str(up.get("content") or ""), attachments, delimiter=self.delimiter)
        key = message_key(guild, channel, mid)
        out_units: List[Dict[str, Any]] = []
        json_warn: List[str] = []
        now = self.clock()

        for b in parsed.blocks:
            if not b.attachment_idx and not b.is_lot and not (b.overrides or b.text):
                continue
            files = []
            for i in b.attachment_idx:
                a = attachments[i]
                files.append(
                    {
                        "name": a.get("filename") or f"photo-{i + 1}.jpg",
                        "content_type": a.get("content_type") or "image/jpeg",
                        "path": a.get("path") or "",
                    }
                )
            photo_sig = self._signature_for_file_records(files) if files else {}
            duplicate = (
                self._find_photo_duplicate(photo_sig, guild=guild, channel=channel, message_id=mid, block=b.index)
                if photo_sig and _env_bool(self.environ, "INTAKE_DUPLICATE_GUARD_ENABLED", True)
                else None
            )
            plan = self._plan_block(b, n_files=len(files))
            kind = "lot" if plan["is_lot"] else "item"
            unit_id = make_discord_unit_id(key=key, block=b.index, kind=kind)
            source_item_id = make_discord_source_item_id(message_id=mid, block=b.index, kind=kind)
            label = f"{kind}-{b.index}"
            qty = int(b.overrides.get("qty_on_hand") or 1)
            price = b.overrides.get("list_price")
            price_f = float(price) if price is not None else plan.get("list_price")
            intake = {
                "channel": "discord",
                "state": RECEIVED,
                "state_at": now,
                "unit_key": unit_id,
                "guild_id": guild,
                "channel_id": channel,
                "upload_message_id": mid,
                "author_id": str(author.get("id") or ""),
                "author_tag": str(author.get("username") or ""),
                "block": b.index,
                "label": label,
                "plan": plan,
                "job": {"text": b.text, "files": files, "lot_source": b.lot_source},
                **({"photo_signatures": photo_sig} if photo_sig else {}),
                "problems": [],
                "problem_seq": 0,
                "photo_order": [],
                "removed_media": [],
            }
            payload = {
                "unit_id": unit_id,
                "source": "discord",
                "source_item_id": source_item_id,
                "item_type": plan["item_type"],
                "status": "draft",
                "qty_on_hand": qty,
                "list_price": price_f,
                "config_key": f"{'lot' if plan['is_lot'] else ('machine' if plan['item_type'] == 'machine' else 'component')}|discord|{unit_id}",
                "specs_json": {
                    "is_lot": plan["is_lot"],
                    "listing_policy": plan["listing_policy"],
                    "never_multi_qty": plan["listing_policy"] == "individual_sku",
                    "discord_message_id": mid,
                    "discord_channel_id": channel,
                    "discord_block": b.index,
                    "stated_lot_value": plan.get("stated_lot_value"),
                },
                "photo_count": len(files),
                "ebay_sync_meta": {
                    "intake": intake,
                    **({"intake_overrides": overrides_meta(b.overrides, by=str(author.get("id") or ""), at=now)} if b.overrides else {}),
                },
            }
            payload = {k: v for k, v in payload.items() if v is not None}
            row_out: Dict[str, Any] = {
                "unit_id": unit_id,
                "label": label,
                "block": b.index,
                "is_lot": plan["is_lot"],
                "lot_source": b.lot_source,
                "item_type": plan["item_type"],
                "photos": len(files),
                "stated_lot_value": plan.get("stated_lot_value"),
                "lot_price": plan.get("list_price") if plan["is_lot"] else None,
                "overrides": dict(b.overrides),
                "check_crop": (not plan["is_lot"]) and len(files) == 1,
                "state": RECEIVED,
            }
            if duplicate:
                old_row, why = duplicate
                old_intake = intake_meta(old_row)
                old_ref = ref_of(old_row)
                thread = str(old_intake.get("thread_id") or "")
                where = f" in <#{thread}>" if thread else ""
                row_out["minted_id"] = unit_id
                row_out["duplicate_of"] = old_ref
                row_out["error"] = f"duplicate photos already used by `{old_ref}`{where} ({why.replace('_', ' ')}); new draft not created"
                row_out["state"] = ""
            else:
                try:
                    row_out["minted_id"] = unit_id
                    row_out["unit_id"] = self._post(payload)
                    warn = self.json_warnings.pop(row_out["unit_id"], "")
                    if warn:
                        row_out["json_warning"] = warn
                        json_warn.append(f"{row_out['unit_id']}: {warn}")
                except Exception as e:  # noqa: BLE001
                    row_out["error"] = f"could not create unit: {str(e)[:160]}"
                    row_out["state"] = ""
            out_units.append(row_out)

        parsed_dict = parsed.to_dict()
        understood = render_understood(parsed=parsed_dict, units=out_units, image_count=len(parsed.image_idx))
        return {
            "ok": bool(out_units) and all(not u.get("error") for u in out_units),
            "message_id": mid,
            "parsed": parsed_dict,
            "units": out_units,
            "understood": understood,
            "warnings": [*parsed_dict["warnings"], *json_warn],
        }

    def _plan_block(self, b: ParsedBlock, *, n_files: int) -> Dict[str, Any]:
        """Lot / machine / component planning via ``lot_rules`` (shared with mail intake)."""
        cls_text = " ".join(x for x in (b.text, str(b.overrides.get("title") or "")) if x)
        pb = PhotoBlock(
            index=b.index,
            text=cls_text,
            attachment_ids=[str(i) for i in b.attachment_idx],
            is_lot=b.is_lot,
            stated_lot_value=b.stated_lot_value,
        )
        units = blocks_to_base_units([pb])
        if units:
            u = units[0]
            plan = {
                "is_lot": u.is_lot,
                "item_type": u.item_type,
                "listing_policy": u.listing_policy,
                "list_price": u.list_price,
                "stated_lot_value": u.stated_lot_value,
                "reason": u.reason,
                "text": b.text[:240],
            }
        else:
            item_type, policy = classify_sellable(cls_text)
            plan = {
                "is_lot": False,
                "item_type": item_type,
                "listing_policy": policy,
                "list_price": None,
                "stated_lot_value": None,
                "reason": "non-lot block with no photos yet",
                "text": b.text[:240],
            }
        forced = b.overrides.get("item_type")
        if forced and not plan["is_lot"]:
            if forced in ("laptop", "machine"):
                plan.update(item_type="machine", listing_policy="individual_sku")
            else:
                plan.update(item_type="component", listing_policy="bump_qty")
            plan["reason"] += f" · type:{forced} override"
        return plan

    # ---- background processing --------------------------------------------------
    def recover(self) -> List[str]:
        """Re-queue units a restart interrupted; mark the rest needs_attention."""
        again: List[str] = []
        for row in self.api.list_units(source="discord"):
            intake = intake_meta(row)
            if str(intake.get("state")) not in ACTIVE_STATES:
                continue
            uid = ref_of(row)
            ag = intake.get("agent") or {}
            if self.agents is not None and ag.get("job_id"):
                job = self.agents.get(str(ag["job_id"]))
                if job is not None and job.get("state") in (agent_vl.QUEUED, agent_vl.RUNNING):
                    continue
                if job is not None and job.get("state") == agent_vl.FAILED:
                    self._agent_failed(uid, job)
                    continue
                if job is not None and job.get("state") == agent_vl.DONE:
                    again.append(uid)
                    continue
            files = (intake.get("job") or {}).get("files") or []
            ok = bool(files)
            for f in files:
                try:
                    self._read_spool(str(f.get("path") or ""))
                except Exception:  # noqa: BLE001
                    ok = False
            if ok:
                again.append(uid)
                continue
            meta = self._meta(row)
            self._problem(meta["intake"], "error", "interrupted by a restart and the spooled photos are gone: use Retake")
            meta["intake"]["state"] = NEEDS_ATTENTION
            meta["intake"]["state_at"] = self.clock()
            self.api.patch_unit(uid, {"ebay_sync_meta": meta})
        return again

    def process_unit(self, unit_id: str) -> Result:
        """crop -> read -> fill for one received block. Never raises."""
        res = Result(unit_id=unit_id)
        try:
            if self.config_errors:
                raise RuntimeError("worker misconfigured: " + "; ".join(self.config_errors))
            row = self._row(unit_id)
            intake = intake_meta(row)
            job = intake.get("job") or {}
            photos: List[Photo] = []
            for f in job.get("files") or []:
                photos.append(
                    Photo(
                        filename=str(f.get("name") or "photo.jpg"),
                        content_type=str(f.get("content_type") or "image/jpeg"),
                        data=self._read_spool(str(f.get("path") or "")),
                    )
                )
            plan = intake.get("plan") or {}
            row_meta = self._meta(row)
            problems_meta = row_meta["intake"]
            agent_stage = str((intake.get("agent") or {}).get("stage") or "")
            if agent_stage == "read" and self.agents is not None:
                return self._resume_read(unit_id, res)

            if not photos:
                if not plan.get("is_lot"):
                    self._problem(problems_meta, "no_photos", "reply with photos in this thread")
                self.api.patch_unit(unit_id, {"ebay_sync_meta": row_meta})
                return self._fill_unit(unit_id, photos=[], upload=False, run_read=False, res=res)

            quality_problems = False if agent_stage == "process" else self._check_photos(problems_meta, photos)
            if quality_problems:
                self.api.patch_unit(unit_id, {"ebay_sync_meta": row_meta})
                res.steps.append("quality")

            if self.agents is not None and self.enrich and self.vl.enabled():
                if self._agent_gate(unit_id, photos, stage="process", res=res) != "ready":
                    return res

            crops: List[Photo] = []
            if not plan.get("is_lot") and len(photos) == 1:
                crops = self._crop_stage(unit_id, photos[0], res)
            if len(crops) >= 2:
                return self._expand_crops(unit_id, crops, res)
            return self._fill_unit(unit_id, photos=photos, upload=True, run_read=True, res=res)
        except Aborted:
            res.ok, res.state, res.messages = True, SKIPPED, ["skipped while processing"]
            return res
        except Exception as e:  # noqa: BLE001
            return self._fail(unit_id, res, e)

    def _fail(self, unit_id: str, res: Result, exc: Exception) -> Result:
        res.ok, res.error = False, f"{type(exc).__name__}: {str(exc)[:200]}"
        print(f"[intake-worker] process_unit {unit_id} failed: {res.error}", file=sys.stderr, flush=True)
        marked = self.mark_error(unit_id, res.error)
        if marked:
            res.state = NEEDS_ATTENTION
        self.alert("intake", f"pipeline error on {unit_id}: {res.error}" + ("" if marked else " (card NOT updated)"), key=f"intake:fail:{type(exc).__name__}")
        return res

    def mark_error(self, unit_id: str, reason: str) -> bool:
        """Put the reason on the card (state needs_attention + a problem). False when even that could not be written."""
        try:
            row = self._row(unit_id)
            meta = self._meta(row)
            self._problem(meta["intake"], "error", reason)
            meta["intake"]["state"] = NEEDS_ATTENTION
            meta["intake"]["state_at"] = self.clock()
            self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
            return True
        except Exception as e:  # noqa: BLE001
            print(f"[intake-worker] could not mark {unit_id} as errored: {type(e).__name__}: {str(e)[:160]}", file=sys.stderr, flush=True)
            return False

    def stalled_received(self, *, stall_s: float = 120.0) -> List[str]:
        """Discord units that have sat in 'received' longer than ``stall_s`` (their pipeline never started or was lost)."""
        now = datetime.now(timezone.utc)
        out: List[str] = []
        for row in self.api.list_units(source="discord"):
            intake = intake_meta(row)
            if str(intake.get("channel") or "") != "discord" or str(intake.get("state")) != RECEIVED:
                continue
            try:
                at = datetime.strptime(str(intake.get("state_at") or ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if (now - at).total_seconds() > stall_s:
                out.append(ref_of(row))
        return out

    def _check_photos(
        self, intake: Dict[str, Any], photos: List[Photo], numbers: Optional[List[int]] = None
    ) -> bool:
        """Blur / size / decode checks. ``numbers`` = the photo position each file will hold."""
        found = False
        for i, p in enumerate(photos, start=1):
            q = check_photo(p.data, environ=self.environ)
            if q.get("problem") == "too_small":
                continue  # low resolution (stock / test images) is fine
            if q.get("problem"):
                found = True
                n = numbers[i - 1] if numbers and i - 1 < len(numbers) else i
                self._problem(
                    intake,
                    str(q["problem"]),
                    f"photo {n} ({p.filename})" + (f" score={q['score']}" if q.get("score") is not None else ""),
                    photo=n,
                )
        return found

    def _crop_stage(self, unit_id: str, photo: Photo, res: Result) -> List[Photo]:
        """VL detect + crop for a single-photo non-lot block. [] = keep the whole photo."""
        if not self.vl.enabled():
            res.messages.append("VL off or unkeyed: no multi-crop")
            return []
        self._set_state(unit_id, CROPPING)
        res.steps.append("crop")
        detected, crops = self.vl.detect_and_crop(
            photo.data, filename=photo.filename, content_type=photo.content_type, source_attachment_id=photo.filename
        )
        notes = list(getattr(detected, "notes", []) or [])
        if getattr(detected, "skipped", False):
            res.messages.append(f"VL skipped: {getattr(detected, 'skip_reason', '') or 'gated'}")
            return []
        row = self._row(unit_id)
        meta = self._meta(row)
        intake = meta["intake"]
        if not getattr(detected, "ok", False):
            self._problem(intake, "crop_failed", "; ".join(notes)[:200] or "VL detect/crop failed")
            self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
            return []
        if not getattr(detected, "components", None):
            self._problem(intake, "no_item", "VL found no sellable item in the photo")
            self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
            return []
        return [
            Photo(c.filename, c.content_type, c.data, label=c.label, source_attachment_id=c.source_attachment_id,
                  group_key=getattr(c, "group_key", "") or "", component_id=getattr(c, "component_id", "") or "")
            for c in crops
        ]

    def _sibling_ids(self, row: Mapping[str, Any], count: int) -> List[Tuple[str, str, int]]:
        """(unit_id, source_item_id, crop_no) for ``count`` new units next to ``row``."""
        intake = intake_meta(row)
        key = message_key(str(intake.get("guild_id") or ""), str(intake.get("channel_id") or ""), str(intake.get("upload_message_id") or ""))
        block = int(intake.get("block") or 1)
        kind = "lot" if (intake.get("plan") or {}).get("is_lot") else "item"
        out: List[Tuple[str, str, int]] = []
        n = 1
        while len(out) < count:
            n += 1
            uid = make_discord_unit_id(key=key, block=block, kind=kind, crop=n)
            if self.api.get_unit(uid) is not None or any(uid == o[0] for o in out):
                continue
            out.append((uid, make_discord_source_item_id(message_id=str(intake.get("upload_message_id")), block=block, kind=kind, crop=n), n))
        return out

    def _new_unit_like(
        self,
        parent: Mapping[str, Any],
        unit_id: str,
        source_item_id: str,
        *,
        label: str,
        extra_intake: Optional[Mapping[str, Any]] = None,
        inherit_plan: bool = True,
    ) -> str:
        pi = intake_meta(parent)
        plan = dict(pi.get("plan") or {})
        if not inherit_plan:
            plan = {}
        plan.pop("list_price", None)
        plan.pop("vl_label", None)
        plan["vl_crop"] = False
        plan["stated_lot_value"] = None if not plan.get("is_lot") else plan.get("stated_lot_value")
        intake = {
            "channel": "discord",
            "state": RECEIVED,
            "state_at": self.clock(),
            "unit_key": unit_id,
            "guild_id": pi.get("guild_id"),
            "channel_id": pi.get("channel_id"),
            "upload_message_id": pi.get("upload_message_id"),
            "author_id": pi.get("author_id"),
            "author_tag": pi.get("author_tag"),
            "block": pi.get("block"),
            "label": label,
            "plan": plan,
            "job": {"text": (pi.get("job") or {}).get("text", ""), "files": []},
            "problems": [],
            "problem_seq": 0,
            "photo_order": [],
            "removed_media": [],
            "parent_unit": ref_of(parent),
        }
        intake.update(dict(extra_intake or {}))
        item_type = plan.get("item_type") or "component"
        return self._post(
            {
                "unit_id": unit_id,
                "source": "discord",
                "source_item_id": source_item_id,
                "item_type": item_type,
                "status": "draft",
                "qty_on_hand": 1,
                "config_key": f"{'lot' if plan.get('is_lot') else ('machine' if item_type == 'machine' else 'component')}|discord|{unit_id}",
                "specs_json": {
                    "is_lot": bool(plan.get("is_lot")),
                    "listing_policy": plan.get("listing_policy"),
                    "never_multi_qty": plan.get("listing_policy") == "individual_sku",
                    "discord_message_id": pi.get("upload_message_id"),
                    "discord_channel_id": pi.get("channel_id"),
                    "discord_block": pi.get("block"),
                },
                "photo_count": 0,
                "ebay_sync_meta": {"intake": intake},
            }
        )

    def _expand_crops(self, unit_id: str, crops: List[Photo], res: Result) -> Result:
        """One block photo held several components: one unit per commercial group, all group crops kept."""
        row = self._row(unit_id)
        base_label = str(intake_meta(row).get("label") or "item")
        groups, label_kind = group_crop_photos(crops)
        sib = self._sibling_ids(row, len(groups) - 1)
        ids = [unit_id]
        for (uid, sid, n), _group in zip(sib, groups[1:]):
            ids.append(
                self._new_unit_like(
                    row, uid, sid, label=f"{base_label}-{label_kind}-{n}",
                    extra_intake={"crop_parent": unit_id, "crop_label": _group[0].label},
                )
            )
        res.new_units = ids[1:]
        res.messages.append(
            f"VL found {len(crops)} physical components in {len(groups)} listing group(s): "
            f"{len(groups)} individual listing(s)"
        )
        results: List[Result] = []
        for n, (uid, group) in enumerate(zip(ids, groups), start=1):
            sub = Result(unit_id=uid)
            self._mark_crop(uid, group[0], base_label, n)
            self._fill_unit(uid, photos=group, upload=True, run_read=True, res=sub)
            results.append(sub)
        res.state = results[0].state
        res.steps += ["expand"] + results[0].steps
        res.missing = results[0].missing
        return res

    def _mark_crop(self, unit_id: str, crop: Photo, base_label: str, n: int) -> None:
        row = self._row(unit_id)
        meta = self._meta(
            row,
            intake_update={
                "label": base_label if n == 1 else (intake_meta(row).get("label") or base_label),
                "crop_label": crop.label,
                "plan": {**(intake_meta(row).get("plan") or {}), **self._crop_plan(row, crop)},
            },
        )
        self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})

    def _crop_plan(self, row: Mapping[str, Any], crop: Photo) -> Dict[str, Any]:
        text = str((intake_meta(row).get("job") or {}).get("text") or "")
        title = str(values_from_meta(as_obj(row.get("ebay_sync_meta"))).get("title") or "")
        item_type, policy = classify_sellable(" ".join(x for x in (text, title) if x), crop.label)
        forced = values_from_meta(as_obj(row.get("ebay_sync_meta"))).get("item_type")
        if forced in ("laptop", "machine"):
            item_type, policy = "machine", "individual_sku"
        elif forced in ("ram", "ssd", "component"):
            item_type, policy = "component", "bump_qty"
        why = (
            f"VL crop → machine individual SKU ({crop.label or 'machine'}; never multi-qty)"
            if item_type == "machine"
            else f"VL crop → component ({crop.label or 'component'}; bump qty when identical)"
        )
        return {"item_type": item_type, "listing_policy": policy, "reason": why, "vl_label": crop.label, "vl_crop": True}

    # ---- fill: read + envelope + write ---------------------------------------------
    def _lot_from_row(self, row: Mapping[str, Any], n_photos: int) -> LotPlan:
        intake = intake_meta(row)
        plan = intake.get("plan") or {}
        is_lot = bool(plan.get("is_lot"))
        return LotPlan(
            index=int(intake.get("block") or 1),
            label=str(intake.get("label") or "item"),
            section_text=str(plan.get("text") or ""),
            attachment_ids=[str(i) for i in range(n_photos)],
            reason=str(plan.get("reason") or ""),
            is_lot=is_lot,
            item_type=str(plan.get("item_type") or ("lot" if is_lot else "component")),
            listing_policy=str(plan.get("listing_policy") or ("lot" if is_lot else "bump_qty")),
            list_price=plan.get("list_price"),
            stated_lot_value=plan.get("stated_lot_value"),
            vl_label=str(plan.get("vl_label") or ""),
            kind="lot" if is_lot else "item",
        )

    # ---- cursor_agent provider: enqueue, wait, resume -----------------------------------
    def _agent_gate(self, unit_id: str, photos: List[Photo], *, stage: str, res: Result) -> str:
        """ready | pending | failed. Enqueues the analysis job once; the runner resumes the unit when it is done."""
        assert self.agents is not None
        row = self._row(unit_id)
        intake = intake_meta(row)
        overrides = values_from_meta(as_obj(row.get("ebay_sync_meta")))
        plan = intake.get("plan") or {}
        is_lot = bool(plan.get("is_lot"))
        need_crop = (not is_lot) and len(photos) == 1 and not plan.get("vl_crop")
        if not (need_crop or read_needed(overrides)):
            return "ready"
        agent = dict(intake.get("agent") or {})
        if plan.get("vl_crop") and not agent.get("nonce") and photos and self.vl.item_for(photos[0].data) is not None:
            return "ready"
        job = agent_vl.enqueue_block(
            self.agents,
            photos=[{"name": p.filename, "content_type": p.content_type, "data": p.data} for p in photos],
            context_text=str((intake.get("job") or {}).get("text") or ""),
            item_type=str(plan.get("item_type") or ""),
            is_lot=is_lot,
            source="discord",
            owner={"kind": "discord", "unit": unit_id, "stage": stage},
            skip_fields=", ".join(sorted(overrides)),
            nonce=int(agent.get("nonce") or 0),
        )
        status = agent_vl.block_status(self.agents, job)
        if status == "ready":
            if agent.get("applied_job") != job["id"]:
                self._agent_applied(unit_id, self.agents.get(job["id"]) or job)
            return "ready"
        cur = self.agents.get(job["id"]) or job
        if status == "failed":
            self._agent_failed(unit_id, cur)
            res.ok, res.state, res.needs = True, NEEDS_ATTENTION, "agent_failed"
            res.messages.append("the vision agent failed; see the problem on the card")
            return "failed"
        state = CROPPING if (need_crop and stage == "process") else READING
        info = {
            "job_id": job["id"],
            "state": cur.get("state"),
            "attempts": int(cur.get("attempts") or 0),
            "stage": stage,
            "nonce": int(agent.get("nonce") or 0),
        }
        if info != {k: agent.get(k) for k in info}:
            try:
                self._set_state(unit_id, state, agent={**agent, **info, "error": None})
            except Aborted:
                raise
            except Exception as e:  # noqa: BLE001  the job is already queued; recover() / the runner resume it from the queue
                print(f"[intake-worker] {unit_id}: job {job['id']} queued but the state write failed: {str(e)[:160]}", file=sys.stderr, flush=True)
        res.state, res.needs = state, "agent"
        res.steps.append("queued")
        res.messages.append("queued for the vision agent; the card updates when it answers")
        return "pending"

    def _agent_applied(self, unit_id: str, job: Mapping[str, Any]) -> None:
        """First time a finished analysis is used: record its photo-quality findings once."""
        row = self._row(unit_id)
        meta = self._meta(row)
        mi = meta["intake"]
        for p in mi.get("problems") or []:
            if isinstance(p, dict) and p.get("code") == "agent_failed":
                p["acked"] = True
        have = {(p.get("code"), p.get("photo")) for p in open_problems(mi)}
        whole = int(job.get("total_photos") or 0) == int(job.get("n_photos") or 0)
        for ph in (job.get("result") or {}).get("photos") or []:
            code = {"blurry": "blurry", "dark": "blurry", "no_item": "no_item"}.get(str(ph.get("quality")))
            n = int(ph["n"]) if whole else None
            if code and (code, n) not in have:
                self._problem(mi, code, str(ph.get("note") or "reported by the vision agent"), photo=n)
        ag = dict(mi.get("agent") or {})
        ag.update(applied_job=job["id"], state="done", error=None, url=job.get("agent_url"))
        mi["agent"] = ag
        self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})

    def _agent_failed(self, unit_id: str, job: Mapping[str, Any]) -> None:
        with self._lock(unit_id):
            row = self._row(unit_id)
            intake = intake_meta(row)
            if str(intake.get("state")) in (SKIPPED, LISTED):
                return
            if (intake.get("agent") or {}).get("job_id") not in (None, job["id"]):
                return
            meta = self._meta(row)
            mi = meta["intake"]
            if any(p.get("code") == "agent_failed" and p.get("job") == job["id"] for p in open_problems(mi)):
                return
            self._problem(mi, "agent_failed", f"{str(job.get('error') or 'unknown error')[:140]} (attempts {job.get('attempts')})")
            mi["problems"][-1]["job"] = job["id"]
            mi["state"], mi["state_at"] = NEEDS_ATTENTION, self.clock()
            mi["agent"] = {**(mi.get("agent") or {}), "job_id": job["id"], "state": "failed", "error": str(job.get("error") or "")[:200],
                           "attempts": int(job.get("attempts") or 0)}
            self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})

    def handle_agent_event(self, kind: str, job: Mapping[str, Any]) -> List[str]:
        """Queue-runner callback. Returns the unit refs to resume (``process_unit``) when ``kind == 'done'``."""
        resume: List[str] = []
        owners = list(job.get("owners") or [job.get("owner")])
        for owner in owners:
            if not isinstance(owner, dict) or owner.get("kind") != "discord":
                continue
            ref = str(owner.get("unit") or "")
            try:
                row = self._row(ref)
                ag = intake_meta(row).get("agent") or {}
                if ag.get("job_id") != job["id"]:
                    continue
                if kind == "done":
                    resume.append(ref)
                elif kind == "failed":
                    self._agent_failed(ref, job)
                elif kind in ("launched", "retry"):
                    meta = self._meta(row)
                    meta["intake"]["agent"] = {
                        **ag,
                        "state": job.get("state"),
                        "attempts": int(job.get("attempts") or 0),
                        "error": (str(job.get("error"))[:200] if job.get("error") else None),
                        "next_at": job.get("next_at") if kind == "retry" else None,
                        "url": f"https://cursor.com/agents/{job['agent_id']}" if job.get("agent_id") else None,
                    }
                    self.api.patch_unit(ref, {"ebay_sync_meta": meta})
            except Exception:  # noqa: BLE001
                continue
        return resume

    def _resume_read(self, unit_id: str, res: Result) -> Result:
        row = self._row(unit_id)
        photos = self._current_photos(row, limit=1)
        self._fill_unit(unit_id, photos=photos, upload=False, run_read=True, res=res)
        return res

    def _fill_unit(
        self,
        unit_id: str,
        *,
        photos: List[Photo],
        upload: bool,
        run_read: bool,
        res: Result,
    ) -> Result:
        """Read (VL) -> envelope -> PATCH -> media -> verify-fill -> state."""
        with self._lock(unit_id):
            res.unit_id = unit_id
            if run_read and photos and self.agents is not None and self.enrich and self.vl.enabled():
                if self._agent_gate(unit_id, photos, stage="read", res=res) != "ready":
                    return res
            self._set_state(unit_id, READING)
            row = self._row(unit_id)
            meta0 = as_obj(row.get("ebay_sync_meta"))
            overrides = values_from_meta(meta0)
            intake = intake_meta(row)
            plan = intake.get("plan") or {}

            enr: Dict[str, Any] = {}
            vl_out: Dict[str, Any] = {}
            read_done = False
            if run_read and photos and self.enrich and self.vl.enabled() and read_needed(overrides):
                first = photos[0]
                ctx = "\n".join(x for x in (str((intake.get("job") or {}).get("text") or ""), describe_hint(overrides)) if x)
                try:
                    try:
                        vl_out = self.vl.describe(
                            first.data,
                            context_text=ctx,
                            item_type=str(plan.get("item_type") or ""),
                            filename=first.filename,
                            content_type=first.content_type,
                            group_key=first.group_key,
                        ) or {}
                    except TypeError:
                        # Test adapters / older providers do not accept group_key.
                        vl_out = self.vl.describe(
                            first.data,
                            context_text=ctx,
                            item_type=str(plan.get("item_type") or ""),
                            filename=first.filename,
                            content_type=first.content_type,
                        ) or {}
                except Exception:  # noqa: BLE001
                    vl_out = {}
                enr = vl_out
                read_done = True
                res.steps.append("read")
            elif run_read and photos and overrides and not read_needed(overrides):
                res.messages.append("read skipped: every VL field is overridden")
            enr = merge_enrichment(enr, overrides)

            lot = self._lot_from_row(row, len(photos) or int(row.get("photo_count") or 0))
            counted = agent_qty(enr, lot) if read_done else None
            qty = int(overrides.get("qty_on_hand") or counted or row.get("qty_on_hand") or 1)
            qty_note = enr.get("qty_note") if read_done and "qty_on_hand" not in overrides else None
            price = overrides.get("list_price")
            if not str(enr.get("condition_id") or "").strip():
                enr["condition_id"] = (self.environ.get("INTAKE_DEFAULT_CONDITION_ID") or DEFAULT_CONDITION_ID).strip().upper()
            if not str(enr.get("condition_description") or "").strip():
                enr["condition_description"] = DEFAULT_CONDITION_TEXT
            comps: Optional[Dict[str, Any]] = None
            if price is None and lot.list_price is None:
                comps = self._comps(unit_id, intake, enr, plan, res)
            if comps:
                price = comps["price"]
            payload = build_unit_payload(
                lot=lot,
                source="discord",
                source_item_id=str(row.get("source_item_id") or ""),
                unit_id=unit_id,
                specs_extra={
                    "discord_message_id": intake.get("upload_message_id"),
                    "discord_channel_id": intake.get("channel_id"),
                    "discord_block": intake.get("block"),
                },
                enrichment=enr,
                list_price=float(price) if price is not None else (lot.list_price if lot.list_price is not None else None),
                qty=qty,
                photo_count=len(photos) if photos else int(row.get("photo_count") or 0),
                environ=self.environ,
            )
            payload["specs_json"]["vl_crop"] = bool(plan.get("vl_crop"))
            payload = apply_overrides(payload, overrides)
            res.steps.append("envelope")

            ident = {"unit_id", "source", "source_item_id", "status", "config_key"}
            body = {k: v for k, v in payload.items() if k not in ident and v is not None}
            meta = self._meta(row)
            fm = as_obj(payload.get("ebay_sync_meta"))
            keep = dict(meta["intake"])
            meta = deep_merge(meta, {k: v for k, v in fm.items() if k != "intake"})
            meta["intake"] = keep
            if read_done:
                meta["intake_enriched"] = bool(vl_out)
            if read_done:
                if qty_note:
                    meta["intake"]["qty_note"] = str(qty_note)
                else:
                    meta["intake"].pop("qty_note", None)
            if comps:
                meta["intake"]["price_comps"] = comps
                meta["intake"]["price_note"] = intake_comps.note_for(comps)
            elif "list_price" in overrides or lot.list_price is not None:
                meta["intake"].pop("price_comps", None)
                meta["intake"].pop("price_note", None)
            body["ebay_sync_meta"] = meta
            self._patch(unit_id, body)
            res.steps.append("write")

            if upload:
                numeric = self.api.numeric_id(row)
                self._upload_photos(unit_id, numeric, photos)
                res.steps.append("media")

            self._verify_fill(unit_id, payload)
            res.steps.append("verify")
            return self._finalize_state(unit_id, res)

    def _comps(self, unit_id: str, intake: Mapping[str, Any], enr: Mapping[str, Any], plan: Mapping[str, Any], res: Result) -> Optional[Dict[str, Any]]:
        """Suggested list price from similar active eBay listings; None (price stays empty) when comps are off or fail."""
        if self.price_comps is None:
            return None
        title = " ".join(str(enr.get("title") or "").split())
        if not title:
            return None
        cached = intake.get("price_comps")
        if isinstance(cached, dict) and cached.get("query") == title[:100] and cached.get("price") and int(cached.get("filter_version") or 1) >= 2:
            return dict(cached)
        got, why = self.price_comps(
            title,
            item_type=str(enr.get("item_type") or plan.get("item_type") or ""),
            condition=str(enr.get("condition_id") or ""),
            environ=self.environ,
        )
        if got is None:
            print(f"[intake-worker] {unit_id}: no eBay comps price ({why})", file=sys.stderr, flush=True)
            res.messages.append(f"no eBay comps price: {why}")
            return None
        res.steps.append("comps")
        return dict(got)

    def _upload_photos(self, unit_id: str, numeric: str, photos: List[Photo]) -> List[Dict[str, Any]]:
        row = self._row(unit_id)
        before = {str(m.get("id")) for m in row.get("media") or [] if isinstance(m, dict)}
        uploaded: List[Dict[str, Any]] = []
        for p in photos:
            uploaded.append(self.api.upload_media(numeric, filename=p.filename, content_type=p.content_type, data=p.data) or {})
        row = self._row(unit_id)
        new = [m for m in row.get("media") or [] if isinstance(m, dict) and str(m.get("id")) not in before]
        new.sort(key=lambda m: (m.get("sort_order") is None, m.get("sort_order") or 0, _num_id(m.get("id"))))
        intake = intake_meta(row)
        order = [str(x) for x in intake.get("photo_order") or []]
        order += [str(m.get("id")) for m in new if str(m.get("id")) not in order]
        # The board's photo list must not depend on the list API echoing nested media: remember what was attached.
        urls = [str(x) for x in intake.get("photo_urls") or []]
        for u in [str(m.get("url") or "") for m in new] + [str(r.get("url") or "") for r in uploaded]:
            if u and u not in urls:
                urls.append(u)
        meta = self._meta(row, intake_update={"photo_order": order, "photo_urls": urls, "photos_attached": len(urls)})
        self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
        self._sync_images(unit_id)
        return new

    def _sync_images(self, unit_id: str) -> None:
        """product.imageUrls = active photos in intended order (arrays replace on PATCH)."""
        row = self._row(unit_id)
        urls = [self.api.absolute_url(str(m.get("url"))) for m in active_media(row) if m.get("url")]
        meta = self._meta(row)
        body: Dict[str, Any] = {
            "photo_count": len(active_media(row)),
            "ebay_inventory_item": {"product": {"imageUrls": urls[:24]}},
            "ebay_sync_meta": meta,
        }
        self._patch(unit_id, body)

    def _remove_media(self, unit_id: str, media: List[Dict[str, Any]]) -> None:
        if not media:
            return
        row = self._row(unit_id)
        numeric = self.api.numeric_id(row)
        intake = intake_meta(row)
        removed = [str(x) for x in intake.get("removed_media") or []]
        order = [str(x) for x in intake.get("photo_order") or []]
        for m in media:
            mid = str(m.get("id"))
            if not self.api.delete_media(numeric, m.get("id")):
                if mid not in removed:
                    removed.append(mid)
            order = [x for x in order if x != mid]
        gone = {str(m.get("url") or "") for m in media}
        urls = [u for u in intake.get("photo_urls") or [] if u not in gone]
        meta = self._meta(row, intake_update={"removed_media": removed, "photo_order": order, "photo_urls": urls, "photos_attached": len(urls)})
        self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
        self._sync_images(unit_id)

    def _verify_fill(self, unit_id: str, desired: Dict[str, Any]) -> None:
        """GET + fill whatever the API dropped (stored values win). Mirrors poller finalize."""
        row = self._row(unit_id)
        patch = reconcile_patch(row, {k: v for k, v in desired.items() if k not in ("specs_json", "ebay_sync_meta")})
        patch.pop("ebay_sync_meta", None)
        if patch:
            self._patch(unit_id, patch)

    def _finalize_state(self, unit_id: str, res: Result) -> Result:
        """drafted unless something fatal is open (no photo, unreadable photo, failed agent, pipeline error)."""
        row = self._row(unit_id)
        intake = intake_meta(row)
        media = active_media(row)
        if not media and row.get("media") is None and intake.get("photo_urls"):
            media = [{"url": u} for u in intake.get("photo_urls") or [] if u]
        row_for_missing = dict(row)
        row_for_missing["media"] = media
        full = unit_missing_for_ready(row_for_missing)
        flagged = [f for f in FLAG_FIELDS if f in full]
        required = [f for f in DRAFT_REQUIRED_FIELDS if f in full]
        fatal = bool(blocking_problems(intake)) or bool(required)
        state = NEEDS_ATTENTION if fatal else DRAFTED
        meta = self._meta(row, state=state, intake_update={"missing": flagged})
        meta["intake_missing"] = full
        self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
        res.state, res.missing = state, flagged
        if required:
            pretty = {"title": "a name", "list_price": "a price", "photos": "at least one photo"}
            res.messages.append("draft needs " + ", ".join(pretty[f] for f in required))
        res.ok = True
        return res

    # ---- edits ---------------------------------------------------------------------
    def _guard(self, row: Mapping[str, Any], res: Result, *, allow_skipped: bool = False) -> bool:
        st = effective_state(row)
        if st in ACTIVE_STATES:
            res.ok, res.needs, res.error = False, "busy", f"still processing ({st}); try again in a moment"
            return False
        if st == APPROVED:
            res.ok, res.needs, res.error = False, "locked", LOCKED_MSG
            return False
        if st == LISTED:
            res.ok, res.needs, res.error = False, "locked", "already listed: edit live listings with /listing"
            return False
        if st == SKIPPED and not allow_skipped:
            res.ok, res.error = False, "this item was skipped: use Restore first"
            return False
        return True

    def locked_reason(self, unit_id: str) -> str:
        """Non-empty when the unit is past staff approval (status ready_to_list/live): intake may no longer change it."""
        try:
            st = effective_state(self._row(unit_id))
        except Exception:  # noqa: BLE001  unknown unit etc: let the real handler report it
            return ""
        if st == APPROVED:
            return LOCKED_MSG
        if st == LISTED:
            return "already listed: edit live listings with /listing"
        return ""

    def _after_edit_state(self, unit_id: str, res: Result, *, reset_gate: bool = True) -> Result:
        row = self._row(unit_id)
        if reset_gate and str(row.get("status") or "") == "held" and effective_state(row) != SKIPPED:
            self.api.patch_unit(unit_id, {"status": "draft"})
            res.messages.append("status reset to draft: a new draft goes to #listings for approval")
        return self._finalize_state(unit_id, res)

    def apply_edit(self, unit_id: str, edit: ParsedEdit, *, by: str = "") -> Result:
        """Thread reply `field:value`: overrides + lot flip. No VL, no photo work."""
        res = Result(unit_id=unit_id)
        try:
            with self._lock(unit_id):
                row = self._row(unit_id)
                if not self._guard(row, res):
                    return res
                res.warnings = [w.to_dict() for w in edit.warnings]
                meta = self._meta(row)
                intake = meta["intake"]
                plan = dict(intake.get("plan") or {})
                new_over = dict(edit.overrides)
                stored = values_from_meta(meta)
                body: Dict[str, Any] = {}

                if edit.lot is not None and edit.lot != bool(plan.get("is_lot")):
                    self._flip_lot(row, plan, edit, stored, new_over, body, res)
                    res.steps.append("lot")
                    intake["plan"] = plan

                if new_over:
                    now = self.clock()
                    cur = as_obj(meta.get("intake_overrides"))
                    cur.update(overrides_meta(new_over, by=by, at=now))
                    meta["intake_overrides"] = cur
                    body.update(deep_merge(body, patch_for_overrides(new_over)))
                    res.changed = dict(new_over)
                    res.steps.append("overrides")
                    typ = new_over.get("item_type")
                    if typ and "category_id" not in {**stored, **new_over} and typ in ("laptop", "ram", "ssd"):
                        cat = category_id_for(typ, self.environ)
                        if cat:
                            body.update(deep_merge(body, apply_overrides({}, {"category_id": cat})))
                            res.messages.append(f"category {cat} set from type:{typ} (agent default, not an override)")
                    if typ and not plan.get("is_lot"):
                        plan.update(
                            item_type="machine" if typ in ("laptop", "machine") else "component",
                            listing_policy="individual_sku" if typ in ("laptop", "machine") else "bump_qty",
                        )
                        intake["plan"] = plan
                        if typ in ("machine", "component"):
                            body["item_type"] = plan["item_type"]
                    for p in intake.get("problems") or []:
                        if isinstance(p, dict) and not p.get("acked"):
                            p["acked"] = True
                            p["acked_by"] = by
                if not res.steps:
                    res.messages.append("nothing to change")
                    return self._finalize_state(unit_id, res)

                body["ebay_sync_meta"] = meta
                self._patch(unit_id, body)
                return self._after_edit_state(unit_id, res)
        except Exception as e:  # noqa: BLE001
            res.ok, res.error = False, f"{type(e).__name__}: {str(e)[:200]}"
            return res

    def _flip_lot(
        self,
        row: Mapping[str, Any],
        plan: Dict[str, Any],
        edit: ParsedEdit,
        stored: Mapping[str, Any],
        new_over: Mapping[str, Any],
        body: Dict[str, Any],
        res: Result,
    ) -> None:
        text = str(plan.get("text") or "")
        if edit.lot:
            stated = edit.stated_lot_value if edit.stated_lot_value is not None else plan.get("stated_lot_value")
            plan.update(is_lot=True, item_type="lot", listing_policy="lot", stated_lot_value=stated)
            price = lot_list_price(stated)
            plan["list_price"] = price
            body["item_type"] = "lot"
            if price is not None and "list_price" not in {**stored, **new_over}:
                body.update(deep_merge(body, apply_overrides({}, {"list_price": f"{price:.2f}"})))
                res.messages.append(
                    f"lot: stated ${float(stated):.2f} → list ${price:.2f} ({LOT_HAGGLE_FACTOR * 100:.5f}% of stated)"
                )
            elif price is None:
                res.messages.append("lot: no stated value (add `value:$500` or `price:`); price left as is")
        else:
            item_type, policy = classify_sellable(text, str(plan.get("vl_label") or ""))
            plan.update(is_lot=False, item_type=item_type, listing_policy=policy, stated_lot_value=None, list_price=None)
            body["item_type"] = item_type
            if not is_blank(row.get("list_price")) and "list_price" not in {**stored, **new_over}:
                res.messages.append(
                    f"no longer a lot: list price ${row.get('list_price')} kept: set the item's own `price:`"
                )
        plan["reason"] = f"{'lot' if edit.lot else 'individual item'} set by `lot:` in thread"
        res.changed["lot"] = bool(edit.lot)
        body_specs = as_obj(row.get("specs_json"))
        body_specs.update(is_lot=bool(edit.lot), listing_policy=plan["listing_policy"], never_multi_qty=plan["listing_policy"] == "individual_sku")
        body["specs_json"] = body_specs

    # ---- photo operations ------------------------------------------------------------
    def _load_files(self, files: List[Mapping[str, Any]]) -> List[Photo]:
        out: List[Photo] = []
        for f in files:
            out.append(
                Photo(
                    filename=str(f.get("filename") or f.get("name") or "photo.jpg"),
                    content_type=str(f.get("content_type") or "image/jpeg"),
                    data=self._read_spool(str(f.get("path") or "")),
                )
            )
        return out

    def _current_photos(self, row: Mapping[str, Any], limit: Optional[int] = None) -> List[Photo]:
        out: List[Photo] = []
        for m in active_media(row)[:limit]:
            raw = self.api.fetch_media(str(m.get("url") or ""))
            out.append(
                Photo(
                    filename=str(m.get("filename") or f"media-{m.get('id')}.jpg"),
                    content_type="image/jpeg",
                    data=raw,
                    media_id=m.get("id"),
                    url=str(m.get("url") or ""),
                )
            )
        return out

    def _refresh_photo_signature(self, unit_id: str) -> None:
        """Best-effort signature rebuild from the current API media order."""
        row = self._row(unit_id)
        photos = self._current_photos(row)
        sig = signature_set([p.data for p in photos])
        meta = self._meta(row, intake_update={"photo_signatures": sig})
        self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})

    def add_photos(
        self,
        unit_id: str,
        files: List[Mapping[str, Any]],
        mode: str,
        *,
        positions: Optional[List[int]] = None,
        by: str = "",
    ) -> Result:
        """mode: add | replace | retake. Re-runs only what the change touches."""
        res = Result(unit_id=unit_id)
        if mode not in ("add", "replace", "retake"):
            res.ok, res.error = False, "mode must be add, replace or retake"
            return res
        try:
            photos = self._load_files(files)
            if not photos:
                res.ok, res.error = False, "no photos"
                return res
            new_photo_sig = signature_set([p.data for p in photos])
            with self._lock(unit_id):
                row = self._row(unit_id)
                if not self._guard(row, res):
                    return res
                numeric = self.api.numeric_id(row)
                old = active_media(row)
                intake = intake_meta(row)
                meta = self._meta(row)
                mi = meta["intake"]

                if mode == "add":
                    self._check_photos(mi, photos, [len(old) + i for i in range(1, len(photos) + 1)])
                    mi["photo_signatures"] = merge_signature_sets(mi.get("photo_signatures") or {}, new_photo_sig)
                    self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
                    self._upload_photos(unit_id, numeric, photos)
                    res.steps += ["media", "images"]
                    need_read = not as_obj(row.get("ebay_sync_meta")).get("intake_enriched") and not row.get("title")
                    return self._reread_if(unit_id, res, need_read)

                if mode == "replace":
                    pos = [p for p in (positions or []) if 1 <= p <= len(old)]
                    if not pos:
                        flagged = [int(p["photo"]) for p in open_problems(intake) if p.get("photo")]
                        pos = [p for p in flagged if 1 <= p <= len(old)] or list(range(1, min(len(old), len(photos)) + 1))
                    pairs = list(zip(pos, photos))
                    extra = photos[len(pairs):]
                    if len(pos) > len(photos):
                        res.messages.append(f"{len(pos)} photo(s) to replace but {len(photos)} sent: replaced the first {len(photos)}")
                    self._clear_photo_problems(mi, [p for p, _ in pairs] or None)
                    self._check_photos(
                        mi, photos, [p for p, _ in pairs] + [len(old) + i for i in range(1, len(extra) + 1)]
                    )
                    self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
                    before_order = [str(m.get("id")) for m in old]
                    new_media = self._upload_photos(unit_id, numeric, [p for _, p in pairs] + extra)
                    row2 = self._row(unit_id)
                    order = list(before_order)
                    for (pos_i, _), nm in zip(pairs, new_media):
                        order[pos_i - 1] = str(nm.get("id"))
                    order += [str(nm.get("id")) for nm in new_media[len(pairs):]]
                    gone = [old[p - 1] for p, _ in pairs]
                    meta2 = self._meta(row2, intake_update={"photo_order": order})
                    self.api.patch_unit(unit_id, {"ebay_sync_meta": meta2})
                    self._remove_media(unit_id, gone)
                    try:
                        self._refresh_photo_signature(unit_id)
                    except Exception:  # noqa: BLE001 - duplicate metadata must not break photo edits
                        pass
                    res.steps += ["media", "images"]
                    return self._reread_if(unit_id, res, 1 in [p for p, _ in pairs])

                # retake: all old photos out, new set in, crop (if applicable) + read again
                self._clear_photo_problems(mi, None)
                self._check_photos(mi, photos)
                mi["photo_order"] = []
                mi["photo_signatures"] = new_photo_sig
                self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
                plan = mi.get("plan") or {}
                crops: List[Photo] = []
                if not plan.get("is_lot") and not plan.get("vl_crop") and len(photos) == 1:
                    crops = self._crop_stage(unit_id, photos[0], res)
                if len(crops) >= 2:
                    self._remove_media(unit_id, old)
                    sub = self._expand_crops(unit_id, crops, res)
                    res.steps = ["media"] + res.steps
                    return sub
                self._remove_media(unit_id, old)
                self._upload_photos(unit_id, numeric, photos)
                res.steps += ["media", "images"]
                return self._reread_if(unit_id, res, True)
        except Exception as e:  # noqa: BLE001
            res.ok, res.error = False, f"{type(e).__name__}: {str(e)[:200]}"
            return res

    def _clear_photo_problems(self, intake: Dict[str, Any], positions: Optional[List[int]]) -> None:
        keep = []
        for p in intake.get("problems") or []:
            if not isinstance(p, dict):
                continue
            photo_problem = p.get("code") in ("blurry", "too_small", "unreadable", "no_item", "crop_failed", "no_photos")
            if photo_problem and (positions is None or p.get("photo") in positions or p.get("photo") is None):
                continue
            keep.append(p)
        intake["problems"] = keep

    def _reread_if(self, unit_id: str, res: Result, need_read: bool) -> Result:
        """Read again (cover photo or never-read), else only refresh the state."""
        if need_read:
            row = self._row(unit_id)
            photos = self._current_photos(row, limit=1)
            res.unit_id = unit_id
            sub = Result(unit_id=unit_id)
            self._fill_unit(unit_id, photos=photos, upload=False, run_read=True, res=sub)
            res.steps += [s for s in sub.steps if s not in res.steps]
            res.state, res.missing = sub.state, sub.missing
            return res
        return self._finalize_state(unit_id, res)

    # ---- actions ----------------------------------------------------------------------
    def rerun_read(self, unit_id: str, *, by: str = "") -> Result:
        res = Result(unit_id=unit_id)
        try:
            row = self._row(unit_id)
            if not self._guard(row, res):
                return res
            photos = self._current_photos(row, limit=1)
            spooled = bool((intake_meta(row).get("job") or {}).get("files"))
            if not photos and not (self.agents is not None and spooled):
                res.ok, res.error = False, "no photos to read: add some in this thread"
                return res
            if self.agents is not None:
                meta = self._meta(row)
                ag = dict(meta["intake"].get("agent") or {})
                ag["nonce"] = int(ag.get("nonce") or 0) + 1
                ag["stage"] = "process" if not photos else ag.get("stage")
                meta["intake"]["agent"] = ag
                self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
                if not photos:
                    return self.process_unit(unit_id)
            self._fill_unit(unit_id, photos=photos, upload=False, run_read=True, res=res)
            return res
        except Exception as e:  # noqa: BLE001
            return self._fail(unit_id, res, e)

    def remove_photos(self, unit_id: str, positions: List[int], *, by: str = "") -> Result:
        res = Result(unit_id=unit_id)
        try:
            with self._lock(unit_id):
                row = self._row(unit_id)
                if not self._guard(row, res):
                    return res
                old = active_media(row)
                pos = sorted({p for p in positions if 1 <= p <= len(old)})
                if not pos:
                    res.ok, res.error = False, f"no such photo (this item has {len(old)})"
                    return res
                self._remove_media(unit_id, [old[p - 1] for p in pos])
                res.steps += ["media", "images"]
                res.changed = {"removed_photos": pos}
            if 1 in pos and len(old) > len(pos):
                return self._reread_if(unit_id, res, True)
            return self._after_edit_state(unit_id, res)
        except Exception as e:  # noqa: BLE001
            res.ok, res.error = False, f"{type(e).__name__}: {str(e)[:200]}"
            return res

    def split_unit(self, unit_id: str, positions: List[int], *, by: str = "") -> Result:
        """Move photos ``positions`` into a new item (read runs only where the cover/photos changed)."""
        res = Result(unit_id=unit_id)
        try:
            with self._lock(unit_id):
                row = self._row(unit_id)
                if not self._guard(row, res):
                    return res
                old = active_media(row)
                pos = sorted({p for p in positions if 1 <= p <= len(old)})
                if not pos or len(pos) >= len(old):
                    res.ok, res.error = False, f"pick at least one photo to move and leave at least one behind (this item has {len(old)})"
                    return res
                moved = [old[p - 1] for p in pos]
                (new_id, new_sid, n), = self._sibling_ids(row, 1)
                label = f"{intake_meta(row).get('label') or 'item'}-split-{n}"
                new_id = self._new_unit_like(row, new_id, new_sid, label=label, extra_intake={"split_from": unit_id}, inherit_plan=True)
                new_row = self._row(new_id)
                photos = []
                for m in moved:
                    photos.append(
                        Photo(str(m.get("filename") or f"media-{m.get('id')}.jpg"), "image/jpeg", self.api.fetch_media(str(m.get("url") or "")))
                    )
                self._upload_photos(new_id, self.api.numeric_id(new_row), photos)
                self._remove_media(unit_id, moved)
                res.steps += ["media", "images", "split"]
                res.new_units = [new_id]
                res.changed = {"moved_photos": pos}
            sub_new = Result(unit_id=new_id)
            self._fill_unit(new_id, photos=self._current_photos(self._row(new_id), limit=1), upload=False, run_read=True, res=sub_new)
            res.steps.append("read:new")
            if 1 in pos:
                self._reread_if(unit_id, res, True)
                return res
            return self._after_edit_state(unit_id, res)
        except Exception as e:  # noqa: BLE001
            res.ok, res.error = False, f"{type(e).__name__}: {str(e)[:200]}"
            return res

    def merge_units(self, unit_id: str, other_id: str, *, by: str = "") -> Result:
        """Pull ``other_id``'s photos into ``unit_id`` and skip ``other_id``."""
        res = Result(unit_id=unit_id)
        try:
            if unit_id == other_id:
                res.ok, res.error = False, "pick a different item to merge"
                return res
            first, second = sorted((unit_id, other_id))
            with self._lock(first), self._lock(second):
                row = self._row(unit_id)
                if not self._guard(row, res):
                    return res
                other = self._row(other_id)
                other_res = Result()
                if not self._guard(other, other_res):
                    res.ok = False
                    res.needs = other_res.needs if other_res.needs == "locked" else res.needs
                    res.error = (
                        f"{other_id} is already approved: edit it via #listings, it cannot be merged"
                        if other_res.needs == "locked"
                        else f"{other_id} is not mergeable (processing, listed or skipped)"
                    )
                    return res
                moved = active_media(other)
                photos = []
                for m in moved:
                    photos.append(
                        Photo(str(m.get("filename") or f"media-{m.get('id')}.jpg"), "image/jpeg", self.api.fetch_media(str(m.get("url") or "")))
                    )
                if photos:
                    self._upload_photos(unit_id, self.api.numeric_id(row), photos)
                    res.steps += ["media", "images"]
                om = self._meta(other, state=SKIPPED, intake_update={"merged_into": unit_id})
                self.api.patch_unit(other_id, {"status": self.skip_status, "ebay_sync_meta": om})
                res.changed = {"merged_photos": len(photos), "merged_from": other_id}
                if as_obj(other.get("ebay_sync_meta")).get("intake_overrides"):
                    res.messages.append(f"{other_id} had overrides; they were not carried over")
            need_read = not self._row(unit_id).get("title")
            return self._reread_if(unit_id, res, need_read)
        except Exception as e:  # noqa: BLE001
            res.ok, res.error = False, f"{type(e).__name__}: {str(e)[:200]}"
            return res

    def skip_unit(self, unit_id: str, *, by: str = "") -> Result:
        res = Result(unit_id=unit_id)
        try:
            row = self._row(unit_id)
            if effective_state(row) == APPROVED:
                res.ok, res.needs, res.error = False, "locked", LOCKED_MSG
                return res
            if effective_state(row) == LISTED:
                res.ok, res.needs, res.error = False, "locked", "already listed"
                return res
            meta = self._meta(row, state=SKIPPED, intake_update={"skipped_by": by})
            self.api.patch_unit(unit_id, {"status": self.skip_status, "ebay_sync_meta": meta})
            res.state = SKIPPED
            res.messages.append(f"skipped (status={self.skip_status}); nothing will be listed")
            return res
        except Exception as e:  # noqa: BLE001
            res.ok, res.error = False, f"{type(e).__name__}: {str(e)[:200]}"
            return res

    def restore_unit(self, unit_id: str, *, by: str = "") -> Result:
        res = Result(unit_id=unit_id)
        try:
            row = self._row(unit_id)
            if str(intake_meta(row).get("state")) != SKIPPED:
                res.ok, res.error = False, "not skipped"
                return res
            self.api.patch_unit(unit_id, {"status": "draft"})
            meta = self._meta(self._row(unit_id), intake_update={"state": NEEDS_ATTENTION})
            self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
            return self._finalize_state(unit_id, res)
        except Exception as e:  # noqa: BLE001
            res.ok, res.error = False, f"{type(e).__name__}: {str(e)[:200]}"
            return res

    def ack_problems(self, unit_id: str, *, by: str = "") -> Result:
        res = Result(unit_id=unit_id)
        try:
            row = self._row(unit_id)
            meta = self._meta(row)
            for p in meta["intake"].get("problems") or []:
                if isinstance(p, dict):
                    p["acked"] = True
                    p["acked_by"] = by
            self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
            return self._finalize_state(unit_id, res)
        except Exception as e:  # noqa: BLE001
            res.ok, res.error = False, f"{type(e).__name__}: {str(e)[:200]}"
            return res

    def bind(self, unit_id: str, update: Mapping[str, Any]) -> Dict[str, Any]:
        """Gateway bookkeeping: thread/card ids, draft message, awaiting/drafted state."""
        allowed = {"thread_id", "card_message_id", "draft_message_id", "problem_ack_seq", "thread_parent_notified"}
        upd = {k: v for k, v in update.items() if k in allowed}
        state = update.get("state")
        row = self._row(unit_id)
        if state is not None and state not in BINDABLE_STATES:
            return {"ok": False, "error": f"state {state!r} not bindable"}
        meta = self._meta(row, state=state if state else None, intake_update=upd)
        self.api.patch_unit(unit_id, {"ebay_sync_meta": meta})
        return {"ok": True}

    # ---- board ----------------------------------------------------------------------------
    def board(self, *, keep_hours: float = 24.0) -> List[Dict[str, Any]]:
        rows = self.api.list_units(source="discord")
        now = datetime.now(timezone.utc)
        out: List[Dict[str, Any]] = []
        for r in rows:
            intake = intake_meta(r)
            if str(intake.get("channel") or "") != "discord":
                continue
            st = effective_state(r)
            if st in TERMINAL_STATES:
                try:
                    at = datetime.strptime(str(intake.get("state_at") or ""), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    if (now - at).total_seconds() > keep_hours * 3600:
                        continue
                except ValueError:
                    pass
            media = active_media(r)
            if not media and intake.get("photo_urls"):
                media = [{"url": u} for u in intake.get("photo_urls") or [] if u]
            meta = as_obj(r.get("ebay_sync_meta"))
            probs = blocking_problems(intake)
            row_for_missing = dict(r)
            row_for_missing["media"] = media
            missing = list(intake.get("missing") or [])
            if st in (DRAFTED, NEEDS_ATTENTION, AWAITING):
                missing = [f for f in FLAG_FIELDS if f in unit_missing_for_ready(row_for_missing)]
            plan = intake.get("plan") or {}
            out.append(
                {
                    "unit_id": ref_of(r),
                    "minted_id": r.get("unit_id"),
                    "id": r.get("id"),
                    "label": intake.get("label"),
                    "state": st,
                    "state_at": intake.get("state_at"),
                    "title": r.get("title") or "",
                    "list_price": r.get("list_price"),
                    "qty_on_hand": r.get("qty_on_hand"),
                    "condition_id": r.get("condition_id"),
                    "ebay_sku": r.get("ebay_sku"),
                    "category_id": r.get("category_id"),
                    "item_type": r.get("item_type"),
                    "is_lot": bool(plan.get("is_lot")),
                    "status": r.get("status"),
                    "missing": missing,
                    "price_note": intake.get("price_note") or None,
                    "qty_note": intake.get("qty_note") or None,
                    "problems": [
                        {"seq": p.get("seq"), "code": p.get("code"), "text": p.get("text"), "detail": p.get("detail"), "photo": p.get("photo")}
                        for p in probs
                    ],
                    "problem_seq": int(intake.get("problem_seq") or 0),
                    "problem_ack_seq": int(intake.get("problem_ack_seq") or 0),
                    "photos": [self.api.absolute_url(str(m.get("url") or "")) for m in media if m.get("url")],
                    "overrides": sorted(values_from_meta(meta)),
                    "thread_id": intake.get("thread_id"),
                    "card_message_id": intake.get("card_message_id"),
                    "draft_message_id": intake.get("draft_message_id"),
                    "channel_id": intake.get("channel_id"),
                    "upload_message_id": intake.get("upload_message_id"),
                    "guild_id": intake.get("guild_id"),
                    "author_id": intake.get("author_id"),
                    "parent_unit": intake.get("parent_unit"),
                    "crop_parent": intake.get("crop_parent"),
                    "split_from": intake.get("split_from"),
                    "merged_into": intake.get("merged_into"),
                    "ebay_item_id": r.get("ebay_item_id"),
                    "listing_url": self._listing_url(r),
                    "store_url": self._store_url(r),
                    "agent": _agent_view(intake.get("agent")),
                }
            )
        order = {s: i for i, s in enumerate(STATE_ORDER)}
        out.sort(key=lambda x: (order.get(str(x["state"]), 99), str(x["unit_id"])))
        return out

    def _listing_url(self, row: Mapping[str, Any]) -> Optional[str]:
        """eBay link from ``ebay_item_id`` (the publish step never writes ebay_sync_meta; the id is a plain column)."""
        item = str(row.get("ebay_item_id") or "").strip()
        if not item:
            return as_obj(as_obj(row.get("ebay_sync_meta")).get("publish")).get("listing_url")
        host = "www.sandbox.ebay.com" if (self.environ.get("EBAY_ENV") or "production").lower() == "sandbox" else "www.ebay.com"
        return f"https://{host}/itm/{item}"

    def _store_url(self, row: Mapping[str, Any]) -> Optional[str]:
        """S-Mart store link from S_MART_STORE_URL_TEMPLATE ({id} {unit_id} {sku} {item_id}); None when unset."""
        item = str(row.get("ebay_item_id") or "").strip()
        tpl = (self.environ.get("S_MART_STORE_URL_TEMPLATE") or "").strip()
        if not item or not tpl:
            return as_obj(as_obj(row.get("ebay_sync_meta")).get("publish")).get("store_url")
        vals = {
            "id": str(row.get("id") or ""),
            "unit_id": str(row.get("unit_id") or row.get("id") or ""),
            "sku": str(row.get("ebay_sku") or row.get("sku") or ""),
            "item_id": item,
        }
        return re.sub(r"\{(id|unit_id|sku|item_id)\}", lambda m: urllib.parse.quote(vals[m.group(1)], safe=""), tpl)

    def status_summary(self) -> Dict[str, Any]:
        rows = self.board()
        counts: Dict[str, int] = {}
        for r in rows:
            counts[str(r["state"])] = counts.get(str(r["state"]), 0) + 1
        return {"counts": counts, "total": len(rows)}
