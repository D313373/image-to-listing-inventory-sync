"""Match inventory units to eBay inventory items (SKUs) with no hand-built map.

Pure functions, no network. ``units_sync`` feeds in the unit rows and an eBay
catalog (``[{sku, title, brand, mpn, aspects, quantity}]``) and gets back, per
unit, one of ``existing`` / ``matched`` / ``ambiguous`` / ``none``.

Methods, strongest first (a weaker method is only consulted when every stronger
one found nothing):

1. ``existing``    unit already has ebay_sku (or a --sku-map / unit.sku seed)
2. ``sku``         a unit identifier (unit_id, sku, source_item_id, config_key tail, id) equals an eBay SKU
3. ``config_key``  ``config_key_to_sku(unit.config_key)`` equals an eBay SKU (how SKUs were minted)
4. ``item_id`` / ``offer_id``  a unit identifier equals an eBay listing id / offer id
5. ``mpn``         part number tokens from the unit title/specs equal eBay MPN/aspect/title tokens
6. ``title``       normalized title similarity above a conservative threshold

Guards: brand and capacity (GB/TB/MB) conflicts reject fuzzy matches; an eBay
SKU is never given to two units (the stronger match wins only if it is clearly
stronger, otherwise both are ``ambiguous``); near ties are ``ambiguous``.
"""

from __future__ import annotations

import difflib
import hashlib
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import envelope_core as core

METHOD_RANK = {
    "existing": 0,
    "sku-map": 0,
    "unit-sku": 0,
    "sku": 1,
    "config_key": 2,
    "item_id": 3,
    "offer_id": 3,
    "mpn": 4,
    "title": 5,
}

TITLE_THRESHOLD = 0.88
TITLE_AMBIGUOUS_FLOOR = 0.70
TITLE_GAP = 0.05
MPN_GAP = 0.04
MAX_CANDIDATES = 4

_MPN_NAMES = {
    "mpn",
    "manufacturerpartnumber",
    "partnumber",
    "model",
    "modelnumber",
    "manufacturerpart",
    "partno",
}
_BRAND_NAMES = {"brand", "manufacturer"}

_BRANDS: Dict[str, Tuple[str, ...]] = {
    "samsung": ("samsung",),
    "crucial": ("crucial",),
    "micron": ("micron",),
    "kingston": ("kingston", "hyperx"),
    "skhynix": ("sk hynix", "skhynix", "hynix"),
    "corsair": ("corsair",),
    "gskill": ("g.skill", "g skill", "gskill"),
    "westerndigital": ("western digital", "wd", "wdc", "sandisk"),
    "seagate": ("seagate",),
    "toshiba": ("toshiba", "kioxia"),
    "intel": ("intel",),
    "amd": ("amd",),
    "nvidia": ("nvidia", "geforce"),
    "dell": ("dell",),
    "hp": ("hp", "hewlett packard", "hewlett-packard"),
    "lenovo": ("lenovo", "thinkpad"),
    "apple": ("apple", "macbook"),
    "asus": ("asus",),
    "acer": ("acer",),
    "msi": ("msi",),
    "gigabyte": ("gigabyte",),
    "evga": ("evga",),
    "pny": ("pny",),
    "patriot": ("patriot",),
    "adata": ("adata", "xpg"),
    "sabrent": ("sabrent",),
    "teamgroup": ("team group", "teamgroup", "team"),
    "netgear": ("netgear",),
    "cisco": ("cisco",),
    "lexar": ("lexar",),
    "transcend": ("transcend",),
    "silicon": ("silicon power",),
}

_STOP = {
    "the", "and", "for", "with", "new", "used", "lot", "of", "a", "in", "pc", "computer", "laptop", "memory",
    "ram", "module", "oem", "genuine", "tested", "working", "pull", "pulled", "free", "shipping", "ships",
}

_NOISE_PN = re.compile(
    r"^(?:\d+(?:GB|TB|MB|MHZ|GHZ|MBPS|GBPS|RPM|W|V|MM|IN|PIN)|\d+X\d+(?:GB|TB|MB)?|"
    r"(?:PCIE?|USB|WIFI|GEN|DDR|LPDDR|SATA|NVME|SODIMM|UDIMM|RDIMM|LRDIMM|DIMM|PC|ECC|SSD|HDD|RAID|M2)\d*[A-Z]*\d*)$"
)
_CAP = re.compile(r"\b(\d+(?:\.\d+)?)\s?(gb|tb|mb)\b", re.I)


def _s(v: Any) -> str:
    return "" if v is None else str(v).strip()


