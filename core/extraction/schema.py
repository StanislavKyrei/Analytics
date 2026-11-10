"""Response schema of base extraction (P2.md, section "Схема базового извлечения")."""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

TOPICS: tuple[str, ...] = (
    "sanctions_trade",
    "money_markets",
    "war_security",
    "energy_commodities",
    "politics",
    "other",
)
CLAIM_KINDS: tuple[str, ...] = ("fact", "opinion", "rumor", "insider", "forecast", "need")
CONFIDENCE_MIN = 0
CONFIDENCE_MAX = 6

_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")  # "EU" matches too


class ExtractionSchemaError(ValueError):
    """Model response does not match the extraction schema (message is in Russian)."""


def _none_to_default(value: Any, default: Any) -> Any:
    return default if value is None else value


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore")


class Event(_Base):
    who: str = ""
    action: str = ""
    whom: str | None = None
    place: str | None = None
    event_date: date | None = None
    quote: str = ""

    @field_validator("who", "action", "quote", mode="before")
    @classmethod
    def _str_default(cls, v: Any) -> Any:
        return _none_to_default(v, "")

    @field_validator("event_date", mode="before")
    @classmethod
    def _date_blank(cls, v: Any) -> Any:
        return None if isinstance(v, str) and not v.strip() else v


class Forecast(_Base):
    deadline_text: str | None = None
    deadline: date | None = None
    criterion: str | None = None

    @field_validator("deadline", mode="before")
    @classmethod
    def _date_blank(cls, v: Any) -> Any:
        return None if isinstance(v, str) and not v.strip() else v


class Claim(_Base):
    id: str
    kind: str
    text: str
    quote: str = ""
    because: list[str] = Field(default_factory=list)
    source_cited: str | None = None
    confidence: int | None = Field(default=None, ge=CONFIDENCE_MIN, le=CONFIDENCE_MAX)
    hedge: str | None = None
    forecast: Forecast | None = None

    @field_validator("id", mode="before")
    @classmethod
    def _id_str(cls, v: Any) -> Any:
        return str(v) if isinstance(v, int) and not isinstance(v, bool) else v

    @field_validator("quote", mode="before")
    @classmethod
    def _quote_default(cls, v: Any) -> Any:
        return _none_to_default(v, "")

    @field_validator("because", mode="before")
    @classmethod
    def _because_default(cls, v: Any) -> Any:
        return _none_to_default(v, [])

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, v: str) -> str:
        if v not in CLAIM_KINDS:
            raise ValueError(
                f"недопустимый вид утверждения {v!r}; допустимо: {', '.join(CLAIM_KINDS)}"
            )
        return v

    @model_validator(mode="after")
    def _check_forecast(self) -> Claim:
        if self.kind != "forecast":
            # forecast block is meaningful only for kind=forecast: drop it silently
            self.forecast = None
        elif self.confidence is None:
            raise ValueError("у утверждения вида forecast обязательна уверенность confidence (0-6)")
        return self


class NumberItem(_Base):
    metric: str = ""
    country: str | None = None
    period: str | None = None
    value: float | None = None
    unit: str | None = None
    cited_source: str | None = None
    quote: str = ""

    @field_validator("metric", "quote", mode="before")
    @classmethod
    def _str_default(cls, v: Any) -> Any:
        return _none_to_default(v, "")

    @field_validator("period", mode="before")
    @classmethod
    def _period_str(cls, v: Any) -> Any:
        return str(v) if isinstance(v, int) and not isinstance(v, bool) else v

    @field_validator("country")
    @classmethod
    def _check_country(cls, v: str | None) -> str | None:
        if v is not None and not _COUNTRY_RE.match(v):
            raise ValueError(f"недопустимый код страны {v!r}; нужен ISO alpha-2 заглавными или EU")
        return v


class PostExtraction(_Base):
    post_id: int
    skip: bool = False
    skip_reason: str | None = None
    summary: str = ""
    topics: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    events: list[Event] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)
    numbers: list[NumberItem] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)

    @field_validator("summary", mode="before")
    @classmethod
    def _summary_default(cls, v: Any) -> Any:
        return _none_to_default(v, "")

    @field_validator(
        "topics", "countries", "entities", "events", "claims", "numbers", mode="before"
    )
    @classmethod
    def _list_default(cls, v: Any) -> Any:
        return _none_to_default(v, [])

    @field_validator("metrics", mode="before")
    @classmethod
    def _metrics_default(cls, v: Any) -> Any:
        return _none_to_default(v, {})

    @field_validator("topics")
    @classmethod
    def _check_topics(cls, v: list[str]) -> list[str]:
        for topic in v:
            if topic not in TOPICS:
                raise ValueError(f"недопустимая тема {topic!r}; допустимо: {', '.join(TOPICS)}")
        return v

    @field_validator("countries")
    @classmethod
    def _check_countries(cls, v: list[str]) -> list[str]:
        for code in v:
            if not _COUNTRY_RE.match(code):
                raise ValueError(
                    f"недопустимый код страны {code!r}; нужен ISO alpha-2 заглавными или EU"
                )
        return v


