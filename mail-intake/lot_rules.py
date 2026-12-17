"""S-Mart email intake block + unit planning.

Prefs (2026-12-04) + legacy delimiter rules:
- Delimiter default: ~~~~~
- Word "lot" in a photo block → one lot unit; list ~96.96951% of stated lot value
  (haggle room). All images in that block attach to the lot.
- Non-lot block with multiple photos → SAME item (one unit, all photos as media).
- Non-lot block with one photo containing multiple components → sell individually
  via VL crop (always-on in prod when a VL key is present).
- Non-lot single photo / VL off / VL finds ≤1 → one unit.
- Complete machines (laptops / whole systems): ALWAYS individual SKUs
  (service tag, condition differ). Never merge into one multi-qty listing.
- Identical components: bump quantity on ONE listing when the same item
  (listing_policy=bump_qty; intake still drafts qty_on_hand=1).
"""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass, field
from html import unescape
from typing import Iterable, List, Optional, Sequence, Tuple

DEFAULT_DELIMITER = "~~~~~"
# ~96.96951% of stated lot value — room for haggling
LOT_HAGGLE_FACTOR = 0.9696951
LOT_WORD = re.compile(r"\blot\b", re.IGNORECASE)

# Whole-system / laptop signals → individual SKUs (never multi-qty).
_MACHINE_WHOLE = re.compile(
    r"(?i)\b("
    r"laptops?|notebooks?|chromebooks?|macbooks?|thinkpads?|"
    r"latitudes?|inspirons?|precision\s+\d|"
    r"desktops?|towers?|workstations?|all[\s-]?in[\s-]?ones?|"
    r"complete\s+systems?|whole\s+systems?|full\s+systems?|"
    r"complete\s+pcs?|whole\s+pcs?"
    r")\b"
)
_MACHINE_ID = re.compile(
    r"(?i)\b("
    r"service\s*tags?|svc\s*tags?|express\s*service\s*codes?|"
    r"asset\s*tags?"
    r")\b"
)
# "laptop battery / charger / ram" is a component, not a whole machine.
_COMPONENT_PART_OF_MACHINE = re.compile(
    r"(?i)\b(?:laptop|notebook|desktop|macbook|thinkpad|chromebook)s?[\s-]+"
    r"(?:batter(?:y|ies)|chargers?|adapters?|rams?|memory|ssds?|hdds?|"
    r"screens?|keyboards?|palmrests?|hinges?|fans?)\b"
)
IMG_SRC_RE = re.compile(
    r"""<img\b[^>]*\bsrc\s*=\s*(?P<q>['"])(?P<src>.*?)(?P=q)""",
    re.IGNORECASE | re.DOTALL,
)
CID_RE = re.compile(r"^cid:(?P<cid>.+)$", re.IGNORECASE)

# $55 / $55.00 / 55.00 USD / asking 55 / price: 55
_PRICE_PATTERNS = [
    re.compile(
        r"(?i)(?:asking|ask|price|priced|value|for|@|usd|us\$)\s*[:=]?\s*\$?\s*"
        r"(?P<amt>\d{1,5}(?:\.\d{1,2})?)"
    ),
    re.compile(r"\$\s*(?P<amt>\d{1,5}(?:\.\d{1,2})?)"),
    re.compile(
        r"(?P<amt>\d{1,5}(?:\.\d{1,2})?)\s*(?:usd|dollars)\b",
        re.IGNORECASE,
    ),
]


@dataclass
class AttachmentMeta:
    id: str
    filename: Optional[str]
    content_type: str
    size_bytes: int
    inline: bool = False
    content_id: Optional[str] = None


@dataclass
class MediaBlob:
    """In-memory media (VL crop) for multipart upload."""

    filename: str
    content_type: str
    data: bytes
    label: str = ""
    source_attachment_id: str = ""
    group_key: str = ""
    component_id: str = ""


