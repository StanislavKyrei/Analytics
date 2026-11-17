"""Questions section: the list of canonical questions with channel positions and the page of one
question. The author sets the outcome of a question, re-links or detaches a forecast, merges two
questions (`core/questions/store.py`); the route commits, an error rolls back and answers 400.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, Forecast, Post, Question
from core.forecasts import forecast_status, local_today
from core.questions.stats import (
    EMPTY_STATS,
    QUESTION_STATUSES,
    QUESTIONS_PAGE_SIZE,
    check_question_sort,
    check_question_status,
    question_rows,
    question_stats,
)
from core.questions.store import (
    adjusted,
    link_forecast,
    merge_questions,
    set_question_outcome,
    unlink_forecast,
)
from web.deps import SessionDep
from web.templating import templates

STATUS_LABELS = {"open": "ждёт срока", "due": "к проверке", "resolved": "проверен"}
OUTCOME_LABELS = {"yes": "сбылся", "no": "не сбылся", "void": "аннулирован"}
POLARITY_LABELS = {"same": "совпадает", "opposite": "противоположна"}
CLEAR = "none"

router = APIRouter()


@dataclass(frozen=True)
class PositionRow:
    """One forecast of a question: who wrote it, when, and its probability for the question."""

    forecast: Forecast
    post: Post
    channel_id: int
    channel_label: str
    adjusted: float | None


def _fail(request: Request, session: Session, text: str) -> Response:
    """Roll back and answer 400: a fragment for HTMX, an error page for a plain form."""
    session.rollback()
    if request.headers.get("hx-request") == "true":
        return HTMLResponse(f'<p class="status fail">{escape(text)}</p>', status_code=400)
    raise HTTPException(400, text)


def _done(request: Request, url: str) -> Response:
    if request.headers.get("hx-request") == "true":
        return Response(status_code=200, headers={"HX-Redirect": url})
    return RedirectResponse(url, status_code=303)


def _get_question(session: Session, question_id: int) -> Question:
    question = session.get(Question, question_id)
    if question is None:
        raise HTTPException(404, "Вопрос не найден")
    return question


def _get_forecast(session: Session, forecast_id: int) -> Forecast:
    forecast = session.get(Forecast, forecast_id)
    if forecast is None:
        raise HTTPException(404, "Прогноз не найден")
    return forecast


def _channel_label(channel: Channel) -> str:
    if channel.username:
        return "@" + channel.username
    return channel.title or f"канал {channel.id}"


def _positions(session: Session, question_id: int) -> list[PositionRow]:
    """Visible forecasts of the question (current extraction or with an outcome), by channel and
    post date: the revisions of each channel in order."""
    stmt = (
        select(Forecast, Post, Channel)
        .join(Extraction, Extraction.id == Forecast.extraction_id)
        .join(Post, Post.id == Forecast.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .where(
            Forecast.question_id == question_id,
            or_(Extraction.is_current, Forecast.outcome.is_not(None)),
        )
        .order_by(Channel.id, Post.date, Forecast.id)
    )
    return [
        PositionRow(
            forecast=forecast,
            post=post,
            channel_id=channel.id,
            channel_label=_channel_label(channel),
            adjusted=adjusted(forecast.probability, forecast.polarity),
        )
        for forecast, post, channel in session.execute(stmt)
    ]


def _page_url(status: str | None, sort: str, page: int) -> str:
    params: dict[str, str | int] = {}
    if status:
        params["status"] = status
    if sort != "deadline":
        params["sort"] = sort
    if page > 1:
        params["page"] = page
    return "/questions" + (("?" + urlencode(params)) if params else "")


@router.get("/questions", response_class=HTMLResponse)
def questions_index(
    request: Request,
    session: SessionDep,
    status: str | None = None,
    sort: str = "deadline",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
):
    try:
        status = check_question_status(status)
        sort = check_question_sort(sort)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    rows, total = question_rows(session, status, sort, page, datetime.now(UTC))
    context = {
        "rows": rows,
        "total": total,
        "status": status,
        "sort": sort,
        "status_labels": STATUS_LABELS,
        "outcome_labels": OUTCOME_LABELS,
        "status_tabs": [(None, "Все", _page_url(None, sort, 1))]
        + [(s, STATUS_LABELS[s].capitalize(), _page_url(s, sort, 1)) for s in QUESTION_STATUSES],
        "sort_urls": {
            "deadline": _page_url(status, "deadline", 1),
            "disputed": _page_url(status, "disputed", 1),
        },
        "page": page,
        "prev_url": _page_url(status, sort, page - 1) if page > 1 else None,
        "next_url": (
            _page_url(status, sort, page + 1) if page * QUESTIONS_PAGE_SIZE < total else None
        ),
    }
    return templates.TemplateResponse(request, "questions.html", context)


@router.get("/questions/{question_id:int}", response_class=HTMLResponse)
def question_page(request: Request, session: SessionDep, question_id: int):
    question = _get_question(session, question_id)
    merged_into = (
        session.get(Question, question.merged_into_id) if question.merged_into_id else None
    )
    context = {
        "q": question,
        "merged_into": merged_into,
        "status": forecast_status(question.outcome, question.deadline, local_today()),
        "stats": question_stats(session, [question.id]).get(question.id, EMPTY_STATS),
        "positions": _positions(session, question.id),
        "status_labels": STATUS_LABELS,
        "outcome_labels": OUTCOME_LABELS,
        "polarity_labels": POLARITY_LABELS,
    }
    return templates.TemplateResponse(request, "question.html", context)


@router.post("/questions/{question_id:int}/outcome")
def change_question_outcome(
    request: Request,
    session: SessionDep,
    question_id: int,
    outcome: Annotated[str, Form()] = "",
):
    """Set (yes/no/void) or clear (none) the outcome of the question and all its forecasts."""
    question = _get_question(session, question_id)
    try:
        set_question_outcome(session, question, None if outcome == CLEAR else outcome)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, f"/questions/{question_id}")


@router.post("/questions/{question_id:int}/merge")
def merge_question(
    request: Request,
    session: SessionDep,
    question_id: int,
    target_id: Annotated[int, Form()],
):
    """Merge this question into another one; different outcomes -> 400, nothing changes."""
    source = _get_question(session, question_id)
    target = session.get(Question, target_id)
    if target is None:
        return _fail(request, session, f"Вопрос №{target_id} не найден")
    try:
        merge_questions(session, source, target)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, f"/questions/{target.id}")


@router.post("/forecasts/{forecast_id}/question")
def relink_forecast(
    request: Request,
    session: SessionDep,
    forecast_id: int,
    question_id: Annotated[int, Form()],
    polarity: Annotated[str, Form()],
):
    """Link the forecast to another question (outcomes are inherited by `link_forecast`)."""
    forecast = _get_forecast(session, forecast_id)
    question = session.get(Question, question_id)
    if question is None:
        return _fail(request, session, f"Вопрос №{question_id} не найден")
    try:
        link_forecast(session, forecast, question, polarity)
    except ValueError as e:
        return _fail(request, session, str(e))
    session.commit()
    return _done(request, f"/questions/{question.id}")


@router.post("/forecasts/{forecast_id}/unlink")
def unlink_forecast_route(request: Request, session: SessionDep, forecast_id: int):
    """Detach the forecast from its question; its outcome stays."""
    forecast = _get_forecast(session, forecast_id)
    question_id = forecast.question_id
    if question_id is None:
        return _fail(request, session, "Прогноз не привязан к вопросу")
    unlink_forecast(session, forecast)
    session.commit()
    return _done(request, f"/questions/{question_id}")
