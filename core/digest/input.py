"""Input of a digest: the posts waiting for a digest with their current extractions.

A post waits for a digest until it is marked with `posts.digest_id` (P3-fixes, "Отбор постов
в сводку"); the date of publication does not matter, so a post collected late still gets into
the next digest. `collect_input` returns a JSON-compatible dict and the ids of all selected
posts; the caller serialises the dict into the user message of the LLM call.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import Channel, Digest, Extraction, Post

logger = logging.getLogger(__name__)

# The newest posts only: more would not fit into the model context.
MAX_POSTS = 400
# A post collected earlier than this before the digest is not waiting any more.
MAX_AGE = timedelta(hours=72)
# The displayed period of the very first digest.
DEFAULT_PERIOD = timedelta(hours=24)

_EVENT_FIELDS = ("who", "action", "whom", "place", "event_date")


def _role(channel: Channel) -> str | None:
    roles = [r for r in (channel.role_main, channel.role_extra) if r]
    return ", ".join(roles) if roles else None


def _claims(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Claims with a confirmed quote only (the others never reach a digest)."""
    return [
        {"text": c.get("text"), "kind": c.get("kind"), "confidence": c.get("confidence")}
        for c in data.get("claims") or []
        if isinstance(c, dict) and c.get("quote_ok") is True
    ]


def _events(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {field: e.get(field) for field in _EVENT_FIELDS}
        for e in data.get("events") or []
        if isinstance(e, dict) and e.get("quote_ok") is True
    ]


def _previous_stories(session: Session, before: datetime | None) -> list[dict[str, Any]]:
    query = select(Digest.content).order_by(Digest.created_at.desc(), Digest.id.desc()).limit(1)
    if before is not None:
        query = query.where(Digest.created_at < before)
    content = session.execute(query).scalar_one_or_none()
    stories = (content or {}).get("stories") or []
    return [
        {"key": s.get("key"), "title": s.get("title")}
        for s in stories
        if isinstance(s, dict) and s.get("key")
    ]


def period_for(session: Session, now: datetime) -> tuple[datetime, datetime]:
    """From `period_to` of the latest digest (or `now` - 24 h) up to `now`.

    Only the displayed period of a digest: it does not select posts.
    """
    last = session.execute(
        select(Digest.period_to).order_by(Digest.created_at.desc(), Digest.id.desc()).limit(1)
    ).scalar_one_or_none()
    return (last if last is not None else now - DEFAULT_PERIOD), now


def collect_input(
    session: Session,
    now: datetime,
    *,
    digest: Digest | None = None,
) -> tuple[dict[str, Any], list[int]]:
    """Collect the digest input; returns (data for the model, ids of all selected posts).

    Without `digest`: the waiting posts - status `done`, `is_backfill = false`, a current
    extraction without `skip`, `digest_id IS NULL`, `created_at >= now - MAX_AGE`. The date of
    publication does not take part. With `digest` (a trial run): the posts marked with
    `digest.id`, and `previous_stories` come from the digest before it.
    The data holds at most `MAX_POSTS` newest posts (a warning is logged when some are cut
    off), ordered by date ascending; the ids cover all selected posts, cut ones included.
    """
    skipped = func.coalesce(Extraction.data["skip"].astext, "false") == "true"
    base = (
        select(Post, Extraction.data)
        .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
        .where(Post.status == "done", ~skipped)
    )
    if digest is None:
        base = base.where(
            Post.is_backfill.is_(False),
            Post.digest_id.is_(None),
            Post.created_at >= now - MAX_AGE,
        )
        period_from, period_to = period_for(session, now)
        previous_before = None
    else:
        base = base.where(Post.digest_id == digest.id)
        period_from, period_to = digest.period_from, digest.period_to
        previous_before = digest.created_at

    selected_ids = list(session.scalars(base.with_only_columns(Post.id).order_by(Post.id)))
    rows = session.execute(base.order_by(Post.date.desc(), Post.id.desc()).limit(MAX_POSTS)).all()
    if len(selected_ids) > MAX_POSTS:
        logger.warning(
            "digest input cut to the newest %d posts of %d", MAX_POSTS, len(selected_ids)
        )
    rows.reverse()

    posts = []
    channel_ids: set[int] = set()
    for post, data in rows:
        channel_ids.add(post.channel_id)
        item: dict[str, Any] = {
            "id": post.id,
            "channel_id": post.channel_id,
            "date": post.date.isoformat(),
            "summary": data.get("summary"),
            "topics": data.get("topics") or [],
            "countries": data.get("countries") or [],
            "claims": _claims(data),
        }
        events = _events(data)
        if events:
            item["events"] = events
        posts.append(item)

    channels = {}
    if channel_ids:
        for channel in session.scalars(select(Channel).where(Channel.id.in_(channel_ids))):
            channels[str(channel.id)] = {
                "title": channel.title or channel.username,
                "role": _role(channel),
            }

    data = {
        "period": {"from": period_from.isoformat(), "to": period_to.isoformat()},
        "channels": channels,
        "posts": posts,
        "previous_stories": _previous_stories(session, previous_before),
    }
    return data, selected_ids
