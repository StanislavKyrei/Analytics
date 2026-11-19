"""Read-only queries for the MCP server: channels, posts, metrics, digests, forecasts, stories
and questions.

Pure functions over a SQLAlchemy Session. They return JSON-compatible structures (no datetime,
Decimal): dates are ISO strings in the app time zone, long texts are cut to TEXT_LIMIT.
This module must not import the `mcp` package or `web`.
"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from core.config import get_settings
from core.db.models import (
    Channel,
    Digest,
    Extraction,
    Forecast,
    Metric,
    MetricValue,
    Post,
    Question,
    QuestionEdge,
)
from core.digest.stories import story_detail, story_list, thesis_matrix
from core.forecasts import FORECAST_STATUSES, forecast_status, local_today
from core.metrics.aggregate import aggregate_months, aggregate_rows
from core.questions.stats import EMPTY_STATS, question_rows, question_stats
from core.questions.store import adjusted

TEXT_LIMIT = 1500
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
DEFAULT_DIGESTS = 5


def clip(text: str | None, limit: int = TEXT_LIMIT) -> str | None:
    """Cut a text to `limit` characters (with an ellipsis); None stays None."""
    if text is None or len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def clip_json(value: Any, limit: int = TEXT_LIMIT) -> Any:
    """Cut every string inside a JSON structure."""
    if isinstance(value, str):
        return clip(value, limit)
    if isinstance(value, list):
        return [clip_json(v, limit) for v in value]
    if isinstance(value, dict):
        return {k: clip_json(v, limit) for k, v in value.items()}
    return value


def normalize_limit(limit: int | None) -> int:
    """Default 20, minimum 1, maximum 100."""
    if limit is None:
        return DEFAULT_LIMIT
    return max(1, min(int(limit), MAX_LIMIT))


def iso_local(value: datetime | None) -> str | None:
    """Aware datetime -> ISO string in the app time zone."""
    if value is None:
        return None
    return value.astimezone(ZoneInfo(get_settings().app_tz)).isoformat(timespec="seconds")


def parse_day(value: str | date | None, name: str) -> date | None:
    """YYYY-MM-DD string (or date) -> date; empty -> None; wrong format -> ValueError."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        raise ValueError(f"Параметр «{name}»: ожидается дата в формате ГГГГ-ММ-ДД")
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        raise ValueError(
            f"Параметр «{name}»: ожидается дата в формате ГГГГ-ММ-ДД, получено {value!r}"
        ) from None


def resolve_channel(session: Session, ref: int | str) -> Channel:
    """Find a channel by id or by @username (case-insensitive); LookupError if there is none."""
    if isinstance(ref, bool):
        raise ValueError("Канал задаётся числовым id или @username")
    if isinstance(ref, int):
        channel = session.get(Channel, ref)
        if channel is None:
            raise LookupError(f"Канал с id {ref} не найден")
        return channel
    text = str(ref).strip()
    if text.isdigit():
        return resolve_channel(session, int(text))
    username = text.removeprefix("@").lower()
    if not username:
        raise ValueError("Канал задаётся числовым id или @username")
    # A rejected channel may share a username with a live one: prefer the live one.
    channel = session.scalars(
        select(Channel)
        .where(func.lower(Channel.username) == username)
        .order_by((Channel.status == "rejected"), Channel.id.desc())
        .limit(1)
    ).first()
    if channel is None:
        raise LookupError(f"Канал @{username} не найден")
    return channel


def _post_row(post: Post, username: str | None) -> dict:
    return {
        "id": post.id,
        "channel_id": post.channel_id,
        "channel": f"@{username}" if username else None,
        "date": iso_local(post.date),
        "text": clip(post.text),
        "views": post.views,
        "forwards": post.forwards,
        "url": post.url,
        "status": post.status,
    }


