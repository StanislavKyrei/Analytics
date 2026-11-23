"""Weekly channel view ("Взгляд автора"): model input, answer cleaning and the saved view.

The input holds the channel's own analysed posts of the last `VIEW_DAYS` days (summary and
confirmed-quote claims) and the live theses of the channel's previous view. The answer is data:
every `post_id` and `prev_id` is checked against the input, a bad element is dropped, not the
whole answer. `build_view` calls the model before any own DB change and adds a `channel_views`
row (flush only; the caller commits). The paid worker step `channel_view_step` builds one view
per channel per weekly slot (`settings.channel_view_schedule`, local `APP_TZ`).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from core.config import get_settings
from core.db.models import CHANNEL_IDLE_STATUSES, Channel, ChannelView, Extraction, Post
from core.db.settings import get_setting, set_setting
from core.digest.schedule import _parse_iso, _parse_time
from core.llm_gateway import LLMBadResponse, LLMRejected, LLMResult, call_llm
from core.prompts import active_prompt, save_snapshot

logger = logging.getLogger(__name__)

VIEW_DAYS = 7
VIEW_MAX_POSTS = 80
VIEW_MAX_CLAIMS = 6
VIEW_MAX_PREVIOUS = 10
VIEW_MAX_THESES = 10
VIEW_MAX_FORECASTS = 10
VIEW_STATUSES = ("new", "same", "changed", "dropped")
SUMMARY_MAX = 1000
TEXT_MAX = 500
TONE_MAX = 200
# One call and one retry after an unusable answer.
MAX_ATTEMPTS = 2

VIEW_ENABLED_KEY = "channel_view_enabled"
VIEW_SCHEDULE_KEY = "channel_view_schedule"
VIEW_ATTEMPTS_KEY = "channel_view_attempts"
DEFAULT_SCHEDULE: dict[str, Any] = {"weekday": 1, "time": "06:00"}
# Failed step attempts per channel and slot, with a pause between them.
VIEW_MAX_ATTEMPTS = 2
VIEW_RETRY_PAUSE = timedelta(minutes=15)
ERROR_MAX = 500


class ViewSchemaError(ValueError):
    """The model answer is not an object with a non-empty `summary` (message in Russian)."""


class ViewInput(NamedTuple):
    """Model input (`data`) and the number of window posts beyond `VIEW_MAX_POSTS`."""

    data: dict[str, Any]
    left_posts: int


def _is_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _view_posts_filter(channel_id: int, now: datetime) -> tuple[Any, ...]:
    """Own analysed posts of the channel in `[now - VIEW_DAYS, now]`, extraction not `skip`."""
    skipped = func.coalesce(Extraction.data["skip"].astext, "false") == "true"
    return (
        Post.channel_id == channel_id,
        Post.status == "done",
        Post.deleted_at.is_(None),
        Post.origin_post_id.is_(None),
        ~skipped,
        Post.date >= now - timedelta(days=VIEW_DAYS),
        Post.date <= now,
    )


def _claims(data: Any) -> list[dict[str, Any]]:
    """Up to `VIEW_MAX_CLAIMS` claims with `quote_ok is True` and a text (kind, text, origin)."""
    raw = data.get("claims") if isinstance(data, dict) else None
    result: list[dict[str, Any]] = []
    for claim in raw if isinstance(raw, list) else []:
        if not isinstance(claim, dict) or claim.get("quote_ok") is not True:
            continue
        text = claim.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        result.append({"kind": claim.get("kind"), "text": text, "origin": claim.get("origin")})
        if len(result) >= VIEW_MAX_CLAIMS:
            break
    return result


def _previous(session: Session, channel_id: int) -> list[dict[str, Any]]:
    """Theses of the channel's latest view with `status != dropped`, numbered 1..n."""
    content = session.scalar(
        select(ChannelView.content)
        .where(ChannelView.channel_id == channel_id)
        .order_by(ChannelView.created_at.desc(), ChannelView.id.desc())
        .limit(1)
    )
    theses = content.get("theses") if isinstance(content, dict) else None
    texts = [
        t["text"]
        for t in (theses if isinstance(theses, list) else [])
        if isinstance(t, dict)
        and t.get("status") != "dropped"
        and isinstance(t.get("text"), str)
        and t["text"].strip()
    ]
    return [{"id": i, "text": text} for i, text in enumerate(texts[:VIEW_MAX_PREVIOUS], 1)]


