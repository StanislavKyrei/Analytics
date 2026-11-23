"""Channels section: list with progress, add form, status transitions, per-channel post feed."""

from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from core.collector.channels import (
    CARD_TEXT_MAX,
    approve_review,
    archive_channel,
    history_finished,
    pause_channel,
    queue_channel,
    reject_review,
    resume_channel,
    unarchive_channel,
    update_card,
)
from core.collector.subscriptions import (
    parse_channel_ref,
    queue_invite_channel,
    read_invite,
    retry_subscription,
)
from core.config import get_settings
from core.db.models import Channel, ChannelView, Extraction, Forecast, Post, Setting
from core.db.settings import get_setting
from core.extraction.step import retry_errors
from core.forecasts import CALIBRATION_MIN, MIN_RATED, calibration, channel_ratings
from core.llm_gateway import BudgetExceeded, LLMBadResponse, LLMError, PeakHoursDeferred
from core.llm_gateway.pricing import month_start
from core.llm_gateway.stats import estimate_cost
from core.metrics.aggregate import channel_charts
from core.profile.positions import POSITIONS_PAGE_SIZE, story_positions
from core.profile.profile import build_profile
from core.profile.trust import TRUST_DAYS, TRUST_MIN_CLAIMS, TRUST_MIN_POSTS, channel_trust
from core.profile.view import VIEW_ATTEMPTS_KEY, VIEW_DAYS, ViewSchemaError, build_view
from core.questions.graph import author_consistency
from core.topics import load_topics
from web.deps import LlmDep, SessionDep
from web.routes.posts import ORIGIN_LABELS
from web.templating import status_label, templates

PAGE_SIZE = 50
VERDICT_LABELS = {
    "confirmed": "роль подтверждается",
    "partial": "роль подтверждается частично",
    "not_confirmed": "роль не подтверждается",
}
PERIODS = ((1, "1 месяц"), (3, "3 месяца"), (6, "6 месяцев"), (12, "12 месяцев"))
DEFAULT_ANALYZE_MONTHS = 12
PURPOSE_MAX = 200
# Upper bound of the purpose text typed in the add form and the channel card (characters).
CHANNEL_PURPOSE_MAX = 1000
# Tabs of the channel list (`?tab=`): statuses shown in each; "work" is the default.
ChannelTab = Literal["work", "archive", "rejected"]
TAB_STATUSES: dict[str, tuple[str, ...]] = {
    "work": ("new", "review", "backfill", "active", "paused"),
    "archive": ("archived",),
    "rejected": ("rejected",),
}
TAB_LABELS = (("work", "В работе"), ("archive", "Архив"), ("rejected", "Отклонённые"))
# The "Взгляд автора" tab: older views per page and the thesis status badges (label, tone).
VIEW_HISTORY_PAGE_SIZE = 20
VIEW_STATUS_BADGES = {
    "new": ("новый", "ok"),
    "same": ("без изменений", "muted"),
    "changed": ("изменился", "warn"),
    "dropped": ("снят", "fail"),
}
VIEW_NO_INPUT = f"За {VIEW_DAYS} дней нет разобранных постов — срез не построен."

router = APIRouter()


