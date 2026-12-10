"""Poll eBay buyer questions; auto-reply from catalog/FAQ or escalate to admin.

Uses Trading GetMemberMessages + AddMemberMessageRTQ (same IAF OAuth as Best Offer).
Does not invent shipping/logistics answers — those escalate.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import smtplib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from .auth import get_user_access_token
from .best_offers import decide_action
from .catalog_io import load_all_rows
from .trading import (
    get_conversation_for_item_buyer,
    get_item_listing_snapshot,
    get_member_messages,
    reply_to_member_message,
)

_STYLE_PATH = Path(__file__).with_name("SELLER_REPLY_STYLE.md")
_STYLE_CACHE: str | None = None


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def _env_bool(name: str, default: bool = True) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def state_path(root: Path) -> Path:
    from ms_paths import buyer_state

    d = buyer_state(root)
    d.mkdir(parents=True, exist_ok=True)
    return d / "buyer_questions_state.json"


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


_ALERT_HEADER = "BUYER QUESTION — NEEDS ADMIN REPLY"
_ALERT_SEP = "=================================="
_ALERT_PLACEHOLDER_LINES = {
    "",
    "<<< type your reply or instructions above this line >>>",
    "<<< type your reply above the line (admin intent; will be polished to seller voice) >>>",
    "[admin response/instructions here]",
    "(admin response/instructions here)",
    "type your reply here",
    "admin reply here",
}


def _slug(text: str, max_len: int = 40) -> str:
    s = re.sub(r"[^\w.\-]+", "_", (text or "").strip(), flags=re.UNICODE)
    s = re.sub(r"_+", "_", s).strip("._")
    return (s or "x")[:max_len]


def human_alert_filename(
    *,
    buyer: str = "",
    item_id: str = "",
    item_title: str = "",
    reason: str = "",
    message_id: str = "",
) -> str:
    """ADHD-friendly open-alert name: who + what + why + mid (Windows-safe)."""
    mid = _slug(message_id or "unknown", 24)
    buyer_s = _slug(buyer or "buyer", 24)
    item_s = _slug(item_id or "", 18)
    title_s = _slug(item_title or "", 28)
    reason_s = _slug(reason or "ask", 24)
    what = item_s
    if title_s:
        what = f"{item_s}_{title_s}" if item_s else title_s
    if not what:
        what = "item"
    name = f"{buyer_s}__{what}__{reason_s}__{mid}.txt"
    return name[:150]


def _alert_search_dirs(root: Path) -> list[Path]:
    dirs = [alerts_dir(root)]
    desk = desktop_alerts_dir()
    if desk.is_dir():
        dirs.append(desk)
    legacy = root / "_Processing" / "buyer_question_alerts"
    if legacy.is_dir():
        dirs.append(legacy)
    return dirs


def find_alert_files_for_mid(root: Path, message_id: str) -> list[Path]:
    """Find open alert files for a message id (legacy mid.txt + human names)."""
    mid = (message_id or "").strip()
    if not mid:
        return []
    found: list[Path] = []
    seen: set[str] = set()
    legacy_name = f"{_slug(mid, 80)}.txt"
    for folder in _alert_search_dirs(root):
        for path in folder.glob("*.txt"):
            if path.name.upper() in {"OPEN_ALERTS.TXT"}:
                continue
            if path.parent.name.lower() == "done":
                continue
            hit = False
            if path.name == legacy_name or mid in path.name:
                hit = True
            else:
                try:
                    head = path.read_text(encoding="utf-8", errors="replace")[:800]
                except OSError:
                    head = ""
                if f"message_id={mid}" in head:
                    hit = True
            if hit:
                key = str(path.resolve()).lower()
                if key not in seen:
                    seen.add(key)
                    found.append(path)
    return found


def _legacy_state_paths(root: Path) -> list[Path]:
    return [
        root / "_Processing" / "ebay_messaging" / "buyer_questions_state.json",
        root / "tools" / "runtime" / "ebay-messaging" / "buyer_questions_state.json",
    ]


def _merge_handled(dst: dict[str, Any], src: dict[str, Any]) -> None:
    for mid, rec in (src or {}).items():
        key = str(mid).strip()
        if not key or not isinstance(rec, dict):
            continue
        prev = dst.get(key) if isinstance(dst.get(key), dict) else {}
        # Prefer terminal actions already recorded.
        prev_act = (prev.get("action") or "").lower()
        new_act = (rec.get("action") or "").lower()
        if prev_act in {"replied", "escalated"} and new_act not in {"replied", "escalated"}:
            continue
        dst[key] = {**prev, **rec}


def load_state(root: Path) -> dict[str, Any]:
    """Load handled map; merge any leftover _Processing state once."""
    path = state_path(root)
    data: dict[str, Any] = {"handled": {}}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except json.JSONDecodeError:
            pass
    if not isinstance(data.get("handled"), dict):
        data["handled"] = {}

    migrated = False
    for legacy in _legacy_state_paths(root):
        if not legacy.is_file():
            continue
        try:
            old = json.loads(legacy.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if isinstance(old, dict) and isinstance(old.get("handled"), dict):
            before = len(data["handled"])
            _merge_handled(data["handled"], old["handled"])
            if len(data["handled"]) != before or old.get("handled"):
                migrated = True
        # Consume legacy so stale writers don't keep a parallel empty state.
        try:
            legacy.unlink(missing_ok=True)
            migrated = True
        except OSError:
            pass

    if migrated:
        save_state(root, data)
    return data


def save_state(root: Path, state: dict[str, Any]) -> None:
    state_path(root).write_text(json.dumps(state, indent=2), encoding="utf-8")


def _already_handled(handled: dict[str, Any], mid: str, root: Path) -> bool:
    """True if we already replied/escalated this message (any id spelling)."""
    key = (mid or "").strip()
    if not key:
        return False
    candidates = {key, key.lstrip("0") or key}
    for k, rec in handled.items():
        ks = str(k).strip()
        if ks not in candidates and ks.lstrip("0") not in candidates:
            continue
        act = (rec.get("action") or "").strip().lower()
        if act in {"replied", "escalated", "escalate"}:
            return True
    # Alert file already on disk (legacy mid.txt or human name) → escalated.
    hits = find_alert_files_for_mid(root, key)
    if hits:
        handled[key] = {
            "action": "escalated",
            "at": datetime.now().isoformat(timespec="seconds"),
            "recovered_from": "alert_file",
            "alert_path": str(hits[0]),
        }
        return True
    return False


def admin_email() -> str:
    return _env("EBAY_ADMIN_EMAIL") or _env("EMAIL_USER")


def load_seller_style() -> str:
    """One-shot style brief (static file). Cached per process — no per-poll LLM."""
    global _STYLE_CACHE
    if _STYLE_CACHE is not None:
        return _STYLE_CACHE
    try:
        _STYLE_CACHE = _STYLE_PATH.read_text(encoding="utf-8")
    except OSError:
        _STYLE_CACHE = ""
    return _STYLE_CACHE


def style_reminder_for_human() -> str:
    """Compact do/don’t blurb for escalate alerts (human replies in Seller Hub)."""
    text = load_seller_style()
    if not text:
        return ""
    # Keep alert short: Do/Don't sections only when present
    keep: list[str] = []
    capture = False
    for line in text.splitlines():
        if line.startswith("## Do") or line.startswith("## Don’t") or line.startswith("## Don't"):
            capture = True
        elif line.startswith("## ") and capture:
            break
        if capture:
            keep.append(line)
    return "\n".join(keep).strip()


def apply_seller_style(body: str) -> str:
    """
    Light deterministic polish so auto RTQ text matches studied S-Mart voice.
    No LLM — trim fluff, keep short, avoid stiff openers.
    """
    text = (body or "").strip()
    if not text:
        return text
    # Soften stiff openers toward the short/casual voice in SELLER_REPLY_STYLE.md
    replacements = (
        (
            "Thanks for reaching out — here is the shipping info we have on file:",
            "Here’s the shipping info I have on file:",
        ),
        (
            "Thanks for asking — from our notes on this unit:",
            "From our notes on this unit:",
        ),
        (
            "Thanks for your message. Our return terms are the ones shown on the "
            "eBay listing (Return policy section). If something arrived not as "
            "described, reply here with details/photos and we'll help.",
            "Returns follow whatever’s on the eBay listing return policy. "
            "If it arrived not as described, reply with details/photos and I’ll help.",
        ),
        (
            "Thanks for the question — here's what we have on this unit",
            "Here’s what I have on this unit",
        ),
        (
            "Happy to clarify further if needed.",
            "Happy to clarify if needed.",
        ),
        (
            "Thanks — key specs from our catalog:",
            "Key specs from our catalog:",
        ),
        (
            "More detail is also in the listing photos/description.",
            "More detail’s in the listing photos/description.",
        ),
        (
            "Happy to answer questions on those if helpful.",
            "Happy to answer questions on those.",
        ),
        (
            "We don't currently have a live ",
            "I don’t currently have a live ",
        ),
        (
            "we don't currently have a live ",
            "I don’t currently have a live ",
        ),
        (
            "but here is something similar we do have available:",
            "but here’s something similar I do have available:",
        ),
        (
            "This exact unit may not match what you're after — here is a similar "
            "listing we have available right now:",
            "Don’t have an exact match for that — here’s a similar listing I have up:",
        ),
        (
            "If you share the specs you need (RAM/CPU/storage), we can check what we do have or "
            "watch for a match.",
            "If you share the specs you need (RAM/CPU/storage), I can check what I do have "
            "or watch for a match.",
        ),
    )
    for old, new in replacements:
        text = text.replace(old, new)
    return text.strip()


def row_for_item(root: Path, item_id: str) -> dict[str, str] | None:
    iid = (item_id or "").strip()
    if not iid:
        return None
    for _, row in load_all_rows(root):
        if (row.get("ebay_item_id") or "").strip() == iid:
            return row
    return None


# --- ASQ price haggling (same bands as best_offers.decide_action) ---

_OFFER_VERB_AMOUNT = re.compile(
    r"(?i)(?:will|would|can)\s+you\s+(?:do|take|accept)\s*\$?\s*(\d{1,5}(?:\.\d{1,2})?)"
    r"|(?:how\s+about|offer(?:ing)?|for)\s*\$?\s*(\d{1,5}(?:\.\d{1,2})?)"
    r"|(?:take|accept|do)\s*\$?\s*(\d{1,5}(?:\.\d{1,2})?)\s*(?:\?|$)"
)
_DOLLAR_AMOUNT = re.compile(
    r"(?i)\$\s*(\d{1,5}(?:\.\d{1,2})?)|(\d{1,5}(?:\.\d{1,2})?)\s*\$"
)
_SPEC_FALSE_POS = re.compile(
    r"(?i)\b\d{1,5}(?:\.\d{1,2})?\s*(?:gb|tb|mhz|ghz|inch|in\b|cl\d|ddr\d)"
)


def _decode_entities(text: str) -> str:
    return (
        (text or "")
        .replace("&apos;", "'")
        .replace("&#39;", "'")
        .replace("&quot;", '"')
        .replace("&amp;", "&")
    )


def extract_offer_amount(text: str) -> tuple[float | None, str | None]:
    """
    Parse a single numeric price ask from ASQ text.
    Returns (amount, None) on success, or (None, reason) when absent/ambiguous/unsafe.
    """
    raw = _decode_entities(text).strip()
    if not raw:
        return None, "empty"
    # Drop obvious spec tokens so "32GB" isn't treated as $32.
    scrubbed = _SPEC_FALSE_POS.sub(" ", raw)
    amounts: list[float] = []
    for rx in (_OFFER_VERB_AMOUNT, _DOLLAR_AMOUNT):
        for m in rx.finditer(scrubbed):
            for g in m.groups():
                if not g:
                    continue
                try:
                    amounts.append(round(float(g), 2))
                except ValueError:
                    continue
    # Dedup while preserving order
    uniq: list[float] = []
    for a in amounts:
        if a not in uniq:
            uniq.append(a)
    if not uniq:
        return None, None  # not a price ask
    if len(uniq) > 1:
        return None, "ambiguous_multiple_amounts"
    amount = uniq[0]
    if amount < 1 or amount > 100_000:
        return None, "amount_out_of_range"
    return amount, None


def _asq_haggle_key(item_id: str, buyer: str) -> str:
    return f"{(item_id or '').strip()}:{(buyer or '').strip().lower()}"


def _asq_rounds(state: dict[str, Any], item_id: str, buyer: str) -> int:
    bag = state.get("asq_haggle")
    if not isinstance(bag, dict):
        return 0
    prev = bag.get(_asq_haggle_key(item_id, buyer)) or {}
    if (prev.get("last_action") or "") in {"Accept", "Decline"}:
        # Terminal — further asks escalate rather than re-loop forever.
        return max(2, int(prev.get("rounds") or 0))
    return int(prev.get("rounds") or 0)


def _record_asq_haggle(
    state: dict[str, Any],
    *,
    item_id: str,
    buyer: str,
    action: str,
    rounds_done: int,
    offer_price: float,
    counter: float | None,
    list_price: float,
) -> None:
    bag = state.setdefault("asq_haggle", {})
    if not isinstance(bag, dict):
        bag = {}
        state["asq_haggle"] = bag
    new_rounds = rounds_done + (1 if action == "Counter" else 0)
    if action != "Counter":
        new_rounds = rounds_done
    bag[_asq_haggle_key(item_id, buyer)] = {
        "rounds": new_rounds,
        "last_action": action,
        "last_offer": offer_price,
        "last_price": counter if action == "Counter" else offer_price,
        "list_price": list_price,
        "at": datetime.now().isoformat(timespec="seconds"),
    }


def _list_price_from_row(row: dict[str, str] | None) -> float | None:
    if not row:
        return None
    raw = (row.get("list_price") or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
    except ValueError:
        return None
    return val if val > 0 else None


def resolve_listing_for_haggle(
    root: Path,
    *,
    item_id: str,
    row: dict[str, str] | None,
    token: str,
) -> dict[str, Any]:
    """
    Resolve list price + whether the item is still sellable.

    Catalog row is SoR when present. GetItem fills price/active for live
    eBay listings not yet mirrored locally (no new catalog row invented).
    """
    iid = (item_id or "").strip()
    st = ((row or {}).get("status") or "").strip().lower()
    catalog_price = _list_price_from_row(row)

    if st in {"sold", "hold", "attention", "quarantine", "withdrawn", "ended"}:
        return {
            "ok": True,
            "sellable": False,
            "reason": f"catalog_status_{st or 'unknown'}",
            "list_price": catalog_price,
            "source": "catalog",
            "row": row,
        }

    snap: dict[str, Any] | None = None
    if iid:
        try:
            snap = get_item_listing_snapshot(iid, token=token)
        except Exception as exc:  # noqa: BLE001
            snap = {"ok": False, "error": str(exc)}

    live_price = None
    live_active = None
    if isinstance(snap, dict) and snap.get("ok"):
        live_price = snap.get("list_price")
        live_active = bool(snap.get("active"))
        if not live_active:
            return {
                "ok": True,
                "sellable": False,
                "reason": "ebay_not_active_or_qty_zero",
                "list_price": catalog_price or live_price,
                "source": "ebay_getitem",
                "snapshot": snap,
                "row": row,
            }

    list_price = catalog_price if catalog_price is not None else live_price
    if list_price is None:
        return {
            "ok": False,
            "sellable": False,
            "reason": "no_list_price",
            "source": "none",
            "snapshot": snap,
            "row": row,
        }

    # Listed in catalog, or active on eBay with a known price.
    sellable = True
    if row is not None and st and st not in {
        "listed",
        "photographed",
        "priced",
        "ready",
        "active",
        "",
    }:
        # Unknown non-sold status — be safe.
        if st not in {"listed"}:
            sellable = live_active is True

    return {
        "ok": True,
        "sellable": sellable if live_active is not False else False,
        "reason": "ok",
        "list_price": float(list_price),
        "source": "catalog" if catalog_price is not None else "ebay_getitem",
        "snapshot": snap,
        "row": row,
        "off_catalog": row is None,
    }


def format_asq_haggle_reply(
    *,
    action: str,
    note: str,
    offer_price: float,
    counter: float | None,
) -> str:
    """
    Adapt BO SellerResponse notes for ASQ text replies.

    ASQ cannot RespondToBestOffer / mark sold — Accept must ask them to
    complete purchase so order sync remains the SoR for Sold state.
    """
    base = (note or "").strip()
    if action == "Accept":
        price = counter if counter is not None else offer_price
        cta = (
            f" Please purchase at ${price:.2f} (Buy It Now) or send a Best Offer "
            f"for that amount so checkout can complete — I can't finalize a sale "
            f"from Messages alone."
        )
        return apply_seller_style(base + cta)
    if action == "Counter" and counter is not None:
        return apply_seller_style(
            base
            + " If that works, Buy It Now or send a Best Offer at that price."
        )
    return apply_seller_style(base)


def try_asq_price_haggle(
    root: Path,
    *,
    latest: str,
    msg: dict[str, Any],
    row: dict[str, str] | None,
    token: str,
    state: dict[str, Any],
) -> dict[str, Any] | None:
    """
    If latest ASQ is a price ask, return a reply plan using best_offers rules.
    None → not a price ask (fall through to FAQ). Dict with escalate/reply.
    """
    if not _env_bool("EBAY_ASQ_HAGGLE_ENABLED", True):
        return None
    amount, ambig = extract_offer_amount(latest)
    if ambig:
        return {
            "escalate": True,
            "reason": f"price_ask_{ambig}",
            "offer_price": None,
        }
    if amount is None:
        return None

    item_id = (msg.get("item_id") or "").strip()
    buyer = (msg.get("sender_id") or "").strip()
    resolved = resolve_listing_for_haggle(
        root, item_id=item_id, row=row, token=token
    )
    if not resolved.get("ok"):
        return {
            "escalate": True,
            "reason": resolved.get("reason") or "haggle_unresolved",
            "offer_price": amount,
        }
    if not resolved.get("sellable"):
        # Do not accept / counter on unsellable stock — keep SoR honest.
        reason = resolved.get("reason") or "not_sellable"
        if "sold" in str(reason):
            alts = ""
            if root is not None:
                suggestions = find_similar_live_listings(
                    root,
                    reference=row,
                    question_text=latest,
                    exclude_item_id=item_id,
                    limit=2,
                )
                alts = _format_alt_suggestions(suggestions) or ""
            body = "This one’s already sold."
            if alts:
                body += " " + alts
            else:
                body += " Reply if you want me to check similar stock."
            return {
                "escalate": False,
                "reply": apply_seller_style(body),
                "action": "Decline",
                "reason": reason,
                "offer_price": amount,
                "list_price": resolved.get("list_price"),
                "skip_haggle_state": True,
            }
        return {
            "escalate": True,
            "reason": reason,
            "offer_price": amount,
            "list_price": resolved.get("list_price"),
        }

    list_price = float(resolved["list_price"])
    rounds_done = _asq_rounds(state, item_id, buyer)
    action, counter, note = decide_action(
        list_price=list_price,
        offer_price=float(amount),
        rounds_done=rounds_done,
    )
    reply = format_asq_haggle_reply(
        action=action, note=note, offer_price=float(amount), counter=counter
    )
    return {
        "escalate": False,
        "reply": reply,
        "action": action,
        "counter_price": counter,
        "offer_price": amount,
        "list_price": list_price,
        "rounds_done": rounds_done,
        "price_source": resolved.get("source"),
        "off_catalog": bool(resolved.get("off_catalog")),
    }


# --- FAQ / catalog auto-answers (no invented logistics) ---

_SPEC_PATTERNS: list[tuple[re.Pattern[str], list[str], str]] = [
    (
        re.compile(r"\b(cpu|processor|chip)\b", re.I),
        ["cpu", "cpu_cores", "cpu_base_ghz", "cpu_max_ghz"],
        "CPU",
    ),
    (
        re.compile(r"\b(ram|memory)\b", re.I),
        ["ram_gb", "ram_type", "ram_speed_mhz"],
        "RAM",
    ),
    (
        re.compile(r"\b(ssd|hdd|storage|hard\s*drive|disk)\b", re.I),
        ["storage_gb", "storage_type"],
        "Storage",
    ),
    (
        re.compile(r"\b(screen|display|resolution|touch)\b", re.I),
        ["display_size_in", "display_resolution", "display_refresh_hz", "touchscreen"],
        "Display",
    ),
    (
        re.compile(r"\b(battery|charge\s*cycles)\b", re.I),
        ["battery_health"],
        "Battery",
    ),
    (
        re.compile(r"\b(condition|cosmetic|wear)\b", re.I),
        ["condition"],
        "Condition",
    ),
    (
        re.compile(r"\b(os|windows|operating\s*system)\b", re.I),
        ["os"],
        "OS",
    ),
    (
        re.compile(r"\b(gpu|graphics|video\s*card)\b", re.I),
        ["gpu"],
        "GPU",
    ),
    (
        re.compile(r"\b(model|brand|what\s+is\s+this)\b", re.I),
        ["brand", "model_name", "model_number"],
        "Model",
    ),
    (
        re.compile(r"\b(wifi|wireless)\b", re.I),
        ["wifi"],
        "Wi‑Fi",
    ),
]

_LOGISTICS_PATTERNS = re.compile(
    r"\b("
    r"when\s+will\s+you\s+ship|shipping\s+time|how\s+long\s+to\s+ship|"
    r"tracking\s*\?|where\s+is\s+my\s+package|delivery\s+date|"
    r"carrier|usps|ups|fedex|label|"
    r"combine\s+shipping|expedited|overnight"
    r")\b",
    re.I,
)

_CHARGER_PATTERNS = re.compile(
    r"\b(charger|power\s*adapter|power\s*supply|ac\s*adapter|include[sd]?\s+cord)\b",
    re.I,
)

_RETURN_PATTERNS = re.compile(
    r"\b(return|refund|warranty|guarantee|defect)\b", re.I,
)

_BRAND_HUNT_PATTERNS = re.compile(
    r"\b("
    r"do\s+you\s+have|any\s+(?:more\s+)?|looking\s+for|got\s+any|"
    r"still\s+have|available|in\s+stock|other\s+(?:laptops?|units?|ones?)|"
    r"similar|something\s+like|instead|alternative"
    r")\b",
    re.I,
)

_KNOWN_BRANDS = (
    "dell",
    "hp",
    "hewlett",
    "lenovo",
    "apple",
    "asus",
    "acer",
    "msi",
    "samsung",
    "microsoft",
    "toshiba",
    "sony",
    "lg",
    "razer",
    "gateway",
    "fujitsu",
    "panasonic",
    "chromebook",
    "framework",
    "gigabyte",
    "alienware",
    "thinkpad",
    "latitude",
    "inspiron",
    "elitebook",
    "probook",
    "pavilion",
    "ideapad",
    "yoga",
    "surface",
    "macbook",
    "crucial",
    "kingston",
    "corsair",
    "hynix",
    "sk hynix",
    "micron",
    "lexar",
    "pny",
)


def _fmt_fields(row: dict[str, str], keys: list[str]) -> str:
    parts: list[str] = []
    for k in keys:
        v = (row.get(k) or "").strip()
        if not v:
            continue
        label = k.replace("_", " ")
        parts.append(f"{label}: {v}")
    return "; ".join(parts)


def thread_window_size() -> int:
    """Default recent turns attached to FAQ / alerts (most recent N)."""
    return max(1, min(12, _env_int("EBAY_BUYER_QUESTIONS_THREAD_WINDOW", 4)))


def recent_thread(thread: list[dict[str, Any]], *, n: int | None = None) -> list[dict[str, Any]]:
    if not thread:
        return []
    return list(thread[-(n if n is not None else thread_window_size()) :])


def format_thread_transcript(thread: list[dict[str, Any]], *, limit: int | None = None) -> str:
    """Short chronological transcript for FAQ context + admin alerts."""
    if not thread:
        return ""
    cap = limit if limit is not None else thread_window_size()
    lines: list[str] = []
    for turn in thread[-cap:]:
        role = (turn.get("role") or "buyer").strip().lower()
        who = "BUYER" if role == "buyer" else "SELLER"
        when = (turn.get("created") or "")[:19]
        body = (turn.get("turn_body") or turn.get("body") or "").strip()
        if not body:
            continue
        if len(body) > 400:
            body = body[:397] + "..."
        stamp = f"[{when}] " if when else ""
        lines.append(f"{stamp}{who}: {body}")
    return "\n".join(lines)


def needs_full_thread(
    *,
    latest: str,
    recent: list[dict[str, Any]],
    full: list[dict[str, Any]],
    faq_miss_on_recent: bool,
) -> bool:
    """
    Deterministic gate: expand beyond the recent window only when useful.
    Never always-on — requires a recent-window FAQ miss plus an ambiguity signal.
    """
    if not faq_miss_on_recent:
        return False
    if not full or len(full) <= len(recent):
        return False
    if not _env_bool("EBAY_BUYER_QUESTIONS_FULL_THREAD_ON_MISS", True):
        return False
    latest_s = (latest or "").strip()
    recent_text = _thread_text(recent, latest_s)
    full_text = _thread_text(full, latest_s)
    # Short / price-only pings often depend on earlier negotiation.
    if len(latest_s) <= 24:
        return True
    if re.search(
        r"\b(as\s+i\s+(said|asked)|still|that\s+one|the\s+other|same|again|"
        r"like\s+before|previous|earlier)\b",
        latest_s,
        re.I,
    ):
        return True
    if _BRAND_HUNT_PATTERNS.search(full_text) or _extract_asked_brand(full_text):
        # Brand/alt hunt spanning older turns
        if _extract_asked_brand(full_text) and not _extract_asked_brand(latest_s):
            return True
        if _BRAND_HUNT_PATTERNS.search(full_text) and not _BRAND_HUNT_PATTERNS.search(latest_s):
            return True
    # Spec pronouns with no nouns in latest but specs earlier
    if re.search(r"\b(it|this|that|them)\b", latest_s, re.I) and any(
        p.search(recent_text) or p.search(full_text) for p, _, _ in _SPEC_PATTERNS
    ):
        return True
    return False


def _thread_text(thread: list[dict[str, Any]] | None, latest: str) -> str:
    parts = [(t.get("turn_body") or t.get("body") or "") for t in (thread or [])]
    parts.append(latest or "")
    return "\n".join(p for p in parts if p)


def _ebay_item_url(item_id: str) -> str:
    iid = (item_id or "").strip()
    return f"https://www.ebay.com/itm/{iid}" if iid else ""


def _listing_title(row: dict[str, str]) -> str:
    bits = [
        (row.get("brand") or "").strip(),
        (row.get("model_name") or row.get("model_number") or "").strip(),
        (row.get("cpu") or "").strip(),
    ]
    title = " ".join(b for b in bits if b).strip()
    if title:
        return title[:80]
    return (row.get("unit_id") or "listing").strip()


def _listed_catalog_rows(root: Path) -> list[dict[str, str]]:
    """Units that look sellable locally (have item id, not sold/hold)."""
    out: list[dict[str, str]] = []
    for _, row in load_all_rows(root):
        item = (row.get("ebay_item_id") or "").strip()
        if not item:
            continue
        st = (row.get("status") or "").strip().lower()
        if st in {"sold", "hold", "attention", "quarantine", "withdrawn", "ended"}:
            continue
        # Prefer explicitly listed / photographed with offer
        if st in {"listed", "photographed", "priced", "ready", "active", ""} or (
            row.get("ebay_offer_id") or ""
        ).strip():
            out.append(row)
    return out


def _cpu_family(cpu: str) -> str:
    c = (cpu or "").lower()
    for token in (
        "ryzen 7",
        "ryzen 5",
        "ryzen 3",
        "core i7",
        "core i5",
        "core i3",
        "i7-",
        "i5-",
        "i3-",
        "xeon",
        "celeron",
        "pentium",
        "m1",
        "m2",
        "m3",
    ):
        if token in c:
            return token
    return c[:20]


def _similarity_score(needle: dict[str, str], cand: dict[str, str]) -> int:
    score = 0
    n_type = (needle.get("item_type") or "laptop").strip().lower()
    c_type = (cand.get("item_type") or "laptop").strip().lower()
    if n_type and n_type == c_type:
        score += 5
    elif n_type and c_type and n_type != c_type:
        return -100
    if _cpu_family(needle.get("cpu") or "") and _cpu_family(needle.get("cpu") or "") == _cpu_family(
        cand.get("cpu") or ""
    ):
        score += 4
    try:
        nr = float(needle.get("ram_gb") or 0)
        cr = float(cand.get("ram_gb") or 0)
        if nr and cr:
            score += 3 if nr == cr else (1 if abs(nr - cr) <= 8 else 0)
    except ValueError:
        pass
    try:
        ns = float(needle.get("storage_gb") or 0)
        cs = float(cand.get("storage_gb") or 0)
        if ns and cs:
            score += 2 if ns == cs else (1 if abs(ns - cs) / max(ns, cs) <= 0.5 else 0)
    except ValueError:
        pass
    # RAM stick style: match capacity + speed
    if n_type == "ram":
        try:
            nspd = float(needle.get("ram_speed_mhz") or 0)
            cspd = float(cand.get("ram_speed_mhz") or 0)
            if nspd and cspd and abs(nspd - cspd) <= 400:
                score += 3
        except ValueError:
            pass
    return score


def _extract_asked_brand(text: str) -> str:
    """Prefer the brand token that appears first in the buyer text."""
    low = (text or "").lower()
    hits: list[tuple[int, str]] = []
    for brand in _KNOWN_BRANDS:
        m = re.search(rf"\b{re.escape(brand)}\b", low)
        if m:
            hits.append((m.start(), brand))
    if not hits:
        return ""
    hits.sort(key=lambda x: (x[0], -len(x[1])))
    return hits[0][1]


def find_similar_live_listings(
    root: Path,
    *,
    reference: dict[str, str] | None,
    question_text: str,
    exclude_item_id: str = "",
    limit: int = 2,
) -> list[dict[str, str]]:
    """
    Deterministic catalog match for alt / similar units we actually list.
    Does not invent stock — only rows with ebay_item_id and non-sold status.
    """
    listed = _listed_catalog_rows(root)
    exclude = (exclude_item_id or "").strip()
    asked_brand = _extract_asked_brand(question_text)
    ref = reference or {}
    ref_brand = (ref.get("brand") or "").strip().lower()
    scored: list[tuple[int, dict[str, str]]] = []
    for row in listed:
        iid = (row.get("ebay_item_id") or "").strip()
        if not iid or iid == exclude:
            continue
        brand = (row.get("brand") or "").strip().lower()
        score = _similarity_score(ref, row) if ref else 0
        if asked_brand:
            if asked_brand in brand or brand in asked_brand:
                score += 8
            elif asked_brand in _KNOWN_BRANDS and brand and asked_brand not in brand:
                # Different brand but similar specs still useful when we lack asked brand
                score += 0
        # Prefer other brands when buyer asked for a brand we don't have listed
        if asked_brand and not any(
            asked_brand in (r.get("brand") or "").lower()
            or (r.get("brand") or "").lower() in asked_brand
            for r in listed
            if (r.get("ebay_item_id") or "").strip() != exclude
        ):
            score += _similarity_score(ref, row) if ref else 1
        if not ref and not asked_brand:
            continue
        if score <= 0 and not asked_brand:
            continue
        if score < 0:
            continue
        scored.append((score, row))
    # If hunting a brand we don't stock, still offer best similar from ref specs
    have_asked = bool(asked_brand) and any(
        asked_brand in (r.get("brand") or "").lower()
        or (r.get("brand") or "").lower() in asked_brand
        for _, r in scored
    )
    if asked_brand and not have_asked and ref:
        scored = []
        for row in listed:
            iid = (row.get("ebay_item_id") or "").strip()
            if not iid or iid == exclude:
                continue
            score = _similarity_score(ref, row)
            if score > 0:
                scored.append((score, row))
    scored.sort(key=lambda x: (-x[0], (x[1].get("list_price") or "")))
    # Dedup by item id
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, row in scored:
        iid = (row.get("ebay_item_id") or "").strip()
        if iid in seen:
            continue
        seen.add(iid)
        out.append(row)
        if len(out) >= max(1, min(3, limit)):
            break
    return out


def _format_alt_suggestions(alts: list[dict[str, str]], *, asked_brand: str = "") -> str:
    if not alts:
        return ""
    lines = []
    brand_hits = False
    if asked_brand:
        brand_hits = any(
            asked_brand in (a.get("brand") or "").lower()
            or (a.get("brand") or "").lower() in asked_brand
            for a in alts
        )
    if asked_brand and brand_hits:
        lines.append(f"Yep — here’s what I have in {asked_brand.title()} right now:")
    elif asked_brand:
        lines.append(
            f"We don't currently have a live {asked_brand.title()} listing in stock, "
            "but here is something similar we do have available:"
        )
    else:
        lines.append(
            "This exact unit may not match what you're after — here is a similar "
            "listing we have available right now:"
        )
    for row in alts:
        iid = (row.get("ebay_item_id") or "").strip()
        price = (row.get("list_price") or "").strip()
        title = _listing_title(row)
        url = _ebay_item_url(iid)
        bit = f"• {title}"
        if price:
            bit += f" — ${price}" if not price.startswith("$") else f" — {price}"
        if url:
            bit += f"\n  {url}"
        lines.append(bit)
    lines.append("Happy to answer questions on those if helpful.")
    return "\n".join(lines)


def try_auto_answer(
    question_body: str,
    row: dict[str, str] | None,
    *,
    root: Path | None = None,
    thread: list[dict[str, Any]] | None = None,
) -> str | None:
    """
    Return a reply body if catalog/FAQ can answer; else None → escalate.
    Never invent tracking/ETA/charger inclusion. No LLM — deterministic only.
    Uses thread text (prior ASQ turns) so mid-thread asks still match.
    """
    latest = (question_body or "").strip()
    text = _thread_text(thread, latest).strip() or latest
    if not text:
        return None
    low = text.lower()

    # Logistics: only answer tracking if we already have a number on the unit.
    if _LOGISTICS_PATTERNS.search(text) or "tracking" in low:
        track = ((row or {}).get("tracking_number") or "").strip()
        carrier = ((row or {}).get("ship_carrier") or "").strip()
        if track:
            bits = [f"Tracking number: {track}"]
            if carrier:
                bits.append(f"Carrier: {carrier}")
            return apply_seller_style(
                "Thanks for reaching out — here is the shipping info we have on file:\n"
                + "\n".join(bits)
                + "\n\nIf anything looks off, reply here and I'll dig in."
            )
        return None  # escalate — do not invent ETA/carrier

    if _CHARGER_PATTERNS.search(text):
        notes = ((row or {}).get("notes") or "").strip()
        if notes and re.search(r"charger|adapter|psu|power", notes, re.I):
            return apply_seller_style(
                "Thanks for asking — from our notes on this unit:\n"
                f"{notes[:500]}\n\n"
                "Please also check the listing description for what's included."
            )
        return None

    if _RETURN_PATTERNS.search(text):
        return apply_seller_style(
            "Thanks for your message. Our return terms are the ones shown on the "
            "eBay listing (Return policy section). If something arrived not as "
            "described, reply here with details/photos and we'll help."
        )

    # Alt / brand hunt — point at real live catalog listings only.
    asked_brand = _extract_asked_brand(text)
    row_brand = ((row or {}).get("brand") or "").strip().lower()
    row_status = ((row or {}).get("status") or "").strip().lower()
    want_alts = False
    if root is not None:
        if asked_brand and asked_brand not in row_brand and row_brand not in asked_brand:
            want_alts = True
        if _BRAND_HUNT_PATTERNS.search(text) and (
            asked_brand or row_status in {"sold", "hold"} or not row
        ):
            want_alts = True
        if row_status == "sold" and (
            asked_brand or re.search(r"\b(still\s+available|another|similar|other)\b", text, re.I)
        ):
            want_alts = True
    if want_alts and root is not None:
        exclude = (row or {}).get("ebay_item_id") or ""
        alts = find_similar_live_listings(
            root,
            reference=row,
            question_text=text,
            exclude_item_id=exclude,
            limit=2,
        )
        # If they asked for a brand we do have listed, prefer that brand's units
        if asked_brand:
            branded = [
                a
                for a in _listed_catalog_rows(root)
                if asked_brand in (a.get("brand") or "").lower()
                and (a.get("ebay_item_id") or "").strip() != exclude.strip()
            ]
            # Prefer same item_type when possible
            ref_type = ((row or {}).get("item_type") or "").strip().lower()
            if ref_type:
                same = [
                    a
                    for a in branded
                    if (a.get("item_type") or "").strip().lower() == ref_type
                ]
                if same:
                    branded = same
            if branded:
                alts = branded[:2]
        alt_text = _format_alt_suggestions(alts, asked_brand=asked_brand)
        if alt_text:
            return apply_seller_style(alt_text)
        if asked_brand:
            # Honest miss — do not fall through into specs for a different brand.
            return apply_seller_style(
                f"Thanks for asking — we don't currently have a live "
                f"{asked_brand.title()} listing in stock. If you share the specs "
                f"you need (RAM/CPU/storage), we can check what we do have or "
                f"watch for a match."
            )

    if row is None:
        return None

    # Spec FAQ: prefer the latest message so older thread brand-hunts don't
    # falsely trigger RAM/CPU answers on an unrelated ping.
    spec_text = latest or text
    matched: list[str] = []
    for pat, keys, label in _SPEC_PATTERNS:
        if pat.search(spec_text):
            block = _fmt_fields(row, keys)
            if block:
                matched.append(f"{label} — {block}")

    if matched:
        uid = (row.get("unit_id") or "").strip()
        head = "Thanks for the question — here's what we have on this unit"
        if uid:
            head += f" ({uid})"
        head += ":\n"
        return apply_seller_style(
            head
            + "\n".join(f"• {m}" for m in matched)
            + "\n\nHappy to clarify further if needed."
        )

    if re.search(r"\b(specs?|specifications|details|config)\b", text, re.I):
        block = _fmt_fields(
            row,
            [
                "brand",
                "model_name",
                "cpu",
                "ram_gb",
                "storage_gb",
                "storage_type",
                "display_size_in",
                "battery_health",
                "condition",
                "os",
            ],
        )
        if block:
            return apply_seller_style(
                "Thanks — key specs from our catalog:\n"
                + "\n".join(f"• {p}" for p in block.split("; "))
                + "\n\nMore detail is also in the listing photos/description."
            )

    return None


def _notify_orders_cs(msg: dict[str, Any], reason: str) -> None:
    """One line in #orders-cs when a buyer question needs a human (best effort; the alert file and email still go out)."""
    try:
        from . import ops_alerts

        title = str(msg.get("item_title") or "").strip()[:60]
        ops_alerts.channel_post(
            "orders-cs",
            f"Buyer question needs you: {msg.get('sender_id') or 'buyer'} on item {msg.get('item_id') or '?'}"
            + (f" ({title})" if title else "")
            + f" - {reason}. Reply in the buyers/alerts file.",
        )
    except Exception:  # noqa: BLE001
        pass