def _filtered_posts(
    stmt,
    date_from: str | date | None,
    date_to: str | date | None,
    query: str | None,
):
    """Add the period (calendar days in the app time zone, date_to inclusive) and text filters."""
    tz = ZoneInfo(get_settings().app_tz)
    start = parse_day(date_from, "date_from")
    end = parse_day(date_to, "date_to")
    if start:
        stmt = stmt.where(Post.date >= datetime(start.year, start.month, start.day, tzinfo=tz))
    if end:
        stmt = stmt.where(
            Post.date < datetime(end.year, end.month, end.day, tzinfo=tz) + timedelta(days=1)
        )
    query = (query or "").strip()
    if query:
        stmt = stmt.where(
            or_(
                Post.search.op("@@")(func.websearch_to_tsquery("russian", query)),
                Post.search.op("@@")(func.websearch_to_tsquery("english", query)),
            )
        )
    return stmt


def list_channels(session: Session) -> list[dict]:
    """All channels with the number of stored posts and the date of the newest one."""
    stats = (
        select(
            Post.channel_id,
            func.count().label("posts"),
            func.max(Post.date).label("last_post"),
        )
        .group_by(Post.channel_id)
        .subquery()
    )
    rows = session.execute(
        select(Channel, stats.c.posts, stats.c.last_post)
        .outerjoin(stats, stats.c.channel_id == Channel.id)
        .order_by(Channel.id)
    ).all()
    return [
        {
            "id": ch.id,
            "username": f"@{ch.username}" if ch.username else None,
            "title": ch.title,
            "status": ch.status,
            "lang": ch.lang,
            "role_main": ch.role_main,
            "role_extra": ch.role_extra,
            "side": ch.side,
            "school": ch.school,
            "purpose": clip(ch.purpose),
            "posts": posts or 0,
            "last_post": iso_local(last_post),
        }
        for ch, posts, last_post in rows
    ]


