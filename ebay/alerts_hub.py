"""Unified S-Mart admin alerts (buyers/alerts/).

Buyer ASQ alerts keep long names: buyer__item_title__reason__mid.txt
(see ebay.buyer_questions). This module adds:

  - inventory / catalog text alerts (same NEEDS ADMIN fill-zone protocol)
  - photo-retake **directories** — admin drops images; monitor moves them
    into inventory/units/<unit_id>/photos and resumes intake

Does not invent Sold/qty.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic", ".tif", ".tiff", ".bmp"}

ALERT_SEP = "=================================="
# Accept either header (buyer ASQ legacy + unified).
ALERT_HEADERS = (
    "NEEDS ADMIN",
    "BUYER QUESTION — NEEDS ADMIN REPLY",
    "BUYER QUESTION - NEEDS ADMIN REPLY",
)
PLACEHOLDER_LINES = {
    "",
    "<<< type your reply or instructions above this line >>>",
    "<<< type your reply above the line (admin intent; will be polished to seller voice) >>>",
    "[admin response/instructions here]",
    "(admin response/instructions here)",
    "type your reply here",
    "admin reply here",
    "drop new photos into this folder (not into this text file)",
}


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_bool(name: str, default: bool = True) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _slug(text: str, max_len: int = 40) -> str:
    s = re.sub(r"[^\w.\-]+", "_", (text or "").strip(), flags=re.UNICODE)
    s = re.sub(r"_+", "_", s).strip("._")
    return (s or "x")[:max_len]


def alerts_dir(root: Path) -> Path:
    from ms_paths import buyer_alerts

    d = buyer_alerts(root)
    d.mkdir(parents=True, exist_ok=True)
    return d


def alerts_done_dir(root: Path) -> Path:
    d = alerts_dir(root) / "done"
    d.mkdir(parents=True, exist_ok=True)
    return d


def desktop_alerts_dir() -> Path:
    return Path.home() / "Desktop" / "SMart_buyer_question_alerts"


def inventory_alert_filename(
    *,
    unit_id: str = "",
    item_title: str = "",
    reason: str = "",
    kind: str = "inventory",
) -> str:
    """Long readable name for inventory/catalog text alerts (same soup style)."""
    uid = _slug(unit_id or "unit", 28)
    title = _slug(item_title or "", 28)
    reason_s = _slug(reason or kind or "ask", 24)
    kind_s = _slug(kind or "inventory", 16)
    what = f"{uid}_{title}" if title else uid
    return f"{kind_s}__{what}__{reason_s}.txt"[:150]


def photo_retake_dirname(*, unit_id: str, item_title: str = "") -> str:
    uid = _slug(unit_id or "unit", 40)
    title = _slug(item_title or "", 28)
    if title:
        return f"retake__{uid}__{title}"[:120]
    return f"retake__{uid}"[:120]


def _fill_placeholder() -> str:
    return (
        "<<< TYPE YOUR REPLY OR INSTRUCTIONS ABOVE THIS LINE >>>\n"
        "[admin response/instructions here]"
    )


def _unit_label(root: Path, unit_id: str) -> str:
    uid = (unit_id or "").strip()
    if not uid:
        return ""
    try:
        from ebay.catalog_io import load_all_rows

        for _, row in load_all_rows(root):
            if (row.get("unit_id") or "").strip() == uid:
                bits = [
                    (row.get("brand") or "").strip(),
                    (row.get("model_name") or row.get("model_number") or "").strip(),
                ]
                return " ".join(b for b in bits if b)[:80]
    except Exception:
        pass
    return ""


def write_inventory_alert(
    root: Path,
    *,
    unit_id: str,
    reason: str,
    summary: str,
    kind: str = "inventory",
    item_title: str = "",
    extra_meta: dict[str, str] | None = None,
) -> Path:
    """Text alert under buyers/alerts/ with unified NEEDS ADMIN fill zone."""
    uid = (unit_id or "").strip() or "unit"
    title = (item_title or "").strip() or _unit_label(root, uid)
    fname = inventory_alert_filename(
        unit_id=uid, item_title=title, reason=reason, kind=kind
    )
    path = alerts_dir(root) / fname
    # Replace prior open text alerts for same unit+kind+reason
    for old in alerts_dir(root).glob("*.txt"):
        if old.name.upper() == "OPEN_ALERTS.TXT":
            continue
        if old.name == fname:
            continue
        try:
            head = old.read_text(encoding="utf-8", errors="replace")[:600]
        except OSError:
            continue
        if f"unit_id={uid}" in head and f"kind={kind}" in head and f"reason={reason}" in head:
            try:
                old.unlink()
            except OSError:
                pass

    meta_lines = [
        f"at={datetime.now().isoformat(timespec='seconds')}",
        f"kind={kind}",
        f"reason={reason}",
        f"unit_id={uid}",
        f"item_title={title}",
    ]
    for k, v in (extra_meta or {}).items():
        if k and v is not None:
            meta_lines.append(f"{k}={v}")

    lines = [
        "NEEDS ADMIN",
        "",
        _fill_placeholder(),
        "",
        ALERT_SEP,
        *meta_lines,
        "",
        "SUMMARY:",
        (summary or "").strip() or "(none)",
        "",
        "HOW TO REPLY:",
        "  1) Type notes/instructions ABOVE the ===== line.",
        "  2) Save. ship_orders watch archives this alert and clears the wait flag.",
        "  (Inventory/catalog alerts do not send eBay messages.)",
        "",
        f"Alerts folder: {alerts_dir(root)}",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    _append_open_index(root, path.name, buyer="", item=uid, reason=reason)
    _mirror_desktop_file(path)
    # Unit sticky note
    try:
        from ms_paths import find_unit_folder

        folder = find_unit_folder(root, uid)
        if folder is not None:
            (folder / "WAITING_FOR_ADMIN.txt").write_text(
                path.read_text(encoding="utf-8"), encoding="utf-8"
            )
    except Exception:
        pass
    return path


def ensure_photo_retake_alert(
    root: Path,
    *,
    unit_id: str,
    reason: str = "retake_photos",
    summary: str = "",
    item_title: str = "",
) -> Path:
    """Create (or refresh) a photo-retake alert **directory** for this unit."""
    uid = (unit_id or "").strip()
    if not uid:
        raise ValueError("unit_id required for photo retake alert")
    title = (item_title or "").strip() or _unit_label(root, uid)
    dirname = photo_retake_dirname(unit_id=uid, item_title=title)
    d = alerts_dir(root) / dirname
    d.mkdir(parents=True, exist_ok=True)

    alert_txt = d / "ALERT.txt"
    body = "\n".join(
        [
            "NEEDS ADMIN — PHOTO RETAKE",
            "",
            "Drop new photos into THIS FOLDER (same level as ALERT.txt).",
            "Do not put images inside the text file.",
            "When you save images here, ship_orders watch will:",
            "  • move them to inventory/units/<unit>/photos/",
            "  • queue a retake batch for process_inbox",
            "  • clear WAITING_FOR_PHOTOS on the unit",
            "",
            ALERT_SEP,
            f"at={datetime.now().isoformat(timespec='seconds')}",
            "kind=photo_retake",
            f"reason={reason}",
            f"unit_id={uid}",
            f"item_title={title}",
            f"photos_dest=inventory/units/{uid}/photos",
            "",
            "SUMMARY:",
            (summary or "Photos need retaking.").strip(),
            "",
        ]
    )
    if not alert_txt.is_file() or "kind=photo_retake" not in alert_txt.read_text(
        encoding="utf-8", errors="replace"
    ):
        alert_txt.write_text(body, encoding="utf-8")

    (d / "DROP_NEW_PHOTOS_HERE.txt").write_text(
        f"Drop retake photos for {uid} in this folder.\n"
        f"They will be moved to inventory/units/{uid}/photos/\n"
        "Then process_inbox can resume the unit.\n",
        encoding="utf-8",
    )

    # Unit wait flag
    try:
        from ms_paths import find_unit_folder, unit_dir

        folder = find_unit_folder(root, uid) or unit_dir(root, uid)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "WAITING_FOR_PHOTOS.txt").write_text(
            f"waiting_for_photos=true\n"
            f"alert_dir={d}\n"
            f"updated={datetime.now().isoformat(timespec='seconds')}\n"
            f"reason={reason}\n"
            f"{summary}\n",
            encoding="utf-8",
        )
    except Exception:
        pass

    _append_open_index(root, dirname + "/", buyer="", item=uid, reason=reason)
    _mirror_desktop_retake_dir(d)
    return d


def _append_open_index(
    root: Path, name: str, *, buyer: str, item: str, reason: str
) -> None:
    index = alerts_dir(root) / "OPEN_ALERTS.txt"
    existing = index.read_text(encoding="utf-8") if index.is_file() else ""
    tip = name.rstrip("/")
    kept = [ln for ln in existing.splitlines() if tip not in ln]
    kept.append(
        f"{datetime.now().isoformat(timespec='seconds')}  {name}  "
        f"buyer={buyer}  item={item}  reason={reason}"
    )
    index.write_text("\n".join(kept) + "\n", encoding="utf-8")
    if _env_bool("EBAY_ADMIN_DESKTOP_ALERT", True):
        desk = desktop_alerts_dir()
        try:
            desk.mkdir(parents=True, exist_ok=True)
            (desk / "OPEN_ALERTS.txt").write_text(
                index.read_text(encoding="utf-8"), encoding="utf-8"
            )
        except OSError:
            pass


def _mirror_desktop_file(path: Path) -> None:
    if not _env_bool("EBAY_ADMIN_DESKTOP_ALERT", True):
        return
    desk = desktop_alerts_dir()
    try:
        desk.mkdir(parents=True, exist_ok=True)
        (desk / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    except OSError:
        pass


def _mirror_desktop_retake_dir(src: Path) -> None:
    if not _env_bool("EBAY_ADMIN_DESKTOP_ALERT", True):
        return
    desk = desktop_alerts_dir() / src.name
    try:
        desk.mkdir(parents=True, exist_ok=True)
        for p in src.iterdir():
            if p.is_file() and p.suffix.lower() in {".txt"}:
                shutil.copy2(p, desk / p.name)
    except OSError:
        pass


def parse_admin_alert_text(text: str) -> dict[str, Any]:
    lines = text.splitlines()
    header_i = next(
        (
            i
            for i, ln in enumerate(lines)
            if any(ln.strip().upper().startswith(h.upper()[:12]) for h in ALERT_HEADERS)
            or ln.strip().upper().startswith("NEEDS ADMIN")
            or ln.strip().startswith("BUYER QUESTION")
        ),
        None,
    )
    if header_i is None:
        return {"ok": False, "error": "missing_header"}
    sep_i = next(
        (i for i, ln in enumerate(lines) if i > header_i and ln.strip().startswith("====")),
        None,
    )
    if sep_i is None:
        return {"ok": False, "error": "missing_separator"}
    raw_block = "\n".join(lines[header_i + 1 : sep_i])
    meta: dict[str, str] = {}
    for ln in lines[sep_i + 1 :]:
        if "=" in ln and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", ln.strip()):
            k, v = ln.split("=", 1)
            meta[k.strip()] = v.strip()
        if ln.startswith("SUMMARY") or ln.startswith("QUESTION") or ln.startswith("HOW TO"):
            break
    intent_lines: list[str] = []
    for ln in raw_block.splitlines():
        tip = ln.strip()
        if tip.lower() in PLACEHOLDER_LINES:
            continue
        if tip.startswith("<<<") and tip.endswith(">>>"):
            continue
        if tip.lower().startswith("drop new photos"):
            continue
        intent_lines.append(ln.rstrip())
    intent = "\n".join(intent_lines).strip()
    return {
        "ok": True,
        "admin_intent": intent,
        "has_admin_intent": bool(intent),
        "meta": meta,
        "kind": (meta.get("kind") or "").strip().lower(),
        "unit_id": (meta.get("unit_id") or "").strip(),
        "message_id": (meta.get("message_id") or "").strip(),
        "reason": (meta.get("reason") or "").strip(),
    }


def process_inventory_alert_replies(root: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Resolve inventory/catalog text alerts when admin fill-zone is non-empty."""
    if not _env_bool("EBAY_ADMIN_ALERT_REPLY_ENABLED", True):
        return {"ok": True, "skipped": "EBAY_ADMIN_ALERT_REPLY_ENABLED disabled"}

    resolved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for path in list(alerts_dir(root).glob("*.txt")):
        if path.name.upper() == "OPEN_ALERTS.TXT":
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            errors.append({"path": str(path), "error": str(exc)})
            continue
        parsed = parse_admin_alert_text(text)
        if not parsed.get("ok"):
            continue
        kind = (parsed.get("kind") or "").strip().lower()
        name_l = path.name.lower()
        is_inv_name = name_l.startswith(
            ("inventory__", "catalog__", "hold__", "attention__")
        )
        if kind == "photo_retake":
            continue
        if kind not in {"inventory", "catalog", "hold", "attention"} and not is_inv_name:
            continue
        if not kind:
            kind = "inventory"
        if not parsed.get("has_admin_intent"):
            skipped.append({"path": path.name, "skipped": "no_admin_intent_yet"})
            continue
        uid = parsed.get("unit_id") or ""
        note = parsed.get("admin_intent") or ""
        record = {
            "path": str(path),
            "unit_id": uid,
            "kind": kind,
            "note_preview": note[:160],
            "dry_run": dry_run,
        }
        if dry_run:
            resolved.append(record)
            continue
        try:
            _resolve_inventory_alert(root, path=path, unit_id=uid, note=note, kind=kind)
            resolved.append(record)
        except Exception as exc:  # noqa: BLE001
            errors.append({"path": str(path), "error": str(exc)})

    return {
        "ok": not errors,
        "resolved": resolved,
        "skipped": skipped,
        "errors": errors,
        "dry_run": dry_run,
    }