def build_view_input(session: Session, channel: Channel, now: datetime) -> ViewInput:
    """Model input `{"channel", "period", "posts", "previous"}` and the count of posts left out.

    Posts: the channel's own (`origin_post_id IS NULL`), `done`, not deleted, the current
    extraction not `skip`, `posts.date` in `[now - VIEW_DAYS, now]`; the `VIEW_MAX_POSTS` newest,
    newest first. `forwarded: true` for a post forwarded from another chat (`fwd_from_chat_id`).
    An empty `posts` means no call.
    """
    where = _view_posts_filter(channel.id, now)
    join = (Extraction.post_id == Post.id) & Extraction.is_current
    total = session.scalar(select(func.count(Post.id)).join(Extraction, join).where(*where)) or 0
    rows = session.execute(
        select(Post.id, Post.date, Post.fwd_from_chat_id, Extraction.data)
        .join(Extraction, join)
        .where(*where)
        .order_by(Post.date.desc(), Post.id.desc())
        .limit(VIEW_MAX_POSTS)
    ).all()
    posts: list[dict[str, Any]] = []
    for post_id, date, fwd_from_chat_id, data in rows:
        summary = data.get("summary") if isinstance(data, dict) else None
        item: dict[str, Any] = {
            "post_id": post_id,
            "date": date.isoformat(),
            "summary": summary if isinstance(summary, str) else "",
            "claims": _claims(data),
        }
        if fwd_from_chat_id is not None:
            item["forwarded"] = True
        posts.append(item)
    data = {
        "channel": {"title": channel.title, "role_main": channel.role_main},
        "period": {
            "from": (now - timedelta(days=VIEW_DAYS)).isoformat(),
            "to": now.isoformat(),
        },
        "posts": posts,
        "previous": _previous(session, channel.id),
    }
    return ViewInput(data, max(total - len(posts), 0))


