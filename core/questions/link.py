"""Forecast linking step (P11, "Вопросы"): attach forecasts to canonical questions.

A call takes up to `FORECAST_LINK_BATCH` forecasts with candidate questions for each; the model
says which candidate a forecast answers (and with what polarity) or words a new question. The
answer is data: every id (`forecast_id`, `match`) is checked against the input, a bad element is
dropped, not the whole answer. `forecast_link_v2` adds conditions (`condition` edge) and `relations`
of a new question (`suggested` edges); after a batch `cause_edges` runs for its posts. Library
functions only `flush`; the step commits. The LLM is
called before any change in the base.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any, NamedTuple

from sqlalchemy.orm import Session

from core.db.models import FORECAST_POLARITIES, Forecast, Post, Question
from core.db.settings import get_setting
from core.extraction.quotes import normalize
from core.llm_gateway import LLMBadResponse, LLMRejected, LLMResult, call_llm
from core.prompts import active_prompt
from core.questions.candidates import pending_forecasts, question_candidates
from core.questions.graph import add_edge, cause_edges
from core.questions.store import create_question, link_forecast

logger = logging.getLogger(__name__)

FORECAST_LINK_ENABLED_KEY = "forecast_link_enabled"
RELATION_KINDS = ("implies", "excludes", "refines")  # kinds the model may suggest (not `cause`)
FORECAST_LINK_BATCH = 15  # forecasts in one call
FORECAST_LINK_CALLS_PER_TICK = 2  # batches per step run (a retry of a bad answer is extra)
MAX_ATTEMPTS = 2  # calls per batch: one retry of an unusable answer


class LinkSchemaError(ValueError):
    """The model answer is not the `{"links": [...]}` object (message in Russian)."""


class Relation(NamedTuple):
    """A logical edge from a new question to a candidate (`suggested`)."""

    question_id: int
    kind: str


class NewQuestion(NamedTuple):
    text: str
    criterion: str | None
    deadline: date | None
    relations: tuple[Relation, ...] = ()


class ParsedCondition(NamedTuple):
    """The question of a forecast condition: an existing one (`match`) or a new one."""

    match: int | None
    new: NewQuestion | None


class ParsedLink(NamedTuple):
    forecast_id: int
    match: int | None
    polarity: str
    new: NewQuestion | None
    condition: ParsedCondition | None = None


def _is_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _candidate_items(candidates: list[Question]) -> list[dict[str, Any]]:
    return [
        {
            "question_id": q.id,
            "text": q.text,
            "criterion": q.criterion,
            "deadline": q.deadline.isoformat() if q.deadline else None,
        }
        for q in candidates
    ]


def build_link_input(session: Session, forecasts: list[Forecast], now: datetime) -> dict[str, Any]:
    """Model input `{"forecasts": [...]}`: each forecast with its candidate questions.

    Candidates come from `question_candidates` (similar text, close deadline, not merged).
    A forecast with a `condition` also gets `condition` and `condition_candidates` (candidates for
    the condition text, no deadline check): the `forecast_link_v2` prompt uses them. Read-only;
    deadlines are ISO dates or None.
    """
    items: list[dict[str, Any]] = []
    for forecast in forecasts:
        candidates = question_candidates(session, forecast.text, forecast.deadline, now)
        item: dict[str, Any] = {
            "forecast_id": forecast.id,
            "text": forecast.text,
            "criterion": forecast.criterion,
            "deadline": forecast.deadline.isoformat() if forecast.deadline else None,
            "candidates": _candidate_items(candidates),
        }
        if forecast.condition and forecast.condition.strip():
            item["condition"] = forecast.condition
            item["condition_candidates"] = _candidate_items(
                question_candidates(session, forecast.condition, None, now)
            )
        items.append(item)
    return {"forecasts": items}


def _parse_relations(raw: Any, forecast_id: int, allowed: frozenset[int]) -> tuple[Relation, ...]:
    """Relations of a new question: only candidates of this forecast, only logical kinds."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        logger.warning("forecast_link: forecast %s: relations is not a list, dropped", forecast_id)
        return ()
    result: list[Relation] = []
    for item in raw:
        question_id = item.get("question_id") if isinstance(item, dict) else None
        kind = item.get("kind") if isinstance(item, dict) else None
        if not _is_id(question_id) or question_id not in allowed or kind not in RELATION_KINDS:
            logger.warning(
                "forecast_link: forecast %s: relation %r dropped (not its candidate or bad kind)",
                forecast_id,
                item,
            )
            continue
        relation = Relation(question_id, kind)
        if relation not in result:
            result.append(relation)
    return tuple(result)


def _parse_new(
    raw: Any, forecast_id: int, allowed: frozenset[int] = frozenset()
) -> NewQuestion | None:
    """A valid `new` object or None (logged); a bad deadline becomes None, the rest stays.

    `allowed` - the candidate ids the `relations` of this question may point to.
    """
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
    relations = _parse_relations(raw.get("relations"), forecast_id, allowed)
    return NewQuestion(text.strip(), criterion, deadline, relations)


