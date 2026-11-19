"""Forecasts section: tabs "К проверке" / "Все" / "Непроверяемые", outcome buttons."""

from html import escape
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, Forecast, Post
from core.forecasts import (
    CALIBRATION_MIN,
    DEFAULT_PAGE_SIZE,
    MIN_RATED,
    ForecastRow,
    all_forecasts,
    calibration,
    channel_ratings,
    check_status,
    count_forecasts,
    forecast_status,
    local_today,
    set_outcome,
)
from web.deps import SessionDep
from web.templating import templates

# tab -> (title, status filter fixed by the tab; None = the user's filter)
TABS = {
    "due": ("К проверке", "due"),
    "all": ("Все", None),
    "unverifiable": ("Непроверяемые", "unverifiable"),
    "rating": ("Рейтинг", None),
    "calibration": ("Калибровка", None),
}
DEFAULT_TAB = "due"

STATUS_LABELS = {
    "open": "ждёт срока",
    "due": "к проверке",
    "resolved": "проверен",
    "unverifiable": "без срока",
}
OUTCOME_LABELS = {"yes": "сбылся", "no": "не сбылся", "void": "аннулирован"}
# Outcome form value that clears the outcome.
CLEAR = "none"

router = APIRouter()


def _page_url(tab: str, channel_id: int | None, status: str | None, page: int) -> str:
    params: dict[str, str | int] = {"tab": tab}
    if channel_id is not None:
        params["channel_id"] = channel_id
    if status:
        params["status"] = status
    if page > 1:
        params["page"] = page
    return "/forecasts?" + urlencode(params)


def _parse_channel_id(raw: str | None) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        raise HTTPException(400, "Некорректный id канала") from None


@router.get("/forecasts", response_class=HTMLResponse)
def forecasts_index(
    request: Request,
    session: SessionDep,
    tab: str = DEFAULT_TAB,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    channel_id: str | None = None,
    status: str | None = None,
):
    if tab not in TABS:
        raise HTTPException(400, "Неизвестная вкладка: " + ", ".join(TABS))
    channel = _parse_channel_id(channel_id)
    try:
        user_status = check_status(status)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    page = max(page, 1)
    fixed_status = TABS[tab][1]
    status_filter = fixed_status or user_status

    calibration_rows = []
    if tab == "rating":
        # The rating covers all channels: no list, no filters, no paging.
        rows, total = [], 0
        ratings = channel_ratings(session)
    elif tab == "calibration":
        # Calibration: no list, only the channel filter.
        rows, total = [], 0
        ratings = []
        calibration_rows = calibration(session, channel)
    else:
        rows = all_forecasts(
            session,
            channel,
            status_filter,
            limit=DEFAULT_PAGE_SIZE,
            offset=(page - 1) * DEFAULT_PAGE_SIZE,
        )
        total = count_forecasts(session, channel, status_filter)
        ratings = []
    shown_status = None if fixed_status or tab in ("rating", "calibration") else user_status
    channels = list(
        session.execute(
            select(Channel.id, Channel.username, Channel.title)
            .where(Channel.status != "rejected")
            .order_by(Channel.username, Channel.id)
        ).all()
    )
    context = {
        "tab": tab,
        "tabs": TABS,
        "rows": rows,
        "ratings": ratings,
        "min_rated": MIN_RATED,
        "calibration_rows": calibration_rows,
        "calibration_min": CALIBRATION_MIN,
        "calibration_chart": {
            "labels": [f"{c.label} (n={c.n})" for c in calibration_rows],
            "hits": [round(c.hit_share * 100, 1) for c in calibration_rows],
            "probabilities": [
                None if c.mean_probability is None else round(c.mean_probability * 100, 1)
                for c in calibration_rows
            ],
        },
        "total": total,
        "due_count": count_forecasts(session, None, "due"),
        "page": page,
        "prev_url": _page_url(tab, channel, shown_status, page - 1) if page > 1 else None,
        "next_url": (
            _page_url(tab, channel, shown_status, page + 1)
            if page * DEFAULT_PAGE_SIZE < total
            else None
        ),
        "tab_urls": {t: _page_url(t, channel, None, 1) for t in TABS},
        "channels": channels,
        "channel_id": channel,
        "status": shown_status,
        "status_labels": STATUS_LABELS,
        "outcome_labels": OUTCOME_LABELS,
    }
    return templates.TemplateResponse(request, "forecasts.html", context)


def _row_for(session: Session, forecast: Forecast) -> ForecastRow:
    post = session.get(Post, forecast.post_id)
    channel = session.get(Channel, post.channel_id)
    extraction = session.get(Extraction, forecast.extraction_id)
    return ForecastRow(
        forecast=forecast,
        post=post,
        channel_id=channel.id,
        channel_username=channel.username,
        status=forecast_status(forecast.outcome, forecast.deadline, local_today()),
        from_previous=not extraction.is_current,
    )


@router.post("/forecasts/{forecast_id}/outcome", response_class=HTMLResponse)
def change_outcome(
    request: Request,
    session: SessionDep,
    forecast_id: int,
    outcome: Annotated[str, Form()] = "",
    tab: Annotated[str, Form()] = DEFAULT_TAB,
):
    """Set (yes/no/void) or clear (none) the outcome; HTMX gets the updated row.

    In the "К проверке" tab a marked forecast leaves the list, so the row is removed
    (empty response); the counter updates on the next page load.
    """
    htmx = request.headers.get("hx-request") == "true"
    linked = session.get(Forecast, forecast_id)
    if linked is not None and linked.question_id is not None:
        # The outcome of a forecast with a question is set on the question (`set_question_outcome`).
        message = "Исход ставится вопросу"
        if htmx:
            html = f'<tr><td colspan="7"><p class="status fail">{escape(message)}</p></td></tr>'
            return HTMLResponse(html, status_code=400)
        raise HTTPException(400, message)
    try:
        forecast = set_outcome(session, forecast_id, None if outcome == CLEAR else outcome)
    except LookupError as e:
        session.rollback()
        raise HTTPException(404, str(e)) from None
    except ValueError as e:
        session.rollback()
        if htmx:
            html = f'<tr><td colspan="7"><p class="status fail">{escape(str(e))}</p></td></tr>'
            return HTMLResponse(html, status_code=400)
        raise HTTPException(400, str(e)) from None
    session.commit()
    if not htmx:
        return RedirectResponse(_page_url(tab if tab in TABS else DEFAULT_TAB, None, None, 1), 303)
    if tab == "due" and forecast.outcome is not None:
        return HTMLResponse("")
    context = {
        "r": _row_for(session, forecast),
        "tab": tab,
        "status_labels": STATUS_LABELS,
        "outcome_labels": OUTCOME_LABELS,
    }
    return templates.TemplateResponse(request, "_forecast_row.html", context)
