"""Channel profile: SQL statistics plus the model's comparison of the actual role with the declared.

`build_profile` reads the statistics (`core.profile.stats`), a sample of up to 30 analyzed posts
with their summaries, asks the model and saves the result to `channels.profile` (stats and the
cleaned answer), `profile_text`, `profile_verdict` and `profile_updated_at`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from core.db.models import CHANNEL_VERDICTS, Channel, Extraction, Post, Prompt
from core.db.settings import get_setting
from core.llm_gateway import LLMBadResponse, LLMRejected, LLMResult, call_llm
from core.profile.stats import channel_stats
from core.prompts import active_prompt

logger = logging.getLogger(__name__)

SAMPLE_SIZE = 30
POST_CLIP = 300
MAX_EXAMPLES = 5
MAX_POINTS = 5
POINT_MAX = 200
NOTE_MAX = 300
ROLE_MAX = 300
TEXT_MAX = 3000
# One call and one retry after an unusable answer.
MAX_ATTEMPTS = 2


def _clip(value: object, limit: int) -> str | None:
    """Stripped string cut to `limit` characters; None for non-strings and empty strings."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:limit].rstrip() or None


def _points(value: object) -> list[str]:
    """Up to MAX_POINTS non-empty clipped strings from a list; anything else gives []."""
    result = []
    for item in value if isinstance(value, list) else []:
        point = _clip(item, POINT_MAX)
        if point and point not in result:
            result.append(point)
    return result[:MAX_POINTS]


def clean_answer(
    data: dict[str, Any], roles: list[str], sample: list[dict[str, Any]]
) -> dict[str, Any]:
    """Keep only what the lists allow.

    - verdict: one of CHANNEL_VERDICTS, else None;
    - suggested_role: from `roles` (case-insensitive, canonical spelling), else None;
    - examples: post_ids inside the sample only (no repeats, <= 5), with the post url.
    """
    verdict = data.get("verdict")
    verdict = verdict.strip().lower() if isinstance(verdict, str) else None
    if verdict not in CHANNEL_VERDICTS:
        verdict = None

    by_fold = {r.casefold(): r for r in roles if isinstance(r, str)}
    role = data.get("suggested_role")
    role = by_fold.get(role.strip().casefold()) if isinstance(role, str) else None

    urls = {item["id"]: item.get("url") for item in sample}
    examples: list[dict[str, Any]] = []
    raw = data.get("examples")
    for item in raw if isinstance(raw, list) else []:
        post_id = item.get("post_id") if isinstance(item, dict) else None
        if isinstance(post_id, bool) or not isinstance(post_id, int) or post_id not in urls:
            continue
        if any(e["post_id"] == post_id for e in examples):
            continue
        examples.append(
            {"post_id": post_id, "url": urls[post_id], "note": _clip(item.get("note"), NOTE_MAX)}
        )
    return {
        "actual_role": _clip(data.get("actual_role"), ROLE_MAX),
        "verdict": verdict,
        "suggested_role": role,
        "text": _clip(data.get("text"), TEXT_MAX),
        "strengths": _points(data.get("strengths")),
        "weaknesses": _points(data.get("weaknesses")),
        "examples": examples[:MAX_EXAMPLES],
    }