def norm_key(v: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", _s(v).casefold())


def norm_title(v: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", _s(v).casefold()))


def config_key_to_sku(config_key: str) -> str:
    """Same rule as ``ebay.catalog_io.config_key_to_sku``: alphanumeric, upper, max 50 (hash tail)."""
    raw = re.sub(r"[^A-Za-z0-9]+", "", config_key or "").upper()
    if not raw:
        return ""
    if len(raw) <= 50:
        return raw
    digest = hashlib.sha1((config_key or "").encode("utf-8")).hexdigest()[:8].upper()
    return f"{raw[:42]}{digest}"[:50]


def row_ebay_sku(row: Mapping[str, Any]) -> str:
    return _s(row.get("ebay_sku")) or _s(core.as_obj(row.get("ebay_offer")).get("sku"))


def has_identity(row: Mapping[str, Any]) -> bool:
    return bool(row_ebay_sku(row) or _s(row.get("ebay_offer_id")))


def unit_key(row: Mapping[str, Any]) -> str:
    return core.unit_path_key(row) or core.unit_ref(row)


def _tokens(text: Any) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]+", _s(text).casefold()) if t not in _STOP]


def title_similarity(a: Any, b: Any) -> float:
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return 0.0
    seq = difflib.SequenceMatcher(None, na, nb).ratio()
    ta, tb = set(_tokens(a)), set(_tokens(b))
    jac = len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0
    return round(0.5 * seq + 0.5 * jac, 4)


def capacities(text: Any) -> set:
    return {f"{m.group(1)}{m.group(2).lower()}" for m in _CAP.finditer(_s(text))}


def part_numbers(text: Any) -> List[str]:
    """Distinctive alphanumeric tokens (letters AND digits, len >= 5), normalized upper-case."""
    out: List[str] = []
    for tok in re.split(r"[\s,;()\[\]{}|]+", _s(text)):
        n = re.sub(r"[^A-Za-z0-9]", "", tok).upper()
        if len(n) < 5 or not re.search(r"[A-Z]", n) or not re.search(r"\d", n):
            continue
        if _NOISE_PN.match(n):
            continue
        if n not in out:
            out.append(n)
    return out


def _walk_values(obj: Any, names: set, depth: int = 0) -> List[str]:
    out: List[str] = []
    if depth > 4:
        return out
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if norm_key(k) in names:
                if isinstance(v, (list, tuple)):
                    out.extend(_s(x) for x in v if isinstance(x, (str, int, float)) and _s(x))
                elif isinstance(v, (str, int, float)) and _s(v):
                    out.append(_s(v))
            elif isinstance(v, (Mapping, list)):
                out.extend(_walk_values(v, names, depth + 1))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_walk_values(v, names, depth + 1))
    return out


def _json_obj(v: Any) -> Any:
    return core.as_obj(v) if isinstance(v, (str, bytes)) else v


def canonical_brand(text: Any) -> str:
    """Canonical brand key found in ``text`` ('' when none)."""
    t = " " + norm_title(text) + " "
    for canon, aliases in _BRANDS.items():
        for a in aliases:
            if f" {norm_title(a)} " in t:
                return canon
    return ""


def unit_facts(row: Mapping[str, Any]) -> Dict[str, Any]:
    title = _s(row.get("title")) or _s(core.dig(row, ["ebay_inventory_item", "product", "title"]))
    docs = [
        _json_obj(row.get("item_specifics")),
        _json_obj(row.get("specs_json")),
        core.dig(row, ["ebay_inventory_item", "product", "aspects"]),
        core.dig(row, ["ebay_inventory_item", "product"]),
    ]
    mpn_vals: List[str] = []
    brand_vals: List[str] = []
    for d in docs:
        if d:
            mpn_vals += _walk_values(d, _MPN_NAMES)
            brand_vals += _walk_values(d, _BRAND_NAMES)
    for col in ("brand", "model_number", "mpn"):
        v = _s(row.get(col))
        if v:
            (brand_vals if col == "brand" else mpn_vals).append(v)
    strong = []
    for v in mpn_vals:
        for p in part_numbers(v) or ([re.sub(r"[^A-Za-z0-9]", "", v).upper()] if len(re.sub(r"[^A-Za-z0-9]", "", v)) >= 5 else []):
            if p not in strong:
                strong.append(p)
    weak = [p for p in part_numbers(title) if p not in strong]
    brand = ""
    for b in brand_vals:
        brand = canonical_brand(b) or norm_key(b)
        if brand:
            break
    brand = brand or canonical_brand(title)
    return {"title": title, "mpn_strong": strong, "mpn_weak": weak, "brand": brand, "caps": capacities(title)}


