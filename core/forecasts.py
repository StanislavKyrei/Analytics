"""Forecasts: confidence level -> probability, statuses, outcomes, lists and channel rating.

Lists and the rating use visible forecasts: a forecast of the current extraction
(`extractions.is_current`) or a forecast that has an outcome. A forecast without an outcome of
a replaced extraction stays in the table but is ignored; one with an outcome stays visible and
is marked `from_previous` (outcomes are normally moved to the new extraction by `carry_outcomes`).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz
from sqlalchemy import Float, Select, case, func, literal, null, or_, select, update
from sqlalchemy.orm import Session

from core.config import get_settings
from core.db.models import FORECAST_OUTCOMES, Channel, Extraction, Forecast, Post
from core.extraction.quotes import QUOTE_THRESHOLD, normalize
from core.questions.store import adjusted, outcome_for

FORECAST_STATUSES = ("open", "due", "resolved", "unverifiable")
# A channel's Brier score is shown from this number of rated forecasts.
MIN_RATED = 10
# Smoothing strength: the channel mean is pulled to the all-channels mean as if k extra forecasts.
SMOOTHING_K = 10
# A calibration row is shown from this number of closed (yes/no) forecasts.
CALIBRATION_MIN = 5
# Confidence level whose forecasts without hedge words form the "without reservations" row.
PLAIN_LEVEL = 4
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


def recompute_probabilities(session: Session, scale: Iterable[dict[str, Any]] | None) -> int:
    """Set `forecasts.probability` of all forecasts by `scale` in one UPDATE; returns changed rows.

    Covers every forecast (also of replaced extractions and with an outcome). A level that is
    empty or not in the scale gives NULL, as in `probability_for`. Only flushes; the caller commits.
    """
    whens = []
    for row in scale or []:
        level = row.get("level")
        probability = row.get("probability")
        if isinstance(level, int) and not isinstance(level, bool) and probability is not None:
            whens.append((Forecast.confidence_level == level, literal(float(probability), Float)))
    new_value = case(*whens, else_=null()) if whens else null()
    result = session.execute(
        update(Forecast)
        .where(Forecast.probability.is_distinct_from(new_value))
        .values(probability=new_value)
        .execution_options(synchronize_session=False)
    )
    session.flush()
    return result.rowcount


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


def _similarity(a: str | None, b: str | None) -> float:
    """Similarity (0..100) of two whole forecast texts after normalization."""
    return fuzz.ratio(normalize(a), normalize(b))


def same_forecast(a: str | None, b: str | None) -> bool:
    """True if two forecast texts are the same forecast (`ratio` >= QUOTE_THRESHOLD).

    `ratio`, not `partial_ratio`: two whole texts are compared.
    """
    return _similarity(a, b) >= QUOTE_THRESHOLD


def carry_outcomes(session: Session, post_id: int, new_forecasts: Sequence[Forecast]) -> int:
    """Move outcomes and question links of the post's old forecasts to `new_forecasts`.

    Old forecasts of the post with an outcome or a question (from extractions other than the
    new ones) are matched with the new ones one to one, best match above the threshold first.
    The outcome, `resolved_at`, `question_id`, `polarity` and `condition_void` are moved: set on
    the new forecast and cleared on the old one (no duplicates; a forecast with a question but no
    outcome moves its question too). Flushes; the caller commits. Returns the number of moved
    forecasts.
    """
    candidates = [f for f in new_forecasts if f.outcome is None and f.question_id is None]
    if not candidates:
        return 0
    new_extraction_ids = {f.extraction_id for f in new_forecasts}
    session.flush()
    old = session.scalars(
        select(Forecast)
        .where(
            Forecast.post_id == post_id,
            or_(Forecast.outcome.is_not(None), Forecast.question_id.is_not(None)),
            Forecast.extraction_id.not_in(new_extraction_ids),
        )
        .order_by(Forecast.id)
    ).all()
    pairs = []
    for old_index, old_forecast in enumerate(old):
        for new_index, new_forecast in enumerate(candidates):
            score = _similarity(old_forecast.text, new_forecast.text)
            if score >= QUOTE_THRESHOLD:
                pairs.append((-score, old_index, new_index))
    pairs.sort()
    used_old: set[int] = set()
    used_new: set[int] = set()
    moved = 0
    for _, old_index, new_index in pairs:
        if old_index in used_old or new_index in used_new:
            continue
        used_old.add(old_index)
        used_new.add(new_index)
        old_forecast, new_forecast = old[old_index], candidates[new_index]
        new_forecast.outcome = old_forecast.outcome
        new_forecast.resolved_at = old_forecast.resolved_at
        new_forecast.question_id = old_forecast.question_id
        new_forecast.polarity = old_forecast.polarity
        new_forecast.condition_void = old_forecast.condition_void
        old_forecast.condition_void = False
        old_forecast.outcome = None
        old_forecast.resolved_at = None
        old_forecast.question_id = None  # CHECK: no question without polarity
        old_forecast.polarity = None
        moved += 1
    session.flush()
    return moved


# --- lists ---


@dataclass(frozen=True)
class ForecastRow:
    """A forecast with its post and channel username (for lists)."""

    forecast: Forecast
    post: Post  # `post.url` is the link to the source post
    channel_id: int
    channel_username: str | None
    status: str
    # True when the forecast belongs to a replaced extraction (visible only thanks to its outcome).
    from_previous: bool = False


def _visible_forecasts() -> Select:
    """Forecasts of current extractions or with an outcome, with post, channel and `is_current`."""
    return (
        select(Forecast, Post, Channel.id, Channel.username, Extraction.is_current)
        .join(Extraction, Extraction.id == Forecast.extraction_id)
        .join(Post, Post.id == Forecast.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .where(or_(Extraction.is_current, Forecast.outcome.is_not(None)))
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
    """Visible forecasts, optionally of one channel and one status.

    Visible = of the current extraction or with an outcome (`from_previous` for the latter when
    the extraction was replaced). Resolved ones come newest first, others by deadline (no
    deadline last).
    """
    status = check_status(status)
    today = local_today(now)
    stmt = _filtered(_visible_forecasts(), channel_id, status, today)
    if status == "resolved":
        stmt = stmt.order_by(Forecast.resolved_at.desc().nulls_last(), Forecast.id.desc())
    else:
        stmt = stmt.order_by(Forecast.deadline.asc().nulls_last(), Forecast.id)
    rows = session.execute(stmt.limit(limit).offset(offset)).all()
    return [
        ForecastRow(
            f, post, ch_id, username, forecast_status(f.outcome, f.deadline, today), not current
        )
        for f, post, ch_id, username, current in rows
    ]


def count_forecasts(
    session: Session,
    channel_id: int | None = None,
    status: str | None = None,
    now: datetime | None = None,
) -> int:
    """Number of forecasts matching `all_forecasts` filters (for pagination)."""
    status = check_status(status)
    stmt = _filtered(_visible_forecasts(), channel_id, status, local_today(now))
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
    # Rated entries: forecasts without a question and (channel, question) pairs, with yes/no and a
    # probability (they enter Brier).
    n: int
    brier: float | None
    # None while n < MIN_RATED.
    smoothed: float | None
    # Correct / counted among forecasts with outcome yes/no. Correct: (probability > 0.5 or NULL)
    # and yes, or probability < 0.5 and no. Exactly 0.5 is not counted; None if nothing is counted.
    hit_share: float | None
    # True when n >= MIN_RATED: Brier and the smoothed value are shown.
    shown: bool
    # Skill 1 - B / B_ref against the base-rate forecaster, B_ref = r * (1 - r), r = share of yes
    # over the scored entries of all channels. None while n < MIN_RATED or when B_ref = 0.
    skill: float | None = None


def channel_ratings(session: Session) -> list[ChannelRating]:
    """Accuracy rating of channels by visible forecasts (current extraction or with an outcome).

    Channels with at least one yes/no outcome. A rated entry is a forecast without a question, or
    all forecasts of one channel on one question: one entry per (channel, question), its Brier is
    the mean of its forecasts' Brier values and its probability for `hit_share` is their mean
    adjusted probability (the question's own probability). Brier of a forecast is the same in the
    forecast's frame and in the question's frame: the outcome of a forecast with `opposite`
    polarity is already inverted by `set_question_outcome`. B_mean is the mean over the entries of
    all channels together (a channel with 100 entries weighs 100 times a channel with one). Shown
    channels first (best smoothed first), then the rest by n.
    """
    stmt = (
        _visible_forecasts()
        .with_only_columns(
            Channel.id,
            Channel.username,
            Forecast.outcome,
            Forecast.probability,
            Forecast.question_id,
            Forecast.polarity,
        )
        .where(Forecast.outcome.in_(("yes", "no")))
        .order_by(Forecast.id)
    )
    usernames: dict[int, str | None] = {}
    # Entry: (probability for hit_share, outcome is yes, Brier or None without a probability).
    entries: dict[int, list[tuple[float | None, bool, float | None]]] = {}
    # Forecasts of one question: (channel, question) -> [(probability, polarity, question is yes)].
    grouped: dict[tuple[int, int], list[tuple[float | None, str | None, bool]]] = {}
    for channel_id, username, outcome, probability, question_id, polarity in session.execute(
        stmt
    ).all():
        usernames[channel_id] = username
        if question_id is None:
            score = None
            if probability is not None:
                score = brier([(probability, 1.0 if outcome == "yes" else 0.0)])
            entries.setdefault(channel_id, []).append((probability, outcome == "yes", score))
        else:
            question_yes = outcome_for(outcome, polarity) == "yes"
            grouped.setdefault((channel_id, question_id), []).append(
                (probability, polarity, question_yes)
            )
    for (channel_id, _), items in grouped.items():
        pairs = [
            (adjusted(prob, pol), 1.0 if yes else 0.0)
            for prob, pol, yes in items
            if prob is not None
        ]
        if pairs:
            hit_probability = sum(p for p, _ in pairs) / len(pairs)
        else:  # no probabilities: each forecast says "will happen" in its own frame
            says = [adjusted(1.0, pol) for _, pol, _ in items]
            hit_probability = sum(says) / len(says)
        # Entry outcome: the question's, taken from the first forecast (they agree by invariant).
        entries.setdefault(channel_id, []).append((hit_probability, items[0][2], brier(pairs)))
    scores: dict[int, list[float]] = {}
    scored_yes: list[bool] = []
    hits: dict[int, int] = {}
    counted: dict[int, int] = {}
    for channel_id, channel_entries in entries.items():
        for probability, yes, score in channel_entries:
            # NULL probability counts as "will happen" (> 0.5); exactly 0.5 says nothing either way.
            if probability is None or probability != 0.5:
                counted[channel_id] = counted.get(channel_id, 0) + 1
                expected_yes = probability is None or probability > 0.5
                hits[channel_id] = hits.get(channel_id, 0) + (expected_yes == yes)
            if score is not None:
                scores.setdefault(channel_id, []).append(score)
                scored_yes.append(yes)
    briers = {cid: sum(v) / len(v) for cid, v in scores.items()}
    all_scores = [score for channel_scores in scores.values() for score in channel_scores]
    b_mean = sum(all_scores) / len(all_scores) if all_scores else None
    base_rate = sum(scored_yes) / len(scored_yes) if scored_yes else 0.0
    b_ref = base_rate * (1 - base_rate)
    ratings = []
    for channel_id, username in usernames.items():
        n = len(scores.get(channel_id, []))
        b = briers.get(channel_id)
        shown = n >= MIN_RATED
        ratings.append(
            ChannelRating(
                channel_id=channel_id,
                username=username,
                n=n,
                brier=b,
                smoothed=smoothed(n, b, b_mean) if shown else None,
                hit_share=hits[channel_id] / counted[channel_id]
                if counted.get(channel_id)
                else None,
                shown=shown,
                skill=1 - b / b_ref if shown and b is not None and b_ref > 0 else None,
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


@dataclass(frozen=True)
class CalibrationRow:
    # Confidence level; None for the "without reservations" row.
    level: int | None
    label: str
    # Closed (yes/no) forecasts of the row.
    n: int
    # Share of forecasts that came true.
    hit_share: float
    # Mean probability of the row's forecasts that have one; None if none has.
    mean_probability: float | None


def calibration(session: Session, channel_id: int | None = None) -> list[CalibrationRow]:
    """Calibration of visible forecasts with outcome yes/no and a confidence level.

    One row per `confidence_level`, then the "without reservations" row (level `PLAIN_LEVEL` and an
    empty `hedge`; it is a subset of that level's row). A row is returned from `CALIBRATION_MIN`
    closed forecasts. Forecasts are taken in their own frame (own probability and outcome), no
    grouping by question. `channel_id` limits the data to one channel.
    """
    stmt = (
        _visible_forecasts()
        .with_only_columns(
            Forecast.confidence_level, Forecast.hedge, Forecast.probability, Forecast.outcome
        )
        .where(Forecast.outcome.in_(("yes", "no")), Forecast.confidence_level.is_not(None))
    )
    if channel_id is not None:
        stmt = stmt.where(Post.channel_id == channel_id)
    # level -> [(probability, came true)]; the key None is "without reservations".
    groups: dict[int | None, list[tuple[float | None, bool]]] = {}
    for level, hedge, probability, outcome in session.execute(stmt).all():
        item = (probability, outcome == "yes")
        groups.setdefault(level, []).append(item)
        if level == PLAIN_LEVEL and not (hedge or "").strip():
            groups.setdefault(None, []).append(item)
    rows = []
    for level in sorted(groups, key=lambda k: (k is None, k or 0)):
        items = groups[level]
        if len(items) < CALIBRATION_MIN:
            continue
        probabilities = [p for p, _ in items if p is not None]
        rows.append(
            CalibrationRow(
                level=level,
                label="без оговорок" if level is None else f"уровень {level}",
                n=len(items),
                hit_share=sum(yes for _, yes in items) / len(items),
                mean_probability=(
                    sum(probabilities) / len(probabilities) if probabilities else None
                ),
            )
        )
    return rows
