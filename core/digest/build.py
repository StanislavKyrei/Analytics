"""Building a digest: one LLM call over the posts of a period (P2.md, "Сводка").

`build_digest` collects the input, asks the model for stories, drops everything that is not
backed by the input (foreign post ids, foreign channels, empty positions and stories), sorts
the stories and stores a `Digest`. The caller commits.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Digest
from core.digest.input import collect_input
from core.llm_gateway import LLMBadResponse, LLMResult, call_llm
from core.prompts import active_prompt

logger = logging.getLogger(__name__)

# The period of the very first digest.
DEFAULT_PERIOD = timedelta(hours=24)
# One call and one retry after an unusable answer.
MAX_ATTEMPTS = 2


class DigestSchemaError(ValueError):
    """The model answer does not match the digest schema (message in Russian)."""


class DigestFailed(Exception):
    """The model gave no usable answer after the retry."""


class Position(BaseModel):
    model_config = ConfigDict(extra="ignore")

    channel_id: int
    post_ids: list[int] = Field(default_factory=list)
    text: str = ""


class Story(BaseModel):
    model_config = ConfigDict(extra="ignore")

    key: str = Field(min_length=1)
    title: str = Field(min_length=1)
    what_happened: str | None = None
    positions: list[Position]
    disagreement: str | None = None
    new_vs_previous: str | None = None
    continues: str | None = None


class DigestResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    stories: list[Story]


def parse_digest(data: Any) -> DigestResponse:
    """Validate a model answer; `DigestSchemaError` with a Russian message when it is wrong."""
    if not isinstance(data, dict):
        raise DigestSchemaError("Ответ модели не является JSON-объектом")
    try:
        return DigestResponse.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        raise DigestSchemaError(
            f"Ответ модели не соответствует схеме сводки: {where}: {first['msg']}"
        ) from exc


def period_for(session: Session, now: datetime) -> tuple[datetime, datetime]:
    """From `period_to` of the latest digest (or `now` - 24 h) up to `now`."""
    last = session.execute(
        select(Digest.period_to).order_by(Digest.created_at.desc(), Digest.id.desc()).limit(1)
    ).scalar_one_or_none()
    return (last if last is not None else now - DEFAULT_PERIOD), now


def estimate_input_posts(session: Session, now: datetime) -> int:
    """Number of posts a digest built at `now` would get (no LLM call)."""
    period_from, period_to = period_for(session, now)
    return len(collect_input(session, period_from, period_to)["posts"])


def clean_stories(response: DigestResponse, digest_input: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep only what the input backs, then sort the stories.

    A position keeps the post ids that are in the input (foreign ones are removed); a position
    without such posts or with a channel that is not in the input is removed; a story without
    positions is removed. Order: more distinct channels first, then the newest post of the
    story (dates from the input), then the key.
    """
    post_dates = {p["id"]: datetime.fromisoformat(p["date"]) for p in digest_input["posts"]}
    channel_ids = {int(c) for c in digest_input["channels"]}

    cleaned: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
    for story in response.stories:
        positions = []
        for position in story.positions:
            if position.channel_id not in channel_ids:
                logger.warning(
                    "digest: story %s: channel %s is not in the input, position dropped",
                    story.key,
                    position.channel_id,
                )
                continue
            post_ids = [pid for pid in dict.fromkeys(position.post_ids) if pid in post_dates]
            if len(post_ids) != len(set(position.post_ids)):
                logger.warning("digest: story %s: foreign post ids dropped", story.key)
            if not post_ids:
                continue
            positions.append(position.model_copy(update={"post_ids": post_ids}))
        if not positions:
            logger.warning("digest: story %s has no usable positions, dropped", story.key)
            continue
        channels = {p.channel_id for p in positions}
        newest = max(post_dates[pid] for p in positions for pid in p.post_ids)
        kept = story.model_copy(update={"positions": positions})
        cleaned.append(
            ((-len(channels), -newest.timestamp(), story.key), kept.model_dump(mode="json"))
        )
    cleaned.sort(key=lambda item: item[0])
    return [story for _, story in cleaned]


def build_digest(
    session: Session,
    now: datetime,
    llm: Callable[..., LLMResult] = call_llm,
) -> Digest | None:
    """Build and add (flush) a digest for the period up to `now`.

    Returns None, without an LLM call and without a record, when the period has no posts.
    An unusable answer (bad JSON or schema) is retried once; then `DigestFailed`. Gateway
    errors (`BudgetExceeded`, `PeakHoursDeferred`, other `LLMError`) propagate without retry.
    A digest whose stories are all dropped by the cleaning is still saved (with empty stories),
    otherwise the same period would be sent to the model again on every tick.
    """
    period_from, period_to = period_for(session, now)
    digest_input = collect_input(session, period_from, period_to)
    if not digest_input["posts"]:
        return None

    prompt = active_prompt(session, "digest")
    user = json.dumps(digest_input, ensure_ascii=False)
    total_cost = 0.0
    model = None
    response: DigestResponse | None = None
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = llm(
                session,
                purpose="digest",
                priority="daily",
                system=prompt.text,
                user=user,
                items=len(digest_input["posts"]),
            )
        except LLMBadResponse as exc:
            last_error = exc
            logger.warning("digest: unusable answer (attempt %d): %s", attempt, exc)
            continue
        total_cost += result.cost_usd
        model = result.model
        try:
            response = parse_digest(result.data)
            break
        except DigestSchemaError as exc:
            last_error = exc
            logger.warning("digest: schema error (attempt %d): %s", attempt, exc)
    if response is None:
        raise DigestFailed(f"Не удалось получить сводку от модели: {last_error}") from last_error

    digest = Digest(
        created_at=now,
        period_from=period_from,
        period_to=period_to,
        content={
            "stories": clean_stories(response, digest_input),
            "model": model,
            "input_posts": len(digest_input["posts"]),
        },
        cost_usd=total_cost,
    )
    session.add(digest)
    session.flush()
    return digest
