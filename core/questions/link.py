"""Forecast linking step (P11, "Вопросы"): attach forecasts to canonical questions.

A call takes up to `FORECAST_LINK_BATCH` forecasts with candidate questions for each; the model
says which candidate a forecast answers (and with what polarity) or words a new question. The
answer is data: every id (`forecast_id`, `match`) is checked against the input, a bad element is
dropped, not the whole answer. Library functions only `flush`; the step commits. The LLM is
called before any change in the base.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any, NamedTuple

from sqlalchemy.orm import Session

from core.db.models import FORECAST_POLARITIES, Forecast, Question
from core.db.settings import get_setting
from core.extraction.quotes import normalize
from core.llm_gateway import LLMBadResponse, LLMRejected, LLMResult, call_llm
from core.prompts import active_prompt
from core.questions.candidates import pending_forecasts, question_candidates
from core.questions.store import create_question, link_forecast

logger = logging.getLogger(__name__)

FORECAST_LINK_ENABLED_KEY = "forecast_link_enabled"
FORECAST_LINK_BATCH = 15  # forecasts in one call
FORECAST_LINK_CALLS_PER_TICK = 2  # batches per step run (a retry of a bad answer is extra)
MAX_ATTEMPTS = 2  # calls per batch: one retry of an unusable answer


class LinkSchemaError(ValueError):
    """The model answer is not the `{"links": [...]}` object (message in Russian)."""


class NewQuestion(NamedTuple):
    text: str
    criterion: str | None
    deadline: date | None


class ParsedLink(NamedTuple):
    forecast_id: int
    match: int | None
    polarity: str
    new: NewQuestion | None


def _is_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def build_link_input(session: Session, forecasts: list[Forecast], now: datetime) -> dict[str, Any]:
    """Model input `{"forecasts": [...]}`: each forecast with its candidate questions.

    Candidates come from `question_candidates` (similar text, close deadline, not merged).
    Read-only; deadlines are ISO dates or None.
    """
    items: list[dict[str, Any]] = []
    for forecast in forecasts:
        candidates = question_candidates(session, forecast.text, forecast.deadline, now)
        items.append(
            {
                "forecast_id": forecast.id,
                "text": forecast.text,
                "criterion": forecast.criterion,
                "deadline": forecast.deadline.isoformat() if forecast.deadline else None,
                "candidates": [
                    {
                        "question_id": q.id,
                        "text": q.text,
                        "criterion": q.criterion,
                        "deadline": q.deadline.isoformat() if q.deadline else None,
                    }
                    for q in candidates
                ],
            }
        )
    return {"forecasts": items}


def _parse_new(raw: Any, forecast_id: int) -> NewQuestion | None:
    """A valid `new` object or None (logged); a bad deadline becomes None, the rest stays."""
    if not isinstance(raw, dict):
        return None
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip():
        logger.warning("forecast_link: forecast %s: new question without text dropped", forecast_id)
        return None
    criterion = raw.get("criterion")
    criterion = criterion.strip() or None if isinstance(criterion, str) else None
    deadline = None
    raw_deadline = raw.get("deadline")
    if raw_deadline is not None:
        try:
            deadline = date.fromisoformat(raw_deadline) if isinstance(raw_deadline, str) else None
        except ValueError:
            deadline = None
        if deadline is None:
            logger.warning(
                "forecast_link: forecast %s: bad deadline %r, left empty", forecast_id, raw_deadline
            )
    return NewQuestion(text.strip(), criterion, deadline)


def parse_links(data: Any, link_input: dict[str, Any]) -> list[ParsedLink]:
    """Validate the model answer against the input; `LinkSchemaError` if it is not usable.

    Dropped with a `log.warning` (the rest stays): a `forecast_id` not in the input or repeated,
    an unknown `polarity`, a `match` that is not a candidate of that forecast (the `new` question
    is still used when it is valid), an item with neither a valid `match` nor a valid `new`
    (empty `new.text`). `match` together with `new` -> `match` is taken. A bad `new.deadline`
    becomes None.
    """
    if not isinstance(data, dict) or not isinstance(data.get("links"), list):
        raise LinkSchemaError('Ответ модели не является объектом {"links": [...]}')
    candidates = {
        item["forecast_id"]: {c["question_id"] for c in item["candidates"]}
        for item in link_input["forecasts"]
    }
    result: list[ParsedLink] = []
    seen: set[int] = set()
    for raw in data["links"]:
        forecast_id = raw.get("forecast_id") if isinstance(raw, dict) else None
        if not _is_id(forecast_id) or forecast_id not in candidates or forecast_id in seen:
            logger.warning(
                "forecast_link: forecast %r is not in the input (or repeated), dropped",
                forecast_id,
            )
            continue
        seen.add(forecast_id)
        polarity = raw.get("polarity")
        if polarity not in FORECAST_POLARITIES:
            logger.warning(
                "forecast_link: forecast %s: unknown polarity %r, dropped", forecast_id, polarity
            )
            continue
        match = raw.get("match")
        if match is not None:
            if not _is_id(match) or match not in candidates[forecast_id]:
                logger.warning(
                    "forecast_link: forecast %s: match %r is not its candidate, dropped",
                    forecast_id,
                    match,
                )
                match = None
            else:
                result.append(ParsedLink(forecast_id, match, polarity, None))
                continue
        new = _parse_new(raw.get("new"), forecast_id)
        if new is None:
            logger.warning("forecast_link: forecast %s: no usable match or new", forecast_id)
            continue
        result.append(ParsedLink(forecast_id, None, polarity, new))
    return result


def apply_links(session: Session, parsed: list[ParsedLink], forecasts: list[Forecast]) -> set[int]:
    """Link forecasts to the questions of `parsed`; returns the ids of linked forecasts.

    `match` -> `link_forecast` to that question; `new` -> `create_question` then `link_forecast`.
    Equal new questions of one answer (same text after `normalize`, same deadline) are created
    once. A forecast outside `forecasts` is skipped. Only `flush`; the caller commits.
    """
    by_id = {f.id: f for f in forecasts}
    created: dict[tuple[str, date | None], Question] = {}
    linked: set[int] = set()
    for link in parsed:
        forecast = by_id.get(link.forecast_id)
        if forecast is None or forecast.id in linked:
            logger.warning("forecast_link: forecast %s not in the batch, skipped", link.forecast_id)
            continue
        if link.match is not None:
            question = session.get(Question, link.match)
            if question is None:
                logger.warning("forecast_link: question %s not found, skipped", link.match)
                continue
        else:
            assert link.new is not None
            key = (normalize(link.new.text), link.new.deadline)
            question = created.get(key)
            if question is None:
                question = create_question(
                    session, link.new.text, link.new.criterion, link.new.deadline
                )
                created[key] = question
        try:
            link_forecast(session, forecast, question, link.polarity)
        except ValueError as exc:
            logger.warning("forecast_link: forecast %s not linked: %s", forecast.id, exc)
            continue
        linked.add(forecast.id)
    return linked


def _ask_model(
    session: Session,
    system: str,
    link_input: dict[str, Any],
    priority: str,
    llm: Callable[..., LLMResult],
) -> list[ParsedLink]:
    """Call the model; one retry after an unusable answer.

    Raises `LinkSchemaError`/`LLMBadResponse` (after `MAX_ATTEMPTS`) and `LLMRejected` (no
    retry: the same request is rejected again). Gateway errors of other kinds propagate.
    """
    user = json.dumps(link_input, ensure_ascii=False)
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = llm(
                session,
                purpose="forecast_link",
                priority=priority,
                system=system,
                user=user,
                items=len(link_input["forecasts"]),
            )
        except LLMBadResponse as exc:
            last_error = exc
            logger.warning("forecast_link: unusable answer (attempt %d): %s", attempt, exc)
            continue
        try:
            return parse_links(result.data, link_input)
        except LinkSchemaError as exc:
            last_error = exc
            logger.warning("forecast_link: schema error (attempt %d): %s", attempt, exc)
    assert last_error is not None
    raise last_error


def forecast_link_step(
    session: Session,
    llm: Callable[..., LLMResult] = call_llm,
    now: datetime | None = None,
) -> int:
    """Link waiting forecasts to questions. Returns the number of forecasts linked.

    The first action is the `settings.forecast_link_enabled` check: off (the default) -> 0,
    nothing read, no call. Up to `FORECAST_LINK_CALLS_PER_TICK` calls of up to
    `FORECAST_LINK_BATCH` forecasts: the current flow first (`daily`), then history
    (`backfill`); a batch has one priority. A forecast already offered in this run is not offered
    again. Every forecast of a call that did not get a question gets `link_attempts` + 1 (the
    whole batch after an unusable answer or `LLMRejected`), and with `MAX_LINK_ATTEMPTS` it is
    not picked any more. `BudgetExceeded`, `PeakHoursDeferred`, `LLMAuthError`, `LLMError`
    propagate: that call writes nothing and counts nothing (earlier calls are committed).
    Commits after every call.
    """
    if get_setting(session, FORECAST_LINK_ENABLED_KEY, False) is not True:
        return 0
    now = now or datetime.now(UTC)
    linked_total = 0
    calls = 0
    offered: set[int] = set()
    for backfill in (False, True):
        priority = "backfill" if backfill else "daily"
        while calls < FORECAST_LINK_CALLS_PER_TICK:
            picked = pending_forecasts(session, FORECAST_LINK_BATCH + len(offered), backfill)
            forecasts = [f for f in picked if f.id not in offered][:FORECAST_LINK_BATCH]
            if not forecasts:
                break
            calls += 1
            offered.update(f.id for f in forecasts)
            link_input = build_link_input(session, forecasts, now)
            prompt = active_prompt(session, "forecast_link")
            try:
                parsed = _ask_model(session, prompt.text, link_input, priority, llm)
            except (LLMBadResponse, LLMRejected, LinkSchemaError) as exc:
                for forecast in forecasts:
                    forecast.link_attempts += 1
                session.commit()
                logger.warning(
                    "forecast_link: batch of %d forecasts failed (%s): %s",
                    len(forecasts),
                    priority,
                    exc,
                )
                continue
            linked = apply_links(session, parsed, forecasts)
            for forecast in forecasts:
                if forecast.id not in linked:
                    forecast.link_attempts += 1
            session.commit()
            linked_total += len(linked)
            logger.info("forecast_link: %s: %d of %d linked", priority, len(linked), len(forecasts))
    return linked_total
