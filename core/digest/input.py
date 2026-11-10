"""Input of a digest: posts of a period with their current extractions (P2.md, "Сводка").

`collect_input` returns a JSON-compatible dict; the caller serialises it into the user
message of the LLM call.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.db.models import Channel, Digest, Extraction, Post

logger = logging.getLogger(__name__)

# The newest posts of the period only: more would not fit into the model context.
MAX_POSTS = 400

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


def collect_input(
    session: Session,
    period_from: datetime,
    period_to: datetime,
    *,
    previous_before: datetime | None = None,
) -> dict[str, Any]:
    """Collect the digest input for posts with `period_from <= date < period_to`.

    Posts: status `done`, current extraction, not skipped; at most `MAX_POSTS` newest ones
    (a warning is logged when some are cut off), ordered by date ascending.
    `previous_before` limits the previous digest to those created before the moment
    (default: the latest digest).
    """
    skipped = func.coalesce(Extraction.data["skip"].astext, "false") == "true"
    base = (
        select(Post, Extraction.data)
        .join(Extraction, (Extraction.post_id == Post.id) & Extraction.is_current)
        .where(
            Post.status == "done",
            Post.date >= period_from,
            Post.date < period_to,
            ~skipped,
        )
    )
    total = session.execute(select(func.count()).select_from(base.subquery())).scalar_one()
    rows = session.execute(base.order_by(Post.date.desc(), Post.id.desc()).limit(MAX_POSTS)).all()
    if total > MAX_POSTS:
        logger.warning(
            "digest input cut to the newest %d posts of %d in the period", MAX_POSTS, total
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

    return {
        "period": {"from": period_from.isoformat(), "to": period_to.isoformat()},
        "channels": channels,
        "posts": posts,
        "previous_stories": _previous_stories(session, previous_before),
    }