def catalog_facts(entry: Mapping[str, Any]) -> Dict[str, Any]:
    aspects = entry.get("aspects") or {}
    strong_src: List[str] = [_s(entry.get("mpn"))] if entry.get("mpn") else []
    strong_src += _walk_values(aspects, _MPN_NAMES)
    strong = []
    for v in strong_src:
        for p in part_numbers(v) or ([re.sub(r"[^A-Za-z0-9]", "", v).upper()] if len(re.sub(r"[^A-Za-z0-9]", "", v)) >= 5 else []):
            if p not in strong:
                strong.append(p)
    title = _s(entry.get("title"))
    weak = [p for p in part_numbers(title) if p not in strong]
    brand_vals = ([_s(entry.get("brand"))] if entry.get("brand") else []) + _walk_values(aspects, _BRAND_NAMES)
    brand = ""
    for b in brand_vals:
        brand = canonical_brand(b) or norm_key(b)
        if brand:
            break
    brand = brand or canonical_brand(title)
    caps = capacities(title)
    for v in _walk_values(aspects, {"capacity", "storagecapacity", "ramsize", "totalcapacity"}):
        caps |= capacities(v if re.search(r"[a-z]", v, re.I) else v + "gb")
    return {"title": title, "mpn_strong": strong, "mpn_weak": weak, "brand": brand, "caps": caps}


def _conflict(u: Mapping[str, Any], e: Mapping[str, Any]) -> bool:
    if u["brand"] and e["brand"] and u["brand"] != e["brand"]:
        return True
    uc, ec = u["caps"], e["caps"]
    return bool(uc and ec and not (uc & ec))


def _cand(entry: Mapping[str, Any], score: float, method: str, **extra: Any) -> Dict[str, Any]:
    return {"sku": entry["sku"], "title": entry.get("title"), "score": round(score, 3), "method": method, **extra}