def _resolve_inventory_alert(
    root: Path, *, path: Path, unit_id: str, note: str, kind: str
) -> None:
    done = alerts_done_dir(root)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    dest = done / f"{stamp}__{path.name}"
    header = (
        f"RESOLVED at={datetime.now().isoformat(timespec='seconds')}\n"
        f"kind={kind}\nunit_id={unit_id}\n"
        f"--- ADMIN NOTE ---\n{note}\n--- END ---\n\n"
    )
    dest.write_text(header + path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
    path.unlink(missing_ok=True)
    # Desktop twin
    desk = desktop_alerts_dir() / path.name
    if desk.is_file():
        try:
            desk.unlink()
        except OSError:
            pass
    if unit_id:
        from ms_paths import find_unit_folder

        folder = find_unit_folder(root, unit_id)
        if folder is not None:
            waiting = folder / "WAITING_FOR_ADMIN.txt"
            if waiting.is_file():
                waiting.unlink(missing_ok=True)
            (folder / "ADMIN_NOTE.txt").write_text(
                f"at={datetime.now().isoformat(timespec='seconds')}\n{note}\n",
                encoding="utf-8",
            )
            (folder / "READY_FOR_REVIEW.txt").write_text(
                f"ready=true\nat={datetime.now().isoformat(timespec='seconds')}\n"
                f"cleared_alert={path.name}\n",
                encoding="utf-8",
            )
    # Refresh index
    index = alerts_dir(root) / "OPEN_ALERTS.txt"
    if index.is_file():
        lines = [ln for ln in index.read_text(encoding="utf-8").splitlines() if path.name not in ln]
        index.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _list_new_images(folder: Path) -> list[Path]:
    out: list[Path] = []
    if not folder.is_dir():
        return out
    for p in folder.iterdir():
        if not p.is_file():
            continue
        if p.name.upper() in {"ALERT.TXT", "DROP_NEW_PHOTOS_HERE.TXT", "OPEN_ALERTS.TXT"}:
            continue
        if p.name.startswith("."):
            continue
        if p.suffix.lower() in IMAGE_EXTS:
            out.append(p)
    return sorted(out, key=lambda x: x.name.lower())


def _photo_state_path(root: Path) -> Path:
    from ms_paths import buyer_state

    d = buyer_state(root)
    d.mkdir(parents=True, exist_ok=True)
    return d / "photo_retake_alerts_state.json"


def _load_photo_state(root: Path) -> dict[str, Any]:
    path = _photo_state_path(root)
    if not path.is_file():
        return {"seen": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"seen": {}}
    if not isinstance(data.get("seen"), dict):
        data["seen"] = {}
    return data


def _save_photo_state(root: Path, state: dict[str, Any]) -> None:
    _photo_state_path(root).write_text(json.dumps(state, indent=2), encoding="utf-8")


def _file_fingerprint(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()[:32]


def process_photo_retake_alerts(root: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """
    Scan retake__* alert dirs for new images → unit photos + intake resume.
    Also scans matching Desktop mirror dirs.
    """
    if not _env_bool("EBAY_PHOTO_RETAKE_ALERT_ENABLED", True):
        return {"ok": True, "skipped": "EBAY_PHOTO_RETAKE_ALERT_ENABLED disabled"}

    state = _load_photo_state(root)
    seen: dict[str, Any] = state.setdefault("seen", {})
    applied: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    candidates: list[Path] = []
    for folder in (alerts_dir(root), desktop_alerts_dir()):
        if not folder.is_dir():
            continue
        for child in folder.iterdir():
            if child.is_dir() and child.name.lower().startswith("retake__"):
                candidates.append(child)

    # Dedupe by resolved path name (prefer primary alerts_dir over desktop)
    by_name: dict[str, Path] = {}
    for c in candidates:
        prev = by_name.get(c.name)
        if prev is None:
            by_name[c.name] = c
        elif alerts_dir(root) in c.parents or c.parent.resolve() == alerts_dir(root).resolve():
            by_name[c.name] = c

    for d in by_name.values():
        alert_meta = {}
        alert_txt = d / "ALERT.txt"
        unit_id = ""
        if alert_txt.is_file():
            parsed = parse_admin_alert_text(
                alert_txt.read_text(encoding="utf-8", errors="replace")
            )
            if parsed.get("ok"):
                alert_meta = parsed.get("meta") or {}
                unit_id = (parsed.get("unit_id") or alert_meta.get("unit_id") or "").strip()
        if not unit_id:
            # retake__UNIT or retake__UNIT__title
            parts = d.name.split("__")
            if len(parts) >= 2:
                unit_id = parts[1]
        if not unit_id:
            errors.append({"dir": str(d), "error": "missing_unit_id"})
            continue

        images = _list_new_images(d)
        # Also images only on desktop mirror
        desk = desktop_alerts_dir() / d.name
        if desk.is_dir() and desk.resolve() != d.resolve():
            for img in _list_new_images(desk):
                if img.name not in {p.name for p in images}:
                    images.append(img)

        if not images:
            skipped.append({"unit_id": unit_id, "dir": d.name, "skipped": "no_new_images"})
            continue

        new_files: list[Path] = []
        for img in images:
            fp = _file_fingerprint(img)
            key = f"{unit_id}:{fp}"
            if key in seen:
                continue
            new_files.append(img)
        if not new_files:
            skipped.append({"unit_id": unit_id, "dir": d.name, "skipped": "already_ingested"})
            continue

        record: dict[str, Any] = {
            "unit_id": unit_id,
            "dir": str(d),
            "images": [p.name for p in new_files],
            "dry_run": dry_run,
        }
        if dry_run:
            applied.append(record)
            continue
        pre_fps = [(img, img.name, _file_fingerprint(img)) for img in new_files]
        try:
            result = _ingest_retake_photos(
                root, unit_id=unit_id, images=new_files, alert_dir=d
            )
            record.update(result)
            for img, name, fp in pre_fps:
                seen[f"{unit_id}:{fp}"] = {
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "name": name,
                    "dest": result.get("photos_dir"),
                }
            _save_photo_state(root, state)
            applied.append(record)
        except Exception as exc:  # noqa: BLE001
            errors.append({"unit_id": unit_id, "error": str(exc)})

    if not dry_run:
        _save_photo_state(root, state)
    return {
        "ok": not errors,
        "applied": applied,
        "skipped": skipped,
        "errors": errors,
        "dry_run": dry_run,
    }


def _ingest_retake_photos(
    root: Path,
    *,
    unit_id: str,
    images: list[Path],
    alert_dir: Path,
) -> dict[str, Any]:
    from ms_paths import find_unit_folder, intake_drop, unit_dir, unit_photos

    uid = unit_id.strip()
    photos = unit_photos(root, uid)
    photos.mkdir(parents=True, exist_ok=True)
    folder = find_unit_folder(root, uid) or unit_dir(root, uid)
    folder.mkdir(parents=True, exist_ok=True)

    moved: list[str] = []
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for src in images:
        dest_name = src.name
        dest = photos / dest_name
        if dest.exists():
            stem, suf = dest.stem, dest.suffix
            dest = photos / f"{stem}_retake_{stamp}{suf}"
        shutil.copy2(src, dest)
        moved.append(dest.name)
        # Remove from alert drop dirs (primary + desktop) after successful copy
        try:
            if src.parent.resolve() in {
                alert_dir.resolve(),
                (desktop_alerts_dir() / alert_dir.name).resolve(),
            }:
                src.unlink(missing_ok=True)
        except OSError:
            pass

    # NeedsAttention attach (best-effort)
    try:
        from quarantine import attach_retake_photos_to_case

        attach_retake_photos_to_case(
            root,
            uid,
            [photos / n for n in moved],
            note=f"from alert dir {alert_dir.name}",
        )
    except Exception:
        pass

    # Queue process_inbox retake batch (shallow ADHD-friendly drop)
    drop = intake_drop(root)
    drop.mkdir(parents=True, exist_ok=True)
    batch = drop / f"{stamp}_retake_{_slug(uid, 40)}"
    batch.mkdir(parents=True, exist_ok=False)
    for name in moved:
        shutil.copy2(photos / name, batch / name)
    (batch / "TARGET_UNIT.txt").write_text(
        f"unit_id: {uid}\nmode: retake\nsource: alerts_hub_photo_retake\n",
        encoding="utf-8",
    )
    (batch / "EMAIL_SOURCE.txt").write_text(
        f"mode: retake\n"
        f"target_unit_id: {uid}\n"
        f"source_alert_dir: {alert_dir}\n"
        f"photos: {len(moved)}\n",
        encoding="utf-8",
    )

    # Clear wait / mark ready on unit
    waiting = folder / "WAITING_FOR_PHOTOS.txt"
    if waiting.is_file():
        waiting.unlink(missing_ok=True)
    (folder / "PHOTOS_READY.txt").write_text(
        f"ready=true\n"
        f"at={datetime.now().isoformat(timespec='seconds')}\n"
        f"photos_added={len(moved)}\n"
        f"batch={batch.name}\n"
        f"alert_dir={alert_dir.name}\n",
        encoding="utf-8",
    )
    # Stamp alert dir
    (alert_dir / "LAST_INGEST.txt").write_text(
        f"at={datetime.now().isoformat(timespec='seconds')}\n"
        f"moved={len(moved)}\n"
        f"batch={batch.name}\n"
        f"files={','.join(moved)}\n",
        encoding="utf-8",
    )
    return {
        "photos_dir": str(photos),
        "moved": moved,
        "batch": str(batch),
        "unit_folder": str(folder),
    }


def process_all_admin_side_alerts(root: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Inventory text resolve + photo-retake ingest (buyer ASQ stays in buyer_questions)."""
    inv = process_inventory_alert_replies(root, dry_run=dry_run)
    photos = process_photo_retake_alerts(root, dry_run=dry_run)
    return {
        "ok": bool(inv.get("ok", True)) and bool(photos.get("ok", True)),
        "inventory": inv,
        "photo_retakes": photos,
        "dry_run": dry_run,
    }