def write_question_alert(
    root: Path,
    *,
    msg: dict[str, Any],
    row: dict[str, str] | None,
    reason: str,
    thread: list[dict[str, Any]] | None = None,
) -> Path:
    """Human-visible alert under buyers/alerts/ (readable filename)."""
    mid = (msg.get("message_id") or "unknown").strip()
    buyer = (msg.get("sender_id") or "").strip()
    item_id = (msg.get("item_id") or "").strip()
    title = (msg.get("item_title") or "").strip()
    fname = human_alert_filename(
        buyer=buyer,
        item_id=item_id,
        item_title=title,
        reason=reason,
        message_id=mid,
    )
    # Remove any prior open files for this mid (legacy mid.txt or old human name).
    for old in find_alert_files_for_mid(root, mid):
        try:
            if old.parent.resolve() == alerts_dir(root).resolve() and old.name != fname:
                old.unlink(missing_ok=True)
            desk = desktop_alerts_dir()
            if old.parent.resolve() == desk.resolve() and old.name != fname:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    path = alerts_dir(root) / fname
    unit_id = (row or {}).get("unit_id") or ""
    transcript = format_thread_transcript(thread or [])
    fill = (
        "<<< TYPE YOUR REPLY OR INSTRUCTIONS ABOVE THIS LINE >>>\n"
        "[admin response/instructions here]"
    )
    lines = [
        _ALERT_HEADER,
        "",
        fill,
        "",
        _ALERT_SEP,
        f"at={datetime.now().isoformat(timespec='seconds')}",
        f"reason={reason}",
        f"message_id={mid}",
        f"item_id={item_id}",
        f"item_title={title}",
        f"unit_id={unit_id}",
        f"buyer={buyer}",
        f"created={msg.get('created') or ''}",
        f"question_type={msg.get('question_type') or ''}",
        f"subject={msg.get('subject') or ''}",
        "",
        "QUESTION (latest):",
        (msg.get("body") or "").strip() or "(empty)",
        "",
    ]
    if transcript:
        lines.extend(["THREAD (recent ASQ history):", transcript, ""])
    reminder = style_reminder_for_human()
    if reminder:
        lines.extend(["SELLER STYLE (for your reply):", reminder, ""])
    lines.extend(
        [
            "HOW TO REPLY (no eBay needed):",
            "  1) Type your intent/reply ABOVE the ===== line (replace the placeholder).",
            "  2) Save the file. ship_orders watch polishes to seller voice and sends ASQ.",
            "  3) On success the alert moves to buyers/alerts/done/.",
            "",
            "Or: py -3.11 tools\\ship_orders.py admin-alert-replies --dry-run",
            "",
            "Alerts folder:",
            f"  {alerts_dir(root)}",
            "",
        ]
    )
    path.write_text("\n".join(lines), encoding="utf-8")

    # Sticky index of open alerts (human filename)
    index = alerts_dir(root) / "OPEN_ALERTS.txt"
    existing = index.read_text(encoding="utf-8") if index.is_file() else ""
    # Drop stale lines for this mid
    kept = [ln for ln in existing.splitlines() if mid not in ln]
    stamp = (
        f"{datetime.now().isoformat(timespec='seconds')}  {fname}  "
        f"buyer={buyer}  item={item_id}  reason={reason}"
    )
    kept.append(stamp)
    index.write_text("\n".join(kept) + "\n", encoding="utf-8")

    if _env_bool("EBAY_ADMIN_DESKTOP_ALERT", True):
        desktop = desktop_alerts_dir()
        try:
            desktop.mkdir(parents=True, exist_ok=True)
            # Clear legacy desktop mid-only copy
            legacy_desk = desktop / f"{_slug(mid, 80)}.txt"
            if legacy_desk.is_file() and legacy_desk.name != fname:
                legacy_desk.unlink(missing_ok=True)
            (desktop / fname).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            (desktop / "OPEN_ALERTS.txt").write_text(
                index.read_text(encoding="utf-8"), encoding="utf-8"
            )
        except OSError:
            pass

    if unit_id:
        from ms_paths import find_unit_folder

        folder = find_unit_folder(root, unit_id)
        if folder is not None:
            (folder / "BUYER_QUESTION.txt").write_text(
                path.read_text(encoding="utf-8"), encoding="utf-8"
            )
    return path


