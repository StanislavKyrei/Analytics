"""Quick analysis of a channel in `review`: the model suggests role, topics, side and purpose.

The input is the text sample saved by the collector in `channels.quick["sample"]` (the posts
themselves are not stored). The answer is cleaned (a role outside the settings list and topics
outside the taxonomy are dropped) and saved to `channels.quick["suggestion"]`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from core.db.models import Channel
from core.db.settings import get_setting
from core.llm_gateway import LLMBadResponse, LLMRejected, LLMResult, call_llm
from core.prompts import active_prompt
from core.topics import load_topics, topic_codes

logger = logging.getLogger(__name__)

SAMPLE_LIMIT = 50
POST_CLIP = 500
MAX_TOPICS = 5
SIDE_MAX = 200
PURPOSE_MAX = 200
COMMENT_MAX = 500
# One call and one retry after an unusable answer.
MAX_ATTEMPTS = 2


def _clip(value: object, limit: int) -> str | None:
    """Stripped string cut to `limit` characters; None for non-strings and empty strings."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit].rstrip() or None


def clean_suggestion(
    data: dict[str, Any], roles: list[str], topics: list[dict[str, str]]
) -> dict[str, Any]:
    """Keep only what the lists allow: role from `roles`, topic codes from `topics` (<= 5)."""
    allowed = topic_codes(topics)
    by_fold = {r.casefold(): r for r in roles if isinstance(r, str)}
    role = data.get("role")
    role = by_fold.get(role.strip().casefold()) if isinstance(role, str) else None

    chosen: list[str] = []
    raw_topics = data.get("topics")
    for topic in raw_topics if isinstance(raw_topics, list) else []:
        if isinstance(topic, str) and topic.strip() in allowed and topic.strip() not in chosen:
            chosen.append(topic.strip())
    return {
        "role": role,
        "topics": chosen[:MAX_TOPICS],
        "side": _clip(data.get("side"), SIDE_MAX),
        "purpose": _clip(data.get("purpose"), PURPOSE_MAX),
        "comment": _clip(data.get("comment"), COMMENT_MAX),
    }


def build_user(
    channel: Channel,
    sample: list[dict[str, Any]],
    roles: list[str],
    topics: list[dict[str, str]],
) -> str:
    """User message: channel title and description, roles, topics, up to 50 clipped posts."""
    posts = [
        {"date": item.get("date"), "text": (item.get("text") or "")[:POST_CLIP]}
        for item in sample[:SAMPLE_LIMIT]
    ]
    payload = {
        "channel": {"title": channel.title, "description": channel.description},
        "roles": roles,
        "topics": list(topic_codes(topics)),
        "posts": posts,
    }
    return json.dumps(payload, ensure_ascii=False)


def analyze_quick(
    session: Session,
    channel: Channel,
    llm: Callable[..., LLMResult] = call_llm,
) -> dict[str, Any]:
    """Ask the model for suggestions and save them to `channel.quick["suggestion"]` (flush).

    The LLM call is made before any change in the database; the caller commits. Without a
    sample there is no call: `{"no_sample": True}` is saved so the step does not repeat forever.
    An unusable answer is retried once, then `LLMBadResponse` propagates and the channel stays
    without a suggestion. Other gateway errors propagate at once.
    """
    quick = dict(channel.quick or {})
    sample = quick.get("sample") or []
    if not sample:
        suggestion: dict[str, Any] = {"no_sample": True}
    else:
        roles = get_setting(session, "roles", [])
        roles = roles if isinstance(roles, list) else []
        prompt = active_prompt(session, "channel_quick")
        topics = load_topics(session)
        user = build_user(channel, sample, roles, topics)
        result: LLMResult | None = None
        last_error: Exception | None = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                result = llm(
                    session,
                    purpose="channel_quick",
                    priority="daily",
                    system=prompt.text,
                    user=user,
                    items=1,
                )
            except LLMBadResponse as exc:
                last_error = exc
                logger.warning("quick analysis: unusable answer (attempt %d): %s", attempt, exc)
                continue
            if isinstance(result.data, dict):
                break
            last_error = LLMBadResponse("ответ модели не является JSON-объектом")
            logger.warning("quick analysis: answer is not an object (attempt %d)", attempt)
            result = None
        if result is None:
            raise last_error or LLMBadResponse("нет ответа модели")
        suggestion = clean_suggestion(result.data, roles, topics)
        suggestion["cost_usd"] = result.cost_usd
        suggestion["model"] = result.model

    quick["suggestion"] = suggestion
    channel.quick = quick  # a new dict: the JSONB change is detected
    session.flush()
    return suggestion


def quick_analysis_step(
    session: Session,
    max_channels: int = 5,
    llm: Callable[..., LLMResult] = call_llm,
) -> int:
    """Analyze `review` channels whose quick analysis has no suggestion yet; commit per channel.

    An unusable answer (`LLMBadResponse`) or a rejected request (`LLMRejected`) for one channel
    is saved as `suggestion = {"error", "failed_at"}` and the step goes on to the next channel;
    the channel is not picked again until the author presses "Повторить анализ". Other gateway
    errors (`BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError`) propagate and end
    the step.
    """
    kind = func.jsonb_typeof(Channel.quick["suggestion"])
    ids = (
        session.execute(
            select(Channel.id)
            .where(
                Channel.status == "review",
                func.jsonb_typeof(Channel.quick) == "object",
                or_(kind.is_(None), kind == "null"),
            )
            .order_by(Channel.id)
            .limit(max_channels)
        )
        .scalars()
        .all()
    )
    done = 0
    for channel_id in ids:
        channel = session.get(Channel, channel_id)
        try:
            analyze_quick(session, channel, llm)
        except (LLMBadResponse, LLMRejected) as exc:
            logger.warning("quick analysis of channel %s failed: %s", channel_id, exc)
            quick = dict(channel.quick or {})
            quick["suggestion"] = {
                "error": str(exc),
                "failed_at": datetime.now(UTC).isoformat(),
            }
            channel.quick = quick
        session.commit()
        done += 1
    return done