def _clip(value: Any, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _post_ids(value: Any, known: set[int], where: str) -> list[int]:
    """Input post ids of the list (ints, not bool), no repeats; the others are dropped."""
    result: dict[int, None] = {}
    for pid in value if isinstance(value, list) else []:
        if _is_id(pid) and pid in known:
            result[pid] = None
        else:
            logger.warning("channel_view: %s: foreign post_id %r dropped", where, pid)
    return list(result)


def parse_view(data: Any, view_input: ViewInput) -> dict[str, Any]:
    """Validate the model answer against the input; returns `channel_views.content`.

    `ViewSchemaError` if the answer is not an object or its `summary` is empty. Dropped with a
    `log.warning` (the rest stays): a thesis with an empty text or a status not in
    `VIEW_STATUSES`, a not-`dropped` thesis without an input `post_id`, a not-`new` thesis
    without a `prev_id` of `previous` or with a repeated one; a forecast with an empty text or
    without an input `post_id`; items beyond `VIEW_MAX_THESES` / `VIEW_MAX_FORECASTS`.
    `prev_text` comes from the input by `prev_id` (`None` for `new`).
    """
    if not isinstance(data, dict):
        raise ViewSchemaError("Ответ модели не является JSON-объектом")
    summary = _clip(data.get("summary"), SUMMARY_MAX)
    if not summary:
        raise ViewSchemaError("В ответе модели пустой summary")
    known = {p["post_id"] for p in view_input.data["posts"]}
    previous = {p["id"]: p["text"] for p in view_input.data["previous"]}

    theses: list[dict[str, Any]] = []
    used_prev: set[int] = set()
    raw_theses = data.get("theses")
    for raw in raw_theses if isinstance(raw_theses, list) else []:
        if len(theses) >= VIEW_MAX_THESES:
            logger.warning("channel_view: more than %d theses, the rest dropped", VIEW_MAX_THESES)
            break
        if not isinstance(raw, dict):
            continue
        text = _clip(raw.get("text"), TEXT_MAX)
        status = raw.get("status")
        if not text or status not in VIEW_STATUSES:
            logger.warning("channel_view: thesis without text or with status %r dropped", status)
            continue
        post_ids = _post_ids(raw.get("post_ids"), known, "thesis")
        if status != "dropped" and not post_ids:
            logger.warning("channel_view: thesis without input posts dropped")
            continue
        prev_text = None
        if status != "new":
            prev_id = raw.get("prev_id")
            if not _is_id(prev_id) or prev_id not in previous or prev_id in used_prev:
                logger.warning("channel_view: thesis with bad or repeated prev_id %r", prev_id)
                continue
            used_prev.add(prev_id)
            prev_text = previous[prev_id]
        theses.append(
            {"text": text, "post_ids": post_ids, "status": status, "prev_text": prev_text}
        )

    forecasts: list[dict[str, Any]] = []
    raw_forecasts = data.get("forecasts")
    for raw in raw_forecasts if isinstance(raw_forecasts, list) else []:
        if len(forecasts) >= VIEW_MAX_FORECASTS:
            logger.warning(
                "channel_view: more than %d forecasts, the rest dropped", VIEW_MAX_FORECASTS
            )
            break
        if not isinstance(raw, dict):
            continue
        text = _clip(raw.get("text"), TEXT_MAX)
        post_ids = _post_ids(raw.get("post_ids"), known, "forecast")
        if not text or not post_ids:
            logger.warning("channel_view: forecast without text or input posts dropped")
            continue
        forecasts.append({"text": text, "post_ids": post_ids})

    return {
        "summary": summary,
        "theses": theses,
        "forecasts": forecasts,
        "tone": _clip(data.get("tone"), TONE_MAX),
        "input_posts": len(view_input.data["posts"]),
        "left_posts": view_input.left_posts,
    }


def build_view(
    session: Session,
    channel: Channel,
    llm: Callable[..., LLMResult],
    now: datetime,
    priority: str,
) -> ChannelView | None:
    """Ask the model for the channel's view and add a `channel_views` row (flush).

    `None` without input posts: no call, nothing written. The call comes before any own DB
    change (the gateway commits the session). An unusable answer (`LLMBadResponse`,
    `ViewSchemaError`) is retried once, then the last error propagates and nothing is saved;
    `LLMRejected` and other gateway errors propagate at once. Then the active `channel_view`
    prompt text is saved as a snapshot and the row gets its hash, the model, the cost of all
    attempts, the period `[now - VIEW_DAYS, now]` and `created_at = now`.
    """
    view_input = build_view_input(session, channel, now)
    if not view_input.data["posts"]:
        return None
    prompt = active_prompt(session, "channel_view")
    user = json.dumps(view_input.data, ensure_ascii=False)
    cost = 0.0
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            result = llm(
                session,
                purpose="channel_view",
                priority=priority,
                system=prompt.text,
                user=user,
                items=1,
            )
        except LLMBadResponse as exc:
            last_error = exc
            logger.warning("channel_view: unusable answer (attempt %d): %s", attempt, exc)
            continue
        cost += result.cost_usd
        try:
            content = parse_view(result.data, view_input)
        except ViewSchemaError as exc:
            last_error = exc
            logger.warning("channel_view: schema error (attempt %d): %s", attempt, exc)
            continue
        row = ChannelView(
            channel_id=channel.id,
            period_from=now - timedelta(days=VIEW_DAYS),
            period_to=now,
            content=content,
            model=result.model,
            snapshot_hash=save_snapshot(session, prompt.text, prompt.id),
            cost_usd=round(cost, 6),
            created_at=now,
        )
        session.add(row)
        session.flush()
        return row
    assert last_error is not None
    raise last_error


def _schedule(value: Any) -> dict[str, Any]:
    """`{"weekday": 1..7 (ISO), "time": "HH:MM"}` as is; anything else -> `DEFAULT_SCHEDULE`."""
    if not isinstance(value, dict):
        return dict(DEFAULT_SCHEDULE)
    weekday = value.get("weekday")
    if not _is_id(weekday) or not 1 <= weekday <= 7 or _parse_time(value.get("time")) is None:
        return dict(DEFAULT_SCHEDULE)
    return {"weekday": weekday, "time": value["time"].strip()}


def view_schedule(session: Session) -> dict[str, Any]:
    """`settings.channel_view_schedule`, checked; junk -> `DEFAULT_SCHEDULE` (Monday 06:00)."""
    return _schedule(get_setting(session, VIEW_SCHEDULE_KEY, DEFAULT_SCHEDULE))


def due_week_slot(now_utc: datetime, schedule: Any, tz: ZoneInfo) -> datetime:
    """UTC moment of the latest weekly slot at or before `now_utc` (weekday and time in `tz`)."""
    schedule = _schedule(schedule)
    at = _parse_time(schedule["time"])
    assert at is not None
    local_today = now_utc.astimezone(tz).date()
    day = local_today - timedelta(days=(local_today.isoweekday() - schedule["weekday"]) % 7)
    slot = datetime.combine(day, at, tzinfo=tz).astimezone(UTC)
    if slot > now_utc:
        slot = datetime.combine(day - timedelta(days=7), at, tzinfo=tz).astimezone(UTC)
    return slot


def _slot_channels(session: Session, slot: datetime) -> dict[str, Any]:
    """Per-channel attempts of `slot` from `settings.channel_view_attempts`; another slot -> {}."""
    record = get_setting(session, VIEW_ATTEMPTS_KEY)
    if not isinstance(record, dict) or _parse_iso(record.get("slot")) != slot:
        return {}
    channels = record.get("channels")
    return dict(channels) if isinstance(channels, dict) else {}


def _count(entry: Any) -> int:
    count = entry.get("count") if isinstance(entry, dict) else None
    return count if _is_id(count) else 0


def _blocked(channels: dict[str, Any], now: datetime) -> list[int]:
    """Channel ids with attempts used up or still in the pause after a failure."""
    result = []
    for key, entry in channels.items():
        if not key.isdigit():
            continue
        last_at = _parse_iso(entry.get("last_at")) if isinstance(entry, dict) else None
        if _count(entry) >= VIEW_MAX_ATTEMPTS or (
            last_at is not None and now - last_at < VIEW_RETRY_PAUSE
        ):
            result.append(int(key))
    return result


def _next_channel(
    session: Session, slot: datetime, now: datetime, blocked: list[int]
) -> Channel | None:
    """First channel (by id) not idle, without a view since `slot`, with input posts."""
    join = (Extraction.post_id == Post.id) & Extraction.is_current
    has_input = exists(
        select(Post.id).join(Extraction, join).where(*_view_posts_filter(Channel.id, now))
    )
    has_view = exists(
        select(ChannelView.id).where(
            ChannelView.channel_id == Channel.id, ChannelView.created_at >= slot
        )
    )
    return session.scalar(
        select(Channel)
        .where(
            Channel.status.notin_(CHANNEL_IDLE_STATUSES),
            Channel.id.notin_(blocked),
            ~has_view,
            has_input,
        )
        .order_by(Channel.id)
        .limit(1)
    )


def channel_view_step(
    session: Session,
    llm: Callable[..., LLMResult] = call_llm,
    now: datetime | None = None,
) -> int:
    """Build the weekly view of one channel due in the current slot. Returns 1 if one was built.

    Off unless `settings.channel_view_enabled` is `True` (then no other reads). A channel is due:
    not idle, no view with `created_at >= slot`, input posts exist, attempts not used up. Failures
    (`ViewSchemaError`, `LLMBadResponse`, `LLMRejected`) are counted per channel in
    `settings.channel_view_attempts`: at most `VIEW_MAX_ATTEMPTS` per slot, `VIEW_RETRY_PAUSE`
    between them, a new slot starts from zero, success removes the channel's entry. Budget,
    peak-hours, auth and network errors propagate and are not counted. Commits.
    """
    if get_setting(session, VIEW_ENABLED_KEY, False) is not True:
        return 0
    now = now or datetime.now(UTC)
    slot = due_week_slot(now, view_schedule(session), ZoneInfo(get_settings().app_tz))
    channels = _slot_channels(session, slot)
    channel = _next_channel(session, slot, now, _blocked(channels, now))
    if channel is None:
        return 0
    key = str(channel.id)
    try:
        row = build_view(session, channel, llm, now, "backfill")
    except (ViewSchemaError, LLMBadResponse, LLMRejected) as exc:
        count = _count(channels.get(key)) + 1
        logger.warning(
            "channel_view: channel %s, slot %s failed (attempt %d of %d): %s",
            key,
            slot.isoformat(),
            count,
            VIEW_MAX_ATTEMPTS,
            exc,
        )
        channels[key] = {"count": count, "last_at": now.isoformat(), "error": str(exc)[:ERROR_MAX]}
        set_setting(session, VIEW_ATTEMPTS_KEY, {"slot": slot.isoformat(), "channels": channels})
        session.commit()
        return 0
    if row is None:
        return 0
    if key in channels:
        del channels[key]
        set_setting(session, VIEW_ATTEMPTS_KEY, {"slot": slot.isoformat(), "channels": channels})
    session.commit()
    logger.info("channel_view: view %s of channel %s for slot %s", row.id, key, slot.isoformat())
    return 1