def send_admin_email(*, subject: str, body: str) -> dict[str, Any]:
    """Notify admin via Gmail SMTP using existing EMAIL_USER / EMAIL_PASSWORD."""
    to_addr = admin_email()
    from_addr = _env("EMAIL_USER")
    password = _env("EMAIL_PASSWORD")
    if not to_addr:
        return {"ok": False, "skipped": "no_admin_email"}
    if not from_addr or not password:
        return {
            "ok": False,
            "skipped": "email_not_configured",
            "hint": "Set EMAIL_USER + EMAIL_PASSWORD (Gmail app password) in tools/.env",
        }
    if not _env_bool("EBAY_BUYER_QUESTIONS_EMAIL", True):
        return {"ok": True, "skipped": "EBAY_BUYER_QUESTIONS_EMAIL disabled"}

    host = _env("EMAIL_SMTP_HOST", "smtp.gmail.com")
    port = _env_int("EMAIL_SMTP_PORT", 587)
    msg = EmailMessage()
    msg["Subject"] = subject[:200]
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg.set_content(body)

    try:
        with smtplib.SMTP(host, port, timeout=45) as smtp:
            smtp.ehlo()
            smtp.starttls()
            smtp.ehlo()
            smtp.login(from_addr, password)
            smtp.send_message(msg)
        return {"ok": True, "to": to_addr, "from": from_addr}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "to": to_addr}


