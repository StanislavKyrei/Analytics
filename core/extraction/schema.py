"""Response schema of base extraction (P2.md, section "Схема базового извлечения")."""

from __future__ import annotations

import copy
import logging
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from core.topics import topic_codes as topic_codes_of

log = logging.getLogger(__name__)

CLAIM_KINDS: tuple[str, ...] = ("fact", "opinion", "rumor", "insider", "forecast", "need")
CLAIM_ORIGINS: tuple[str, ...] = ("own", "named_source", "anonymous_source", "rumor")
CONFIDENCE_MIN = 0
CONFIDENCE_MAX = 6
FORECAST_DEFAULT_CONFIDENCE = 4  # put when the model gave a forecast without confidence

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
    condition: str | None = None  # v3: the condition of the forecast in the author's words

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
    origin: str | None = None  # v3: one of CLAIM_ORIGINS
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

    @field_validator("origin")
    @classmethod
    def _check_origin(cls, v: str | None) -> str | None:
        if v is not None and v not in CLAIM_ORIGINS:
            raise ValueError(
                f"недопустимое происхождение {v!r}; допустимо: {', '.join(CLAIM_ORIGINS)}"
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
    indicator: str | None = None  # v3: code from the indicators block of the request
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


def _norm_country(value: Any) -> str | None:
    """Normalized ISO alpha-2 code (`UK` -> `GB`) or None if the value is not a valid code."""
    if not isinstance(value, str):
        return None
    code = value.strip().upper()
    if code == "UK":
        code = "GB"
    return code if _COUNTRY_RE.match(code) else None


_DATE_ADAPTER = TypeAdapter(date)


def _valid_date(value: Any) -> bool:
    if value is None or (isinstance(value, str) and not value.strip()):
        return True  # blank is turned into null by the models
    try:
        _DATE_ADAPTER.validate_python(value)
    except ValidationError:
        return False
    return True


def _clean_confidence(claim: dict, warnings: list[str]) -> None:
    value = claim.get("confidence")
    cid = claim.get("id")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if value is None:
        pass
    elif isinstance(value, bool) or not isinstance(value, int):
        warnings.append(f"уверенность утверждения {cid} не целое число — убрана")
        value = None
    elif value > CONFIDENCE_MAX or value < CONFIDENCE_MIN:
        limited = min(max(value, CONFIDENCE_MIN), CONFIDENCE_MAX)
        warnings.append(f"уверенность утверждения {cid} = {value} вне шкалы — поставлено {limited}")
        value = limited
    if value is None and claim.get("kind") == "forecast":
        warnings.append(
            f"у прогноза {cid} не было уверенности — поставлено {FORECAST_DEFAULT_CONFIDENCE}"
        )
        value = FORECAST_DEFAULT_CONFIDENCE
    claim["confidence"] = value


def _clean_origin(claim: dict, warnings: list[str]) -> None:
    value = claim.get("origin")
    if value is not None and value not in CLAIM_ORIGINS:
        warnings.append(
            f'происхождение утверждения {claim.get("id")} "{value}" неизвестно — убрано'
        )
        claim["origin"] = None


def _clean_condition(forecast: dict, cid: Any, warnings: list[str]) -> None:
    value = forecast.get("condition")
    if value is None:
        return
    if not isinstance(value, str):
        warnings.append(f"условие прогноза {cid} не строка — убрано")
        forecast["condition"] = None
    elif not value.strip():
        forecast["condition"] = None


def _clean_indicator(number: dict, indicators: Collection[str] | None, warnings: list[str]) -> None:
    value = number.get("indicator")
    if value is None:
        return
    if not isinstance(value, str) or indicators is None or value not in indicators:
        warnings.append(f'индикатор "{value}" не из списка — убран')
        number["indicator"] = None


def _clean_claim(claim: Any, warnings: list[str]) -> dict | None:
    """Cleaned claim, or None if it must be dropped."""
    if not isinstance(claim, dict):
        warnings.append("утверждение не объект — отброшено")
        return None
    kind = claim.get("kind")
    cid = claim.get("id")
    if kind not in CLAIM_KINDS:
        label = cid if cid not in (None, "") else "без id"
        warnings.append(f'утверждение {label} неизвестного вида "{kind}" — отброшено')
        return None
    if cid in (None, "") or claim.get("text") in (None, ""):
        warnings.append(f'утверждение вида "{kind}" без id или текста — отброшено')
        return None
    _clean_confidence(claim, warnings)
    _clean_origin(claim, warnings)
    forecast = claim.get("forecast")
    if isinstance(forecast, dict):
        if not _valid_date(forecast.get("deadline")):
            warnings.append(f'срок прогноза {cid} "{forecast["deadline"]}" — неверная дата, убран')
            forecast["deadline"] = None
        _clean_condition(forecast, cid, warnings)
    return claim


def clean_post(
    raw: dict, topic_codes: Sequence[str], indicators: Collection[str] | None = None
) -> tuple[dict, list[str]]:
    """Soften a raw post element of the model answer before pydantic validation.

    Returns (cleaned copy, Russian warnings). Normalizes country codes, drops topics that are not
    in `topic_codes` (the `topics` setting; `PostExtraction` does not check them again) and claims
    that are not allowed, fixes confidence, nulls invalid dates. The v3 fields are optional: an
    unknown `origin`, a non-string `condition` and an `indicator` not in `indicators` (codes; None =
    no indicators known yet, any value goes to null) become null with a warning. Never raises:
    whatever is still wrong is found by `PostExtraction` validation.
    """
    post = copy.deepcopy(raw)
    warnings: list[str] = []

    countries = post.get("countries")
    if isinstance(countries, list):
        kept = []
        for value in countries:
            code = _norm_country(value)
            if code is None:
                warnings.append(f'страна "{value}" — неверный код, отброшена')
            else:
                kept.append(code)
        post["countries"] = kept

    topics = post.get("topics")
    if isinstance(topics, list):
        kept = []
        for topic in topics:
            if topic in topic_codes:
                kept.append(topic)
            else:
                warnings.append(f'тема "{topic}" не из списка — отброшена')
        post["topics"] = kept

    claims = post.get("claims")
    if isinstance(claims, list):
        cleaned = (_clean_claim(claim, warnings) for claim in claims)
        post["claims"] = [claim for claim in cleaned if claim is not None]

    numbers = post.get("numbers")
    if isinstance(numbers, list):
        for number in numbers:
            if not isinstance(number, dict):
                continue
            if number.get("country") is not None:
                code = _norm_country(number["country"])
                if code is None:
                    warnings.append(f'страна "{number["country"]}" — неверный код, отброшена')
                number["country"] = code
            _clean_indicator(number, indicators, warnings)

    events = post.get("events")
    if isinstance(events, list):
        for event in events:
            if isinstance(event, dict) and not _valid_date(event.get("event_date")):
                warnings.append(f'дата события "{event["event_date"]}" — неверная, убрана')
                event["event_date"] = None

    return post, warnings


@dataclass
class ParsedBatch:
    """Result of `parse_batch`: valid items, requested posts without a usable item, warnings."""

    items: list[PostExtraction] = field(default_factory=list)
    missing: list[int] = field(default_factory=list)
    warnings: dict[int, list[str]] = field(default_factory=dict)


def parse_batch(
    data: dict,
    expected_ids: set[int] | list[int],
    topic_codes: Sequence[str],
    indicators: Collection[str] | None = None,  # codes of the request's indicators block (P12)
) -> ParsedBatch:
    """Softly validate a model response for a batch (items in the order of the response).

    Raises ExtractionSchemaError only if the structure is wrong (not `{"posts": [...]}`).
    A bad element is skipped (logged), an unrequested post is ignored, a repeated `post_id`
    keeps the first element; a requested post without a valid element goes to `missing`.
    """
    if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
        raise ExtractionSchemaError('Ответ должен быть объектом вида {"posts": [...]}.')

    expected = set(expected_ids)
    result = ParsedBatch()
    seen: set[int] = set()
    for raw in data["posts"]:
        raw_id = raw.get("post_id") if isinstance(raw, dict) else None
        if not isinstance(raw_id, int) or isinstance(raw_id, bool):
            log.warning("extraction answer: element without an integer post_id skipped")
            continue
        if raw_id not in expected:
            log.warning("extraction answer: post %s was not requested, ignored", raw_id)
            continue
        if raw_id in seen:
            log.warning("extraction answer: post %s is repeated, the first one is kept", raw_id)
            continue
        seen.add(raw_id)
        cleaned, warnings = clean_post(raw, topic_codes, indicators)
        try:
            item = PostExtraction.model_validate(cleaned)
        except ValidationError as exc:
            log.warning("extraction answer: %s", _format_error(raw_id, exc))
            continue
        result.items.append(item)
        if warnings:
            result.warnings[raw_id] = warnings

    done = {item.post_id for item in result.items}
    ordered = list(expected_ids) if isinstance(expected_ids, list) else sorted(expected)
    result.missing = [post_id for post_id in dict.fromkeys(ordered) if post_id not in done]
    return result


def validate_extraction(
    data: Any, post_id: int, topic_codes: Sequence[str]
) -> tuple[dict, list[str]]:
    """Validate one extraction object (e.g. a hand-edited gold item) the way `parse_batch` does.

    `post_id` is put into the object. Returns (JSON-ready dict, Russian warnings).
    Raises ExtractionSchemaError (Russian text) if what is left after `clean_post` is invalid.
    """
    if not isinstance(data, dict):
        raise ExtractionSchemaError(f"Пост {post_id}: извлечение должно быть объектом.")
    cleaned, warnings = clean_post({**data, "post_id": post_id}, topic_codes)
    try:
        item = PostExtraction.model_validate(cleaned)
    except ValidationError as exc:
        raise ExtractionSchemaError(_format_error(post_id, exc)) from exc
    return item.model_dump(mode="json"), warnings


_ORIGIN_V3 = (
    "  - origin — откуда у автора это утверждение: own — высказывание самого автора канала, "
    "без ссылки на источник; named_source — со ссылкой на названного источника (человек, "
    "ведомство, издание); anonymous_source — «источники сообщают», «инсайдеры», неназванный "
    "источник; rumor — слух или «говорят» без источника, автор сам не уверен в достоверности; "
    "null, если неясно. Инсайдерский прогноз — это kind = forecast и origin = anonymous_source."
)
_CONDITION_V3 = (
    "  - forecast.condition — условие, при котором прогноз сбывается, словами автора "
    "(«если ... то ...»), или null, если автор условия не ставит."
)
_INDICATOR_V3 = (
    " В цифре может быть поле indicator — код из блока индикаторов, если он есть в запросе, "
    "иначе null."
)


def schema_description(topics: Sequence[dict], version: int) -> str:
    """Deterministic Russian schema description (part of the cached prompt prefix).

    `topics` is the `topics` setting; `version` is the version of the extraction prompt. Below
    version 3 the text is the original one, byte for byte (`test_schema_description_hash_unchanged`
    calls it with `DEFAULT_TOPICS`, 2): topics are only codes, comma separated. From version 3 the
    text also describes `claims[].origin`, `forecast.condition` and `numbers[].indicator`, and the
    topics go as a list "code — title: hint".
    """
    kinds = ", ".join(CLAIM_KINDS)
    if version >= 3:
        lines = []
        for topic in topics:
            hint = topic.get("hint") or ""
            lines.append(f"  - {topic['code']} — {topic['title']}" + (f": {hint}" if hint else ""))
        topics_part = "только коды из списка (код — название: подсказка):\n" + "\n".join(lines)
        origin_extra = "\n" + _ORIGIN_V3
        condition_extra = "\n" + _CONDITION_V3
        indicator_extra = _INDICATOR_V3
    else:
        topics_part = f"только из: {', '.join(topic_codes_of(topics))}."
        origin_extra = condition_extra = indicator_extra = ""
    return f"""Формат ответа: один JSON-объект {{"posts": [...]}} — ровно один элемент на каждый пост из запроса, в том же порядке. Никакого текста вне JSON.

Объект поста:
- post_id — число, идентификатор поста из запроса (копируй без изменений).
- skip — true, если пост не нужно разбирать (реклама, розыгрыш, пустой или не по теме), иначе false.
- skip_reason — короткая причина, если skip = true, иначе null. При skip = true остальные поля можно не заполнять.
- summary — краткий итог поста, до 25 слов.
- topics — список тем, {topics_part}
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
  - hedge — оговорка автора дословно ("скорее всего", "возможно"), или null.{origin_extra}
  - forecast — объект только у kind = forecast, у остальных видов его нет или null: {{"deadline_text": срок словами автора или null, "deadline": срок датой ГГГГ-ММ-ДД, вычисленной от даты поста, или null, если срока нет, "criterion": как проверить, что прогноз сбылся}}. У kind = forecast поле confidence обязательно.{condition_extra}
- numbers — список цифр: {{"metric": что измеряется, "country": код страны или null, "period": период ("2026-10", "2026") или null, "value": число, "unit": единица измерения или null, "cited_source": источник цифры или null, "quote": дословная цитата из поста}}.{indicator_extra}
- metrics — объект {{"код метрики": значение}} только для метрик из блока метрик; если метрика к посту не относится, ключа нет; нет метрик — пустой объект.

Правила:
- Все даты — строго в формате ГГГГ-ММ-ДД или null; относительные сроки пересчитывай от даты поста.
- Цитаты — дословные фрагменты текста поста, без перевода и пересказа.
- Не выдумывай: чего нет в посте, того нет в ответе; пустые списки допустимы."""  # noqa: E501
