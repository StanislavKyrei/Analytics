"""Outcome hint step (P11, "Подсказка исходов"): the model suggests an outcome of a due question.

A question whose deadline has passed and which has no outcome gets a hint: posts found by the
words of the question (full-text search over `posts.search`) go to the model as evidence, the
model answers `yes` / `no` / `unclear` with the post ids it relied on. The hint is only saved in
`questions.hint`; the outcome is never set here, the author accepts the hint by hand.

The answer is data: `post_ids` are checked against the evidence, a foreign id is dropped, an
unknown `outcome` makes the answer unusable. Library functions only `flush`/read; the step
commits. The LLM is called before any change in the base.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, Forecast, Post, Question
from core.db.settings import get_setting
from core.forecasts import local_today
from core.llm_gateway import LLMBadResponse, LLMRejected, LLMResult, call_llm
from core.prompts import active_prompt

logger = logging.getLogger(__name__)

OUTCOME_HINT_ENABLED_KEY = "outcome_hint_enabled"
HINTS_PER_DAY_KEY = "outcome_hints_per_day"
HINTS_PER_DAY_DEFAULT = 10
HINT_OUTCOMES = ("yes", "no", "unclear")
# A question with a fresher hint (`hint_at`) is not taken again.
HINT_REPEAT_AFTER = timedelta(days=7)
HINT_WINDOW = timedelta(hours=24)
# Evidence: posts up to this many, words of the question up to this many (length >= WORD_MIN).
EVIDENCE_MAX = 12
QUERY_WORDS_MAX = 12
WORD_MIN = 4
# Posts are looked for up to this many days after the deadline.
AFTER_DEADLINE_DAYS = 14
NO_EVIDENCE_REASON = "Нет постов по теме"
# Calls per step run (one retry of an unusable answer).
MAX_ATTEMPTS = 2
ERROR_MAX = 500
REASON_MAX = 1000

_WORD_RE = re.compile(r"[^\W_]+")


class HintSchemaError(ValueError):
    """The model answer is not the `{"outcome": ..., ...}` object (message in Russian)."""


def _query_words(*texts: str | None) -> list[str]:
    """Up to `QUERY_WORDS_MAX` distinct words of `WORD_MIN` letters or more, in text order."""
    words: list[str] = []
    for text in texts:
        for word in _WORD_RE.findall(text or ""):
            word = word.casefold()
            if len(word) >= WORD_MIN and word not in words:
                words.append(word)
                if len(words) >= QUERY_WORDS_MAX:
                    return words
    return words


def _items(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = data.get(key)
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _evidence_item(post: Post, channel: Channel, data: dict[str, Any]) -> dict[str, Any]:
    """One evidence entry: summary, claims except forecasts, events and numbers with `quote_ok`."""
    return {
        "post_id": post.id,
        "date": post.date.astimezone(UTC).date().isoformat(),
        "channel": channel.title or channel.username,
        "summary": data.get("summary") if isinstance(data.get("summary"), str) else "",
        "claims": [
            {"kind": c.get("kind"), "text": c.get("text")}
            for c in _items(data, "claims")
            if c.get("kind") != "forecast"
        ],
        "events": [
            {
                "who": e.get("who"),
                "action": e.get("action"),
                "whom": e.get("whom"),
                "place": e.get("place"),
                "event_date": e.get("event_date"),
                "quote": e.get("quote"),
            }
            for e in _items(data, "events")
            if e.get("quote_ok") is True
        ],
        "numbers": [
            {
                "metric": n.get("metric"),
                "country": n.get("country"),
                "period": n.get("period"),
                "value": n.get("value"),
                "unit": n.get("unit"),
                "quote": n.get("quote"),
            }
            for n in _items(data, "numbers")
            if n.get("quote_ok") is True
        ],
    }


def hint_evidence(session: Session, question: Question) -> list[dict[str, Any]]:
    """Posts that may show how the question ended; at most `EVIDENCE_MAX`, best match first.

    Posts of status `done` with a current extraction without `skip`, found by
    `posts.search @@ (websearch_to_tsquery('russian', q) || websearch_to_tsquery('english', q))`
    where `q` is the words of the question text and criterion joined by `or`. The post date is
    from the earliest post with a forecast of the question to `deadline + AFTER_DEADLINE_DAYS`
    (inclusive); the order is `ts_rank` descending (then newer posts, then id). Empty when the
    question has no forecasts or no usable words. Read only.
    """
    words = _query_words(question.text, question.criterion)
    if not words:
        return []
    start = session.scalar(
        select(func.min(Post.date))
        .join(Forecast, Forecast.post_id == Post.id)
        .where(Forecast.question_id == question.id)
    )
    if start is None:
        return []
    q = " or ".join(words)
    tsquery = func.websearch_to_tsquery("russian", q).op("||")(
        func.websearch_to_tsquery("english", q)
    )
    conditions = [
        Post.status == "done",
        Post.search.op("@@")(tsquery),
        Post.date >= start,
        func.coalesce(Extraction.data["skip"].astext, "false") != "true",
    ]
    if question.deadline is not None:
        end = datetime.combine(
            question.deadline + timedelta(days=AFTER_DEADLINE_DAYS + 1), time.min, tzinfo=UTC
        )
        conditions.append(Post.date < end)
    rows = session.execute(
        select(Post, Channel, Extraction.data)
        .join(Extraction, and_(Extraction.post_id == Post.id, Extraction.is_current))
        .join(Channel, Channel.id == Post.channel_id)
        .where(*conditions)
        .order_by(func.ts_rank(Post.search, tsquery).desc(), Post.date.desc(), Post.id.desc())
        .limit(EVIDENCE_MAX)
    ).all()
    return [_evidence_item(post, channel, data or {}) for post, channel, data in rows]


def parse_hint(data: Any, evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate the model answer against the evidence: `{"outcome", "post_ids", "reason"}`.

    `HintSchemaError` when the answer is not an object or `outcome` is not `yes` / `no` /
    `unclear`. A `post_id` that is not the id of an evidence post (or a repeat) is dropped with a
    `log.warning`; `post_ids` that is not a list is empty; a missing `reason` is an empty string.
    """
    if not isinstance(data, dict):
        raise HintSchemaError("Ответ модели не является JSON-объектом")
    outcome = data.get("outcome")
    if not isinstance(outcome, str) or outcome not in HINT_OUTCOMES:
        raise HintSchemaError("Поле outcome должно быть yes, no или unclear")
    known = {item["post_id"] for item in evidence}
    post_ids: list[int] = []
    raw_ids = data.get("post_ids")
    for post_id in raw_ids if isinstance(raw_ids, list) else []:
        if isinstance(post_id, bool) or not isinstance(post_id, int) or post_id not in known:
            logger.warning("outcome_hint: post_id %r is not in the evidence, dropped", post_id)
            continue
        if post_id not in post_ids:
            post_ids.append(post_id)
    reason = data.get("reason")
    reason = reason.strip()[:REASON_MAX] if isinstance(reason, str) else ""
    return {"outcome": outcome, "post_ids": post_ids, "reason": reason}