def _lookback_start_iso() -> str:
    days = max(1, _env_int("EBAY_BUYER_QUESTIONS_LOOKBACK_DAYS", 14))
    start = datetime.now(timezone.utc) - timedelta(days=days)
    return start.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _load_thread(
    *,
    token: str,
    msg: dict[str, Any],
    mail_type: str,
) -> list[dict[str, Any]]:
    """Fetch Answered+Unanswered ASQ for item+buyer (Trading GetMemberMessages)."""
    item_id = (msg.get("item_id") or "").strip()
    buyer = (msg.get("sender_id") or "").strip()
    if not item_id:
        # Fallback: single turn from the unanswered poll hit.
        body = (msg.get("body") or "").strip()
        return (
            [
                {
                    **msg,
                    "role": "buyer",
                    "turn_body": body,
                }
            ]
            if body
            else []
        )
    try:
        turns = get_conversation_for_item_buyer(
            token=token,
            item_id=item_id,
            buyer_id=buyer,
            start_creation_time=_lookback_start_iso(),
            end_creation_time=_now_iso(),
            mail_message_type=mail_type,
            entries_per_page=_env_int("EBAY_BUYER_QUESTIONS_PAGE_SIZE", 50),
        )
    except Exception:
        turns = []
    # Ensure the current unanswered body is present even if filter missed it.
    mid = (msg.get("message_id") or "").strip()
    if mid and not any(
        (t.get("message_id") or "") == mid and (t.get("role") or "") == "buyer" for t in turns
    ):
        turns.append({**msg, "role": "buyer", "turn_body": (msg.get("body") or "").strip()})
        turns.sort(
            key=lambda t: (t.get("created") or "", t.get("role") or "", t.get("message_id") or "")
        )
    return turns