def channel_posts(
    session: Session,
    channel: int | str,
    date_from: str | date | None = None,
    date_to: str | date | None = None,
    query: str | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Newest posts of one channel (id or @username), optionally by period and text query."""
    ch = resolve_channel(session, channel)
    stmt = _filtered_posts(select(Post).where(Post.channel_id == ch.id), date_from, date_to, query)
    posts = session.scalars(
        stmt.order_by(Post.date.desc(), Post.id.desc()).limit(normalize_limit(limit))
    ).all()
    return [_post_row(p, ch.username) for p in posts]


def get_post(session: Session, post_id: int) -> dict:
    """A post with its current extraction and the current-version values of all metrics."""
    post = session.get(Post, post_id)
    if post is None:
        raise LookupError(f"Пост с id {post_id} не найден")
    channel = session.get(Channel, post.channel_id)
    result = _post_row(post, channel.username if channel else None)
    result["channel_title"] = channel.title if channel else None
    extraction = session.scalars(
        select(Extraction).where(Extraction.post_id == post.id, Extraction.is_current)
    ).first()
    result["extraction"] = (
        None
        if extraction is None
        else {
            "id": extraction.id,
            "model": extraction.model,
            "created_at": iso_local(extraction.created_at),
            "quote_ok_share": extraction.quote_ok_share,
            "review": extraction.review,
            "data": clip_json(extraction.data),
        }
    )
    values = session.execute(
        select(Metric, MetricValue.value)
        .join(
            MetricValue,
            (MetricValue.metric_id == Metric.id) & (MetricValue.metric_version == Metric.version),
        )
        .where(MetricValue.post_id == post.id)
        .order_by(Metric.code)
    ).all()
    result["metrics"] = [
        {
            "code": metric.code,
            "name": metric.name,
            "type": metric.type,
            "version": metric.version,
            "value": clip_json(value),
        }
        for metric, value in values
    ]
    return result


def search_posts(
    session: Session,
    query: str,
    date_from: str | date | None = None,
    date_to: str | date | None = None,
    channels: Sequence[int | str] | None = None,
    limit: int | None = None,
) -> list[dict]:
    """Full-text search (Russian and English stems) over all posts, newest first."""
    if not (query or "").strip():
        raise ValueError("Пустой поисковый запрос")
    stmt = select(Post, Channel.username).join(Channel, Channel.id == Post.channel_id)
    if channels:
        ids = [resolve_channel(session, ref).id for ref in channels]
        stmt = stmt.where(Post.channel_id.in_(ids))
    stmt = _filtered_posts(stmt, date_from, date_to, query)
    rows = session.execute(
        stmt.order_by(Post.date.desc(), Post.id.desc()).limit(normalize_limit(limit))
    ).all()
    return [_post_row(post, username) for post, username in rows]


def list_metrics(session: Session) -> list[dict]:
    """All metrics (any status) with the number of values of the current version."""
    counts = (
        select(MetricValue.metric_id, MetricValue.metric_version, func.count().label("n"))
        .group_by(MetricValue.metric_id, MetricValue.metric_version)
        .subquery()
    )
    rows = session.execute(
        select(Metric, counts.c.n)
        .outerjoin(
            counts, (counts.c.metric_id == Metric.id) & (counts.c.metric_version == Metric.version)
        )
        .order_by(Metric.group_name.nulls_last(), Metric.code)
    ).all()
    return [
        {
            "code": m.code,
            "name": m.name,
            "instruction": clip(m.instruction),
            "type": m.type,
            "params": clip_json(m.params),
            "applies_to": m.applies_to,
            "group": m.group_name,
            "status": m.status,
            "version": m.version,
            "values": n or 0,
        }
        for m, n in rows
    ]


def metric_values(
    session: Session,
    code: str,
    channels: Sequence[int | str] | None = None,
    date_from: str | date | None = None,
    date_to: str | date | None = None,
    by_month: bool = False,
) -> dict:
    """Aggregated values of the current version of a metric over posts of a period.

    Result: `metric` (code, name, type, version, params), `n` (values), `by_month`, then
    `months` (calendar months in UTC, over all selected channels) when by_month, else `total`
    (aggregate over everything, None if there is no valid value) and `channels` (one aggregate
    per channel). Aggregate keys follow `core.metrics.aggregate.aggregate_rows`. A free-text
    metric has no aggregate: `samples` holds its newest values instead.
    """
    code = (code or "").strip()
    metric = session.scalars(select(Metric).where(Metric.code == code)).first()
    if metric is None:
        raise LookupError(f"Метрика с кодом {code!r} не найдена")
    stmt = (
        select(Post.date, Post.id, Post.channel_id, Channel.username, MetricValue.value)
        .join(Post, Post.id == MetricValue.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .where(MetricValue.metric_id == metric.id, MetricValue.metric_version == metric.version)
    )
    if channels:
        ids = [resolve_channel(session, ref).id for ref in channels]
        stmt = stmt.where(Post.channel_id.in_(ids))
    stmt = _filtered_posts(stmt, date_from, date_to, None)
    rows = session.execute(stmt.order_by(Post.date.desc(), Post.id.desc())).all()

    result: dict[str, Any] = {
        "metric": {
            "code": metric.code,
            "name": metric.name,
            "type": metric.type,
            "version": metric.version,
            "params": clip_json(metric.params),
        },
        "n": len(rows),
        "by_month": bool(by_month),
    }
    if by_month:
        result["months"] = aggregate_months(
            metric.type, metric.params, [(moment, value) for moment, _, _, _, value in rows]
        )
    else:
        result["total"] = aggregate_rows(metric.type, metric.params, [r[4] for r in rows])
        per_channel: dict[int, list] = {}
        names: dict[int, str | None] = {}
        for _, _, channel_id, username, value in rows:
            per_channel.setdefault(channel_id, []).append(value)
            names[channel_id] = username
        channel_rows = []
        for channel_id, values in per_channel.items():
            aggregate = aggregate_rows(metric.type, metric.params, values)
            if aggregate is not None:
                username = names[channel_id]
                channel_rows.append(
                    {
                        "channel_id": channel_id,
                        "channel": f"@{username}" if username else None,
                        **aggregate,
                    }
                )
        channel_rows.sort(key=lambda r: (-r["n"], r["channel_id"]))
        result["channels"] = channel_rows
    if metric.type == "text":
        result["samples"] = [
            {
                "post_id": post_id,
                "channel": f"@{username}" if username else None,
                "date": iso_local(moment),
                "value": clip_json(value),
            }
            for moment, post_id, _, username, value in rows[:DEFAULT_LIMIT]
        ]
    return result


def _digest_titles(content: Any) -> list[str]:
    stories = content.get("stories") if isinstance(content, dict) else None
    return [s["title"] for s in stories or [] if isinstance(s, dict) and s.get("title")]


def latest_digests(session: Session, n: int | None = None) -> list[dict]:
    """The newest n digests (default 5, max 100): id, dates, period and story titles only."""
    digests = session.scalars(
        select(Digest)
        .order_by(Digest.created_at.desc(), Digest.id.desc())
        .limit(normalize_limit(DEFAULT_DIGESTS if n is None else n))
    ).all()
    return [
        {
            "id": d.id,
            "created_at": iso_local(d.created_at),
            "period_from": iso_local(d.period_from),
            "period_to": iso_local(d.period_to),
            "titles": [clip(t) for t in _digest_titles(d.content)],
        }
        for d in digests
    ]


def get_digest(session: Session, digest_id: int) -> dict:
    """A whole digest: period and stories (title, what happened, positions with post ids)."""
    digest = session.get(Digest, digest_id)
    if digest is None:
        raise LookupError(f"Сводка с id {digest_id} не найдена")
    return {
        "id": digest.id,
        "created_at": iso_local(digest.created_at),
        "period_from": iso_local(digest.period_from),
        "period_to": iso_local(digest.period_to),
        "stories": clip_json((digest.content or {}).get("stories") or []),
    }


def forecasts(
    session: Session,
    channel: int | str | None = None,
    status: str | None = None,
    limit: int | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Visible forecasts, optionally of one channel and one status.

    Visible = of the current extraction or with an outcome; `from_previous` is true for a
    forecast of a replaced extraction (kept because it has an outcome).
    Status: open / due / resolved / unverifiable (see `forecast_status`); `now` is for tests.
    Resolved ones come newest first, others by deadline (no deadline last).
    """
    status = (status or "").strip().lower() or None
    if status is not None and status not in FORECAST_STATUSES:
        raise ValueError(
            "Статус прогноза: один из " + ", ".join(FORECAST_STATUSES) + f", получено {status!r}"
        )
    today = local_today(now)
    stmt = (
        select(Forecast, Post, Channel.username, Extraction.is_current)
        .join(Extraction, Extraction.id == Forecast.extraction_id)
        .join(Post, Post.id == Forecast.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .where(or_(Extraction.is_current, Forecast.outcome.is_not(None)))
    )
    if channel is not None and channel != "":
        stmt = stmt.where(Post.channel_id == resolve_channel(session, channel).id)
    no_outcome = Forecast.outcome.is_(None)
    if status == "resolved":
        stmt = stmt.where(Forecast.outcome.is_not(None))
    elif status == "unverifiable":
        stmt = stmt.where(no_outcome, Forecast.deadline.is_(None))
    elif status == "due":
        stmt = stmt.where(no_outcome, Forecast.deadline < today)
    elif status == "open":
        stmt = stmt.where(no_outcome, Forecast.deadline >= today)
    if status == "resolved":
        stmt = stmt.order_by(Forecast.resolved_at.desc().nulls_last(), Forecast.id.desc())
    else:
        stmt = stmt.order_by(Forecast.deadline.asc().nulls_last(), Forecast.id)
    rows = session.execute(stmt.limit(normalize_limit(limit))).all()
    return [
        {
            "id": f.id,
            "status": forecast_status(f.outcome, f.deadline, today),
            "text": clip(f.text),
            "criterion": clip(f.criterion),
            "deadline": f.deadline.isoformat() if f.deadline else None,
            "deadline_text": f.deadline_text,
            "confidence_level": f.confidence_level,
            "probability": f.probability,
            "outcome": f.outcome,
            "resolved_at": iso_local(f.resolved_at),
            "post_id": post.id,
            "post_date": iso_local(post.date),
            "post_url": post.url,
            "channel_id": post.channel_id,
            "channel": f"@{username}" if username else None,
            "from_previous": not current,
        }
        for f, post, username, current in rows
    ]


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def _stat_fields(stats) -> dict:
    """Consensus and spread of a question as JSON (rounded), per side too."""
    return {
        "channels": stats.channels,
        "consensus": _rounded(stats.consensus),
        "spread": _rounded(stats.spread),
        "sides": [
            {
                "side": side.code,
                "label": side.label,
                "channels": side.channels,
                "consensus": _rounded(side.consensus),
            }
            for side in stats.sides
        ],
    }


def _external_url(url: str | None) -> str | None:
    """A post URL; the internal admin link (no post URL) is of no use here."""
    return url if (url or "").startswith("http") else None


def list_stories(
    session: Session, limit: int | None = None, now: datetime | None = None
) -> list[dict]:
    """Active stories (seen within the last 14 days), the most recently seen first.

    Per story: posts, channels and channels by side. `now` is for tests.
    """
    rows, _total = story_list(
        session, now or datetime.now(UTC), page=1, page_size=normalize_limit(limit)
    )
    return [
        {
            "id": r["story"].id,
            "key": r["story"].key,
            "title": clip(r["story"].title),
            "first_seen_at": iso_local(r["story"].first_seen_at),
            "last_seen_at": iso_local(r["story"].last_seen_at),
            "posts": r["posts"],
            "channels": r["channels"],
            "sides": [
                {"side": s["code"], "label": s["label"], "channels": s["channels"]}
                for s in r["sides"]
            ],
        }
        for r in rows
    ]


def get_story(session: Session, story_id: int, limit: int | None = None) -> dict:
    """A story: feed by digests (newest first, up to `limit` digests) and the thesis matrix.

    Matrix: `theses` and `matrix` (channels grouped by side); a cell is the channel's latest
    stance on the thesis (`support` / `oppose`, `null` - no position) with the post link.
    """
    detail = story_detail(session, story_id, page=1, page_size=normalize_limit(limit))
    if detail is None:
        raise LookupError(f"Сюжет с id {story_id} не найден")
    story = detail["story"]
    matrix = thesis_matrix(session, story_id)
    theses = matrix["theses"]
    return {
        "id": story.id,
        "key": story.key,
        "title": clip(story.title),
        "first_seen_at": iso_local(story.first_seen_at),
        "last_seen_at": iso_local(story.last_seen_at),
        "digests_total": detail["total"],
        "feed": [
            {
                "digest_id": item["digest_id"],
                "created_at": iso_local(item["created_at"]),
                "what_happened": clip(item["what_happened"]),
                "new_vs_previous": clip(item["new_vs_previous"]),
                "posts": [
                    {
                        "post_id": p["post_id"],
                        "channel_id": p["channel_id"],
                        "channel": p["channel_name"],
                        "url": p["url"] if p["external"] else None,
                    }
                    for p in item["posts"]
                ],
            }
            for item in detail["feed"]
        ],
        "theses": [{"id": t["id"], "text": clip(t["text"])} for t in theses],
        "matrix": [
            {
                "side": group["code"],
                "label": group["label"],
                "channels": [
                    {
                        "channel_id": row["channel_id"],
                        "channel": row["channel_name"],
                        "cells": [
                            {
                                "thesis_id": thesis["id"],
                                "stance": cell["stance"],
                                "url": _external_url(cell["url"]),
                            }
                            for thesis, cell in zip(theses, row["cells"], strict=True)
                        ],
                    }
                    for row in group["rows"]
                ],
            }
            for group in matrix["groups"]
        ],
    }


def list_questions(
    session: Session,
    status: str | None = None,
    sort: str | None = None,
    limit: int | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Questions (not merged, with a forecast of an own visible post) with consensus and spread.

    Status: open / due / resolved; sort: deadline (default) or disputed (spread, then channels).
    An unknown value is a `ValueError`.
    """
    rows, _total = question_rows(
        session, status, sort or "deadline", page=1, now=now, page_size=normalize_limit(limit)
    )
    return [
        {
            "id": r.question.id,
            "text": clip(r.question.text),
            "criterion": clip(r.question.criterion),
            "deadline": r.question.deadline.isoformat() if r.question.deadline else None,
            "status": r.status,
            "outcome": r.question.outcome,
            "resolved_at": iso_local(r.question.resolved_at),
            **_stat_fields(r.stats),
        }
        for r in rows
    ]


def get_question(session: Session, question_id: int, now: datetime | None = None) -> dict:
    """A question: status, consensus, forecasts of the channels and the edges of the graph.

    `channels`: per channel its visible forecasts (by post date) with the probability for the
    question (`adjusted`: the polarity is applied) and `position` - the latest one of an own
    post. `edges`: direct edges not rejected (`direction`: `out` - from this question, `in` - to
    it).
    """
    question = session.get(Question, question_id)
    if question is None:
        raise LookupError(f"Вопрос с id {question_id} не найден")
    stats = question_stats(session, [question.id]).get(question.id, EMPTY_STATS)
    rows = session.execute(
        select(Forecast, Post, Channel)
        .join(Extraction, Extraction.id == Forecast.extraction_id)
        .join(Post, Post.id == Forecast.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .where(
            Forecast.question_id == question_id,
            or_(Extraction.is_current, Forecast.outcome.is_not(None)),
        )
        .order_by(Channel.id, Post.date, Forecast.id)
    ).all()
    by_channel: dict[int, dict] = {}
    for forecast, post, channel in rows:
        entry = by_channel.setdefault(
            channel.id,
            {
                "channel_id": channel.id,
                "channel": f"@{channel.username}" if channel.username else channel.title,
                "side": channel.side_code,
                "position": None,
                "forecasts": [],
            },
        )
        value = adjusted(forecast.probability, forecast.polarity)
        entry["forecasts"].append(
            {
                "id": forecast.id,
                "text": clip(forecast.text),
                "probability": forecast.probability,
                "polarity": forecast.polarity,
                "adjusted": _rounded(value),
                "outcome": forecast.outcome,
                "post_id": post.id,
                "post_date": iso_local(post.date),
                "post_url": post.url,
                "repost": post.origin_post_id is not None,
            }
        )
        if value is not None and post.origin_post_id is None:
            entry["position"] = _rounded(value)  # ascending order: the last one wins
    edges = list(
        session.scalars(
            select(QuestionEdge)
            .where(
                QuestionEdge.status != "rejected",
                or_(QuestionEdge.from_id == question_id, QuestionEdge.to_id == question_id),
            )
            .order_by(QuestionEdge.id)
        )
    )
    other_ids = {e.to_id if e.from_id == question_id else e.from_id for e in edges}
    texts: dict[int, str] = {}
    if other_ids:
        texts = {
            qid: text
            for qid, text in session.execute(
                select(Question.id, Question.text).where(Question.id.in_(other_ids))
            )
        }
    result_edges = []
    for e in edges:
        outgoing = e.from_id == question_id
        other = e.to_id if outgoing else e.from_id
        result_edges.append(
            {
                "id": e.id,
                "kind": e.kind,
                "status": e.status,
                "direction": "out" if outgoing else "in",
                "question_id": other,
                "question": clip(texts.get(other)),
                "channel_id": e.channel_id,
                "post_id": e.post_id,
            }
        )
    return {
        "id": question.id,
        "text": clip(question.text),
        "criterion": clip(question.criterion),
        "deadline": question.deadline.isoformat() if question.deadline else None,
        "status": forecast_status(question.outcome, question.deadline, local_today(now)),
        "outcome": question.outcome,
        "resolved_at": iso_local(question.resolved_at),
        "merged_into_id": question.merged_into_id,
        "hint": clip_json(question.hint),
        **_stat_fields(stats),
        "channels": list(by_channel.values()),
        "edges": result_edges,
    }