@dataclass
class PhotoBlock:
    """One delimiter section (or whole email) with its images."""

    index: int
    text: str
    attachment_ids: List[str] = field(default_factory=list)
    is_lot: bool = False
    stated_lot_value: Optional[float] = None


def classify_sellable(text: str = "", vl_label: str = "") -> Tuple[str, str]:
    """Classify a non-lot sellable as machine vs component.

    Returns ``(item_type, listing_policy)``:
    - machine → ``individual_sku`` (never multi-qty / never merge machines)
    - component → ``bump_qty`` (identical parts share one listing)
    """
    blob = f"{text or ''}\n{vl_label or ''}".strip()
    if not blob:
        return "component", "bump_qty"
    if _COMPONENT_PART_OF_MACHINE.search(blob):
        return "component", "bump_qty"
    if _MACHINE_ID.search(blob) or _MACHINE_WHOLE.search(blob):
        return "machine", "individual_sku"
    return "component", "bump_qty"


@dataclass
class LotPlan:
    """One draft inventory unit to create (lot or individual)."""

    index: int
    label: str
    section_text: str
    attachment_ids: List[str] = field(default_factory=list)
    reason: str = ""
    is_lot: bool = False
    item_type: str = "component"  # "lot" | "component" | "machine"
    listing_policy: str = "bump_qty"  # "lot" | "bump_qty" | "individual_sku"
    list_price: Optional[float] = None
    stated_lot_value: Optional[float] = None
    media_blobs: List[MediaBlob] = field(default_factory=list)
    block_index: int = 0
    vl_label: str = ""
    kind: str = "item"  # "lot" | "item" — for source_item_id / unit_id


@dataclass
class LotParseResult:
    mode: str  # delimiter_blocks | whole_email | empty | …
    delimiter: str
    lots: List[LotPlan]  # draft units (name kept for poller compat)
    unassigned_attachment_ids: List[str]
    notes: List[str]
    blocks: List[PhotoBlock] = field(default_factory=list)


def _strip_html(html: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
    text = re.sub(r"(?is)<br\s*/?>", "\n", text)
    text = re.sub(r"(?is)</p>", "\n", text)
    text = re.sub(r"(?is)<[^>]+>", " ", text)
    text = unescape(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def body_text(plain: Optional[str], html: Optional[str]) -> str:
    if plain and plain.strip():
        return plain.strip()
    if html and html.strip():
        return _strip_html(html)
    return ""


def split_sections(text: str, delimiter: str = DEFAULT_DELIMITER) -> List[str]:
    if delimiter not in text:
        return [text] if text else []
    parts = text.split(delimiter)
    return [p.strip() for p in parts]


def is_image_attachment(att: AttachmentMeta) -> bool:
    ct = (att.content_type or "").lower()
    if ct.startswith("image/"):
        return True
    name = (att.filename or "").lower()
    return name.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".tif", ".tiff"))


def _norm_cid(content_id: Optional[str]) -> Optional[str]:
    if not content_id:
        return None
    cid = content_id.strip()
    if cid.startswith("<") and cid.endswith(">"):
        cid = cid[1:-1]
    return cid.lower()


def extract_stated_price(text: str) -> Optional[float]:
    """Best-effort dollar amount from a photo block / subject."""
    if not text:
        return None
    hits: List[float] = []
    for pat in _PRICE_PATTERNS:
        for m in pat.finditer(text):
            try:
                amt = float(m.group("amt"))
            except (TypeError, ValueError):
                continue
            if 0.5 <= amt <= 50000:
                hits.append(amt)
    if not hits:
        return None
    # Prefer the last explicit mention (often the asking price near the end).
    return hits[-1]


def lot_list_price(stated: Optional[float], factor: float = LOT_HAGGLE_FACTOR) -> Optional[float]:
    """Apply ~96.96951% haggle factor; round to cents."""
    if stated is None:
        return None
    return round(float(stated) * float(factor), 2)


