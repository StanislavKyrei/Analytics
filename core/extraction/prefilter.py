"""Pre-filter before the LLM call (P2.md, item 4): cheap checks that skip a post."""

from __future__ import annotations

import re

MIN_TEXT_LENGTH = 40

_DIGIT_RE = re.compile(r"\d")
_LINK_RE = re.compile(r"https?://|www\.|t\.me/", re.IGNORECASE)
# Narrow ad rule: "erid" is a token of the Russian ad-labelling marker; the bare word
# "реклама" counts only as a whole line (optionally "#", ".", ":"), not inside a phrase
_AD_RE = re.compile(
    r"\berid\b"
    r"|#реклама\b"
    r"|на\s+правах\s+рекламы"
    r"|партн[её]рский\s+пост"
    r"|^[ \t]*реклама[ \t]*[.:]?[ \t\r]*$",
    re.IGNORECASE | re.MULTILINE,
)


def skip_reason(text: str | None) -> str | None:
    """Return a Russian reason to skip the post without an LLM call, or None."""
    stripped = (text or "").strip()
    if _AD_RE.search(stripped):
        return "реклама"
    if (
        len(stripped) < MIN_TEXT_LENGTH
        and not _DIGIT_RE.search(stripped)
        and not _LINK_RE.search(stripped)
    ):
        return "короткий пост без цифр и ссылок"
    return None
