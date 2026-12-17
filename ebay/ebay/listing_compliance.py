"""Deterministic listing-compliance text rules (no agent inference)."""

from __future__ import annotations

import os
import re
from typing import Mapping, Optional

RESALE_DISCLAIMER_TEXT = (
    "Any manufacturer, brand, or model names mentioned in the title or description are used strictly for identification and compatibility reference. "
    "This item is an independent resale and is not affiliated with, endorsed by, sponsored by, or sold on behalf of any named manufacturer or brand owner, "
    "nor does it include manufacturer warranty or support unless explicitly stated."
)
RESALE_DISCLAIMER_HTML = (
    '<p><strong>Disclaimer:</strong> ' + RESALE_DISCLAIMER_TEXT + "</p>"
)
SHIPPING_NOTICE_TEXT = (
    "We ship only to direct delivery addresses in the United States. We do not ship to freight forwarders or pac"
    "kage forwarding/reshipping services, and orders addressed to one will not be shipped."
)
SHIPPING_NOTICE_HTML = "<p><strong>Shipping:</strong> " + SHIPPING_NOTICE_TEXT + "</p>"

DEFAULT_BLOCKED_TITLE_PHRASES = (
    "Pacific Office Automation",
    "Pacific Office",
)


def blocked_title_phrases(environ: Optional[Mapping[str, str]] = None) -> tuple[str, ...]:
    env = environ if environ is not None else os.environ
    phrases = set(DEFAULT_BLOCKED_TITLE_PHRASES)
    for part in re.split(r'[|,]', env.get('LISTING_TITLE_BLOCKED_PHRASES') or ''):
        phrase = part.strip()
        if phrase and not re.match(r'poa(?:\b|[-_])', phrase, re.I):
            phrases.add(phrase)
    return tuple(sorted(phrases, key=lambda p: (-len(p), p)))


def sanitize_listing_title(title: object, environ: Optional[Mapping[str, str]] = None, *, identifiers=()) -> str:
    """Return a safe title, or an empty string when staff review is needed."""
    original = ' '.join(str(title or '').split())
    s = original
    for phrase in blocked_title_phrases(environ):
        words = r'\s+'.join(re.escape(x) for x in phrase.split())
        s = re.sub(rf'(?<!\w){words}(?!\w)', ' ', s, flags=re.I)
    s = ' '.join(s.split()).strip(' -–—|,.;:')
    if len(s) > 80 or not any(c.isalnum() for c in s) or re.match(r'\(no title yet\)(?:\s|$)', s, re.I):
        return ''
    if s == original:
        return s
    for group in identifiers:
        for value in group if isinstance(group, (list, tuple)) else (group,):
            key = ' '.join(str(value or '').split()).casefold()
            if key and key in original.casefold() and key not in s.casefold():
                return ''
    codes = re.findall(r'\bPOA[-_./]?[A-Z0-9][A-Z0-9_./-]*', original, re.I)
    if any(code not in s for code in codes):
        return ''
    if re.search(r'\b(?:for|fits|compatible with|by|from)\s+pacific office\b|[^\W_][./_-]pacific office\b|\bpacific office(?: automation)?[./_-][^\W_]', original, re.I):
        return ''
    if re.search(r'\bpacific office\b', original, re.I) and not re.search(
            r'\b(?=[A-Z0-9_-]*[A-Z])(?=[A-Z0-9_-]*[0-9])[A-Z0-9_-]{3,}\b', s, re.I):
        return ''
    return s


def _visible_text(html: object) -> str:
    from html import unescape

    visible = re.sub(r"<!--.*?-->|<(script|style)\b[^>]*>.*?</\1\s*>", "", str(html or ""), flags=re.I | re.S)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", visible)).split())


def has_resale_disclaimer(html: object) -> bool:
    return "Disclaimer: " + RESALE_DISCLAIMER_TEXT in _visible_text(html)


def has_shipping_notice(html: object) -> bool:
    return "Shipping: " + SHIPPING_NOTICE_TEXT in _visible_text(html)


def ensure_resale_disclaimer(html: object) -> str:
    """Append the shipping notice and the exact resale disclaimer once to description HTML."""
    s = str(html or "").rstrip()
    notice, disclaimer = has_shipping_notice(s), has_resale_disclaimer(s)
    if notice and disclaimer:
        return s
    if not notice and not disclaimer:
        footer = SHIPPING_NOTICE_HTML + "\n" + RESALE_DISCLAIMER_HTML
        return s + "\n<hr>\n" + footer if s else footer
    if disclaimer and RESALE_DISCLAIMER_HTML in s:
        return s.replace(RESALE_DISCLAIMER_HTML, SHIPPING_NOTICE_HTML + "\n" + RESALE_DISCLAIMER_HTML, 1)
    return s + "\n" + (RESALE_DISCLAIMER_HTML if notice else SHIPPING_NOTICE_HTML)
