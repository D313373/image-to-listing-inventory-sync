"""Message grammar for the Discord #intake channel.

Spec: docs/intake/discord-intake-grammar.md. Pure + stdlib only (no Discord, no
network) so the exact same text is parsed in tests and on the VPS.

Items are separated by the existing email delimiter (`~~~~~`), a line of `---`,
or - when neither is present - a blank line. Per block:

* the word "lot" (or ``lot:yes`` / ``lot:$500``) makes it one lot; ``lot:no`` forces
  a non-lot; the lot price rule itself stays in ``lot_rules``;
* ``key:value`` pairs (``qty:3 price:$440 title:... condition:... sku:...``) are
  per-item overrides (see ``intake_overrides``);
* ``photos:N`` says how many attachments (in message order) belong to the block.

Anything the parser cannot honour becomes a warning that is sent back to the
user. Nothing is dropped silently.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from intake_overrides import (
    DIRECTIVE_KEYS,
    NOT_OVERRIDABLE,
    FIELD_SPECS,
    OverrideError,
    all_known_keys,
    canonical_field,
    normalize_value,
)
from lot_rules import (
    DEFAULT_DELIMITER,
    LOT_WORD,
    AttachmentMeta,
    extract_stated_price,
    is_image_attachment,
)

MAX_PHOTOS_DECLARED = 50
_DASH_LINE = re.compile(r"^\s*-{3,}\s*$")
_PAIR_RE = re.compile(
    r"(?<![\w/.\-])(?P<k>" + "|".join(re.escape(k) for k in all_known_keys()) + r")\s*:\s*",
    re.IGNORECASE,
)
_EQ_KEY_RE = re.compile(
    r"^\s*(?P<k>" + "|".join(re.escape(k) for k in all_known_keys()) + r")\s*=\s*\S",
    re.IGNORECASE,
)
_UNKNOWN_KEY_RE = re.compile(r"^\s*(?P<k>[A-Za-z][A-Za-z0-9_\-]{0,31})\s*:\s*(?P<v>\S.*)$")
_QUOTE_SPAN = re.compile(r"\"[^\"\n]*\"|\u201c[^\u201d\n]*\u201d")
_TRUE = {"", "yes", "y", "true", "1", "on"}
_FALSE = {"no", "n", "false", "0", "off"}
_PHOTO_WORD = re.compile(r"^\s*(add|replace|retake)(?:\s*[:=]?\s*(all|[\d][\d,\s]*))?\s*$", re.IGNORECASE)


@dataclass
class Warn:
    code: str
    message: str
    block: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"code": self.code, "message": self.message, "block": self.block}


@dataclass
class ParsedBlock:
    index: int  # 1-based position in the message
    text: str  # free text (override pairs removed)
    overrides: Dict[str, Any] = field(default_factory=dict)
    override_raw: Dict[str, str] = field(default_factory=dict)
    is_lot: bool = False
    lot_source: str = "none"  # keyword | declared | declared-no | none
    stated_lot_value: Optional[float] = None
    photos_declared: Optional[int] = None
    attachment_idx: List[int] = field(default_factory=list)
    uses_keys: bool = False
    warnings: List[Warn] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "text": self.text,
            "overrides": self.overrides,
            "override_raw": self.override_raw,
            "is_lot": self.is_lot,
            "lot_source": self.lot_source,
            "stated_lot_value": self.stated_lot_value,
            "photos_declared": self.photos_declared,
            "attachment_idx": self.attachment_idx,
            "warnings": [w.to_dict() for w in self.warnings],
        }


@dataclass
class ParsedMessage:
    blocks: List[ParsedBlock]
    mode: str  # single | delimiter | dashes | blank
    image_idx: List[int] = field(default_factory=list)
    unassigned_idx: List[int] = field(default_factory=list)
    ignored_idx: List[int] = field(default_factory=list)
    warnings: List[Warn] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def all_warnings(self) -> List[Warn]:
        out = list(self.warnings)
        for b in self.blocks:
            out.extend(b.warnings)
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "blocks": [b.to_dict() for b in self.blocks],
            "image_idx": self.image_idx,
            "unassigned_idx": self.unassigned_idx,
            "ignored_idx": self.ignored_idx,
            "warnings": [w.to_dict() for w in self.all_warnings()],
            "notes": self.notes,
        }


def _quoted_spans(line: str) -> List[Tuple[int, int]]:
    return [m.span() for m in _QUOTE_SPAN.finditer(line)]


def _clean_value(raw: str) -> str:
    v = raw.strip().rstrip(",;").strip()
    if len(v) >= 2 and (
        (v[0] == '"' and v[-1] == '"') or (v[0] == "\u201c" and v[-1] == "\u201d")
    ):
        v = v[1:-1].strip()
    return v


def _scan_line(line: str) -> Tuple[str, List[Tuple[str, str]]]:
    """-> (free text before the first known pair, [(key, raw value), ...])."""
    spans = _quoted_spans(line)
    pairs = [
        m
        for m in _PAIR_RE.finditer(line)
        if not any(a <= m.start() < b for a, b in spans)
    ]
    if not pairs:
        return line, []
    out: List[Tuple[str, str]] = []
    for i, m in enumerate(pairs):
        end = pairs[i + 1].start() if i + 1 < len(pairs) else len(line)
        out.append((m.group("k").lower(), _clean_value(line[m.end():end])))
    return line[: pairs[0].start()], out


def parse_block_text(raw: str, index: int = 1) -> ParsedBlock:
    """Parse one item block (free text + `key:value` pairs + lot declaration)."""
    block = ParsedBlock(index=index, text="")
    free_lines: List[str] = []
    lot_declared: Optional[bool] = None
    lot_value: Optional[float] = None
    value_directive: Optional[float] = None
    seen: Dict[str, str] = {}

    def warn(code: str, msg: str) -> None:
        block.warnings.append(Warn(code, msg, index))

    for line in (raw or "").split("\n"):
        prefix, pairs = _scan_line(line)
        if prefix.strip():
            free_lines.append(prefix.strip())
            em = _EQ_KEY_RE.match(prefix)
            if em:
                warn(
                    "bad_separator",
                    f"`{em.group('k')}=...` is not read: use a colon, `{em.group('k')}:value` (line kept as plain text)",
                )
            um = _UNKNOWN_KEY_RE.match(prefix)
            if um and not um.group("v").startswith("//") and not (
                canonical_field(um.group("k")) or um.group("k").lower() in DIRECTIVE_KEYS
                or um.group("k").lower() in NOT_OVERRIDABLE
            ):
                warn(
                    "unknown_key",
                    f"unknown key `{um.group('k')}` (line kept as plain text, not applied): `{prefix.strip()[:80]}`",
                )
        for key, val in pairs:
            block.uses_keys = True
            if key in NOT_OVERRIDABLE:
                warn("not_overridable", f"`{key}` is owned by the system and can't be set from intake (ignored)")
                continue
            if key == "lot":
                low = val.lower()
                if low in _TRUE:
                    lot_declared = True
                elif low in _FALSE:
                    lot_declared = False
                elif re.fullmatch(r"\$?\s*\d[\d,]*(?:\.\d{1,2})?", val):
                    lot_declared = True
                    lot_value = float(val.replace("$", "").replace(",", "").strip())
                else:
                    warn("bad_value", f"`lot:{val}` not understood (use `lot`, `lot:yes`, `lot:no` or `lot:$500`)")
                continue
            if key == "value":
                try:
                    value_directive = float(
                        re.sub(r"[$,\s]", "", val)
                    )
                    if value_directive <= 0:
                        raise ValueError
                except ValueError:
                    warn("bad_value", f"`value:{val}` is not a positive dollar amount (ignored)")
                    value_directive = None
                continue
            if key == "photos":
                if re.fullmatch(r"\d{1,2}", val) and int(val) <= MAX_PHOTOS_DECLARED:
                    block.photos_declared = int(val)
                else:
                    warn("bad_value", f"`photos:{val}` must be a whole number 0-{MAX_PHOTOS_DECLARED} (ignored)")
                continue
            field_name = canonical_field(key)
            if field_name is None:  # pragma: no cover - guarded by all_known_keys
                warn("unknown_key", f"unknown key `{key}` (ignored)")
                continue
            if field_name in seen:
                warn("duplicate_key", f"`{key}` given twice (`{seen[field_name]}` and `{key}`); the last one is used")
            seen[field_name] = key
            try:
                block.overrides[field_name] = normalize_value(field_name, val)
                block.override_raw[field_name] = val
            except OverrideError as e:
                block.overrides.pop(field_name, None)
                block.override_raw.pop(field_name, None)
                warn("bad_value", f"`{key}`: {e} (ignored)")

    block.text = "\n".join(free_lines).strip()

    if lot_declared is True:
        block.is_lot, block.lot_source = True, "declared"
    elif lot_declared is False:
        block.is_lot, block.lot_source = False, "declared-no"
        if LOT_WORD.search(block.text):
            block.warnings.append(
                Warn("lot_keyword_overridden", "the word \"lot\" appears in the text but `lot:no` wins: sold as individual item(s)", index)
            )
    elif LOT_WORD.search(block.text):
        block.is_lot, block.lot_source = True, "keyword"

    if block.is_lot:
        stated = lot_value if lot_value is not None else value_directive
        if stated is None:
            stated = extract_stated_price(block.text)
        block.stated_lot_value = stated
    elif value_directive is not None or lot_value is not None:
        warn("value_ignored", "`value`/`lot:$` only applies to lots; ignored for this individual item (use `price:`)")
    return block


def _split_raw(text: str, delimiter: str) -> Tuple[List[str], str]:
    lines = text.split("\n")
    explicit = any(delimiter in ln or _DASH_LINE.match(ln) for ln in lines)
    if explicit:
        used_delim = any(delimiter in ln for ln in lines)
        blocks: List[List[str]] = [[]]
        for ln in lines:
            if _DASH_LINE.match(ln):
                blocks.append([])
                continue
            if delimiter in ln:
                parts = ln.split(delimiter)
                blocks[-1].append(parts[0])
                for p in parts[1:]:
                    blocks.append([p])
                continue
            blocks[-1].append(ln)
        raw = ["\n".join(b).strip() for b in blocks]
        while raw and not raw[0]:
            raw.pop(0)
        while raw and not raw[-1]:
            raw.pop()
        return raw, "delimiter" if used_delim else "dashes"
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paras) <= 1:
        return ([text.strip()] if text.strip() else []), "single"
    return paras, "blank"


def assign_attachments(
    blocks: Sequence[ParsedBlock], image_idx: Sequence[int]
) -> Tuple[List[int], List[Warn]]:
    """Map attachment order to blocks. Returns (unassigned, warnings)."""
    warns: List[Warn] = []
    n, m = len(blocks), len(image_idx)
    if n == 0:
        return list(image_idx), warns
    declared = [b.photos_declared for b in blocks]
    explicit_total = sum(d for d in declared if d is not None)
    implicit = [b for b in blocks if b.photos_declared is None]
    remaining = m - explicit_total
    if remaining < 0:
        warns.append(
            Warn(
                "photo_count_mismatch",
                f"`photos:` counts add up to {explicit_total} but only {m} image(s) were attached; "
                "later blocks get what is left",
            )
        )
        remaining = 0
    share_all = len(implicit) == 1
    if len(implicit) > 1 and remaining != len(implicit):
        if remaining < len(implicit):
            warns.append(
                Warn(
                    "photo_count_mismatch",
                    f"{len(implicit)} item blocks but only {remaining} unclaimed image(s): one photo each in order, "
                    "the last block(s) have none (add photos in the unit thread, or use `photos:N`)",
                )
            )
        else:
            warns.append(
                Warn(
                    "photo_count_mismatch",
                    f"{len(implicit)} item blocks but {remaining} unclaimed images: one photo each in order and "
                    f"{remaining - len(implicit)} left unassigned. Say how many photos each item has with `photos:N`",
                )
            )
    pool = list(image_idx)
    cursor = 0
    for b in blocks:
        if b.photos_declared is not None:
            take = b.photos_declared
        elif share_all:
            take = remaining
        else:
            take = 1
        b.attachment_idx = pool[cursor: cursor + take]
        cursor += len(b.attachment_idx)
    return pool[cursor:], warns


def parse_message(
    content: str,
    attachments: Sequence[Mapping[str, Any]],
    *,
    delimiter: str = DEFAULT_DELIMITER,
) -> ParsedMessage:
    """Parse a #intake upload (text + attachments in message order)."""
    text = (content or "").replace("\r\n", "\n").replace("\r", "\n")
    metas = [
        AttachmentMeta(
            id=str(i),
            filename=a.get("filename"),
            content_type=str(a.get("content_type") or a.get("contentType") or ""),
            size_bytes=int(a.get("size") or 0),
        )
        for i, a in enumerate(attachments)
    ]
    image_idx = [i for i, a in enumerate(metas) if is_image_attachment(a)]
    ignored = [i for i in range(len(metas)) if i not in set(image_idx)]

    raw_blocks, mode = _split_raw(text, delimiter)
    blocks = [parse_block_text(r, i) for i, r in enumerate(raw_blocks, start=1)]
    notes: List[str] = []

    if mode == "blank" and image_idx:
        # A stray blank line inside one item's notes must not create a phantom item.
        while len(blocks) > max(len(image_idx), 1):
            cand = next(
                (
                    i
                    for i in range(len(blocks) - 1, 0, -1)
                    if not blocks[i].uses_keys and blocks[i].lot_source == "none"
                ),
                None,
            )
            if cand is None:
                break
            raw_blocks[cand - 1] = raw_blocks[cand - 1] + "\n" + raw_blocks[cand]
            del raw_blocks[cand]
            notes.append(f"blank-line paragraph {cand + 1} had no photo/keys: merged into item {cand}")
            blocks = [parse_block_text(r, i) for i, r in enumerate(raw_blocks, start=1)]

    if not blocks and image_idx:
        blocks = [parse_block_text("", 1)]
        mode = "single"

    msg = ParsedMessage(
        blocks=blocks, mode=mode, image_idx=image_idx, ignored_idx=ignored, notes=notes
    )
    if not image_idx:
        msg.warnings.append(Warn("no_images", "no image attachments found: attach photos to create items"))
    for i in ignored:
        name = attachments[i].get("filename") or f"attachment {i + 1}"
        msg.warnings.append(Warn("ignored_attachment", f"`{name}` is not an image (ignored)"))
    if image_idx:
        unassigned, warns = assign_attachments(blocks, image_idx)
        msg.unassigned_idx = unassigned
        msg.warnings.extend(warns)
        if unassigned and not any(w.code == "photo_count_mismatch" for w in warns):
            msg.warnings.append(
                Warn("photo_count_mismatch", f"{len(unassigned)} image(s) not assigned to any block")
            )
        for b in blocks:
            if not b.attachment_idx and not b.is_lot:
                if b.text or b.overrides:
                    b.warnings.append(
                        Warn("no_photos", "no photo for this item yet: it is created as *needs attention* so you can add photos in its thread", b.index)
                    )
                else:
                    b.warnings.append(Warn("empty_block", "empty block with no photo or text: ignored", b.index))
    return msg


