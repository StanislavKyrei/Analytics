"""Question storage: polarity, outcomes, forecast links, merge.

Every function only flushes; the caller commits. Errors for a human are `ValueError` /
`LookupError` with Russian text.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from core.db.models import FORECAST_OUTCOMES, FORECAST_POLARITIES, Forecast, Question
from core.questions.graph import move_edges

_SWAP = {"yes": "no", "no": "yes"}


def _check_polarity(polarity: str) -> None:
    if polarity not in FORECAST_POLARITIES:
        raise ValueError(
            "Полярность: одно из " + ", ".join(FORECAST_POLARITIES) + f", получено {polarity!r}"
        )


def _check_outcome(outcome: str | None) -> None:
    if outcome is not None and outcome not in FORECAST_OUTCOMES:
        raise ValueError(
            "Исход вопроса: одно из " + ", ".join(FORECAST_OUTCOMES) + f", получено {outcome!r}"
        )


def _check_not_merged(question: Question) -> None:
    if question.merged_into_id is not None:
        raise ValueError(f"Вопрос {question.id} слит с вопросом {question.merged_into_id}")


def adjusted(probability: float | None, polarity: str | None) -> float | None:
    """Probability of the question itself: `p` for `same`, `1 - p` for `opposite`."""
    if probability is None:
        return None
    if polarity == "opposite":
        return 1.0 - probability
    return probability


def outcome_for(outcome: str | None, polarity: str | None) -> str | None:
    """Outcome of a forecast from the outcome of its question (or back): `opposite` swaps
    yes and no, `void` and None stay as they are."""
    if polarity == "opposite":
        return _SWAP.get(outcome, outcome) if outcome is not None else None
    return outcome


def create_question(
    session: Session,
    text: str,
    criterion: str | None = None,
    deadline: date | None = None,
) -> Question:
    """Create a question. Empty text -> ValueError. Flushes."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Текст вопроса не может быть пустым")
    question = Question(text=text, criterion=(criterion or "").strip() or None, deadline=deadline)
    session.add(question)
    session.flush()
    return question


def _forecasts_of(session: Session, question: Question) -> list[Forecast]:
    session.flush()
    return list(
        session.scalars(
            select(Forecast).where(Forecast.question_id == question.id).order_by(Forecast.id)
        )
    )


def _push_outcome(question: Question, forecast: Forecast) -> None:
    if forecast.condition_void:
        # Voided because its condition failed: the outcome of the question does not touch it.
        return
    forecast.outcome = outcome_for(question.outcome, forecast.polarity)
    forecast.resolved_at = None if question.outcome is None else question.resolved_at


def set_question_outcome(
    session: Session,
    question: Question,
    outcome: str | None,
    now: datetime | None = None,
) -> Question:
    """Set the outcome of the question and of all its forecasts in one transaction.

    A forecast gets the outcome with its polarity (`opposite` swaps yes and no, `void` stays);
    a forecast with `condition_void` is skipped and stays `void`.
    None clears the question and all its forecasts. Merged question or unknown outcome ->
    ValueError. Flushes; the caller commits.
    """
    _check_outcome(outcome)
    _check_not_merged(question)
    question.outcome = outcome
    question.resolved_at = None if outcome is None else (now or datetime.now(UTC))
    for forecast in _forecasts_of(session, question):
        _push_outcome(question, forecast)
    session.flush()
    return question


def link_forecast(
    session: Session, forecast: Forecast, question: Question, polarity: str
) -> Forecast:
    """Link the forecast to the question with a polarity; outcomes are inherited both ways.

    The question has an outcome -> the forecast gets it (with polarity), replacing its own.
    Only the forecast has an outcome -> the question gets it (with polarity) and passes it on to
    its other forecasts that have none. Merged question or unknown polarity -> ValueError.
    Flushes; the caller commits.
    """
    _check_polarity(polarity)
    _check_not_merged(question)
    forecast.question_id = question.id
    forecast.polarity = polarity
    if question.outcome is not None:
        _push_outcome(question, forecast)
    elif forecast.outcome is not None:
        question.outcome = outcome_for(forecast.outcome, polarity)
        question.resolved_at = forecast.resolved_at or datetime.now(UTC)
        for other in _forecasts_of(session, question):
            if other.id != forecast.id and other.outcome is None:
                _push_outcome(question, other)
    session.flush()
    return forecast


def unlink_forecast(session: Session, forecast: Forecast) -> Forecast:
    """Detach the forecast from its question; its outcome stays. Flushes."""
    forecast.question_id = None
    forecast.polarity = None
    session.flush()
    return forecast


def merge_questions(session: Session, source: Question, target: Question) -> Question:
    """Merge `source` into `target`: forecasts and graph edges move (loops and duplicate edges
    are deleted, see `graph.move_edges`), `source.merged_into_id = target.id`.

    Different non-empty outcomes, the same question, or an already merged question -> ValueError
    (nothing changes). An outcome only on `source` is inherited by `target`; an outcome of
    `target` is then written to all its forecasts, the moved ones included. Questions that were
    merged into `source` now point at `target`. Flushes; the caller commits.
    """
    if source.id == target.id:
        raise ValueError("Нельзя слить вопрос с самим собой")
    _check_not_merged(source)
    _check_not_merged(target)
    if (
        source.outcome is not None
        and target.outcome is not None
        and source.outcome != target.outcome
    ):
        raise ValueError(
            f"Исходы вопросов расходятся ({source.outcome} и {target.outcome}): "
            "сначала приведите их к одному"
        )
    moved = _forecasts_of(session, source)
    for forecast in moved:
        forecast.question_id = target.id
    move_edges(session, source.id, target.id)
    if target.outcome is None and source.outcome is not None:
        target.outcome = source.outcome
        target.resolved_at = source.resolved_at or datetime.now(UTC)
    source.merged_into_id = target.id
    session.execute(
        update(Question)
        .where(Question.merged_into_id == source.id)
        .values(merged_into_id=target.id)
    )
    if target.outcome is not None:
        for forecast in _forecasts_of(session, target):
            _push_outcome(target, forecast)
    session.flush()
    return target