def parse_alert_file(path: Path) -> dict[str, Any]:
    """
    Parse escalated alert: admin block between header and =====, plus metadata.
    Supports legacy files where ===== immediately follows the header (empty block).
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {"ok": False, "error": str(exc), "path": str(path)}
    lines = text.splitlines()
    header_i = next(
        (i for i, ln in enumerate(lines) if ln.strip().startswith("BUYER QUESTION")),
        None,
    )
    if header_i is None:
        return {"ok": False, "error": "missing_header", "path": str(path)}
    sep_i = next(
        (
            i
            for i, ln in enumerate(lines)
            if i > header_i and ln.strip().startswith("====")
        ),
        None,
    )
    if sep_i is None:
        return {"ok": False, "error": "missing_separator", "path": str(path)}
    raw_block = "\n".join(lines[header_i + 1 : sep_i])
    meta: dict[str, str] = {}
    for ln in lines[sep_i + 1 :]:
        if "=" in ln and not ln.startswith(" ") and ln.split("=", 1)[0].isidentifier():
            k, v = ln.split("=", 1)
            meta[k.strip()] = v.strip()
        # stop at freeform sections
        if ln.startswith("QUESTION") or ln.startswith("THREAD") or ln.startswith("SELLER"):
            break
    # QUESTION body (best-effort)
    q_lines: list[str] = []
    capture = False
    for ln in lines[sep_i + 1 :]:
        if ln.startswith("QUESTION"):
            capture = True
            continue
        if capture:
            if ln.startswith("THREAD") or ln.startswith("SELLER") or ln.startswith("HOW TO"):
                break
            q_lines.append(ln)
    admin_intent = _clean_admin_block(raw_block)
    return {
        "ok": True,
        "path": str(path),
        "admin_raw": raw_block,
        "admin_intent": admin_intent,
        "has_admin_intent": bool(admin_intent),
        "meta": meta,
        "message_id": meta.get("message_id") or "",
        "item_id": meta.get("item_id") or "",
        "buyer": meta.get("buyer") or "",
        "item_title": meta.get("item_title") or "",
        "reason": meta.get("reason") or "",
        "unit_id": meta.get("unit_id") or "",
        "question": "\n".join(q_lines).strip(),
        "mtime": path.stat().st_mtime if path.is_file() else 0.0,
    }


def _clean_admin_block(raw: str) -> str:
    lines_out: list[str] = []
    for ln in (raw or "").splitlines():
        tip = ln.strip()
        if tip.lower() in _ALERT_PLACEHOLDER_LINES:
            continue
        if tip.startswith("<<<") and tip.endswith(">>>"):
            continue
        lines_out.append(ln.rstrip())
    text = "\n".join(lines_out).strip()
    return text


def polish_admin_intent(intent: str) -> tuple[str | None, str | None]:
    """
    Deterministic polish to seller voice (no LLM).
    Returns (body, None) or (None, escalate_reason).
    """
    text = (intent or "").strip()
    if not text:
        return None, "empty_admin_block"
    low = text.lower()
    # Instruction-only without a sendable answer
    if re.search(
        r"\b(figure\s+it\s+out|you\s+decide|idk|i\s+don'?t\s+know|make\s+something\s+up)\b",
        low,
    ):
        return None, "ambiguous_admin_intent"
    # Unsafe invent signals without concrete facts in the intent
    invent_ask = re.search(
        r"\b(invent|make\s+up|pretend|fake)\b.{0,40}\b(tracking|eta|charger|ship\s*date)\b",
        low,
    )
    if invent_ask:
        return None, "unsafe_invent_request"
    # Soften instruction prefixes: "tell them …" / "say …" / "reply:"
    text = re.sub(
        r"(?is)^\s*(please\s+)?(tell\s+them|say|reply|respond|write)\s*[:\-]\s*",
        "",
        text,
    ).strip()
    text = re.sub(r"(?is)^\s*(please\s+)?(tell\s+them|say)\s+", "", text).strip()
    if len(text) < 2:
        return None, "admin_intent_too_short"
    if len(text) > 2000:
        text = text[:2000].rstrip()
    # Light voice: drop stiff openers; apply shared style map
    polished = apply_seller_style(text)
    # Prefer first-person contractions already handled in apply_seller_style map
    if not polished.endswith((".", "!", "?")):
        # Keep short fragments OK ("Yes", "Yah I can do that")
        if len(polished.split()) > 4:
            polished += "."
    return polished, None


def _inject_admin_fill_zone(raw: str) -> str:
    """Ensure header → fill zone → ===== exists (legacy alerts had header then =====)."""
    lines = raw.splitlines()
    header_i = next(
        (i for i, ln in enumerate(lines) if ln.strip().startswith("BUYER QUESTION")),
        None,
    )
    if header_i is None:
        return raw
    sep_i = next(
        (i for i, ln in enumerate(lines) if i > header_i and ln.strip().startswith("====")),
        None,
    )
    if sep_i is None:
        return raw
    between = [ln for ln in lines[header_i + 1 : sep_i] if ln.strip()]
    if between:
        return raw  # already has a fill zone (placeholder or real)
    fill = [
        "",
        "<<< TYPE YOUR REPLY OR INSTRUCTIONS ABOVE THIS LINE >>>",
        "[admin response/instructions here]",
        "",
    ]
    new_lines = lines[: header_i + 1] + fill + lines[sep_i:]
    # Append how-to if missing
    blob = "\n".join(new_lines)
    if "HOW TO REPLY" not in blob:
        blob += (
            "\nHOW TO REPLY (no eBay needed):\n"
            "  1) Type your intent/reply ABOVE the ===== line (replace the placeholder).\n"
            "  2) Save the file. ship_orders watch polishes to seller voice and sends ASQ.\n"
            "  3) On success the alert moves to buyers/alerts/done/.\n"
        )
    return blob


def migrate_open_alert_filenames(root: Path) -> list[dict[str, str]]:
    """Rename legacy `{mid}.txt` open alerts to human-readable names; inject fill zone."""
    moved: list[dict[str, str]] = []
    for folder in (alerts_dir(root), desktop_alerts_dir()):
        if not folder.is_dir():
            continue
        for path in list(folder.glob("*.txt")):
            if path.name.upper() == "OPEN_ALERTS.TXT":
                continue
            try:
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                moved.append({"from": str(path), "error": str(exc)})
                continue
            if "BUYER QUESTION" not in raw[:200]:
                continue
            injected = _inject_admin_fill_zone(raw)
            parsed = parse_alert_file(path) if injected == raw else None
            # Re-parse after possible inject write
            if injected != raw:
                try:
                    path.write_text(injected, encoding="utf-8")
                    moved.append({"from": str(path), "action": "inject_fill_zone"})
                except OSError as exc:
                    moved.append({"from": str(path), "error": str(exc)})
                    continue
            parsed = parse_alert_file(path)
            if not parsed.get("ok"):
                continue
            mid = (parsed.get("message_id") or "").strip()
            if not mid:
                continue
            legacy = f"{_slug(mid, 80)}.txt"
            target_name = human_alert_filename(
                buyer=str(parsed.get("buyer") or ""),
                item_id=str(parsed.get("item_id") or ""),
                item_title=str(parsed.get("item_title") or ""),
                reason=str(parsed.get("reason") or "ask"),
                message_id=mid,
            )
            if path.name == target_name:
                continue
            # Only auto-rename bare mid.txt (or files without our __ separators)
            if path.name != legacy and "__" in path.name:
                continue
            dest = path.with_name(target_name)
            try:
                if dest.exists():
                    if path.name == legacy:
                        path.unlink(missing_ok=True)
                        moved.append(
                            {"from": str(path), "to": str(dest), "action": "dedupe"}
                        )
                    continue
                path.rename(dest)
                moved.append({"from": str(path), "to": str(dest), "action": "rename"})
            except OSError as exc:
                moved.append({"from": str(path), "error": str(exc)})
    _rewrite_open_alerts_index(root)
    return moved


def _rewrite_open_alerts_index(root: Path) -> None:
    rows: list[str] = []
    for path in sorted(alerts_dir(root).glob("*.txt")):
        if path.name.upper() == "OPEN_ALERTS.TXT":
            continue
        parsed = parse_alert_file(path)
        if not parsed.get("ok"):
            continue
        rows.append(
            f"{datetime.now().isoformat(timespec='seconds')}  {path.name}  "
            f"buyer={parsed.get('buyer') or ''}  item={parsed.get('item_id') or ''}  "
            f"reason={parsed.get('reason') or ''}"
        )
    index = alerts_dir(root) / "OPEN_ALERTS.txt"
    index.write_text("\n".join(rows) + ("\n" if rows else ""), encoding="utf-8")
    if _env_bool("EBAY_ADMIN_DESKTOP_ALERT", True):
        desk = desktop_alerts_dir()
        try:
            desk.mkdir(parents=True, exist_ok=True)
            (desk / "OPEN_ALERTS.txt").write_text(index.read_text(encoding="utf-8"), encoding="utf-8")
        except OSError:
            pass


def _archive_alert_files(
    root: Path, *, message_id: str, sent_body: str, source_paths: list[Path]
) -> list[str]:
    done = alerts_done_dir(root)
    archived: list[str] = []
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    mid = (message_id or "unknown").strip()
    for path in source_paths:
        if not path.is_file():
            continue
        try:
            body = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        header = (
            f"SENT ASQ REPLY at={datetime.now().isoformat(timespec='seconds')}\n"
            f"message_id={mid}\n"
            f"--- SENT BODY ---\n{sent_body}\n--- END SENT ---\n\n"
        )
        dest = done / f"{stamp}__{path.name}"
        try:
            dest.write_text(header + body, encoding="utf-8")
            path.unlink(missing_ok=True)
            archived.append(str(dest))
        except OSError:
            continue
    # Also clear desktop twins for this mid
    for path in find_alert_files_for_mid(root, mid):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    _rewrite_open_alerts_index(root)
    return archived


def process_admin_alert_replies(root: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """
    Watch escalated alert files for admin fill-in above =====; polish + ASQ reply.
    Does not change Sold/qty — message reply only.
    """
    if not _env_bool("EBAY_ADMIN_ALERT_REPLY_ENABLED", True):
        return {"ok": True, "skipped": "EBAY_ADMIN_ALERT_REPLY_ENABLED disabled"}

    migrated = migrate_open_alert_filenames(root)
    # Collect candidate open alerts (primary + desktop); prefer newest mtime per mid
    by_mid: dict[str, dict[str, Any]] = {}
    for folder in _alert_search_dirs(root):
        if not folder.is_dir():
            continue
        for path in folder.glob("*.txt"):
            if path.name.upper() == "OPEN_ALERTS.TXT":
                continue
            if path.parent.name.lower() == "done":
                continue
            parsed = parse_alert_file(path)
            if not parsed.get("ok"):
                continue
            mid = (parsed.get("message_id") or "").strip()
            if not mid:
                # try filename …__mid.txt
                stem = path.stem
                if "__" in stem:
                    mid = stem.split("__")[-1]
                    parsed["message_id"] = mid
            if not mid:
                continue
            prev = by_mid.get(mid)
            if prev is None or float(parsed.get("mtime") or 0) >= float(prev.get("mtime") or 0):
                by_mid[mid] = parsed

    state = load_state(root)
    handled: dict[str, Any] = state.setdefault("handled", {})
    sent_map: dict[str, Any] = state.setdefault("admin_alert_replies", {})
    token = None
    sent: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    needs_clarify: list[dict[str, Any]] = []

    for mid, parsed in by_mid.items():
        if not parsed.get("has_admin_intent"):
            skipped.append({"message_id": mid, "skipped": "no_admin_intent_yet"})
            continue
        intent = str(parsed.get("admin_intent") or "")
        intent_hash = hashlib.sha256(intent.encode("utf-8")).hexdigest()[:32]
        if mid in sent_map and (sent_map[mid] or {}).get("intent_hash") == intent_hash:
            skipped.append({"message_id": mid, "skipped": "already_sent_same_intent"})
            continue
        # Already ASQ-replied — archive leftover open alerts, don't double-send.
        prev_act = ((handled.get(mid) or {}).get("action") or "").lower()
        if prev_act == "replied":
            if not dry_run:
                paths = find_alert_files_for_mid(root, mid)
                _archive_alert_files(
                    root,
                    message_id=mid,
                    sent_body="(already replied — archived open alert)",
                    source_paths=paths,
                )
            skipped.append({"message_id": mid, "skipped": "already_replied_handled"})
            continue
        body, bad = polish_admin_intent(intent)
        if bad or not body:
            needs_clarify.append(
                {
                    "message_id": mid,
                    "reason": bad or "polish_failed",
                    "path": parsed.get("path"),
                }
            )
            continue
        buyer = (parsed.get("buyer") or "").strip()
        item_id = (parsed.get("item_id") or "").strip()
        if not buyer:
            errors.append({"message_id": mid, "error": "missing_buyer_in_alert"})
            continue
        record: dict[str, Any] = {
            "message_id": mid,
            "buyer": buyer,
            "item_id": item_id,
            "path": parsed.get("path"),
            "preview": body[:160],
            "dry_run": dry_run,
        }
        if dry_run:
            sent.append(record)
            continue
        try:
            if token is None:
                token = get_user_access_token()
            result = reply_to_member_message(
                parent_message_id=mid,
                recipient_id=buyer,
                body=body,
                token=token,
                item_id=item_id,
            )
            record["result"] = result
            if not result.get("ok"):
                errors.append(
                    {"message_id": mid, "error": result.get("error") or "reply_failed"}
                )
                continue
            handled[mid] = {
                "action": "replied",
                "at": datetime.now().isoformat(timespec="seconds"),
                "item_id": item_id,
                "buyer": buyer,
                "via": "admin_alert_file",
            }
            sent_map[mid] = {
                "at": datetime.now().isoformat(timespec="seconds"),
                "intent_hash": intent_hash,
                "preview": body[:160],
            }
            save_state(root, state)
            paths = find_alert_files_for_mid(root, mid)
            # include the parsed path even if renamed mid-flight
            p0 = Path(str(parsed.get("path") or ""))
            if p0.is_file() and p0 not in paths:
                paths.append(p0)
            archived = _archive_alert_files(
                root, message_id=mid, sent_body=body, source_paths=paths
            )
            record["archived"] = archived
            sent.append(record)
        except Exception as exc:  # noqa: BLE001
            errors.append({"message_id": mid, "error": str(exc)})

    if not dry_run:
        save_state(root, state)

    return {
        "ok": not errors,
        "sent": sent,
        "skipped": skipped,
        "errors": errors,
        "needs_clarify": needs_clarify,
        "migrated": migrated,
        "dry_run": dry_run,
        "alerts_dir": str(alerts_dir(root)),
        "done_dir": str(alerts_done_dir(root)),
    }


def clear_handled_message(root: Path, message_id: str) -> dict[str, Any]:
    """Remove one message from handled + alert files so the next poll can retry."""
    mid = (message_id or "").strip()
    if not mid:
        return {"ok": False, "error": "missing_message_id"}
    state = load_state(root)
    handled = state.setdefault("handled", {})
    removed = handled.pop(mid, None)
    twin = mid.lstrip("0") or mid
    if twin != mid:
        removed = handled.pop(twin, None) or removed
    state.get("admin_alert_replies", {}).pop(mid, None)
    save_state(root, state)
    deleted: list[str] = []
    for path in find_alert_files_for_mid(root, mid):
        try:
            path.unlink()
            deleted.append(str(path))
        except OSError:
            pass
    for index in (
        alerts_dir(root) / "OPEN_ALERTS.txt",
        desktop_alerts_dir() / "OPEN_ALERTS.txt",
    ):
        if not index.is_file():
            continue
        try:
            lines = [ln for ln in index.read_text(encoding="utf-8").splitlines() if mid not in ln]
            index.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        except OSError:
            pass
    return {
        "ok": True,
        "message_id": mid,
        "removed_handled": removed,
        "deleted_alerts": deleted,
    }


def process_buyer_questions(
    root: Path,
    *,
    dry_run: bool = False,
    retry_message_ids: list[str] | None = None,
) -> dict[str, Any]:
    if not _env_bool("EBAY_BUYER_QUESTIONS_ENABLED", True):
        return {"ok": True, "skipped": "EBAY_BUYER_QUESTIONS_ENABLED disabled"}
    if not _env_bool("EBAY_BUYER_QUESTIONS_POLL", True):
        return {"ok": True, "skipped": "EBAY_BUYER_QUESTIONS_POLL disabled"}

    retry_clears: list[dict[str, Any]] = []
    for mid in retry_message_ids or []:
        retry_clears.append(clear_handled_message(root, mid))

    token = get_user_access_token()
    state = load_state(root)
    handled: dict[str, Any] = state.setdefault("handled", {})
    mail_type = _env("EBAY_BUYER_QUESTIONS_MAIL_TYPE", "AskSellerQuestion")

    try:
        messages = get_member_messages(
            token=token,
            mail_message_type=mail_type,
            message_status="Unanswered",
            start_creation_time=_lookback_start_iso(),
            end_creation_time=_now_iso(),
            entries_per_page=_env_int("EBAY_BUYER_QUESTIONS_PAGE_SIZE", 50),
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "replied": [], "escalated": []}

    auto_reply = _env_bool("EBAY_BUYER_QUESTIONS_AUTO_REPLY", True)
    replied: list[dict[str, Any]] = []
    escalated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for msg in messages:
        mid = (msg.get("message_id") or "").strip()
        if not mid:
            continue
        if _already_handled(handled, mid, root):
            skipped.append({"message_id": mid, "skipped": "already_handled"})
            continue

        row = row_for_item(root, msg.get("item_id") or "")
        full_thread = _load_thread(token=token, msg=msg, mail_type=mail_type)
        window = recent_thread(full_thread)
        latest = (msg.get("body") or "").strip()
        thread_used = window
        expanded = False
        haggle_meta: dict[str, Any] | None = None

        answer = None
        escalate_reason: str | None = None
        if auto_reply:
            haggle_meta = try_asq_price_haggle(
                root,
                latest=latest,
                msg=msg,
                row=row,
                token=token,
                state=state,
            )
            if haggle_meta is not None:
                if haggle_meta.get("escalate"):
                    escalate_reason = str(
                        haggle_meta.get("reason") or "price_ask_escalate"
                    )
                else:
                    answer = (haggle_meta.get("reply") or "").strip() or None

        if auto_reply and answer is None and escalate_reason is None:
            answer = try_auto_answer(latest, row, root=root, thread=window)
            if answer is None and needs_full_thread(
                latest=latest,
                recent=window,
                full=full_thread,
                faq_miss_on_recent=True,
            ):
                expanded = True
                thread_used = full_thread
                answer = try_auto_answer(latest, row, root=root, thread=full_thread)

        record: dict[str, Any] = {
            "message_id": mid,
            "item_id": msg.get("item_id"),
            "unit_id": (row or {}).get("unit_id") if row else "",
            "buyer": msg.get("sender_id"),
            "dry_run": dry_run,
            "thread_turns": len(thread_used),
            "thread_expanded": expanded,
        }
        if haggle_meta and not haggle_meta.get("escalate"):
            record["haggle_action"] = haggle_meta.get("action")
            record["offer_price"] = haggle_meta.get("offer_price")
            record["list_price"] = haggle_meta.get("list_price")
            record["price_source"] = haggle_meta.get("price_source")

        if answer and (msg.get("sender_id") or "").strip():
            record["action"] = "reply"
            record["answer_preview"] = answer[:160]
            if dry_run:
                replied.append(record)
                continue
            try:
                result = reply_to_member_message(
                    parent_message_id=mid,
                    recipient_id=(msg.get("sender_id") or "").strip(),
                    body=answer,
                    token=token,
                    item_id=(msg.get("item_id") or "").strip(),
                )
                record["result"] = result
                if result.get("ok"):
                    handled[mid] = {
                        "action": "replied",
                        "at": datetime.now().isoformat(timespec="seconds"),
                        "item_id": msg.get("item_id"),
                        "haggle_action": (haggle_meta or {}).get("action"),
                        "offer_price": (haggle_meta or {}).get("offer_price"),
                    }
                    # ASQ Accept/Counter/Decline are text-only — never mark Sold here.
                    # Sale + qty changes only via orders / fulfillment_sync after checkout.
                    if (
                        haggle_meta
                        and not haggle_meta.get("escalate")
                        and not haggle_meta.get("skip_haggle_state")
                        and haggle_meta.get("action")
                    ):
                        _record_asq_haggle(
                            state,
                            item_id=(msg.get("item_id") or "").strip(),
                            buyer=(msg.get("sender_id") or "").strip(),
                            action=str(haggle_meta.get("action")),
                            rounds_done=int(haggle_meta.get("rounds_done") or 0),
                            offer_price=float(haggle_meta.get("offer_price") or 0),
                            counter=haggle_meta.get("counter_price"),
                            list_price=float(haggle_meta.get("list_price") or 0),
                        )
                    save_state(root, state)
                    replied.append(record)
                else:
                    errors.append(
                        {"message_id": mid, "error": result.get("error") or "reply_failed"}
                    )
                    answer = None
            except Exception as exc:  # noqa: BLE001
                errors.append({"message_id": mid, "error": str(exc)})
                answer = None

        if answer:
            continue

        # Escalate — mark handled BEFORE alert/email so retries cannot double-notify.
        if escalate_reason:
            reason = escalate_reason
        elif auto_reply:
            reason = "no_catalog_faq_match"
        else:
            reason = "auto_reply_disabled"
        record["action"] = "escalate"
        record["reason"] = reason
        if dry_run:
            escalated.append(record)
            continue

        handled[mid] = {
            "action": "escalated",
            "at": datetime.now().isoformat(timespec="seconds"),
            "item_id": msg.get("item_id"),
            "buyer": msg.get("sender_id"),
            "email_ok": False,
        }
        save_state(root, state)

        alert_path = write_question_alert(
            root, msg=msg, row=row, reason=reason, thread=thread_used
        )
        record["alert_path"] = str(alert_path)
        _notify_orders_cs(msg, reason)
        transcript = format_thread_transcript(
            thread_used, limit=len(thread_used) if expanded else thread_window_size()
        )

        email_body = (
            f"Unanswered eBay buyer question needs you.\n\n"
            f"Buyer: {msg.get('sender_id')}\n"
            f"Item: {msg.get('item_id')} — {msg.get('item_title')}\n"
            f"Unit: {(row or {}).get('unit_id') if row else ''}\n"
            f"Message ID: {mid}\n"
            f"Alert file: {alert_path}\n"
            f"Thread context: {'full' if expanded else f'recent/{thread_window_size()}'}"
            f" ({len(thread_used)} turns)\n\n"
            f"QUESTION (latest):\n{latest}\n\n"
        )
        if transcript:
            email_body += f"THREAD:\n{transcript}\n\n"
        email_body += (
            f"Desktop copy (if enabled): "
            f"{Path.home() / 'Desktop' / 'SMart_buyer_question_alerts'}\n"
            f"Folder: {alerts_dir(root)}\n"
        )
        mail = send_admin_email(
            subject=f"[S-Mart] Buyer question needs reply — {msg.get('item_id')}",
            body=email_body,
        )
        record["email"] = mail
        handled[mid] = {
            "action": "escalated",
            "at": datetime.now().isoformat(timespec="seconds"),
            "item_id": msg.get("item_id"),
            "buyer": msg.get("sender_id"),
            "alert_path": str(alert_path),
            "email_ok": bool(mail.get("ok")),
        }
        save_state(root, state)
        escalated.append(record)

    if not dry_run:
        save_state(root, state)

    out: dict[str, Any] = {
        "ok": True,
        "seen": len(messages),
        "replied": replied,
        "escalated": escalated,
        "skipped": skipped,
        "errors": errors,
        "admin_email": admin_email() or "",
        "alerts_dir": str(alerts_dir(root)),
        "dry_run": dry_run,
        "thread_window": thread_window_size(),
    }
    if retry_clears:
        out["retry_clears"] = retry_clears
    return out