def _sku_level(row: Mapping[str, Any], entries: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    aliases = [a for a in core.unit_aliases(row) if len(norm_key(a)) >= 4]
    out: List[Dict[str, Any]] = []
    for e in entries:
        sku = _s(e["sku"])
        for i, a in enumerate(aliases):
            if a == sku:
                out.append(_cand(e, 1.0 - 0.0001 * i, "sku"))
                break
            if norm_key(a) == norm_key(sku):
                out.append(_cand(e, 0.99 - 0.0001 * i, "sku"))
                break
    return out


def _config_key_level(row: Mapping[str, Any], entries: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    ck = _s(row.get("config_key"))
    want = config_key_to_sku(ck) if ck else ""
    if not want:
        return []
    return [_cand(e, 0.99, "config_key") for e in entries if _s(e["sku"]).upper() == want]


def _id_level(row: Mapping[str, Any], by_sku: Mapping[str, Mapping[str, Any]], index: Mapping[str, Tuple[str, str]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for a in core.unit_aliases(row):
        if a.isdigit() and len(a) >= 6 and a in index:
            sku, kind = index[a]
            if sku in by_sku and not any(c["sku"] == sku for c in out):
                out.append(_cand(by_sku[sku], 0.98, kind))
    return out


def _mpn_level(uf: Mapping[str, Any], entries: Sequence[Tuple[Mapping[str, Any], Dict[str, Any]]]) -> List[Dict[str, Any]]:
    u_all = list(uf["mpn_strong"]) + list(uf["mpn_weak"])
    if not u_all:
        return []
    out: List[Dict[str, Any]] = []
    for e, ef in entries:
        best = 0.0
        for p in u_all:
            for q, strong in [(x, True) for x in ef["mpn_strong"]] + [(x, False) for x in ef["mpn_weak"]]:
                if p == q:
                    s = 0.93 if strong else 0.86
                elif min(len(p), len(q)) >= 8 and (p.startswith(q) or q.startswith(p)):
                    s = 0.88 if strong else 0.82
                else:
                    continue
                best = max(best, s)
        if best <= 0 or _conflict(uf, ef):
            continue
        if uf["brand"] and uf["brand"] == ef["brand"]:
            best += 0.04
        sim = title_similarity(uf["title"], ef["title"])
        out.append(_cand(e, min(best, 0.97) + 0.03 * sim, "mpn"))
    return out


def _title_level(uf: Mapping[str, Any], entries: Sequence[Tuple[Mapping[str, Any], Dict[str, Any]]]) -> List[Dict[str, Any]]:
    if not _tokens(uf["title"]):
        return []
    out: List[Dict[str, Any]] = []
    for e, ef in entries:
        if _conflict(uf, ef):
            continue
        up, ep = set(uf["mpn_strong"] + uf["mpn_weak"]), set(ef["mpn_strong"] + ef["mpn_weak"])
        if up and ep and not (up & ep):
            continue
        s = title_similarity(uf["title"], ef["title"])
        if s >= TITLE_AMBIGUOUS_FLOOR:
            out.append(_cand(e, s, "title"))
    return out


def _decide(cands: List[Dict[str, Any]], *, gap: float, accept: float = 0.0) -> Tuple[str, List[Dict[str, Any]]]:
    cands = sorted(cands, key=lambda c: (-c["score"], c["sku"]))[:MAX_CANDIDATES * 2]
    top = cands[0]
    if top["score"] < accept:
        return "ambiguous", cands[:MAX_CANDIDATES]
    if len(cands) == 1 or top["score"] - cands[1]["score"] >= gap:
        return "matched", cands[:MAX_CANDIDATES]
    return "ambiguous", cands[:MAX_CANDIDATES]


def match_units(
    rows: Sequence[Mapping[str, Any]],
    catalog: Sequence[Mapping[str, Any]],
    *,
    offer_index: Optional[Mapping[str, Tuple[str, str]]] = None,
    offer_index_fn: Optional[Callable[[], Mapping[str, Tuple[str, str]]]] = None,
    title_threshold: float = TITLE_THRESHOLD,
) -> Dict[str, Dict[str, Any]]:
    """Return ``{unit_key: result}``; ``result`` has status, method, confidence, ebay_sku, ebay_title, candidates."""
    results: Dict[str, Dict[str, Any]] = {}
    claimed: Dict[str, str] = {}
    unresolved: List[Mapping[str, Any]] = []
    for row in rows:
        k = unit_key(row)
        sku = row_ebay_sku(row)
        if has_identity(row):
            results[k] = {"status": "existing", "method": "existing", "confidence": 1.0, "ebay_sku": sku or None}
            if sku:
                claimed[norm_key(sku)] = k
        else:
            unresolved.append(row)

    free = [e for e in catalog if _s(e.get("sku")) and norm_key(e["sku"]) not in claimed]
    by_sku = {e["sku"]: e for e in free}
    facts = [(e, catalog_facts(e)) for e in free]

    index = dict(offer_index or {})
    need_ids = any(
        a.isdigit() and len(a) >= 6 for r in unresolved for a in core.unit_aliases(r)
    )
    if need_ids and not index and offer_index_fn is not None:
        index = dict(offer_index_fn())

    decided: Dict[str, Dict[str, Any]] = {}
    for row in unresolved:
        k = unit_key(row)
        uf = unit_facts(row)
        for level in ("sku", "config_key", "id", "mpn", "title"):
            if level == "sku":
                cands = _sku_level(row, free)
            elif level == "config_key":
                cands = _config_key_level(row, free)
            elif level == "id":
                cands = _id_level(row, by_sku, index)
            elif level == "mpn":
                cands = _mpn_level(uf, facts)
            else:
                cands = _title_level(uf, facts)
            if not cands:
                continue
            if level == "title":
                status, ordered = _decide(cands, gap=TITLE_GAP, accept=title_threshold)
            elif level == "mpn":
                status, ordered = _decide(cands, gap=MPN_GAP)
            else:
                status, ordered = _decide(cands, gap=0.0005)
            top = ordered[0]
            decided[k] = {
                "status": status,
                "method": top["method"] if status == "matched" else "ambiguous",
                "level_method": top["method"],
                "confidence": round(top["score"], 2) if status == "matched" else None,
                "ebay_sku": top["sku"] if status == "matched" else None,
                "ebay_title": top.get("title") if status == "matched" else None,
                "candidates": ordered,
            }
            break
        else:
            decided[k] = {"status": "none", "method": None, "confidence": None, "ebay_sku": None, "candidates": []}

    by_target: Dict[str, List[str]] = {}
    for k, d in decided.items():
        if d["status"] == "matched":
            by_target.setdefault(norm_key(d["ebay_sku"]), []).append(k)
    for target, keys in by_target.items():
        if len(keys) < 2:
            continue
        ranked = sorted(keys, key=lambda x: (METHOD_RANK.get(decided[x]["level_method"], 9), -decided[x]["confidence"]))
        first, second = decided[ranked[0]], decided[ranked[1]]
        clear = METHOD_RANK.get(first["level_method"], 9) < METHOD_RANK.get(second["level_method"], 9) or (
            first["confidence"] - second["confidence"] >= 0.05
        )
        losers = ranked[1:] if clear else ranked
        for lk in losers:
            d = decided[lk]
            d.update(
                status="ambiguous",
                method="ambiguous",
                confidence=None,
                ebay_sku=None,
                ebay_title=None,
                reason="sku_claimed_by_other_unit",
            )
    results.update(decided)
    return results