def _parse_condition(
    raw: Any, forecast_id: int, allowed: frozenset[int] | None
) -> ParsedCondition | None:
    """A valid `condition` object or None (logged).

    `allowed` - the `condition_candidates` ids of this forecast; None - the forecast had no
    condition in the input, so the answer part is dropped. `match` only from `allowed` (a bad one
    falls back to a valid `new`); `match` with `new` -> `match`. Whether the polarity of the
    condition is the candidate's is decided by the model (the prompt says so): the edge has no
    polarity and the code cannot check it.
    """
    if raw is None:
        return None
    if allowed is None or not isinstance(raw, dict):
        logger.warning("forecast_link: forecast %s: condition not expected, dropped", forecast_id)
        return None
    match = raw.get("match")
    if match is not None:
        if _is_id(match) and match in allowed:
            return ParsedCondition(match, None)
        logger.warning(
            "forecast_link: forecast %s: condition match %r is not its candidate, dropped",
            forecast_id,
            match,
        )
    new = _parse_new(raw.get("new"), forecast_id, allowed)
    if new is None:
        logger.warning("forecast_link: forecast %s: no usable condition match or new", forecast_id)
        return None
    return ParsedCondition(None, new)


def parse_links(data: Any, link_input: dict[str, Any]) -> list[ParsedLink]:
    """Validate the model answer against the input; `LinkSchemaError` if it is not usable.

    Dropped with a `log.warning` (the rest stays): a `forecast_id` not in the input or repeated,
    an unknown `polarity`, a `match` that is not a candidate of that forecast (the `new` question
    is still used when it is valid), an item with neither a valid `match` nor a valid `new`
    (empty `new.text`). `match` together with `new` -> `match` is taken. A bad `new.deadline`
    becomes None. `v2` fields: `new.relations` - only candidates of this forecast and kinds
    `implies|excludes|refines`; `condition` - `match` only from `condition_candidates` of this
    forecast, a bad part is dropped without the link. A `v1` answer (no such fields) passes.
    """
    if not isinstance(data, dict) or not isinstance(data.get("links"), list):
        raise LinkSchemaError('Ответ модели не является объектом {"links": [...]}')
    candidates = {
        item["forecast_id"]: frozenset(c["question_id"] for c in item["candidates"])
        for item in link_input["forecasts"]
    }
    condition_candidates = {
        item["forecast_id"]: frozenset(c["question_id"] for c in item["condition_candidates"])
        for item in link_input["forecasts"]
        if "condition_candidates" in item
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
        condition = _parse_condition(
            raw.get("condition"), forecast_id, condition_candidates.get(forecast_id)
        )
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
                result.append(ParsedLink(forecast_id, match, polarity, None, condition))
                continue
        new = _parse_new(raw.get("new"), forecast_id, candidates[forecast_id])
        if new is None:
            logger.warning("forecast_link: forecast %s: no usable match or new", forecast_id)
            continue
        result.append(ParsedLink(forecast_id, None, polarity, new, condition))
    return result


def _create_new(
    session: Session, new: NewQuestion, created: dict[tuple[str, date | None], Question]
) -> Question:
    """The question for `new` (equal ones of one answer are one) + its `suggested` relations."""
    key = (normalize(new.text), new.deadline)
    question = created.get(key)
    if question is None:
        question = create_question(session, new.text, new.criterion, new.deadline)
        created[key] = question
    for relation in new.relations:
        try:
            add_edge(session, question.id, relation.question_id, relation.kind)
        except ValueError as exc:
            logger.warning("forecast_link: relation %s not added: %s", relation, exc)
    return question


def _apply_condition(
    session: Session,
    condition: ParsedCondition,
    forecast: Forecast,
    question: Question,
    created: dict[tuple[str, date | None], Question],
) -> None:
    """`condition` edge: question of the condition -> question of the forecast, `confirmed`."""
    if condition.match is not None:
        condition_question = session.get(Question, condition.match)
        if condition_question is None:
            logger.warning("forecast_link: condition question %s not found", condition.match)
            return
    else:
        assert condition.new is not None
        condition_question = _create_new(session, condition.new, created)
    post = session.get(Post, forecast.post_id)
    try:
        add_edge(
            session,
            condition_question.id,
            question.id,
            "condition",
            channel_id=post.channel_id if post else None,
            post_id=forecast.post_id,
        )
    except ValueError as exc:
        logger.warning("forecast_link: forecast %s: condition not added: %s", forecast.id, exc)


def apply_links(session: Session, parsed: list[ParsedLink], forecasts: list[Forecast]) -> set[int]:
    """Link forecasts to the questions of `parsed`; returns the ids of linked forecasts.

    `match` -> `link_forecast` to that question; `new` -> `create_question` then `link_forecast`.
    Equal new questions of one answer (same text after `normalize`, same deadline) are created
    once. The `relations` of a new question become `suggested` edges from it to the candidate. The
    `condition` of a linked forecast: an existing question (`match`) or a new one -> a `condition`
    edge to the forecast question with the channel and post of the forecast; a refusal of the edge
    (loop, merged question) is logged and does not unlink the forecast. A forecast outside
    `forecasts` is skipped. Only `flush`; the caller commits.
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
            question = _create_new(session, link.new, created)
        try:
            link_forecast(session, forecast, question, link.polarity)
        except ValueError as exc:
            logger.warning("forecast_link: forecast %s not linked: %s", forecast.id, exc)
            continue
        linked.add(forecast.id)
        if link.condition is not None:
            _apply_condition(session, link.condition, forecast, question, created)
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
            if linked:
                cause_edges(session, {f.post_id for f in forecasts})
            session.commit()
            linked_total += len(linked)
            logger.info("forecast_link: %s: %d of %d linked", priority, len(linked), len(forecasts))
    return linked_total