def _format_loc(loc: tuple[Any, ...]) -> str:
    return ".".join(str(part) for part in loc) or "(объект)"


def _format_error(post_id: Any, exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        msg = str(err["msg"]).removeprefix("Value error, ")
        if err["type"] == "missing":
            msg = "поле обязательно, но отсутствует"
        elif not err["type"].startswith("value_error"):
            msg = f"неверное значение или тип ({msg})"
        parts.append(f"поле {_format_loc(err['loc'])}: {msg}")
    return f"Пост {post_id}: " + "; ".join(parts)


def parse_batch(data: dict, expected_ids: set[int] | list[int]) -> list[PostExtraction]:
    """Validate a model response for a batch. Returns items in the order of the response.

    Raises ExtractionSchemaError if the structure is wrong, an item is invalid,
    a requested post is missing, or an unrequested/duplicate post is present.
    """
    if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
        raise ExtractionSchemaError('Ответ должен быть объектом вида {"posts": [...]}.')

    expected = set(expected_ids)
    items: list[PostExtraction] = []
    seen: set[int] = set()
    for raw in data["posts"]:
        raw_id = raw.get("post_id") if isinstance(raw, dict) else None
        if not isinstance(raw, dict):
            raise ExtractionSchemaError("Элемент списка posts должен быть объектом.")
        try:
            item = PostExtraction.model_validate(raw)
        except ValidationError as exc:
            raise ExtractionSchemaError(_format_error(raw_id, exc)) from exc
        if item.post_id in seen:
            raise ExtractionSchemaError(
                f"Пост {item.post_id} встречается в ответе больше одного раза."
            )
        seen.add(item.post_id)
        items.append(item)

    extra = sorted(seen - expected)
    if extra:
        raise ExtractionSchemaError(
            "В ответе есть посты, которых не было в запросе: " + ", ".join(map(str, extra)) + "."
        )
    missing = sorted(expected - seen)
    if missing:
        raise ExtractionSchemaError(
            "В ответе нет постов из запроса: " + ", ".join(map(str, missing)) + "."
        )
    return items


def schema_description() -> str:
    """Deterministic Russian schema description (part of the cached prompt prefix)."""
    topics = ", ".join(TOPICS)
    kinds = ", ".join(CLAIM_KINDS)
    return f"""Формат ответа: один JSON-объект {{"posts": [...]}} — ровно один элемент на каждый пост из запроса, в том же порядке. Никакого текста вне JSON.

Объект поста:
- post_id — число, идентификатор поста из запроса (копируй без изменений).
- skip — true, если пост не нужно разбирать (реклама, розыгрыш, пустой или не по теме), иначе false.
- skip_reason — короткая причина, если skip = true, иначе null. При skip = true остальные поля можно не заполнять.
- summary — краткий итог поста, до 25 слов.
- topics — список тем, только из: {topics}.
- countries — список стран: код ISO 3166 alpha-2 заглавными буквами (RU, CN, US) или EU для Евросоюза.
- entities — список имён и названий (организации, персоны, площадки) в том виде, как они приняты.
- events — список событий: {{"who": кто, "action": что сделал, "whom": над кем или null, "place": где или null, "event_date": дата события в формате ГГГГ-ММ-ДД или null, "quote": дословная цитата из поста}}.
- claims — список утверждений:
  - id — короткий идентификатор в пределах поста: "c1", "c2", ...
  - kind — вид, только из: {kinds}.
  - text — одна мысль своими словами, до 25 слов.
  - quote — дословная цитата из поста, подтверждающая утверждение.
  - because — список id других утверждений этого поста, на которые опирается это (пустой список, если нет).
  - source_cited — на кого или что ссылается автор поста, или null.
  - confidence — целое число от 0 до 6: насколько уверенно автор поста выражает утверждение (по шкале уверенности).
  - hedge — оговорка автора дословно ("скорее всего", "возможно"), или null.
  - forecast — объект только у kind = forecast, у остальных видов его нет или null: {{"deadline_text": срок словами автора или null, "deadline": срок датой ГГГГ-ММ-ДД, вычисленной от даты поста, или null, если срока нет, "criterion": как проверить, что прогноз сбылся}}. У kind = forecast поле confidence обязательно.
- numbers — список цифр: {{"metric": что измеряется, "country": код страны или null, "period": период ("2026-10", "2026") или null, "value": число, "unit": единица измерения или null, "cited_source": источник цифры или null, "quote": дословная цитата из поста}}.
- metrics — объект {{"код метрики": значение}} только для метрик из блока метрик; если метрика к посту не относится, ключа нет; нет метрик — пустой объект.

Правила:
- Все даты — строго в формате ГГГГ-ММ-ДД или null; относительные сроки пересчитывай от даты поста.
- Цитаты — дословные фрагменты текста поста, без перевода и пересказа.
- Не выдумывай: чего нет в посте, того нет в ответе; пустые списки допустимы."""  # noqa: E501