def _map_html_images_to_sections(
    html: str,
    delimiter: str,
    attachments: Sequence[AttachmentMeta],
) -> List[List[str]]:
    """Walk HTML split by delimiter; map <img src=cid:...> to section buckets."""
    sections_html = html.split(delimiter)
    by_cid = {}
    for a in attachments:
        cid = _norm_cid(a.content_id)
        if cid:
            by_cid[cid] = a.id

    buckets: List[List[str]] = []
    for section in sections_html:
        ids: List[str] = []
        for m in IMG_SRC_RE.finditer(section):
            src = m.group("src").strip()
            cm = CID_RE.match(src)
            if not cm:
                continue
            cid = cm.group("cid").strip()
            if cid.startswith("<") and cid.endswith(">"):
                cid = cid[1:-1]
            aid = by_cid.get(cid.lower())
            if aid and aid not in ids:
                ids.append(aid)
        buckets.append(ids)
    return buckets


def plan_blocks(
    *,
    subject: str,
    plain: Optional[str],
    html: Optional[str],
    attachments: Sequence[AttachmentMeta],
    delimiter: str = DEFAULT_DELIMITER,
) -> Tuple[List[PhotoBlock], List[str], List[str], str]:
    """Split email into photo blocks; return (blocks, unassigned_ids, notes, mode)."""
    notes: List[str] = []
    images = [a for a in attachments if is_image_attachment(a)]
    image_ids = [a.id for a in images]
    text = body_text(plain, html)
    combined = f"{subject or ''}\n{text}".strip()

    if not image_ids:
        notes.append("no image attachments")
        return [], [], notes, "empty"

    has_delimiter = delimiter in text or (html is not None and delimiter in html)
    sections = split_sections(text, delimiter) if has_delimiter else [combined]
    if not sections:
        sections = [combined or subject or ""]

    mapped: Optional[List[List[str]]] = None
    if has_delimiter and html and delimiter in html:
        mapped = _map_html_images_to_sections(html, delimiter, images)

    blocks: List[PhotoBlock] = []
    assigned: List[str] = []

    if has_delimiter and mapped and any(mapped):
        # Align text sections with HTML section indices when lengths match.
        for i, sec in enumerate(sections):
            ids = list(mapped[i]) if i < len(mapped) else []
            is_lot = bool(LOT_WORD.search(sec or ""))
            stated = extract_stated_price(sec) if is_lot else None
            if ids:
                assigned.extend(ids)
            blocks.append(
                PhotoBlock(
                    index=i,
                    text=sec or "",
                    attachment_ids=ids,
                    is_lot=is_lot,
                    stated_lot_value=stated,
                )
            )
        # Drop empty non-lot text-only edges with no images
        blocks = [b for b in blocks if b.attachment_ids or b.is_lot or (b.text and b.text.strip())]
        unassigned = [i for i in image_ids if i not in set(assigned)]
        if unassigned and len([b for b in blocks if b.is_lot]) == 1:
            sole = next(b for b in blocks if b.is_lot)
            if not sole.attachment_ids:
                sole.attachment_ids = list(image_ids)
                unassigned = []
                notes.append("assigned all images to sole lot block (no cid hits)")
        elif unassigned:
            notes.append(f"{len(unassigned)} image(s) not mapped to a delimiter block")
        return blocks, unassigned, notes, "delimiter_blocks"

    if has_delimiter:
        # Plain-text delimiter sections — distribute images only when single image-bearing block.
        lot_secs = [(i, s) for i, s in enumerate(sections) if LOT_WORD.search(s or "")]
        if lot_secs and len(lot_secs) == 1 and len([s for s in sections if s.strip()]) <= 3:
            i, sec = lot_secs[0]
            stated = extract_stated_price(f"{subject}\n{sec}")
            blocks = [
                PhotoBlock(
                    index=i,
                    text=sec,
                    attachment_ids=list(image_ids),
                    is_lot=True,
                    stated_lot_value=stated,
                )
            ]
            notes.append("delimiter lot block (plain) — all images → sole lot")
            return blocks, [], notes, "delimiter_blocks"

        # Non-lot delimiter: treat each non-empty section; if only one has content,
        # attach all images there. Multiple content sections without cid → caution.
        content_secs = [(i, s) for i, s in enumerate(sections) if (s or "").strip()]
        if len(content_secs) == 1:
            i, sec = content_secs[0]
            is_lot = bool(LOT_WORD.search(sec))
            blocks = [
                PhotoBlock(
                    index=i,
                    text=sec,
                    attachment_ids=list(image_ids),
                    is_lot=is_lot,
                    stated_lot_value=extract_stated_price(f"{subject}\n{sec}") if is_lot else None,
                )
            ]
            return blocks, [], notes, "delimiter_blocks"

        notes.append(
            "multiple delimiter blocks without html/cid image map — "
            "images left unassigned (do not invent split)"
        )
        for i, sec in content_secs:
            is_lot = bool(LOT_WORD.search(sec))
            blocks.append(
                PhotoBlock(
                    index=i,
                    text=sec,
                    attachment_ids=[],
                    is_lot=is_lot,
                    stated_lot_value=extract_stated_price(sec) if is_lot else None,
                )
            )
        return blocks, list(image_ids), notes, "delimiter_blocks"

    # Whole email = one block
    is_lot = bool(LOT_WORD.search(combined))
    stated = extract_stated_price(combined) if is_lot else None
    if is_lot:
        notes.append("whole email is a lot (keyword in subject/body)")
    else:
        notes.append("whole email non-lot block (multi-photo = same item; VL may split one photo)")
    blocks = [
        PhotoBlock(
            index=0,
            text=combined,
            attachment_ids=list(image_ids),
            is_lot=is_lot,
            stated_lot_value=stated,
        )
    ]
    return blocks, [], notes, "whole_email"


