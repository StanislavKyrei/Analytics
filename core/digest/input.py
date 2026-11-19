"""Input of a digest: the posts waiting for a digest with their current extractions.

A post waits for a digest until it is marked with `posts.digest_id` (P3-fixes, "Отбор постов
в сводку"); the date of publication does not matter, so a post collected late still gets into
the next digest. `collect_input` returns a JSON-compatible dict, the ids of the posts that go
to the model and the number of selected posts left for the next digest (cut by `MAX_POSTS`);
the caller serialises the dict into the user message of the LLM call.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import CHANNEL_IDLE_STATUSES, Channel, Digest, Extraction, Post
from core.digest.stories import previous_stories

logger = logging.getLogger(__name__)

# The newest posts only: more would not fit into the model context.
MAX_POSTS = 400
# A post collected earlier than this before the digest is not waiting any more.
MAX_AGE = timedelta(hours=72)
# How far back `expired_without_digest` looks for posts that left the window without a digest.
EXPIRED_WINDOW = timedelta(days=7)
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


def period_for(session: Session, now: datetime) -> tuple[datetime, datetime]:
    """From `period_to` of the latest digest (or `now` - 24 h) up to `now`.

    Only the displayed period of a digest: it does not select posts.
    """
    last = session.execute(
        select(Digest.period_to).order_by(Digest.created_at.desc(), Digest.id.desc()).limit(1)
    ).scalar_one_or_none()
    return (last if last is not None else now - DEFAULT_PERIOD), now


def expired_without_digest(session: Session, now: datetime) -> int:
    """Number of posts that left the `MAX_AGE` window without a digest in the last `EXPIRED_WINDOW`.

    The posts that `collect_input` would have taken (status `done`, `is_backfill = false`, a
    current extraction without `skip`, `digest_id IS NULL`, `deleted_at IS NULL`,
    `origin_post_id IS NULL` - own posts only, repeats never wait; the channel is not idle,
    `CHANNEL_IDLE_STATUSES`) whose `created_at + MAX_AGE` falls into `[now - EXPIRED_WINDOW, now)`.
    """
    skipped = func.coalesce(Extraction.data["skip"].astext, "false") == "true"
    query = (
        select(func.count(Post.id))
        .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
        .join(Channel, Channel.id == Post.channel_id)
        .where(
            Post.status == "done",
            ~skipped,
            Post.is_backfill.is_(False),
            Post.digest_id.is_(None),
            Post.deleted_at.is_(None),
            Post.origin_post_id.is_(None),
            Channel.status.notin_(CHANNEL_IDLE_STATUSES),
            Post.created_at >= now - EXPIRED_WINDOW - MAX_AGE,
            Post.created_at < now - MAX_AGE,
        )
    )
    return session.scalar(query) or 0


def collect_input(
    session: Session,
    now: datetime,
    *,
    digest: Digest | None = None,
) -> tuple[dict[str, Any], list[int], int]:
    """Collect the digest input; returns (data for the model, ids of the posts sent, left count).

    Without `digest`: the waiting posts - status `done`, `is_backfill = false`, a current
    extraction without `skip`, `digest_id IS NULL`, `deleted_at IS NULL` (not deleted in
    Telegram), `origin_post_id IS NULL` (own posts only: a repeat of a post that is in the
    base never goes to a digest), the channel is not idle (`CHANNEL_IDLE_STATUSES`),
    `created_at >= now - MAX_AGE`. The date of publication does not take part. With `digest`
    (a trial run): the posts marked with `digest.id`, whatever the channel status.
    `previous_stories` are the active stories (`core.digest.stories`); for a trial run - as of
    `digest.created_at`.
    The data holds at most `MAX_POSTS` newest posts, ordered by date ascending; the ids cover
    exactly these posts (the caller marks only them with `digest_id`). The older posts that did
    not fit stay unmarked and wait for the next digest; their number is the third value
    (a warning is logged when it is above 0).
    """
    skipped = func.coalesce(Extraction.data["skip"].astext, "false") == "true"
    base = (
        select(Post, Extraction.data)
        .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
        .where(Post.status == "done", ~skipped)
    )
    if digest is None:
        base = base.join(Channel, Channel.id == Post.channel_id).where(
            Post.is_backfill.is_(False),
            Post.digest_id.is_(None),
            Post.deleted_at.is_(None),
            Post.origin_post_id.is_(None),
            Channel.status.notin_(CHANNEL_IDLE_STATUSES),
            Post.created_at >= now - MAX_AGE,
        )
        period_from, period_to = period_for(session, now)
        previous_before = None
        previous_now = now
    else:
        base = base.where(Post.digest_id == digest.id)
        period_from, period_to = digest.period_from, digest.period_to
        previous_before = digest.created_at
        previous_now = digest.created_at

    total = session.scalar(base.with_only_columns(func.count(Post.id))) or 0
    rows = session.execute(base.order_by(Post.date.desc(), Post.id.desc()).limit(MAX_POSTS)).all()
    sent_ids = sorted(post.id for post, _ in rows)
    left = total - len(rows)
    if left > 0:
        logger.warning(
            "digest input cut to the newest %d posts, %d left for the next digest",
            len(rows),
            left,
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
        # A forward from a channel outside the base (a forward of a known post is a repeat and
        # never gets here); the key is absent for the other posts.
        if post.fwd_from_chat_id is not None and post.origin_post_id is None:
            item["forwarded"] = True
        posts.append(item)

    channels = {}
    if channel_ids:
        for channel in session.scalars(select(Channel).where(Channel.id.in_(channel_ids))):
            channels[str(channel.id)] = {
                "title": channel.title or channel.username,
                "role": _role(channel),
                "side_code": channel.side_code,
                "school": channel.school,
            }

    data = {
        "period": {"from": period_from.isoformat(), "to": period_to.isoformat()},
        "channels": channels,
        "posts": posts,
        "previous_stories": previous_stories(session, previous_now, before=previous_before),
    }
    return data, sent_ids, left
