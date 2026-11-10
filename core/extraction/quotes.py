"""Quote verification: is a model's quote a fragment of the post (P2.md, "Проверка цитат")."""

from __future__ import annotations

import re
from typing import Any

from rapidfuzz import fuzz

QUOTE_THRESHOLD = 90
ITEM_LISTS: tuple[str, ...] = ("claims", "events", "numbers")

# all quote marks -> '"'
_QUOTES_RE = re.compile("[«»„“”‟″‹›‘’‚‛′`'\"]")
# all dashes and minus signs -> '-'
_DASHES_RE = re.compile("[‐‑‒–—―−﹘﹣－]")
_SPACES_RE = re.compile(r"\s+")


def normalize(text: str | None) -> str:
    """Lowercase, ё->е, unify quotes and dashes, collapse whitespace."""
    if not text:
        return ""
    result = text.lower().replace("ё", "е")
    result = _QUOTES_RE.sub('"', result)
    result = _DASHES_RE.sub("-", result)
    return _SPACES_RE.sub(" ", result).strip()


def quote_found(quote: str | None, text: str | None) -> bool:
    """True if the quote is found in the text (fuzzy, partial_ratio >= 90). Empty quote: False."""
    normalized_quote = normalize(quote)
    if not normalized_quote:
        return False
    normalized_text = normalize(text)
    if not normalized_text:
        return False
    return fuzz.partial_ratio(normalized_quote, normalized_text) >= QUOTE_THRESHOLD


def annotate_quotes(item: dict[str, Any], text: str) -> float | None:
    """Set `quote_ok` on every claim/event/number of an extraction dict (mutates `item`).

    Elements without a quote get `quote_ok = False` (nothing to verify; they never reach
    forecasts). Returns the share of found quotes among elements that have a quote,
    or None if no element has a quote.
    """
    with_quote = 0
    found = 0
    for key in ITEM_LISTS:
        for element in item.get(key) or []:
            quote = element.get("quote")
            if not isinstance(quote, str) or not quote.strip():
                element["quote_ok"] = False
                continue
            with_quote += 1
            ok = quote_found(quote, text)
            element["quote_ok"] = ok
            if ok:
                found += 1
    if with_quote == 0:
        return None
    return found / with_quote