def blocks_to_base_units(blocks: Sequence[PhotoBlock]) -> List[LotPlan]:
    """Map photo blocks → draft units BEFORE VL multi-crop expansion.

    - lot block → one lot unit (all images)
    - non-lot multi-photo → one unit (same item; machines still individual_sku)
    - non-lot single photo → one unit (VL may replace later)
    """
    units: List[LotPlan] = []
    n = 0
    for block in blocks:
        if not block.attachment_ids and not block.is_lot:
            continue
        n += 1
        if block.is_lot:
            price = lot_list_price(block.stated_lot_value)
            reason = "block contains 'lot' → one lot unit"
            if block.stated_lot_value is not None:
                reason += (
                    f" (stated ${block.stated_lot_value:.2f} → "
                    f"list ${price:.2f} @ {LOT_HAGGLE_FACTOR})"
                )
            else:
                reason += " (no stated value found — list_price null)"
            units.append(
                LotPlan(
                    index=n,
                    label=f"lot-{n}",
                    section_text=(block.text or "")[:240],
                    attachment_ids=list(block.attachment_ids),
                    reason=reason,
                    is_lot=True,
                    item_type="lot",
                    listing_policy="lot",
                    list_price=price,
                    stated_lot_value=block.stated_lot_value,
                    block_index=block.index,
                    kind="lot",
                )
            )
            continue

        # Non-lot — classify machine vs component for listing identity.
        item_type, listing_policy = classify_sellable(block.text or "")
        n_img = len(block.attachment_ids)
        if n_img > 1:
            reason = (
                f"non-lot block with {n_img} photos → same item "
                "(photo set, not separate SKUs)"
            )
        elif n_img == 1:
            reason = "non-lot single photo → one unit (VL may split if multi-item)"
        else:
            reason = "non-lot block with no mapped images"
        if item_type == "machine":
            reason += (
                " · machine → always individual SKU "
                "(never multi-qty; service tag/condition differ)"
            )
        else:
            reason += " · component → bump qty on one listing when identical"
        units.append(
            LotPlan(
                index=n,
                label=f"item-{n}",
                section_text=(block.text or "")[:240],
                attachment_ids=list(block.attachment_ids),
                reason=reason,
                is_lot=False,
                item_type=item_type,
                listing_policy=listing_policy,
                list_price=None,
                block_index=block.index,
                kind="item",
            )
        )
    return units


