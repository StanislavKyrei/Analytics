"""Forecasts: confidence level -> probability, statuses, outcomes, lists and channel rating.

Lists and the rating use only forecasts of current extractions (`extractions.is_current`);
forecasts of replaced extractions stay in the table but are ignored (P2.md, item 10).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from core.config import get_settings
from core.db.models import FORECAST_OUTCOMES, Channel, Extraction, Forecast, Post

FORECAST_STATUSES = ("open", "due", "resolved", "unverifiable")
# A channel's Brier score is shown from this number of rated forecasts.
MIN_RATED = 10
# Smoothing strength: the channel mean is pulled to the all-channels mean as if k extra forecasts.
SMOOTHING_K = 10
DEFAULT_PAGE_SIZE = 50


def probability_for(level: int | None, scale: Iterable[dict[str, Any]] | None) -> float | None:
    """Probability for a confidence level by `settings.confidence_scale`.

    `scale` is a list of `{"level", "hedges", "probability"}`. Returns None when the level is
    empty or not in the scale (the forecast is then stored without probability).
    """
    if level is None or isinstance(level, bool) or not scale:
        return None
    for row in scale:
        if row.get("level") == level:
            probability = row.get("probability")
            return None if probability is None else float(probability)
    return None


# --- statuses ---


def local_today(now: datetime | None = None) -> date:
    """Current date in the app time zone (`APP_TZ`); `now` is for tests."""
    tz = ZoneInfo(get_settings().app_tz)
    return (now or datetime.now(tz)).astimezone(tz).date()


def forecast_status(outcome: str | None, deadline: date | None, today: date) -> str:
    """Status of a forecast.

    resolved: has an outcome (yes/no/void); unverifiable: no outcome and no deadline;
    due: no outcome, deadline before today; open: no outcome, deadline today or later.
    """
    if outcome is not None:
        return "resolved"
    if deadline is None:
        return "unverifiable"
    return "due" if deadline < today else "open"


def check_status(status: str | None) -> str | None:
    """Normalize a status filter ('' -> None); unknown status -> ValueError."""
    status = (status or "").strip().lower() or None
    if status is not None and status not in FORECAST_STATUSES:
        raise ValueError(
            "Статус прогноза: один из " + ", ".join(FORECAST_STATUSES) + f", получено {status!r}"
        )
    return status


# --- outcomes ---


def set_outcome(session: Session, forecast_id: int, outcome: str | None) -> Forecast:
    """Set the outcome (yes/no/void) and `resolved_at` = now (UTC); None clears both.

    Unknown forecast -> LookupError, unknown outcome -> ValueError. Flushes; the caller commits.
    """
    if outcome is not None and outcome not in FORECAST_OUTCOMES:
        raise ValueError(
            "Исход прогноза: один из " + ", ".join(FORECAST_OUTCOMES) + f", получено {outcome!r}"
        )
    forecast = session.get(Forecast, forecast_id)
    if forecast is None:
        raise LookupError(f"Прогноз с id {forecast_id} не найден")
    forecast.outcome = outcome
    forecast.resolved_at = None if outcome is None else datetime.now(UTC)
    session.flush()
    return forecast


# --- lists ---


@dataclass(frozen=True)
class ForecastRow:
    """A forecast with its post and channel username (for lists)."""

    forecast: Forecast
    post: Post  # `post.url` is the link to the source post
    channel_id: int
    channel_username: str | None
    status: str


def _current_forecasts() -> Select:
    return (
        select(Forecast, Post, Channel.id, Channel.username)
        .join(Extraction, (Extraction.id == Forecast.extraction_id) & Extraction.is_current)
        .join(Post, Post.id == Forecast.post_id)
        .join(Channel, Channel.id == Post.channel_id)
    )


def _filtered(stmt: Select, channel_id: int | None, status: str | None, today: date) -> Select:
    if channel_id is not None:
        stmt = stmt.where(Post.channel_id == channel_id)
    no_outcome = Forecast.outcome.is_(None)
    if status == "resolved":
        stmt = stmt.where(Forecast.outcome.is_not(None))
    elif status == "unverifiable":
        stmt = stmt.where(no_outcome, Forecast.deadline.is_(None))
    elif status == "due":
        stmt = stmt.where(no_outcome, Forecast.deadline < today)
    elif status == "open":
        stmt = stmt.where(no_outcome, Forecast.deadline >= today)
    return stmt


def all_forecasts(
    session: Session,
    channel_id: int | None = None,
    status: str | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
    now: datetime | None = None,
) -> list[ForecastRow]:
    """Forecasts of current extractions, optionally of one channel and one status.

    Resolved ones come newest first, others by deadline (no deadline last).
    """
    status = check_status(status)
    today = local_today(now)
    stmt = _filtered(_current_forecasts(), channel_id, status, today)
    if status == "resolved":
        stmt = stmt.order_by(Forecast.resolved_at.desc().nulls_last(), Forecast.id.desc())
    else:
        stmt = stmt.order_by(Forecast.deadline.asc().nulls_last(), Forecast.id)
    rows = session.execute(stmt.limit(limit).offset(offset)).all()
    return [
        ForecastRow(f, post, ch_id, username, forecast_status(f.outcome, f.deadline, today))
        for f, post, ch_id, username in rows
    ]


def count_forecasts(
    session: Session,
    channel_id: int | None = None,
    status: str | None = None,
    now: datetime | None = None,
) -> int:
    """Number of forecasts matching `all_forecasts` filters (for pagination)."""
    status = check_status(status)
    stmt = _filtered(_current_forecasts(), channel_id, status, local_today(now))
    return session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0


def due(
    session: Session,
    channel_id: int | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
    now: datetime | None = None,
) -> list[ForecastRow]:
    """Forecasts whose deadline has passed and which have no outcome yet."""
    return all_forecasts(session, channel_id, "due", limit, offset, now)


def unverifiable(
    session: Session,
    channel_id: int | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
    now: datetime | None = None,
) -> list[ForecastRow]:
    """Forecasts with neither a deadline nor an outcome."""
    return all_forecasts(session, channel_id, "unverifiable", limit, offset, now)


# --- rating ---


def brier(pairs: Iterable[tuple[float, float]]) -> float | None:
    """Mean squared error (p - o)^2 over (probability, outcome) pairs, o = 1 or 0; None if empty."""
    squares = [(p - o) ** 2 for p, o in pairs]
    return sum(squares) / len(squares) if squares else None


def smoothed(n: int, b: float | None, b_mean: float | None, k: int = SMOOTHING_K) -> float | None:
    """(n*B + k*B_mean) / (n + k): channel Brier pulled to the mean of all channels."""
    if b is None or b_mean is None:
        return None
    return (n * b + k * b_mean) / (n + k)


@dataclass(frozen=True)
class ChannelRating:
    channel_id: int
    username: str | None
    # Forecasts with outcome yes/no and a probability (they enter Brier).
    n: int
    brier: float | None
    # None while n < MIN_RATED.
    smoothed: float | None
    # yes / (yes + no) over all forecasts with outcome yes/no (also those without probability).
    hit_share: float | None
    # True when n >= MIN_RATED: Brier and the smoothed value are shown.
    shown: bool


def channel_ratings(session: Session) -> list[ChannelRating]:
    """Accuracy rating of channels by forecasts of current extractions.

    Channels with at least one yes/no outcome. B_mean is the plain mean of Brier over all
    channels with n >= 1. Shown channels first (best smoothed first), then the rest by n.
    """
    stmt = (
        _current_forecasts()
        .with_only_columns(Channel.id, Channel.username, Forecast.outcome, Forecast.probability)
        .where(Forecast.outcome.in_(("yes", "no")))
    )
    usernames: dict[int, str | None] = {}
    pairs: dict[int, list[tuple[float, float]]] = {}
    yes: dict[int, int] = {}
    total: dict[int, int] = {}
    for channel_id, username, outcome, probability in session.execute(stmt).all():
        usernames[channel_id] = username
        total[channel_id] = total.get(channel_id, 0) + 1
        yes[channel_id] = yes.get(channel_id, 0) + (outcome == "yes")
        if probability is not None:
            pairs.setdefault(channel_id, []).append((probability, 1.0 if outcome == "yes" else 0.0))
    briers = {cid: brier(p) for cid, p in pairs.items()}
    values = [b for b in briers.values() if b is not None]
    b_mean = sum(values) / len(values) if values else None
    ratings = []
    for channel_id, username in usernames.items():
        n = len(pairs.get(channel_id, []))
        b = briers.get(channel_id)
        shown = n >= MIN_RATED
        ratings.append(
            ChannelRating(
                channel_id=channel_id,
                username=username,
                n=n,
                brier=b,
                smoothed=smoothed(n, b, b_mean) if shown else None,
                hit_share=yes[channel_id] / total[channel_id],
                shown=shown,
            )
        )
    ratings.sort(
        key=lambda r: (
            not r.shown,
            r.smoothed if r.smoothed is not None else 0.0,
            -r.n,
            r.channel_id,
        )
    )
    return ratings