def progress_percent(channel: Channel) -> int | None:
    """Backfill progress in % (None when the total is unknown)."""
    if history_finished(channel):
        return 100
    total = channel.backfill_total
    if not total:
        return None
    return max(0, min(100, (channel.backfill_done or 0) * 100 // total))


def history_loaded(channel: Channel) -> str | None:
    """Messages loaded so far, 'N из ~M' (only 'N' when the total is unknown).

    None unless the history is being loaded or paused unfinished: a finished one shows 100%.
    """
    if history_finished(channel) or channel.status not in ("backfill", "paused"):
        return None
    done = channel.backfill_done or 0
    return f"{done} из ~{channel.backfill_total}" if channel.backfill_total else str(done)


def extraction_percent(session: Session, channel: Channel) -> int:
    """Share of the channel's posts that are no longer in status 'new', in %.

    Without posts it is 0 while the history is still loading and 100 once it is finished.
    """
    total, processed = session.execute(
        select(func.count(), func.count().filter(Post.status != "new")).where(
            Post.channel_id == channel.id
        )
    ).one()
    if not total:
        return 100 if progress_percent(channel) == 100 else 0
    return processed * 100 // total


def progress_context(session: Session, channel: Channel) -> dict:
    """Two stages for the progress block: history backfill, then extraction.

    The block keeps polling while the channel is being worked on (new/backfill/active) and one
    of the stages is below 100%. A paused or failed channel does not move, so it is not polled.
    """
    history = progress_percent(channel)
    extraction = extraction_percent(session, channel)
    complete = history == 100 and extraction == 100
    return {
        "ch": channel,
        "history": history,
        "loaded": history_loaded(channel),
        "extraction": extraction,
        "polling": channel.status in ("new", "backfill", "active") and not complete,
    }


def _roles(session: Session) -> list[str]:
    value = session.scalar(select(Setting.value).where(Setting.key == "roles"))
    return [r for r in value if isinstance(r, str)] if isinstance(value, list) else []


def channel_costs(session: Session, now: datetime) -> dict[int, tuple[float, float]]:
    """Extraction cost per channel: channel_id -> (since the month start, all time), USD.

    One query for all channels; a channel without extractions is absent from the result.
    """
    month = func.coalesce(
        func.sum(Extraction.cost_usd).filter(Extraction.created_at >= month_start(now)), 0.0
    )
    rows = session.execute(
        select(Post.channel_id, month, func.sum(Extraction.cost_usd))
        .join(Post, Post.id == Extraction.post_id)
        .group_by(Post.channel_id)
    ).all()
    return {channel_id: (float(m), float(total or 0.0)) for channel_id, m, total in rows}


def _list_item(
    session: Session,
    channel: Channel,
    costs: dict[int, tuple[float, float]],
    posts: int | None = None,
) -> dict:
    """Data of one list row (`_channel_row.html`), shared by the list and the HTMX row.

    `costs` is `channel_costs`; `posts` is the channel's post count when the list already
    counted it in one query, otherwise it is counted here.
    """
    if posts is None:
        posts = session.scalar(select(func.count()).where(Post.channel_id == channel.id))
    month, total = costs.get(channel.id, (0.0, 0.0))
    return {
        "ch": channel,
        "posts": posts,
        "progress": progress_percent(channel),
        "loaded": history_loaded(channel),
        "cost_month": month,
        "cost_total": total,
        "invite": invite_state(session, channel),
    }


def invite_state(session: Session, channel: Channel) -> str | None:
    """State of a private channel's invite for the admin: 'задана' or 'не читается' (none
    stored, or the key changed); None for a public channel. The value never leaves here."""
    if channel.username is not None:
        return None
    return "задана" if read_invite(session, channel) is not None else "не читается"


def _tab_url(tab: ChannelTab) -> str:
    return "/channels" if tab == "work" else "/channels?" + urlencode({"tab": tab})


def _render_list(
    request: Request,
    session: Session,
    status_code: int = 200,
    form: dict | None = None,
    error: str | None = None,
    message: str | None = None,
    tab: ChannelTab = "work",
    existing: Channel | None = None,
):
    """The list page: channels of one tab (`TAB_STATUSES`) and the counts of all tabs.

    `existing`: an archived channel the author tried to add again (the template links to it).
    """
    by_status = dict(
        session.execute(select(Channel.status, func.count()).group_by(Channel.status)).all()
    )
    counts = select(Post.channel_id, func.count().label("n")).group_by(Post.channel_id).subquery()
    rows = session.execute(
        select(Channel, func.coalesce(counts.c.n, 0))
        .outerjoin(counts, counts.c.channel_id == Channel.id)
        .where(Channel.status.in_(TAB_STATUSES[tab]))
        .order_by(Channel.id)
    ).all()
    costs = channel_costs(session, datetime.now(UTC))
    context = {
        "tab": tab,
        "tab_items": [
            (key, label, _tab_url(key), sum(by_status.get(s, 0) for s in TAB_STATUSES[key]))
            for key, label in TAB_LABELS
        ],
        "items": [_list_item(session, ch, costs, n) for ch, n in rows],
        "roles": _roles(session),
        "periods": PERIODS,
        "purpose_max": CHANNEL_PURPOSE_MAX,
        "form": form or {"username": "", "months": 12, "role": "", "purpose": ""},
        "error": error,
        "message": message,
        "existing": existing,
    }
    return templates.TemplateResponse(request, "channels.html", context, status_code=status_code)


@router.get("/channels", response_class=HTMLResponse)
def channels_page(request: Request, session: SessionDep, tab: ChannelTab = "work"):
    """The channel list by tab; an unknown `tab` → 422."""
    return _render_list(request, session, tab=tab)


@router.post("/channels", response_class=HTMLResponse)
def channels_add(
    request: Request,
    session: SessionDep,
    username: str = Form(""),
    months: int = Form(12),
    role: str = Form(""),
    purpose: str = Form(""),
    mode: str = Form("add"),
):
    """Queue a channel (status 'new'); the worker resolves it in Telegram. No Telegram here.

    The field takes @username, a t.me link or an invite link (`parse_channel_ref`); an invite
    queues a private channel with the invite stored encrypted (`queue_invite_channel`).
    `mode=analyze` ("Быстрый анализ"): the worker only analyses the channel (status 'review');
    the period is chosen later on the channel page, so the one from the form is ignored.
    """
    analyze = mode == "analyze"
    try:
        kind, ref = parse_channel_ref(username)
    except ValueError as e:
        kind, ref, ref_error = None, "", str(e)
    # Only a parsed username goes back into the form: an invite hash is never echoed.
    shown = username if kind == "username" else ""
    form = {"username": shown, "months": months, "role": role, "purpose": purpose}

    def fail(text: str):
        session.rollback()
        return _render_list(request, session, 400, form=form, error=text)

    if kind is None:
        return fail(ref_error)
    if analyze:
        months = DEFAULT_ANALYZE_MONTHS
    elif months not in {m for m, _ in PERIODS}:
        return fail("Период должен быть 1, 3, 6 или 12 месяцев.")
    if role and role not in _roles(session):
        return fail("Такой роли нет в настройках.")
    if len(purpose.strip()) > CHANNEL_PURPOSE_MAX:
        return fail(f"Цель не длиннее {CHANNEL_PURPOSE_MAX} символов.")

    queue = queue_invite_channel if kind == "invite" else queue_channel
    try:
        result = queue(
            session, ref, months, role or None, purpose.strip() or None, analyze_only=analyze
        )
    except ValueError as e:
        return fail(str(e))
    session.commit()

    if kind == "invite":
        if analyze:
            return RedirectResponse(f"/channels/{result.id}", status_code=303)
        return _render_list(
            request, session, message="Канал по ссылке добавлен, воркер подпишется и прочитает его"
        )

    ch = result.channel
    if not result.created and ch.status == "archived":
        return _render_list(request, session, tab="archive", existing=ch)
    if not result.created:
        label = f"@{ch.username}" if ch.username else f"№{ch.id}"
        return _render_list(
            request,
            session,
            message=f"Канал {label} уже добавлен (статус: {status_label(ch.status)}), "
            "ничего не изменено.",
        )
    return RedirectResponse(f"/channels/{ch.id}" if analyze else "/channels", status_code=303)


def _safe_next(value: str) -> str:
    return value if value.startswith("/channels") else "/channels"


def _get_channel(session: Session, channel_id: int) -> Channel:
    channel = session.get(Channel, channel_id)
    if channel is None:
        raise HTTPException(404, "Канал не найден")
    return channel


def _render_row(
    request: Request,
    session: Session,
    channel: Channel,
    error: str | None = None,
    status_code: int = 200,
):
    item = _list_item(session, channel, channel_costs(session, datetime.now(UTC)))
    context = {"item": item, "row_error": error}
    return templates.TemplateResponse(
        request, "_channel_row.html", context, status_code=status_code
    )


def _transition(request: Request, session: Session, channel_id: int, change, next: str):
    """Apply a status transition of `core.collector.channels` and answer.

    HTMX (`HX-Request`) gets the list row `_channel_row.html`; a plain form is redirected
    (303) to the safe `next`. An invalid transition → rollback and 400: the same row with
    the error for HTMX, the list page with the error for a form.
    """
    channel = _get_channel(session, channel_id)
    htmx = request.headers.get("hx-request") == "true"
    try:
        change(session, channel)
    except ValueError as e:
        session.rollback()
        if htmx:
            return _render_row(request, session, channel, error=str(e), status_code=400)
        return _render_list(request, session, 400, error=str(e))
    session.commit()
    if htmx:
        return _render_row(request, session, channel)
    return RedirectResponse(_safe_next(next), status_code=303)


@router.post("/channels/{channel_id}/pause", response_class=HTMLResponse)
def channel_pause(
    request: Request, channel_id: int, session: SessionDep, next: str = Form("/channels")
):
    return _transition(request, session, channel_id, pause_channel, next)


@router.post("/channels/{channel_id}/resume", response_class=HTMLResponse)
def channel_resume(
    request: Request, channel_id: int, session: SessionDep, next: str = Form("/channels")
):
    """A channel that never finished its history goes back to the backfill."""
    return _transition(request, session, channel_id, resume_channel, next)


@router.post("/channels/{channel_id}/archive", response_class=HTMLResponse)
def channel_archive(
    request: Request, channel_id: int, session: SessionDep, next: str = Form("/channels")
):
    """The channel is neither collected nor analysed; its data stays."""
    return _transition(request, session, channel_id, archive_channel, next)


@router.post("/channels/{channel_id}/unarchive", response_class=HTMLResponse)
def channel_unarchive(
    request: Request, channel_id: int, session: SessionDep, next: str = Form("/channels")
):
    """Back from the archive: paused, or review for a quick-analysis channel."""
    return _transition(request, session, channel_id, unarchive_channel, next)


@router.post("/channels/{channel_id}/subscription/retry", response_class=HTMLResponse)
def channel_subscription_retry(
    request: Request,
    channel_id: int,
    session: SessionDep,
    invite: str = Form(""),
    next: str = Form("/channels"),
):
    """«Повторить» a failed subscription, optionally with a new invite link (private only).

    The link is stored encrypted and never echoed: the error texts of `retry_subscription`
    are fixed.
    """

    def change(session: Session, channel: Channel) -> None:
        retry_subscription(session, channel, invite or None)

    return _transition(request, session, channel_id, change, next)


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _extraction_filter(forecast: bool, topic: str, reviewed: bool):
    """One EXISTS over the post's current extraction (no duplicate post rows).

    Returns None when no extraction filter is set. "Has forecast" means a row in `forecasts`
    that belongs to the current extraction (claims with a failed quote check are not copied there).
    """
    conditions = []
    if forecast:
        conditions.append(
            select(Forecast.id).where(Forecast.extraction_id == Extraction.id).exists()
        )
    if topic:
        conditions.append(Extraction.data["topics"].contains([topic]))
    if reviewed:
        conditions.append(Extraction.review.is_not(None))
    if not conditions:
        return None
    return (
        select(Extraction.id)
        .where(Extraction.post_id == Post.id, Extraction.is_current, *conditions)
        .exists()
    )


def _feed_context(
    session: Session,
    channel_id: int,
    q: str | None,
    date_from: str | None,
    date_to: str | None,
    page: int,
    forecast: str | None = None,
    topic: str | None = None,
    reviewed: str | None = None,
) -> dict:
    q = (q or "").strip()
    date_from = (date_from or "").strip()
    date_to = (date_to or "").strip()
    page = max(page, 1)
    tz = ZoneInfo(get_settings().app_tz)
    # Checkboxes are on when the value is "1"; an unknown topic is ignored (the select
    # only offers known ones, so it can come only from a hand-made URL).
    forecast_on = forecast == "1"
    reviewed_on = reviewed == "1"
    topic_list = load_topics(session)
    topic = (topic or "").strip()
    if topic not in {t["code"] for t in topic_list}:
        topic = ""

    stmt = select(Post).where(Post.channel_id == channel_id)
    extraction_exists = _extraction_filter(forecast_on, topic, reviewed_on)
    if extraction_exists is not None:
        stmt = stmt.where(extraction_exists)
    if q:
        stmt = stmt.where(
            or_(
                Post.search.op("@@")(func.websearch_to_tsquery("russian", q)),
                Post.search.op("@@")(func.websearch_to_tsquery("english", q)),
            )
        )
    # Dates are calendar days in the app time zone; date_to is inclusive.
    errors = []
    bounds = {}
    for key, raw, name in (("from", date_from, "С даты"), ("to", date_to, "По дату")):
        parsed = _parse_date(raw)
        if raw and parsed is None:
            errors.append(f"«{name}»: ожидается дата в формате ГГГГ-ММ-ДД.")
        bounds[key] = parsed
    if bounds["from"]:
        d = bounds["from"]
        stmt = stmt.where(Post.date >= datetime(d.year, d.month, d.day, tzinfo=tz))
    if bounds["to"]:
        d = bounds["to"]
        stmt = stmt.where(
            Post.date < datetime(d.year, d.month, d.day, tzinfo=tz) + timedelta(days=1)
        )

    rows = session.scalars(
        stmt.order_by(Post.date.desc(), Post.id.desc())
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    ).all()

    def query_string(target_page: int) -> str:
        params = {
            "q": q,
            "date_from": date_from,
            "date_to": date_to,
            "forecast": "1" if forecast_on else "",
            "topic": topic,
            "reviewed": "1" if reviewed_on else "",
        }
        params = {k: v for k, v in params.items() if v}
        if target_page > 1:
            params["page"] = str(target_page)
        return "?" + urlencode(params) if params else ""

    return {
        "channel_id": channel_id,
        "posts": rows[:PAGE_SIZE],
        "page": page,
        "qs_prev": query_string(page - 1) if page > 1 else None,
        "qs_next": query_string(page + 1) if len(rows) > PAGE_SIZE else None,
        "q": q,
        "date_from": date_from,
        "date_to": date_to,
        "forecast": forecast_on,
        "topic": topic,
        "reviewed": reviewed_on,
        "topics": [(t["code"], t["title"]) for t in topic_list],
        "filter_errors": errors,
    }


def profile_context(
    session: Session,
    channel: Channel,
    message: str | None = None,
    error: str | None = None,
) -> dict:
    """Context of the profile block: stored profile, role choices and the recalculation price."""
    profile = channel.profile if isinstance(channel.profile, dict) else None
    answer = profile.get("answer") if profile else None
    answer = answer if isinstance(answer, dict) else None
    suggested = answer.get("suggested_role") if answer else None
    return {
        "ch": channel,
        "profile": profile,
        "stats": (profile or {}).get("stats") or {},
        "answer": answer,
        "verdict_label": VERDICT_LABELS.get(channel.profile_verdict or ""),
        "suggested_role": suggested if suggested != channel.role_main else None,
        "roles": _roles(session),
        "estimate": estimate_cost(session, "profile", 1),
        "message": message,
        "error": error,
    }


def rating_context(session: Session, channel: Channel) -> dict:
    """Context of the rating block: the channel row of `channel_ratings` (or None), calibration."""
    row = next((r for r in channel_ratings(session) if r.channel_id == channel.id), None)
    return {
        "rating": row,
        "min_rated": MIN_RATED,
        "calibration_rows": calibration(session, channel.id),
        "calibration_min": CALIBRATION_MIN,
    }


def trust_context(session: Session, channel: Channel) -> dict:
    """Context of the shares under the rating in «Насколько верить»: `channel_trust` for now."""
    return {
        "trust": channel_trust(session, channel.id, datetime.now(UTC)),
        "trust_days": TRUST_DAYS,
        "trust_min_claims": TRUST_MIN_CLAIMS,
        "trust_min_posts": TRUST_MIN_POSTS,
        "origin_labels": ORIGIN_LABELS,
    }


def positions_context(
    session: Session, channel: Channel, topic: str | None = None, page: int = 1
) -> dict:
    """Context of the "Позиции" tab: one page of `story_positions`, the topic filter, the pager
    and the hint that theses (stance changes) are off. An unknown topic is ignored."""
    topic_list = load_topics(session)
    topic = (topic or "").strip()
    if topic not in {t["code"] for t in topic_list}:
        topic = ""
    page = max(page, 1)
    rows, total = story_positions(session, channel.id, topic or None, page)

    def query_string(target_page: int) -> str:
        params = {"topic": topic} if topic else {}
        if target_page > 1:
            params["page"] = str(target_page)
        return "?" + urlencode(params) if params else ""

    return {
        "channel_id": channel.id,
        "rows": rows,
        "total": total,
        "page": page,
        "qs_prev": query_string(page - 1) if page > 1 else None,
        "qs_next": query_string(page + 1) if page * POSITIONS_PAGE_SIZE < total else None,
        "topic": topic,
        "topics": [(t["code"], t["title"]) for t in topic_list],
        "theses_off": get_setting(session, "theses_enabled", False) is not True,
    }


def _view_post_ids(content: dict) -> set[int]:
    """All `post_ids` of a view's theses and forecasts (ints only)."""
    ids: set[int] = set()
    for key in ("theses", "forecasts"):
        items = content.get(key)
        for item in items if isinstance(items, list) else []:
            post_ids = item.get("post_ids") if isinstance(item, dict) else None
            for pid in post_ids if isinstance(post_ids, list) else []:
                if isinstance(pid, int) and not isinstance(pid, bool):
                    ids.add(pid)
    return ids


def _view_item(row: ChannelView, links: dict[int, dict]) -> dict:
    """One `channel_views` row for the template; post ids not of the channel are dropped."""
    content = row.content if isinstance(row.content, dict) else {}

    def posts(item: dict) -> list[dict]:
        post_ids = item.get("post_ids")
        return [
            links[pid]
            for pid in (post_ids if isinstance(post_ids, list) else [])
            if isinstance(pid, int) and not isinstance(pid, bool) and pid in links
        ]

    theses = []
    for item in content.get("theses") or []:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            continue
        status = item.get("status")
        label, tone = VIEW_STATUS_BADGES.get(status, (str(status), "muted"))
        prev_text = item.get("prev_text")
        theses.append(
            {
                "text": item["text"],
                "label": label,
                "tone": tone,
                "prev_text": prev_text if isinstance(prev_text, str) else None,
                "posts": posts(item),
            }
        )
    forecasts = [
        {"text": item["text"], "posts": posts(item)}
        for item in content.get("forecasts") or []
        if isinstance(item, dict) and isinstance(item.get("text"), str)
    ]
    left = content.get("left_posts")
    return {
        "id": row.id,
        "created_at": row.created_at,
        "period_from": row.period_from,
        "period_to": row.period_to,
        "model": row.model,
        "cost_usd": row.cost_usd,
        "summary": content.get("summary") if isinstance(content.get("summary"), str) else "",
        "tone": content.get("tone") if isinstance(content.get("tone"), str) else "",
        "theses": theses,
        "forecasts": forecasts,
        "left_posts": left if isinstance(left, int) and not isinstance(left, bool) else 0,
    }


def _view_attempt_error(session: Session, channel: Channel, latest: ChannelView | None):
    """The worker step's last failed attempt for the channel (`settings.channel_view_attempts`):
    `{"error", "at", "count"}`, or None if there is none or a view was built after it."""
    record = get_setting(session, VIEW_ATTEMPTS_KEY)
    channels = record.get("channels") if isinstance(record, dict) else None
    entry = channels.get(str(channel.id)) if isinstance(channels, dict) else None
    if not isinstance(entry, dict) or not entry.get("error"):
        return None
    try:
        at = datetime.fromisoformat(entry.get("last_at"))
    except (TypeError, ValueError):
        at = None
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    if latest is not None and at is not None and latest.created_at >= at:
        return None
    return {"error": str(entry["error"]), "at": at, "count": entry.get("count")}


def view_context(
    session: Session,
    channel: Channel,
    page: int = 1,
    message: str | None = None,
    error: str | None = None,
) -> dict:
    """Context of the "Взгляд автора" tab: the latest view, one page of older views
    (`VIEW_HISTORY_PAGE_SIZE`), the step's last failed attempt and the rebuild price.
    Post links come from `posts` of this channel; ids from the model answer that are not
    there are dropped (the answer is data)."""
    page = max(page, 1)
    order = (ChannelView.created_at.desc(), ChannelView.id.desc())
    where = ChannelView.channel_id == channel.id
    latest = session.scalar(select(ChannelView).where(where).order_by(*order).limit(1))
    total = session.scalar(select(func.count(ChannelView.id)).where(where)) or 0
    history = list(
        session.scalars(
            select(ChannelView)
            .where(where)
            .order_by(*order)
            .offset(1 + (page - 1) * VIEW_HISTORY_PAGE_SIZE)
            .limit(VIEW_HISTORY_PAGE_SIZE)
        )
    )
    rows = ([latest] if latest is not None else []) + history
    ids: set[int] = set()
    for row in rows:
        if isinstance(row.content, dict):
            ids |= _view_post_ids(row.content)
    links: dict[int, dict] = {}
    if ids:
        found = session.execute(
            select(Post.id, Post.tg_msg_id, Post.url).where(
                Post.id.in_(ids), Post.channel_id == channel.id
            )
        ).all()
        links = {pid: {"label": f"пост {msg_id}", "url": url} for pid, msg_id, url in found}
    history_total = max(total - 1, 0)
    return {
        "channel_id": channel.id,
        "latest": _view_item(latest, links) if latest is not None else None,
        "history": [_view_item(row, links) for row in history],
        "history_total": history_total,
        "page": page,
        "prev_page": page - 1 if page > 1 else None,
        "next_page": page + 1 if page * VIEW_HISTORY_PAGE_SIZE < history_total else None,
        "attempt": _view_attempt_error(session, channel, latest),
        "estimate": estimate_cost(session, "channel_view", 1),
        "days": VIEW_DAYS,
        "message": message,
        "error": error,
    }


def consistency_context(session: Session, channel: Channel) -> dict:
    """Context of the "Связность прогнозов" block: contradictions of the channel's positions with
    confirmed question edges (empty list without questions or edges)."""
    return {"consistency": author_consistency(session, channel.id)}


def retry_context(session: Session, channel: Channel, message: str | None = None) -> dict:
    """Context of the 'retry posts with error' block: how many posts of the channel failed."""
    count = session.scalar(
        select(func.count()).where(Post.channel_id == channel.id, Post.status == "error")
    )
    return {"ch": channel, "error_count": count or 0, "message": message}


def _card_options(values: list[str], current: str | None) -> list[tuple[str, str]]:
    """Select options: the settings list; a stale current value stays visible, marked."""
    options = [(v, v) for v in values]
    if current and current not in values:
        options.append((current, f"{current} (нет в настройках)"))
    return options


def card_context(
    session: Session,
    channel: Channel,
    form: dict | None = None,
    message: str | None = None,
    error: str | None = None,
) -> dict:
    """Context of the channel card block. `form` (submitted values) wins over the stored ones."""
    form = form or {
        "role_main": channel.role_main or "",
        "role_extra": channel.role_extra or "",
        "purpose": channel.purpose or "",
        "side": channel.side or "",
        "school": channel.school or "",
        "side_code": channel.side_code or "",
    }
    schools = get_setting(session, "schools")
    schools = [s for s in schools if isinstance(s, str)] if isinstance(schools, list) else []
    sides = get_setting(session, "sides")
    sides = [s for s in sides if isinstance(s, str)] if isinstance(sides, list) else []
    roles = _roles(session)
    return {
        "ch": channel,
        "form": form,
        "options": {
            "role_main": _card_options(roles, form["role_main"]),
            "role_extra": _card_options(roles, form["role_extra"]),
            "school": _card_options(schools, form["school"]),
            "side_code": _card_options(sides, form["side_code"]),
        },
        "text_max": CARD_TEXT_MAX,
        "message": message,
        "error": error,
    }


def _render_profile(
    request: Request,
    session: Session,
    channel: Channel,
    message: str | None = None,
    error: str | None = None,
    status_code: int = 200,
):
    context = profile_context(session, channel, message, error)
    return templates.TemplateResponse(request, "_profile.html", context, status_code=status_code)


@router.get("/channels/{channel_id}", response_class=HTMLResponse)
def channel_page(
    request: Request,
    channel_id: int,
    session: SessionDep,
    q: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    forecast: str | None = None,
    topic: str | None = None,
    reviewed: str | None = None,
):
    channel = _get_channel(session, channel_id)
    if channel.status == "review":
        return _render_review(request, session, channel)
    context = _feed_context(
        session, channel_id, q, date_from, date_to, page, forecast, topic, reviewed
    )
    context.update(progress_context(session, channel))
    context.update(profile_context(session, channel))
    context.update(rating_context(session, channel))
    context.update(trust_context(session, channel))
    context.update(consistency_context(session, channel))
    context.update(retry_context(session, channel))
    context["card"] = card_context(session, channel)
    # `topic` and `page` of the page belong to the feed; the tab pages via its own fragment.
    context["positions"] = positions_context(session, channel, None, 1)
    context["view"] = view_context(session, channel, 1)
    context["charts"] = channel_charts(session, channel_id)
    context["invite"] = invite_state(session, channel)
    return templates.TemplateResponse(request, "channel.html", context)


@router.post("/channels/{channel_id}/card", response_class=HTMLResponse)
def channel_card_save(
    request: Request,
    channel_id: int,
    session: SessionDep,
    role_main: str = Form(""),
    role_extra: str = Form(""),
    purpose: str = Form(""),
    side: str = Form(""),
    school: str = Form(""),
    side_code: str = Form(""),
):
    """Save the channel card (roles, purpose, side, school, side_code); answers with the block."""
    channel = _get_channel(session, channel_id)
    form = {
        "role_main": role_main,
        "role_extra": role_extra,
        "purpose": purpose,
        "side": side,
        "school": school,
        "side_code": side_code,
    }
    try:
        if len(purpose.strip()) > CHANNEL_PURPOSE_MAX:
            raise ValueError(f"Цель не длиннее {CHANNEL_PURPOSE_MAX} символов.")
        update_card(session, channel, **form)
    except ValueError as e:
        session.rollback()
        context = card_context(session, channel, form, error=str(e))
        return templates.TemplateResponse(request, "_channel_card.html", context, status_code=400)
    session.commit()
    return templates.TemplateResponse(
        request, "_channel_card.html", card_context(session, channel, message="Сохранено")
    )


@router.get("/channels/{channel_id}/progress", response_class=HTMLResponse)
def channel_progress(request: Request, channel_id: int, session: SessionDep):
    """The progress block alone: polled every 5 s until history and extraction reach 100%."""
    channel = _get_channel(session, channel_id)
    return templates.TemplateResponse(request, "_progress.html", progress_context(session, channel))


@router.post("/channels/{channel_id}/retry-errors", response_class=HTMLResponse)
def channel_retry_errors(request: Request, channel_id: int, session: SessionDep):
    """Put the channel's posts with status 'error' back to 'new'; the worker picks them up."""
    channel = _get_channel(session, channel_id)
    count = retry_errors(session, channel_id)
    session.commit()
    message = f"{count} {_posts_queued(count)}" if count else "Постов с ошибкой нет."
    return templates.TemplateResponse(
        request, "_retry_errors.html", retry_context(session, channel, message)
    )


def _posts_queued(count: int) -> str:
    """Russian plural: 'пост поставлен', 'поста поставлены', 'постов поставлены' в очередь."""
    if count % 10 == 1 and count % 100 != 11:
        return "пост поставлен в очередь"
    if count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14):
        return "поста поставлены в очередь"
    return "постов поставлены в очередь"


@router.post("/channels/{channel_id}/profile/rebuild", response_class=HTMLResponse)
def profile_rebuild(request: Request, channel_id: int, session: SessionDep, llm: LlmDep):
    """Rebuild the profile now (synchronously); answers with the profile block."""
    channel = _get_channel(session, channel_id)

    def fail(text: str):
        session.rollback()
        return _render_profile(request, session, channel, error=text, status_code=400)

    try:
        # The LLM call goes first: the gateway commits the session after writing llm_usage.
        build_profile(session, channel, llm)
        session.commit()
    except BudgetExceeded:
        return fail("Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
    except LLMBadResponse as e:
        return fail(f"Модель ответила неверно дважды подряд: {e}")
    except LLMError as e:
        return fail(f"Ошибка обращения к LLM: {e}")
    except LookupError:
        return fail("Нет активного промпта профиля.")
    return _render_profile(request, session, channel, message="Профиль пересчитан.")


def _set_role(request: Request, session: Session, channel: Channel, role: str, message: str):
    """Set `role_main` to a role from the settings list; 400 for any other value."""
    if not role or role not in _roles(session):
        session.rollback()
        return _render_profile(
            request, session, channel, error="Такой роли нет в настройках.", status_code=400
        )
    channel.role_main = role
    session.commit()
    return _render_profile(request, session, channel, message=message)


@router.post("/channels/{channel_id}/profile/accept-role", response_class=HTMLResponse)
def profile_accept_role(request: Request, channel_id: int, session: SessionDep):
    """'Принять роль': role_main becomes the role suggested by the profile."""
    channel = _get_channel(session, channel_id)
    profile = channel.profile if isinstance(channel.profile, dict) else {}
    answer = profile.get("answer") if isinstance(profile.get("answer"), dict) else {}
    role = answer.get("suggested_role")
    if not isinstance(role, str) or not role:
        return _render_profile(
            request, session, channel, error="В профиле нет предложенной роли.", status_code=400
        )
    return _set_role(request, session, channel, role, f"Роль канала: «{role}».")


@router.post("/channels/{channel_id}/profile/set-role", response_class=HTMLResponse)
def profile_set_role(request: Request, channel_id: int, session: SessionDep, role: str = Form("")):
    """'Сменить роль': role_main becomes the chosen role."""
    channel = _get_channel(session, channel_id)
    return _set_role(request, session, channel, role, f"Роль канала: «{role}».")


def period_options(session: Session, channel: Channel) -> list[dict]:
    """Periods for the 'review' form: months, label, message count and price estimate.

    The count comes from the quick analysis (`quick["counts"]`, keys are strings); an unknown
    count gives no price either (None).
    """
    counts = (channel.quick or {}).get("counts") or {}
    options = []
    for months, label in PERIODS:
        count = counts.get(str(months))
        count = count if isinstance(count, int) and not isinstance(count, bool) else None
        cost = estimate_cost(session, "extraction", count) if count is not None else None
        options.append({"months": months, "label": label, "count": count, "cost": cost})
    return options


def _review_context(
    session: Session,
    channel: Channel,
    form: dict | None = None,
    error: str | None = None,
) -> dict:
    suggestion = (channel.quick or {}).get("suggestion")
    suggestion = suggestion if isinstance(suggestion, dict) else None
    # {"error": ..., "failed_at": ...}: the analysis failed; no advice, a retry button instead.
    failure = suggestion if suggestion and isinstance(suggestion.get("error"), str) else None
    failed_at = None
    if failure and isinstance(failure.get("failed_at"), str):
        try:
            failed_at = datetime.fromisoformat(failure["failed_at"])
        except ValueError:
            failed_at = None
    # {"no_sample": true} is a final answer without recommendations: the form is shown empty.
    advice = suggestion if suggestion and not suggestion.get("no_sample") and not failure else {}
    roles = _roles(session)
    if form is None:
        # What the author typed when adding the channel wins over the model's advice.
        role = channel.role_main or advice.get("role") or ""
        topics = advice.get("topics")
        form = {
            "role": role if role in roles else "",
            "purpose": channel.purpose or advice.get("purpose") or "",
            "months": channel.backfill_months
            if channel.backfill_months in {m for m, _ in PERIODS}
            else DEFAULT_ANALYZE_MONTHS,
        }
    else:
        topics = advice.get("topics")
    # A code removed from the list later stays readable: its label is the code itself.
    titles = {t["code"]: t["title"] for t in load_topics(session)}
    topics = [titles.get(t, t) for t in topics if isinstance(t, str)] if topics else []
    return {
        "ch": channel,
        "analyzing": suggestion is None,
        "advice": advice,
        "quick_error": failure["error"] if failure else None,
        "quick_failed_at": failed_at,
        "topic_labels": topics,
        "roles": roles,
        "options": period_options(session, channel),
        "form": form,
        "error": error,
        "purpose_max": PURPOSE_MAX,
    }


def _render_review(
    request: Request,
    session: Session,
    channel: Channel,
    form: dict | None = None,
    error: str | None = None,
    status_code: int = 200,
):
    context = _review_context(session, channel, form, error)
    return templates.TemplateResponse(
        request, "channel_review.html", context, status_code=status_code
    )


@router.get("/channels/{channel_id}/review", response_class=HTMLResponse)
def channel_review_fragment(request: Request, channel_id: int, session: SessionDep):
    """The review block alone: polled every 5 s until the quick analysis has an answer."""
    channel = _get_channel(session, channel_id)
    return templates.TemplateResponse(
        request, "_channel_review.html", _review_context(session, channel)
    )


@router.post("/channels/{channel_id}/quick/retry", response_class=HTMLResponse)
def channel_quick_retry(request: Request, channel_id: int, session: SessionDep):
    """'Повторить анализ': clear the failure mark; the worker analyzes the channel again."""
    channel = _get_channel(session, channel_id)
    if channel.status != "review":
        error = "Канал не ожидает решения после быстрого анализа."
        context = _review_context(session, channel, error=error)
        return templates.TemplateResponse(request, "_channel_review.html", context, status_code=400)
    quick = dict(channel.quick or {})
    quick["suggestion"] = None
    channel.quick = quick
    session.commit()
    return templates.TemplateResponse(
        request, "_channel_review.html", _review_context(session, channel)
    )


@router.post("/channels/{channel_id}/approve", response_class=HTMLResponse)
def channel_approve(
    request: Request,
    channel_id: int,
    session: SessionDep,
    months: int = Form(0),
    role: str = Form(""),
    purpose: str = Form(""),
):
    """'Добавить': review -> backfill with the chosen period, role and purpose. No Telegram."""
    channel = _get_channel(session, channel_id)
    form = {"role": role, "purpose": purpose, "months": months}

    def fail(text: str):
        session.rollback()
        return _render_review(request, session, channel, form, text, 400)

    purpose = purpose.strip()
    if role and role not in _roles(session):
        return fail("Такой роли нет в настройках.")
    if len(purpose) > PURPOSE_MAX:
        return fail(f"Цель не длиннее {PURPOSE_MAX} символов.")
    try:
        approve_review(session, channel, months, role or None, purpose or None, datetime.now(UTC))
    except ValueError as e:
        return fail(str(e))
    session.commit()
    return RedirectResponse("/channels", status_code=303)


@router.post("/channels/{channel_id}/reject", response_class=HTMLResponse)
def channel_reject(request: Request, channel_id: int, session: SessionDep):
    """'Отклонить': review -> rejected."""
    channel = _get_channel(session, channel_id)
    try:
        reject_review(session, channel)
    except ValueError as e:
        session.rollback()
        return _render_review(request, session, channel, error=str(e), status_code=400)
    session.commit()
    return RedirectResponse("/channels", status_code=303)


@router.get("/channels/{channel_id}/posts", response_class=HTMLResponse)
def channel_posts(
    request: Request,
    channel_id: int,
    session: SessionDep,
    q: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    forecast: str | None = None,
    topic: str | None = None,
    reviewed: str | None = None,
):
    """The feed block alone: the HTMX target of the search form."""
    _get_channel(session, channel_id)
    context = _feed_context(
        session, channel_id, q, date_from, date_to, page, forecast, topic, reviewed
    )
    return templates.TemplateResponse(request, "_posts.html", context)


@router.get("/channels/{channel_id}/positions", response_class=HTMLResponse)
def channel_positions(
    request: Request,
    channel_id: int,
    session: SessionDep,
    topic: str | None = None,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
):
    """The "Позиции" tab alone: the HTMX target of its topic filter and pager."""
    channel = _get_channel(session, channel_id)
    context = {"positions": positions_context(session, channel, topic, page)}
    return templates.TemplateResponse(request, "_channel_positions.html", context)


def _render_view(
    request: Request,
    session: Session,
    channel: Channel,
    page: int = 1,
    message: str | None = None,
    error: str | None = None,
    status_code: int = 200,
):
    context = {"view": view_context(session, channel, page, message, error)}
    return templates.TemplateResponse(
        request, "_channel_view.html", context, status_code=status_code
    )


@router.get("/channels/{channel_id}/view", response_class=HTMLResponse)
def channel_view(
    request: Request,
    channel_id: int,
    session: SessionDep,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
):
    """The "Взгляд автора" tab alone: the HTMX target of its pager."""
    channel = _get_channel(session, channel_id)
    return _render_view(request, session, channel, page)


@router.post("/channels/{channel_id}/view/rebuild", response_class=HTMLResponse)
def channel_view_rebuild(request: Request, channel_id: int, session: SessionDep, llm: LlmDep):
    """Build the channel's view now (synchronously, `daily`); the step's attempts are untouched.
    Answers with the tab block; gateway errors and no input posts → rollback and 400."""
    channel = _get_channel(session, channel_id)

    def fail(text: str):
        session.rollback()
        return _render_view(request, session, channel, error=text, status_code=400)

    try:
        # The LLM call goes first: the gateway commits the session after writing llm_usage.
        row = build_view(session, channel, llm, datetime.now(UTC), "daily")
    except BudgetExceeded:
        return fail("Месячный лимит расходов на LLM исчерпан.")
    except PeakHoursDeferred:
        return fail("Сейчас часы пик: вызов отложен, попробуйте позже.")
    except (LLMBadResponse, ViewSchemaError) as e:
        return fail(f"Модель ответила неверно дважды подряд: {e}")
    except LLMError as e:
        return fail(f"Ошибка обращения к LLM: {e}")
    except LookupError:
        return fail("Нет активного промпта «Взгляд автора».")
    if row is None:
        return fail(VIEW_NO_INPUT)
    session.commit()
    return _render_view(request, session, channel, message="Срез обновлён.")