def expand_unit_with_vl_crops(
    unit: LotPlan,
    crops: Sequence[MediaBlob],
    *,
    vl_notes: Optional[Sequence[str]] = None,
) -> List[LotPlan]:
    """Replace a single-photo non-lot unit with one unit per VL listing group."""
    if unit.is_lot or len(crops) < 2:
        return [unit]
    grouped: "OrderedDict[str, List[MediaBlob]]" = OrderedDict()
    for i, crop in enumerate(crops):
        grouped.setdefault(crop.group_key or f"legacy-crop-{i + 1}", []).append(crop)
    if not any(c.group_key for c in crops):
        grouped = OrderedDict((f"legacy-crop-{i + 1}", [c]) for i, c in enumerate(crops))
    label_kind = "group" if any(c.group_key for c in crops) else "crop"
    out: List[LotPlan] = []
    for n, group in enumerate(grouped.values(), start=1):
        first = group[0]
        item_type, listing_policy = classify_sellable(unit.section_text or "", first.label or "")
        if item_type == "machine":
            why = f"VL {label_kind} → machine individual SKU ({first.label or 'machine'}; never multi-qty)"
        else:
            why = f"VL {label_kind} → component ({first.label or 'component'}; bump qty when identical)"
        detail = f"VL multi-item crop of attachment {first.source_attachment_id or '?'} → {why}"
        if vl_notes:
            detail += f"; {vl_notes[0]}"
        out.append(
            LotPlan(
                index=unit.index,  # renumbered by caller
                label=f"item-{unit.index}-{label_kind}-{n}",
                section_text=unit.section_text,
                attachment_ids=[],  # media comes from crop bytes
                reason=detail,
                is_lot=False,
                item_type=item_type,
                listing_policy=listing_policy,
                list_price=None,
                media_blobs=list(group),
                block_index=unit.block_index,
                vl_label=first.label,
                kind="item",
            )
        )
    return out


def plan_lots(
    *,
    subject: str,
    plain: Optional[str],
    html: Optional[str],
    attachments: Sequence[AttachmentMeta],
    delimiter: str = DEFAULT_DELIMITER,
) -> LotParseResult:
    """Plan draft units from email (no VL network). VL expansion is separate."""
    blocks, unassigned, notes, mode = plan_blocks(
        subject=subject,
        plain=plain,
        html=html,
        attachments=attachments,
        delimiter=delimiter,
    )
    if mode == "empty":
        return LotParseResult(
            mode="empty",
            delimiter=delimiter,
            lots=[],
            unassigned_attachment_ids=[],
            notes=notes,
            blocks=[],
        )

    units = blocks_to_base_units(blocks)
    # Renumber sequentially
    for i, u in enumerate(units, start=1):
        u.index = i
        if u.is_lot:
            u.label = f"lot-{i}"
        else:
            u.label = f"item-{i}"

    return LotParseResult(
        mode=mode,
        delimiter=delimiter,
        lots=units,
        unassigned_attachment_ids=unassigned,
        notes=notes,
        blocks=list(blocks),
    )


def summarize_attachments(attachments: Iterable[AttachmentMeta]) -> List[dict]:
    out = []
    for a in attachments:
        out.append(
            {
                "id": a.id,
                "filename": a.filename,
                "contentType": a.content_type,
                "sizeBytes": a.size_bytes,
                "inline": a.inline,
                "contentId": a.content_id,
                "isImage": is_image_attachment(a),
            }
        )
    return out
