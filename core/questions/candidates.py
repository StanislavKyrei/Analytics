"""Candidates for linking a forecast to a question, and the forecasts a linking step picks up.

Read-only: nothing here writes to the database.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from core.db.models import CHANNEL_IDLE_STATUSES, Channel, Extraction, Forecast, Post, Question

CANDIDATE_MIN_SIMILARITY = 0.15  # `similarity(question text, forecast text)` threshold
CANDIDATE_LIMIT = 5
CANDIDATE_RESOLVED_DAYS = 30  # a resolved question stays a candidate this long
CANDIDATE_DEADLINE_DAYS = 45  # allowed gap between deadlines
MAX_LINK_ATTEMPTS = 2  # a forecast with this many failed attempts is not picked up again


def question_candidates(
    session: Session,
    text: str,
    deadline: date | None,
    now: datetime,
    exclude: Iterable[int] = (),
) -> list[Question]:
    """Questions a forecast with this text and deadline may be linked to, most similar first.

    Not merged, open or resolved within `CANDIDATE_RESOLVED_DAYS`, text similarity at least
    `CANDIDATE_MIN_SIMILARITY`; deadlines within `CANDIDATE_DEADLINE_DAYS` of each other (a
    missing deadline on either side matches). At most `CANDIDATE_LIMIT`.
    """
    similarity = func.similarity(Question.text, text)
    query = select(Question).where(
        Question.merged_into_id.is_(None),
        or_(
            Question.outcome.is_(None),
            Question.resolved_at >= now - timedelta(days=CANDIDATE_RESOLVED_DAYS),
        ),
        similarity >= CANDIDATE_MIN_SIMILARITY,
    )
    if deadline is not None:
        gap = timedelta(days=CANDIDATE_DEADLINE_DAYS)
        query = query.where(
            or_(
                Question.deadline.is_(None),
                Question.deadline.between(deadline - gap, deadline + gap),
            )
        )
    excluded = list(exclude)
    if excluded:
        query = query.where(Question.id.not_in(excluded))
    return list(
        session.scalars(query.order_by(similarity.desc(), Question.id).limit(CANDIDATE_LIMIT))
    )


def pending_forecasts(session: Session, limit: int, backfill: bool) -> list[Forecast]:
    """Forecasts waiting to be linked to a question, newest posts first.

    Forecasts of current extractions of posts in channels that are not idle (`paused`,
    `archived`, `rejected`: `CHANNEL_IDLE_STATUSES`), without a
    question and with fewer than `MAX_LINK_ATTEMPTS` attempts. `backfill` picks history posts
    (`is_backfill = true`) or the current flow; the step asks for the flow first.
    """
    return list(
        session.scalars(
            select(Forecast)
            .join(Extraction, Extraction.id == Forecast.extraction_id)
            .join(Post, Post.id == Extraction.post_id)
            .join(Channel, Channel.id == Post.channel_id)
            .where(
                Extraction.is_current,
                Forecast.question_id.is_(None),
                Forecast.link_attempts < MAX_LINK_ATTEMPTS,
                Post.is_backfill == backfill,
                Channel.status.notin_(CHANNEL_IDLE_STATUSES),
            )
            .order_by(Post.date.desc(), Forecast.id.desc())
            .limit(limit)
        )
    )
