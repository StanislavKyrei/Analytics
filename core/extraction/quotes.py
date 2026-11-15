"""Quote verification: is a model's quote a fragment of the post (P2.md, "Проверка цитат")."""

from __future__ import annotations

import math
import re
from typing import Any

from rapidfuzz import fuzz

QUOTE_THRESHOLD = 90
MIN_QUOTE_LENGTH = 12  # normalized chars; claims and events only (numbers: "2%" is a fine quote)
ITEM_LISTS: tuple[str, ...] = ("claims", "events", "numbers")
SHORT_QUOTE_LISTS: frozenset[str] = frozenset({"claims", "events"})

# all quote marks -> '"'
_QUOTES_RE = re.compile("[«»„“”‟″‹›‘’‚‛′`'\"]")
# all dashes and minus signs -> '-'
_DASHES_RE = re.compile("[‐‑‒–—―−﹘﹣－]")
_SPACES_RE = re.compile(r"\s+")

# A number as written: optional minus, digits, thousands separated by spaces (plain, no-break
# U+00A0, narrow no-break U+202F, thin and other Unicode spaces; never a line break), optional
# decimal part with a comma or a dot. The separator is allowed only before a digit, so the match
# never ends with a space ("в 2024 году" -> "2024"). The minus is not taken after a digit
# ("2020-2024" -> 2020, 2024).
_NUMBER_RE = re.compile(r"(?<!\d)-?\d+(?:[^\S\r\n]+\d+)*(?:[.,]\d+)?")
_NUMBER_SPACES_RE = re.compile(r"\s+")

# Negation words of a normalized text (apostrophes are already '"'): whole words, "n't" ending.
_NEGATION_RE = re.compile(r"\b(?:не|нет|ни|без|not|no|never)\b|n\"t\b")


def normalize(text: str | None) -> str:
    """Lowercase, ё->е, unify quotes and dashes, collapse whitespace."""
    if not text:
        return ""
    result = text.lower().replace("ё", "е")
    result = _QUOTES_RE.sub('"', result)
    result = _DASHES_RE.sub("-", result)
    return _SPACES_RE.sub(" ", result).strip()


def _negations(normalized: str) -> set[str]:
    """Negation words of an already normalized text (apostrophes are '"' after `normalize`)."""
    return {match.group().replace('"', "'") for match in _NEGATION_RE.finditer(normalized)}


def _whole_words(text: str, start: int, end: int) -> str:
    """text[start:end] widened to whole whitespace-separated tokens (the window may cut a word)."""
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    while end < len(text) and not text[end].isspace():
        end += 1
    return text[start:end]


def quote_found(quote: str | None, text: str | None, min_length: int = 0) -> bool:
    """True if the quote is found in the text (fuzzy, partial_ratio >= 90).

    Empty quote, or a quote shorter than `min_length` after `normalize`: False
    (a one-word quote matches almost any text). If the normalized quote is an exact substring,
    that is enough. Otherwise the matched fragment of the text must have the same set of
    negations and the same set of numbers as the quote: a typo is forgiven, "не" or 5 -> 6 is not.
    """
    normalized_quote = normalize(quote)
    if not normalized_quote or len(normalized_quote) < min_length:
        return False
    normalized_text = normalize(text)
    if not normalized_text:
        return False
    if normalized_quote in normalized_text:
        return True
    alignment = fuzz.partial_ratio_alignment(normalized_text, normalized_quote)
    if alignment.score < QUOTE_THRESHOLD:
        return False
    fragment = _whole_words(normalized_text, alignment.src_start, alignment.src_end)
    if _negations(normalized_quote) != _negations(fragment):
        return False
    return set(numbers_in(normalized_quote)) == set(numbers_in(fragment))


def numbers_in(text: str | None) -> list[float]:
    """All numbers written in the text, in order ("16,5%" -> 16.5, "1 200 000" -> 1200000.0).

    Space-separated digit groups glue into one number ("5 10" -> 510; accepted). The scale is not
    applied: "2 млрд" -> 2.0.
    """
    if not text:
        return []
    result: list[float] = []
    for match in _NUMBER_RE.finditer(_DASHES_RE.sub("-", text)):
        raw = _NUMBER_SPACES_RE.sub("", match.group()).replace(",", ".")
        try:
            result.append(float(raw))
        except ValueError:
            continue
    return result


def _number_in_quote(quote: str, value: Any) -> bool:
    """True if `value` is None (nothing to compare) or equals one of the numbers in the quote."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    try:
        target = float(value)
    except (TypeError, ValueError):
        return False
    return any(math.isclose(number, target, rel_tol=1e-9) for number in numbers_in(quote))


def annotate_quotes(item: dict[str, Any], text: str) -> float | None:
    """Set `quote_ok` on every claim/event/number of an extraction dict (mutates `item`).

    Elements without a quote get `quote_ok = False` (nothing to verify; they never reach
    forecasts). A claim/event quote shorter than `MIN_QUOTE_LENGTH` is also `False`
    but still counts as "has a quote" in the returned share. A number is `quote_ok` only if its
    quote is found and contains a number equal to `value` (`value = None`: the search only).
    Returns the share of found quotes among elements that have a quote,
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
            min_length = MIN_QUOTE_LENGTH if key in SHORT_QUOTE_LISTS else 0
            ok = quote_found(quote, text, min_length)
            if ok and key == "numbers":
                ok = _number_in_quote(quote, element.get("value"))
            element["quote_ok"] = ok
            if ok:
                found += 1
    if with_quote == 0:
        return None
    return found / with_quote
