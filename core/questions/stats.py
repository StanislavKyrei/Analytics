"""Question list and its statistics: channel positions, consensus, spread, sides (read only).

Own posts only (`posts.origin_post_id IS NULL`) and visible forecasts (current extraction or with
an outcome). A channel's position on a question is its latest forecast with a probability (by
`posts.date`, then `forecasts.id`); a repeated forecast of the same post is one position.
Consensus is the mean of the adjusted probabilities (`adjusted`) of the positions, spread is their
population standard deviation (0 for one position). Merged questions are hidden.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, Forecast, Post, Question
from core.digest.stories import NO_SIDE_LABEL
from core.forecasts import forecast_status, local_today
from core.questions.store import adjusted

QUESTIONS_PAGE_SIZE = 50
# Status filters work on the question's `deadline` and `outcome` as `forecast_status` does.
QUESTION_STATUSES = ("open", "due", "resolved")
# `deadline`: by deadline (resolved - newest first); `disputed`: spread desc, then channels desc.
QUESTION_SORTS = ("deadline", "disputed")


@dataclass(frozen=True)
class SideStat:
    """Positions of the channels of one side; `code` None is "не задана"."""

    code: str | None
    label: str
    channels: int
    consensus: float | None


@dataclass(frozen=True)
class QuestionStats:
    """`channels` - channels with a position; `consensus` and `spread` are None without one."""

    channels: int
    consensus: float | None
    spread: float | None
    sides: list[SideStat]


@dataclass(frozen=True)
class QuestionRow:
    question: Question
    status: str
    stats: QuestionStats


EMPTY_STATS = QuestionStats(channels=0, consensus=None, spread=None, sides=[])


def check_question_status(status: str | None) -> str | None:
    """Normalize a status filter ('' -> None); unknown status -> ValueError."""
    status = (status or "").strip().lower() or None
    if status is not None and status not in QUESTION_STATUSES:
        raise ValueError(
            "Статус вопроса: один из " + ", ".join(QUESTION_STATUSES) + f", получено {status!r}"
        )
    return status


def check_question_sort(sort: str | None) -> str:
    """Normalize a sort name ('' -> 'deadline'); unknown name -> ValueError."""
    sort = (sort or "").strip().lower() or "deadline"
    if sort not in QUESTION_SORTS:
        raise ValueError(
            "Сортировка вопросов: одна из " + ", ".join(QUESTION_SORTS) + f", получено {sort!r}"
        )
    return sort


def _own_visible(stmt):
    return stmt.where(
        Post.origin_post_id.is_(None), or_(Extraction.is_current, Forecast.outcome.is_not(None))
    )


def _positions(session: Session, *conditions) -> dict[tuple[int, int], tuple[str | None, float]]:
    """Channel positions: (question id, channel id) -> (side code, adjusted p), one query.

    `conditions` narrow the forecasts (they may use `Forecast`, `Post`, `Channel`); only linked
    forecasts with a probability count, the latest one of a pair (by `posts.date`, then id) wins.
    """
    stmt = _own_visible(
        select(
            Forecast.question_id,
            Channel.id,
            Channel.side_code,
            Forecast.probability,
            Forecast.polarity,
        )
        .select_from(Forecast)
        .join(Extraction, Extraction.id == Forecast.extraction_id)
        .join(Post, Post.id == Forecast.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .where(Forecast.question_id.is_not(None), Forecast.probability.is_not(None), *conditions)
    ).order_by(Post.date.desc(), Forecast.id.desc())
    positions: dict[tuple[int, int], tuple[str | None, float]] = {}
    for question_id, channel_id, side_code, probability, polarity in session.execute(stmt):
        value = adjusted(probability, polarity)
        if value is not None:
            # The first row of a pair is the latest one.
            positions.setdefault((question_id, channel_id), (side_code, value))
    return positions


def channel_positions(session: Session, channel_id: int) -> dict[int, float]:
    """Positions of one channel: question id -> adjusted probability of its latest forecast.

    Merged questions are left out (their forecasts moved to the target).
    """
    positions = _positions(
        session,
        Post.channel_id == channel_id,
        Forecast.question_id.in_(select(Question.id).where(Question.merged_into_id.is_(None))),
    )
    return {question_id: value for (question_id, _), (_, value) in positions.items()}


def question_stats(session: Session, question_ids: list[int]) -> dict[int, QuestionStats]:
    """Statistics of the given questions (one query); no positions - `EMPTY_STATS`."""
    if not question_ids:
        return {}
    positions = _positions(session, Forecast.question_id.in_(question_ids))
    values: dict[int, list[float]] = defaultdict(list)
    by_side: dict[int, dict[str | None, list[float]]] = defaultdict(lambda: defaultdict(list))
    for (question_id, _channel_id), (side_code, value) in positions.items():
        values[question_id].append(value)
        by_side[question_id][side_code].append(value)
    result = {}
    for question_id in question_ids:
        points = values.get(question_id)
        if not points:
            result[question_id] = EMPTY_STATS
            continue
        sides = [
            SideStat(code, code or NO_SIDE_LABEL, len(items), statistics.fmean(items))
            for code, items in sorted(
                by_side[question_id].items(), key=lambda item: (item[0] is None, item[0] or "")
            )
        ]
        result[question_id] = QuestionStats(
            channels=len(points),
            consensus=statistics.fmean(points),
            spread=statistics.pstdev(points),
            sides=sides,
        )
    return result


def _list_filter(status: str | None, today):
    """Conditions of the status filter on `questions` (as `forecast_status`)."""
    own_forecast = _own_visible(
        select(Forecast.id)
        .join(Extraction, Extraction.id == Forecast.extraction_id)
        .join(Post, Post.id == Forecast.post_id)
        .where(Forecast.question_id == Question.id)
    ).exists()
    conditions = [Question.merged_into_id.is_(None), own_forecast]
    if status == "resolved":
        conditions.append(Question.outcome.is_not(None))
    elif status == "due":
        conditions += [Question.outcome.is_(None), Question.deadline < today]
    elif status == "open":
        conditions += [Question.outcome.is_(None), Question.deadline >= today]
    return conditions


def question_rows(
    session: Session,
    status: str | None = None,
    sort: str = "deadline",
    page: int = 1,
    now: datetime | None = None,
    page_size: int = QUESTIONS_PAGE_SIZE,
) -> tuple[list[QuestionRow], int]:
    """One page of questions with statistics and the total number of matching questions.

    Questions are not merged and have at least one own visible forecast. `status`: `open`, `due`,
    `resolved` or None (all); `sort`: see `QUESTION_SORTS`. Unknown values - `ValueError`.
    """
    status = check_question_status(status)
    sort = check_question_sort(sort)
    today = local_today(now)
    conditions = _list_filter(status, today)
    total = session.scalar(select(func.count()).select_from(Question).where(*conditions)) or 0
    stmt = select(Question).where(*conditions)
    if status == "resolved":
        stmt = stmt.order_by(Question.resolved_at.desc().nulls_last(), Question.id.desc())
    else:
        stmt = stmt.order_by(Question.deadline.asc().nulls_last(), Question.id)
    offset = (page - 1) * page_size
    if sort == "disputed":
        # The spread is computed in Python, so the order needs all matching questions.
        questions = list(session.scalars(stmt))
        stats = question_stats(session, [q.id for q in questions])
        questions.sort(key=lambda q: (-(stats[q.id].spread or 0.0), -stats[q.id].channels))
        questions = questions[offset : offset + page_size]
    else:
        questions = list(session.scalars(stmt.limit(page_size).offset(offset)))
        stats = question_stats(session, [q.id for q in questions])
    rows = [
        QuestionRow(q, forecast_status(q.outcome, q.deadline, today), stats[q.id])
        for q in questions
    ]
    return rows, total
