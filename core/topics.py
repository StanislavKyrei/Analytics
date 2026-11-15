"""Topics list of the extraction schema: the `topics` setting with a default in code.

Topics are data (the `topics` key of `settings`, edited on `/settings`), not code: a new topic
needs no deploy. The default below is the same six topics the migration `0018` puts in the base.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from core.db.settings import get_setting

TOPICS_KEY = "topics"

DEFAULT_TOPICS: list[dict[str, str]] = [
    {
        "code": "sanctions_trade",
        "title": "Санкции и торговля",
        "hint": (
            "санкции, торговля, пошлины, "
            "экспортный и импортный контроль, торговые соглашения и споры"
        ),
    },
    {
        "code": "money_markets",
        "title": "Деньги и рынки",
        "hint": (
            "валюты, ставки, инфляция, центральные банки, облигации, акции, долг, банки, бюджет"
        ),
    },
    {
        "code": "war_security",
        "title": "Война и безопасность",
        "hint": (
            "войны, вооружённые конфликты, оборона, оружие, разведка, переговоры о безопасности"
        ),
    },
    {
        "code": "energy_commodities",
        "title": "Энергия и сырьё",
        "hint": (
            "нефть, газ, уголь, электроэнергия, металлы, зерно и другие сырьевые товары, "
            "их цены и поставки"
        ),
    },
    {
        "code": "politics",
        "title": "Политика",
        "hint": (
            "выборы, правительства, внутренняя и внешняя политика, "
            "дипломатия, международные организации"
        ),
    },
    {
        "code": "other",
        "title": "Другое",
        "hint": "всё остальное, что относится к теме, но не подходит ни под один пункт выше",
    },
]


def _copy_default() -> list[dict[str, str]]:
    return [dict(topic) for topic in DEFAULT_TOPICS]


def load_topics(session: Session) -> list[dict[str, str]]:
    """Topics `[{"code", "title", "hint"}]` from the `topics` setting.

    A bad value (not a list, or nothing usable in it) gives `DEFAULT_TOPICS`; a bad row (not an
    object, no non-empty string `code` or `title`) is skipped; `hint` is optional (""); a repeated
    code keeps the first row.
    """
    value: Any = get_setting(session, TOPICS_KEY)
    if not isinstance(value, list):
        return _copy_default()
    topics: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in value:
        if not isinstance(row, dict):
            continue
        code, title, hint = row.get("code"), row.get("title"), row.get("hint")
        if not isinstance(code, str) or not code.strip():
            continue
        if not isinstance(title, str) or not title.strip():
            continue
        code = code.strip()
        if code in seen:
            continue
        seen.add(code)
        topics.append(
            {
                "code": code,
                "title": title.strip(),
                "hint": hint.strip() if isinstance(hint, str) else "",
            }
        )
    return topics or _copy_default()


def topic_codes(topics: list[dict[str, str]]) -> tuple[str, ...]:
    """Codes of the topics in the order of the list."""
    return tuple(topic["code"] for topic in topics)