def sample_posts(session: Session, channel: Channel, size: int = SAMPLE_SIZE) -> list[dict]:
    """Posts with a current extraction (not skipped), evenly spread over the channel's period.

    Rows: id, date (ISO), url, summary, text (clipped). Deterministic: the same posts give the
    same sample. Fewer than `size` posts are all returned.
    """
    ids = (
        session.execute(
            select(Post.id)
            .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
            .where(Post.channel_id == channel.id, Post.status == "done")
            .order_by(Post.date, Post.id)
        )
        .scalars()
        .all()
    )
    if len(ids) > size:
        ids = [ids[i * len(ids) // size] for i in range(size)]
    if not ids:
        return []
    rows = session.execute(
        select(Post.id, Post.date, Post.url, Post.text, Extraction.data["summary"].astext)
        .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
        .where(Post.id.in_(ids))
        .order_by(Post.date, Post.id)
    ).all()
    return [
        {
            "id": post_id,
            "date": date.isoformat(),
            "url": url,
            "summary": summary or "",
            "text": (body or "")[:POST_CLIP],
        }
        for post_id, date, url, body, summary in rows
    ]


def build_user(
    channel: Channel, roles: list[str], stats: dict[str, Any], sample: list[dict[str, Any]]
) -> str:
    """User message: channel, declared role, role list, statistics and the post sample."""
    payload = {
        "channel": {
            "title": channel.title,
            "description": channel.description,
            "declared_role": channel.role_main,
            "extra_role": channel.role_extra,
        },
        "roles": roles,
        "stats": stats,
        "posts": [{k: item[k] for k in ("id", "date", "summary", "text")} for item in sample],
    }
    return json.dumps(payload, ensure_ascii=False)


def store_profile(session: Session, channel: Channel, profile: dict[str, Any]) -> None:
    """Write the profile and the derived columns (flush). A repeat overwrites, never duplicates."""
    answer = profile.get("answer") or {}
    channel.profile = profile  # a new dict: the JSONB change is detected
    channel.profile_text = answer.get("text")
    channel.profile_verdict = answer.get("verdict")
    channel.profile_updated_at = datetime.now(UTC)
    session.flush()


def build_profile(
    session: Session,
    channel: Channel,
    llm: Callable[..., LLMResult] = call_llm,
    *,
    prompt: Prompt | None = None,
    purpose: str = "profile",
    store: bool = True,
) -> dict[str, Any]:
    """Build and save the profile of the channel (flush); the caller commits.

    `prompt` is a version of the profile prompt (the active one when None); `purpose` goes to the
    gateway (`profile_trial` for trial runs). With `store=False` the profile is only returned:
    the channel is not changed.

    `channel.profile` keys: stats (see `channel_stats`), answer (cleaned model answer: actual_role,
    verdict, suggested_role, text, strengths, weaknesses, examples; None without a sample),
    sample_ids, model, cost_usd, error (only for a failed build, see `profile_step`).
    The LLM call is made before any change in the database. Without analyzed posts there is no
    call: the profile holds only the statistics. An unusable answer is retried once, then
    `LLMBadResponse` propagates; other gateway errors propagate at once.
    """
    stats = channel_stats(session, channel)
    sample = sample_posts(session, channel)
    profile: dict[str, Any] = {
        "stats": stats,
        "answer": None,
        "sample_ids": [item["id"] for item in sample],
        "model": None,
        "cost_usd": 0.0,
    }
    if sample:
        roles = get_setting(session, "roles", [])
        roles = roles if isinstance(roles, list) else []
        if prompt is None:
            prompt = active_prompt(session, "profile")
        user = build_user(channel, roles, stats, sample)
        result: LLMResult | None = None
        answer: dict[str, Any] | None = None
        last_error: Exception | None = None
        cost = 0.0
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                result = llm(
                    session,
                    purpose=purpose,
                    priority="daily",
                    system=prompt.text,
                    user=user,
                    items=1,
                )
            except LLMBadResponse as exc:
                last_error = exc
                logger.warning("profile: unusable answer (attempt %d): %s", attempt, exc)
                continue
            cost += result.cost_usd
            if not isinstance(result.data, dict):
                last_error = LLMBadResponse("ответ модели не является JSON-объектом")
                logger.warning("profile: answer is not an object (attempt %d)", attempt)
                continue
            answer = clean_answer(result.data, roles, sample)
            # With a declared role the verdict is required; the text is always required.
            if answer["text"] and (answer["verdict"] or channel.role_main is None):
                break
            last_error = LLMBadResponse("в ответе нет вердикта или текста вывода")
            logger.warning("profile: answer without verdict or text (attempt %d)", attempt)
            answer = None
        if answer is None or result is None:
            raise last_error or LLMBadResponse("нет ответа модели")
        profile.update(answer=answer, model=result.model, cost_usd=round(cost, 6))
    if store:
        store_profile(session, channel, profile)
    return profile


def profile_step(
    session: Session,
    max_channels: int = 5,
    llm: Callable[..., LLMResult] = call_llm,
) -> int:
    """Build profiles of `active` channels without one; commit per channel.

    A channel qualifies when its history is finished (status `active`), no post waits for
    extraction (`new`) and `profile` is empty. A channel whose answer stayed unusable
    (`LLMBadResponse`) or was rejected by the API (`LLMRejected`) gets a profile with the
    statistics and `error` (it is not retried every tick; "recalculate" fixes it). Other gateway
    errors (`BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError`) propagate and end
    the step.
    """
    pending = select(Post.id).where(Post.channel_id == Channel.id, Post.status == "new").exists()
    kind = func.jsonb_typeof(Channel.profile)  # NULL for SQL NULL, 'null' for JSON null
    ids = (
        session.execute(
            select(Channel.id)
            .where(Channel.status == "active", or_(kind.is_(None), kind == "null"), ~pending)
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
            build_profile(session, channel, llm)
        except (LLMBadResponse, LLMRejected) as exc:
            logger.warning("profile of channel %s failed: %s", channel_id, exc)
            profile = {
                "stats": channel_stats(session, channel),
                "answer": None,
                "sample_ids": [],
                "model": None,
                "cost_usd": 0.0,
                "error": str(exc),
            }
            store_profile(session, channel, profile)
        session.commit()
        done += 1
    return done
