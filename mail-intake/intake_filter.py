"""Strict Mail intake eligibility filter.

Default (MAIL_INTAKE_STRICT=1): only photo/lot intake mail is processed.

Subject qualifies if ANY of:
  - literal marker(s), default **"fuckshit"** (legacy desktop)
  - hex token (default 64-char sha256)
  - configurable keyword list / optional subject regex

AND message must have ≥1 image. Otherwise silent skip (`skipped_not_intake`:
no Discord, no WRITE).

Gates (no secrets):
- MAIL_INTAKE_STRICT=1
- MAIL_INTAKE_REQUIRE_IMAGES=1 / MAIL_INTAKE_MIN_IMAGES=1
- MAIL_INTAKE_REQUIRE_SUBJECT_MARKER=1
- MAIL_INTAKE_SUBJECT_MARKERS=fuckshit
- MAIL_INTAKE_ACCEPT_SUBJECT_HEX=1          accept 64-hex (default ON)
- MAIL_INTAKE_SUBJECT_SHA256_REGEX=         hex pattern override
- MAIL_INTAKE_SUBJECT_KEYWORDS=             extra comma keywords (OR)
- MAIL_INTAKE_SUBJECT_ALLOW_REGEX=          optional extra regex (OR)
- MAIL_INTAKE_FROM_ALLOWLIST=
- MAIL_INTAKE_MARK_NON_INTAKE=1

Compat: MAIL_INTAKE_REQUIRE_SUBJECT_SHA256 still accepted as alias for
MAIL_INTAKE_ACCEPT_SUBJECT_HEX.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

from lot_rules import AttachmentMeta, is_image_attachment

DEFAULT_SUBJECT_SHA256_REGEX = r"(?i)\b[a-f0-9]{64}\b"
DEFAULT_SUBJECT_MARKERS = ("fuckshit",)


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


def env_int(name: str, default: int) -> int:
    v = env(name)
    if v is None:
        return default
    try:
        return int(v.strip())
    except ValueError:
        return default


def _split_csv(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    return [p.strip() for p in raw.split(",") if p.strip()]


def _accept_hex_from_env(strict: bool) -> bool:
    """Prefer MAIL_INTAKE_ACCEPT_SUBJECT_HEX; fall back to REQUIRE_SUBJECT_SHA256."""
    if env("MAIL_INTAKE_ACCEPT_SUBJECT_HEX") is not None:
        return env_bool("MAIL_INTAKE_ACCEPT_SUBJECT_HEX", True if strict else False)
    if env("MAIL_INTAKE_REQUIRE_SUBJECT_SHA256") is not None:
        return env_bool("MAIL_INTAKE_REQUIRE_SUBJECT_SHA256", True if strict else False)
    return True if strict else False


@dataclass
class IntakeFilterConfig:
    strict: bool = True
    require_images: bool = True
    min_images: int = 1
    require_subject_marker: bool = True
    subject_markers: List[str] = field(
        default_factory=lambda: list(DEFAULT_SUBJECT_MARKERS)
    )
    accept_subject_hex: bool = True
    subject_sha256_regex: str = DEFAULT_SUBJECT_SHA256_REGEX
    from_allowlist: List[str] = field(default_factory=list)
    subject_allow_regex: Optional[str] = None
    subject_keywords: List[str] = field(default_factory=list)
    mark_non_intake: bool = True

    # Back-compat alias used by older docs/tests
    @property
    def require_subject_sha256(self) -> bool:
        return self.accept_subject_hex

    @classmethod
    def from_env(cls) -> "IntakeFilterConfig":
        strict = env_bool("MAIL_INTAKE_STRICT", True)
        require_images = env_bool(
            "MAIL_INTAKE_REQUIRE_IMAGES",
            True if strict else False,
        )
        require_marker = env_bool(
            "MAIL_INTAKE_REQUIRE_SUBJECT_MARKER",
            True if strict else False,
        )
        markers_raw = env("MAIL_INTAKE_SUBJECT_MARKERS")
        if markers_raw is None:
            markers = list(DEFAULT_SUBJECT_MARKERS)
        else:
            markers = _split_csv(markers_raw)
        sha_re = (
            env("MAIL_INTAKE_SUBJECT_SHA256_REGEX") or DEFAULT_SUBJECT_SHA256_REGEX
        ).strip()
        return cls(
            strict=strict,
            require_images=require_images,
            min_images=max(0, env_int("MAIL_INTAKE_MIN_IMAGES", 1)),
            require_subject_marker=require_marker,
            subject_markers=[m.lower() for m in markers],
            accept_subject_hex=_accept_hex_from_env(strict),
            subject_sha256_regex=sha_re or DEFAULT_SUBJECT_SHA256_REGEX,
            from_allowlist=[p.lower() for p in _split_csv(env("MAIL_INTAKE_FROM_ALLOWLIST"))],
            subject_allow_regex=(env("MAIL_INTAKE_SUBJECT_ALLOW_REGEX") or "").strip() or None,
            subject_keywords=[p.lower() for p in _split_csv(env("MAIL_INTAKE_SUBJECT_KEYWORDS"))],
            mark_non_intake=env_bool("MAIL_INTAKE_MARK_NON_INTAKE", True),
        )


@dataclass
class IntakeFilterResult:
    ok: bool
    reasons: List[str] = field(default_factory=list)
    image_count: int = 0
    subject_sha256: Optional[str] = None
    subject_marker_hit: Optional[str] = None
    config: Optional[IntakeFilterConfig] = None

    @property
    def skip_reason(self) -> str:
        return "; ".join(self.reasons) if self.reasons else "filtered"


def count_images(attachments: Sequence[AttachmentMeta]) -> int:
    return sum(1 for a in attachments if is_image_attachment(a))


def extract_subject_sha256(
    subject: str,
    pattern: str = DEFAULT_SUBJECT_SHA256_REGEX,
) -> Optional[str]:
    if not subject:
        return None
    try:
        m = re.search(pattern, subject)
    except re.error:
        return None
    if not m:
        return None
    return m.group(0).lower()


def _from_allowed(from_addr: str, allowlist: Sequence[str]) -> bool:
    if not allowlist:
        return True
    addr = (from_addr or "").strip().lower()
    if not addr:
        return False
    for entry in allowlist:
        e = entry.strip().lower()
        if not e:
            continue
        if e.startswith("@") and addr.endswith(e):
            return True
        if "@" not in e and ("@" + e) in addr:
            return addr.endswith("@" + e) or addr.endswith("." + e)
        if addr == e or e in addr:
            return True
    return False


def subject_marker_match(
    subject: str,
    *,
    markers: Sequence[str],
    keywords: Sequence[str],
    sha256_regex: str,
    accept_hex: bool,
    allow_regex: Optional[str],
) -> Tuple[bool, Optional[str], Optional[str]]:
    """OR: marker | keyword | hex | allow_regex. Returns (ok, hit, sha)."""
    subj = subject or ""
    low = subj.lower()
    sha = extract_subject_sha256(subj, sha256_regex) if accept_hex else None

    for m in markers:
        if m and m.lower() in low:
            return True, f"marker:{m.lower()}", sha or extract_subject_sha256(subj, sha256_regex)

    for k in keywords:
        if k and k.lower() in low:
            return True, f"keyword:{k.lower()}", sha or extract_subject_sha256(subj, sha256_regex)

    if accept_hex and sha:
        return True, "sha256", sha

    if allow_regex:
        try:
            if re.search(allow_regex, subj, flags=re.IGNORECASE):
                return True, "subject_regex", sha or extract_subject_sha256(subj, sha256_regex)
        except re.error:
            pass

    return False, None, sha


def evaluate_intake(
    *,
    subject: str,
    from_addr: str,
    attachments: Sequence[AttachmentMeta],
    config: Optional[IntakeFilterConfig] = None,
) -> IntakeFilterResult:
    cfg = config or IntakeFilterConfig.from_env()
    images = count_images(attachments)
    reasons: List[str] = []

    marker_ok, hit, sha = subject_marker_match(
        subject,
        markers=cfg.subject_markers,
        keywords=cfg.subject_keywords,
        sha256_regex=cfg.subject_sha256_regex,
        accept_hex=cfg.accept_subject_hex,
        allow_regex=cfg.subject_allow_regex,
    )

    if cfg.require_images and images < cfg.min_images:
        reasons.append(
            f"{'strict: ' if cfg.strict else ''}need ≥{cfg.min_images} image(s), "
            f"have {images} (not photo/lot intake)"
        )

    if cfg.require_subject_marker and not marker_ok:
        reasons.append(
            "strict: subject missing intake marker "
            "(need 'fuckshit' OR sha256 hex OR SUBJECT_KEYWORDS)"
        )

    if cfg.strict and not _from_allowed(from_addr, cfg.from_allowlist):
        reasons.append("strict: from not in MAIL_INTAKE_FROM_ALLOWLIST")

    return IntakeFilterResult(
        ok=len(reasons) == 0,
        reasons=reasons,
        image_count=images,
        subject_sha256=sha,
        subject_marker_hit=hit,
        config=cfg,
    )


def filter_status_dict(cfg: Optional[IntakeFilterConfig] = None) -> dict:
    c = cfg or IntakeFilterConfig.from_env()
    return {
        "strict": c.strict,
        "require_images": c.require_images,
        "min_images": c.min_images,
        "require_subject_marker": c.require_subject_marker,
        "subject_markers": list(c.subject_markers),
        "accept_subject_hex": c.accept_subject_hex,
        "require_subject_sha256": c.accept_subject_hex,  # compat alias in status
        "subject_sha256_regex": c.subject_sha256_regex,
        "from_allowlist_count": len(c.from_allowlist),
        "subject_regex": bool(c.subject_allow_regex),
        "subject_keywords_count": len(c.subject_keywords),
        "mark_non_intake": c.mark_non_intake,
    }