@dataclass
class ParsedEdit:
    overrides: Dict[str, Any] = field(default_factory=dict)
    override_raw: Dict[str, str] = field(default_factory=dict)
    lot: Optional[bool] = None
    stated_lot_value: Optional[float] = None
    photo_mode: Optional[str] = None  # add | replace | retake
    positions: List[int] = field(default_factory=list)  # 1-based, for replace
    warnings: List[Warn] = field(default_factory=list)
    ignored_text: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "overrides": self.overrides,
            "override_raw": self.override_raw,
            "lot": self.lot,
            "stated_lot_value": self.stated_lot_value,
            "photo_mode": self.photo_mode,
            "positions": self.positions,
            "warnings": [w.to_dict() for w in self.warnings],
            "ignored_text": self.ignored_text,
        }


def parse_edit_text(text: str) -> ParsedEdit:
    """Parse a reply in a unit thread: `field:value` lines + photo mode words."""
    edit = ParsedEdit()
    kept: List[str] = []
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        pm = _PHOTO_WORD.match(line)
        if pm:
            edit.photo_mode = pm.group(1).lower()
            arg = (pm.group(2) or "").strip().lower()
            if arg and arg != "all":
                edit.positions = [int(x) for x in re.findall(r"\d+", arg)]
            continue
        kept.append(line)
    block = parse_block_text("\n".join(kept), 0)
    edit.overrides = block.overrides
    edit.override_raw = block.override_raw
    edit.warnings = [Warn(w.code, w.message, None) for w in block.warnings]
    edit.ignored_text = ""
    if block.lot_source in ("declared", "declared-no"):
        edit.lot = block.lot_source == "declared"
        edit.stated_lot_value = block.stated_lot_value
    elif block.lot_source == "keyword":
        edit.lot = True
        edit.stated_lot_value = block.stated_lot_value
    if block.photos_declared is not None:
        edit.warnings.append(Warn("photos_ignored", "`photos:` only applies to the first upload message (ignored)"))
    free = block.text.strip()
    if free and block.lot_source != "keyword":
        edit.ignored_text = free
        edit.warnings.append(
            Warn("ignored_text", f"I only read `field:value` lines in a unit thread; ignored: `{free[:80]}`")
        )
    elif free and block.lot_source == "keyword" and len(free.split()) > 3:
        edit.ignored_text = free
        edit.warnings.append(
            Warn("ignored_text", f"read it as `lot`; the rest was ignored: `{free[:80]}`")
        )
    return edit


def known_keys_help() -> List[Dict[str, str]]:
    rows = [
        {"key": "/".join(s.aliases), "field": s.field, "value": s.hint} for s in FIELD_SPECS
    ]
    rows.extend(
        [
            {"key": "lot", "field": "(directive)", "value": "lot | lot:no | lot:$500"},
            {"key": "value", "field": "(directive)", "value": "stated lot value, $500"},
            {"key": "photos", "field": "(directive)", "value": "N attachments belong to this block"},
        ]
    )
    return rows
