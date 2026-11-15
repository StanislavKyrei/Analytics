"""SQL statistics of a channel for its profile (P2.md, "Профиль канала").

`channel_stats` reads only current extractions (`is_current`) and returns a JSON-compatible dict
(no Decimal/datetime values): it is stored in `channels.profile` and shown in the prompt.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import exists, func, select, text
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, Forecast, Metric, MetricValue, Post
from core.extraction.prefilter import skip_reason
from core.metrics.aggregate import aggregate_rows

TOP_TOPICS = 15
TOP_COUNTRIES = 15
SECONDS_PER_DAY = 86400

# Counts over current extractions of non-skipped posts of the channel; `jsonb_typeof` guards
# against a field that is not an array.
_DISTRIBUTION_SQL = """
SELECT item AS name, count(*) AS cnt
FROM extractions e
JOIN posts p ON p.id = e.post_id
CROSS JOIN LATERAL jsonb_array_elements_text(
    CASE WHEN jsonb_typeof(e.data -> :field) = 'array' THEN e.data -> :field ELSE '[]'::jsonb END
) AS item
WHERE p.channel_id = :channel_id AND e.is_current AND p.status <> 'skipped'
GROUP BY item
ORDER BY cnt DESC, item
LIMIT :limit
"""


def _share(part: int, total: int) -> float:
    return round(part / total, 4) if total else 0.0


def _distribution(session: Session, channel_id: int, field: str, limit: int) -> list[dict]:
    """The most frequent values of a list field of the extraction data, as ordered rows."""
    rows = session.execute(
        text(_DISTRIBUTION_SQL), {"channel_id": channel_id, "field": field, "limit": limit}
    ).all()
    return [{"name": name, "posts": int(count)} for name, count in rows]


def _ad_posts(session: Session, channel_id: int) -> int:
    """Skipped posts that are advertising: by the pre-filter rule or by the model's reason."""
    rows = session.execute(
        select(Post.text, Extraction.data["skip_reason"].astext)
        .outerjoin(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
        .where(Post.channel_id == channel_id, Post.status == "skipped")
    ).all()
    return sum(
        1
        for body, reason in rows
        if skip_reason(body) == "реклама" or "реклам" in (reason or "").lower()
    )


def _metric_averages(session: Session, channel_id: int) -> list[dict]:
    """Aggregates of active metrics (current version) over the channel posts.

    Free-text metrics and metrics without values of the current version are left out. Keys of
    a row: code, name, type, n, plus the keys of `aggregate_rows` for its type (avg / share /
    shares / counts).
    """
    rows = session.execute(
        select(Metric, MetricValue.value)
        .join(
            MetricValue,
            (MetricValue.metric_id == Metric.id) & (MetricValue.metric_version == Metric.version),
        )
        .join(Post, Post.id == MetricValue.post_id)
        .where(Post.channel_id == channel_id, Metric.status == "active")
        .order_by(Metric.code, MetricValue.id)
    ).all()
    metrics: dict[int, Metric] = {}
    values: dict[int, list[Any]] = {}
    for metric, value in rows:
        metrics[metric.id] = metric
        values.setdefault(metric.id, []).append(value)
    result = []
    for metric_id, metric in metrics.items():
        aggregate = aggregate_rows(metric.type, metric.params, values[metric_id])
        if aggregate is None:
            continue
        result.append({"code": metric.code, "name": metric.name, "type": metric.type, **aggregate})
    return result


def _edited_after_extraction(session: Session, channel_id: int) -> int:
    """Posts whose text changed after at least one of their extractions was made."""
    return session.scalar(
        select(func.count()).where(
            Post.channel_id == channel_id,
            Post.text_changed_at.is_not(None),
            exists().where(
                Extraction.post_id == Post.id, Extraction.created_at < Post.text_changed_at
            ),
        )
    )


def channel_stats(session: Session, channel: Channel) -> dict:
    """Statistics of the channel for the profile.

    Keys:
    - posts, first_post, last_post (ISO UTC or None), posts_per_day (over the span between the
      first and the last post, at least one day);
    - reposts, repost_share (posts with `fwd_from_chat_id`), ad_posts, ad_share,
      skipped_posts, skipped_share (all shares are of all posts of the channel);
    - media_only_posts / _share (`media_kind` set and empty text), deleted_posts / _share
      (`deleted_at` set), edited_after_extraction_posts / _share (`text_changed_at` later than
      the `created_at` of at least one extraction of the post); profiles stored before these
      keys existed do not have them;
    - extracted_posts: posts with a current extraction that were not skipped;
    - topics, countries: [{"name", "posts"}] most frequent first;
    - forecasts: forecasts of current extractions;
    - quote_ok_share: mean of the per-post quote shares (None if no post has quotes);
    - metrics: see `_metric_averages`.
    """
    posts, first, last, reposts, skipped, media_only, deleted = session.execute(
        select(
            func.count(),
            func.min(Post.date),
            func.max(Post.date),
            func.count().filter(Post.fwd_from_chat_id.is_not(None)),
            func.count().filter(Post.status == "skipped"),
            func.count().filter(
                Post.media_kind.is_not(None), func.trim(func.coalesce(Post.text, "")) == ""
            ),
            func.count().filter(Post.deleted_at.is_not(None)),
        ).where(Post.channel_id == channel.id)
    ).one()
    span_days = max((last - first).total_seconds() / SECONDS_PER_DAY, 1.0) if posts else 0.0

    extracted, quote_share = session.execute(
        select(func.count(), func.avg(Extraction.quote_ok_share))
        .select_from(Extraction)
        .join(Post, Post.id == Extraction.post_id)
        .where(Post.channel_id == channel.id, Extraction.is_current, Post.status != "skipped")
    ).one()
    forecasts = session.scalar(
        select(func.count())
        .select_from(Forecast)
        .join(Extraction, Extraction.id == Forecast.extraction_id)
        .join(Post, Post.id == Forecast.post_id)
        .where(Post.channel_id == channel.id, Extraction.is_current)
    )
    ads = _ad_posts(session, channel.id)
    edited = _edited_after_extraction(session, channel.id)
    return {
        "posts": posts,
        "first_post": first.isoformat() if first else None,
        "last_post": last.isoformat() if last else None,
        "posts_per_day": round(posts / span_days, 2) if posts else 0.0,
        "reposts": reposts,
        "repost_share": _share(reposts, posts),
        "ad_posts": ads,
        "ad_share": _share(ads, posts),
        "skipped_posts": skipped,
        "skipped_share": _share(skipped, posts),
        "media_only_posts": media_only,
        "media_only_share": _share(media_only, posts),
        "edited_after_extraction_posts": edited,
        "edited_after_extraction_share": _share(edited, posts),
        "deleted_posts": deleted,
        "deleted_share": _share(deleted, posts),
        "extracted_posts": extracted,
        "topics": _distribution(session, channel.id, "topics", TOP_TOPICS),
        "countries": _distribution(session, channel.id, "countries", TOP_COUNTRIES),
        "forecasts": forecasts or 0,
        "quote_ok_share": None if quote_share is None else round(float(quote_share), 4),
        "metrics": _metric_averages(session, channel.id),
    }