def build_hint_input(question: Question, evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """Model input `{"question": {text, criterion, deadline}, "evidence": [...]}`."""
    return {
        "question": {
            "text": question.text,
            "criterion": question.criterion,
            "deadline": question.deadline.isoformat() if question.deadline else None,
        },
        "evidence": evidence,
    }


def _per_day(session: Session) -> int:
    value = get_setting(session, HINTS_PER_DAY_KEY, HINTS_PER_DAY_DEFAULT)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return HINTS_PER_DAY_DEFAULT
    return value


def _next_question(session: Session, now: datetime, today: date) -> Question | None:
    """The due question with the oldest deadline that may get a hint now; None when none."""
    has_forecasts = exists().where(Forecast.question_id == Question.id)
    return session.scalars(
        select(Question)
        .where(
            Question.merged_into_id.is_(None),
            Question.outcome.is_(None),
            Question.deadline < today,
            or_(Question.hint_at.is_(None), Question.hint_at < now - HINT_REPEAT_AFTER),
            has_forecasts,
        )
        .order_by(Question.deadline, Question.id)
        .limit(1)
    ).first()


def _ask_model(
    session: Session,
    system: str,
    hint_input: dict[str, Any],
    evidence: list[dict[str, Any]],
    llm: Callable[..., LLMResult],
) -> tuple[dict[str, Any], str]:
    """Call the model; one retry after an unusable answer. Returns the hint and the model name.

    Raises `HintSchemaError`/`LLMBadResponse` (after `MAX_ATTEMPTS`) and `LLMRejected` (no
    retry: the same request is rejected again). Gateway errors of other kinds propagate.
    """
    user = json.dumps(hint_input, ensure_ascii=False)
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = llm(
                session,
                purpose="outcome_hint",
                priority="daily",
                system=system,
                user=user,
                items=1,
            )
        except LLMBadResponse as exc:
            last_error = exc
            logger.warning("outcome_hint: unusable answer (attempt %d): %s", attempt, exc)
            continue
        try:
            return parse_hint(result.data, evidence), result.model
        except HintSchemaError as exc:
            last_error = exc
            logger.warning("outcome_hint: schema error (attempt %d): %s", attempt, exc)
    assert last_error is not None
    raise last_error


def outcome_hint_step(
    session: Session,
    llm: Callable[..., LLMResult] = call_llm,
    now: datetime | None = None,
) -> int:
    """Suggest an outcome for one due question. Returns 1 when a hint was saved, else 0.

    The first action is the `settings.outcome_hint_enabled` check: off (the default) -> 0, nothing
    read, no call. At most `settings.outcome_hints_per_day` (10) questions get a hint per rolling
    24 hours (`hint_at`); one question per run. A question is taken when it is not merged, has no
    outcome, `deadline` before today (`APP_TZ`), forecasts, and no `hint_at` newer than
    `HINT_REPEAT_AFTER`; the oldest deadline first. Without evidence (`hint_evidence`) the hint is
    `unclear` ("Нет постов по теме") with no call. An unusable answer (`LLMBadResponse`, schema,
    `LLMRejected`) is saved as `hint = {"error": ...}`; every outcome of the call sets
    `hint_at = now`, so the next ticks do not pay again. `BudgetExceeded`, `PeakHoursDeferred`,
    `LLMAuthError`, `LLMError` propagate: nothing is written. The question outcome is never set.
    Commits.
    """
    if get_setting(session, OUTCOME_HINT_ENABLED_KEY, False) is not True:
        return 0
    now = now or datetime.now(UTC)
    limit = _per_day(session)
    used = session.scalar(
        select(func.count()).select_from(Question).where(Question.hint_at >= now - HINT_WINDOW)
    )
    if used >= limit:
        return 0
    question = _next_question(session, now, local_today(now))
    if question is None:
        return 0

    evidence = hint_evidence(session, question)
    if not evidence:
        question.hint = {
            "outcome": "unclear",
            "post_ids": [],
            "reason": NO_EVIDENCE_REASON,
            "at": now.isoformat(),
        }
        question.hint_at = now
        session.commit()
        logger.info("outcome_hint: question %s has no evidence, no call", question.id)
        return 1

    prompt = active_prompt(session, "outcome_hint")
    try:
        hint, model = _ask_model(
            session, prompt.text, build_hint_input(question, evidence), evidence, llm
        )
    except (LLMBadResponse, LLMRejected, HintSchemaError) as exc:
        question.hint = {"error": str(exc)[:ERROR_MAX]}  # a new object: the JSONB change is seen
        question.hint_at = now
        session.commit()
        logger.warning("outcome_hint: question %s failed: %s", question.id, exc)
        return 0

    question.hint = {**hint, "model": model, "at": now.isoformat()}
    question.hint_at = now
    session.commit()
    logger.info("outcome_hint: question %s: hint %s saved", question.id, hint["outcome"])
    return 1
