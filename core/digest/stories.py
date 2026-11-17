"""Persistent stories: a story key seen in digests continues one `stories` row (P11, "Сюжеты").

`active_stories` feeds `previous_stories` of the digest input; `save_stories` links the stories
of a freshly built digest to the rows (create or continue) and records their posts. Library
functions: only `flush`, the caller commits.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core.db.models import Channel, Digest, Post, Story, StoryPost, Thesis, ThesisClaim

logger = logging.getLogger(__name__)

# A story key goes into a URL path and a draft link: lowercase latin, digits, hyphens.
STORY_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
# A story is active (continues under the same key) if it was seen this recently.
STORY_ACTIVE_DAYS = 14
# At most this many stories (the most recently seen) go to the model as `previous_stories`.
PREVIOUS_STORIES_MAX = 40


def free_key(base: str, taken: set[str]) -> str:
    """`base`, else `base-2`, `base-3`, ... (cut to fit STORY_KEY_RE): the first one not taken."""
    n = 1
    while True:
        suffix = "" if n == 1 else f"-{n}"
        candidate = base[: 63 - len(suffix)] + suffix
        if candidate not in taken and STORY_KEY_RE.fullmatch(candidate):
            return candidate
        n += 1


def active_stories(
    session: Session,
    now: datetime,
    *,
    before: datetime | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[Story]:
    """Stories seen within `STORY_ACTIVE_DAYS` before `now`, the most recently seen first.

    `before` (a trial run of a digest) keeps only `last_seen_at < before`: the state of the
    stories at the moment of that digest, without the digest's own update. `offset` is for
    paging (the story list page).
    """
    query = (
        select(Story)
        .where(Story.last_seen_at >= now - timedelta(days=STORY_ACTIVE_DAYS))
        .order_by(Story.last_seen_at.desc(), Story.id.desc())
    )
    if before is not None:
        query = query.where(Story.last_seen_at < before)
    if limit is not None:
        query = query.limit(limit)
    if offset:
        query = query.offset(offset)
    return list(session.scalars(query))


def previous_stories(
    session: Session, now: datetime, *, before: datetime | None = None
) -> list[dict[str, Any]]:
    """`[{key, title}]` of up to `PREVIOUS_STORIES_MAX` active stories for the digest input."""
    return [
        {"key": s.key, "title": s.title}
        for s in active_stories(session, now, before=before, limit=PREVIOUS_STORIES_MAX)
    ]


def save_stories(
    session: Session,
    digest: Digest,
    stories: list[dict[str, Any]],
    now: datetime,
) -> list[dict[str, Any]]:
    """Link the digest stories to `stories` rows; return new story dicts with `story_id`.

    The key of an active story continues that row (`title` and `last_seen_at` are updated). A
    new key creates a row. The key of an inactive story (not seen for `STORY_ACTIVE_DAYS`) is
    taken: the story gets a free key (`<key>-2`, ...) and a new row, and the returned dict holds
    the new `key`. The posts of the positions go to `story_posts` (existing pairs are kept).
    The input is not mutated; the order is kept. Only `flush`.
    """
    if not stories:
        return []
    answer_keys = [s["key"] for s in stories]
    existing = {s.key: s for s in session.scalars(select(Story).where(Story.key.in_(answer_keys)))}
    active_since = now - timedelta(days=STORY_ACTIVE_DAYS)
    # Keys that a new key must not take: everything the answer uses and every stored key that
    # starts like one of them (candidates are `<key>`, `<key>-2`, ...).
    taken = set(answer_keys)
    for key in answer_keys:
        taken.update(session.scalars(select(Story.key).where(Story.key.like(f"{key}%"))))

    result: list[dict[str, Any]] = []
    link_rows: list[dict[str, int]] = []
    for story in stories:
        key = story["key"]
        row = existing.get(key)
        if row is not None and row.last_seen_at >= active_since:
            row.title = story["title"]
            row.last_seen_at = now
        else:
            if row is not None:
                key = free_key(key, taken)
                taken.add(key)
                logger.info("digest: story key %r is inactive, new story %r", story["key"], key)
            row = Story(key=key, title=story["title"], first_seen_at=now, last_seen_at=now)
            session.add(row)
        session.flush()
        post_ids = dict.fromkeys(
            pid for position in story.get("positions") or [] for pid in position["post_ids"]
        )
        link_rows.extend(
            {"story_id": row.id, "post_id": pid, "digest_id": digest.id} for pid in post_ids
        )
        result.append({**story, "key": key, "story_id": row.id})

    if link_rows:
        session.execute(
            insert(StoryPost)
            .values(link_rows)
            .on_conflict_do_nothing(constraint="uq_story_posts_story_post")
        )
    return result


# --- pages: list, detail, thesis matrix (read only) ---

STORIES_PAGE_SIZE = 50
FEED_PAGE_SIZE = 50
NO_SIDE_LABEL = "не задана"


def _channel_name(channel_id: int, title: str | None, username: str | None) -> str:
    return title or (f"@{username}" if username else None) or f"канал {channel_id}"


def _post_link(post: Post) -> tuple[str, bool]:
    """`posts.url` (external), else the channel page."""
    if post.url:
        return post.url, True
    return f"/channels/{post.channel_id}", False


def _side_key(side_code: str | None) -> tuple[bool, str]:
    return (side_code is None, side_code or "")


def story_list(
    session: Session, now: datetime, page: int = 1, page_size: int = STORIES_PAGE_SIZE
) -> tuple[list[dict[str, Any]], int]:
    """One page of active stories (`last_seen_at` desc) and the total number of them.

    A row: `story` (the model), `posts`, `channels` (distinct channels of the story posts) and
    `sides` - `[{"code", "label", "channels"}]` by `channels.side_code` (`None` is "не задана";
    sorted by code, the unset side last). Two grouped queries for the whole page.
    """
    cutoff = now - timedelta(days=STORY_ACTIVE_DAYS)
    total = (
        session.scalar(select(func.count()).select_from(Story).where(Story.last_seen_at >= cutoff))
        or 0
    )
    stories = active_stories(session, now, limit=page_size, offset=(page - 1) * page_size)
    ids = [s.id for s in stories]
    posts_by: dict[int, int] = {}
    sides_by: dict[int, list[tuple[str | None, int]]] = defaultdict(list)
    if ids:
        posts_by = {
            story_id: n
            for story_id, n in session.execute(
                select(StoryPost.story_id, func.count())
                .where(StoryPost.story_id.in_(ids))
                .group_by(StoryPost.story_id)
            )
        }
        for story_id, side_code, n in session.execute(
            select(StoryPost.story_id, Channel.side_code, func.count(func.distinct(Channel.id)))
            .select_from(StoryPost)
            .join(Post, Post.id == StoryPost.post_id)
            .join(Channel, Channel.id == Post.channel_id)
            .where(StoryPost.story_id.in_(ids))
            .group_by(StoryPost.story_id, Channel.side_code)
        ):
            sides_by[story_id].append((side_code, n))
    rows = []
    for story in stories:
        sides = sorted(sides_by.get(story.id, []), key=lambda item: _side_key(item[0]))
        rows.append(
            {
                "story": story,
                "posts": posts_by.get(story.id, 0),
                "channels": sum(n for _, n in sides),
                "sides": [
                    {"code": code, "label": code or NO_SIDE_LABEL, "channels": n}
                    for code, n in sides
                ],
            }
        )
    return rows, total


def story_detail(
    session: Session, story_id: int, page: int = 1, page_size: int = FEED_PAGE_SIZE
) -> dict[str, Any] | None:
    """The story and its feed by digests (newest first, one page); `None` for an unknown id.

    `{"story", "total", "feed"}`; a feed item is `{"digest_id", "created_at", "what_happened",
    "new_vs_previous", "posts"}`. The texts come from the digest `content` (the entry with this
    `story_id`; old digests have none, then `None`). `posts` are the posts the digest added to
    the story, by date, with their channels and links (`posts.url`, else the channel page).
    """
    story = session.get(Story, story_id)
    if story is None:
        return None
    digest_ids = select(StoryPost.digest_id).where(StoryPost.story_id == story_id)
    total = (
        session.scalar(select(func.count()).select_from(Digest).where(Digest.id.in_(digest_ids)))
        or 0
    )
    digests = list(
        session.scalars(
            select(Digest)
            .where(Digest.id.in_(digest_ids))
            .order_by(Digest.created_at.desc(), Digest.id.desc())
            .limit(page_size)
            .offset((page - 1) * page_size)
        )
    )
    posts_by: dict[int, list[dict[str, Any]]] = defaultdict(list)
    if digests:
        for digest_id, post, title, username in session.execute(
            select(StoryPost.digest_id, Post, Channel.title, Channel.username)
            .join(Post, Post.id == StoryPost.post_id)
            .join(Channel, Channel.id == Post.channel_id)
            .where(StoryPost.story_id == story_id, StoryPost.digest_id.in_([d.id for d in digests]))
            .order_by(Post.date, Post.id)
        ):
            url, external = _post_link(post)
            posts_by[digest_id].append(
                {
                    "post_id": post.id,
                    "label": f"пост {post.tg_msg_id}",
                    "url": url,
                    "external": external,
                    "channel_id": post.channel_id,
                    "channel_name": _channel_name(post.channel_id, title, username),
                }
            )
    feed = []
    for digest in digests:
        entry: dict[str, Any] = {}
        for item in (digest.content or {}).get("stories") or []:
            sid = item.get("story_id") if isinstance(item, dict) else None
            if isinstance(sid, int) and not isinstance(sid, bool) and sid == story_id:
                entry = item
                break
        feed.append(
            {
                "digest_id": digest.id,
                "created_at": digest.created_at,
                "what_happened": entry.get("what_happened") or None,
                "new_vs_previous": entry.get("new_vs_previous") or None,
                "posts": posts_by.get(digest.id, []),
            }
        )
    return {"story": story, "total": total, "feed": feed}


def thesis_matrix(session: Session, story_id: int) -> dict[str, Any]:
    """The channel x thesis matrix of a story, rows grouped by `channels.side_code`.

    `{"theses": [{"id", "text"}], "groups": [{"code", "label", "rows"}]}`; a row is
    `{"channel_id", "channel_name", "cells"}` with one cell per thesis (same order):
    `{"stance": "support" | "oppose" | None, "url"}`. A pair takes the stance of its latest
    `thesis_claims` row (by `digest_id`, then `id`); no row - an empty cell. A cell links to the
    post (`posts.url`, else the channel page). Only channels with a stance on some thesis appear.
    Groups: by side code, the unset side ("не задана") last; rows: by channel name.
    """
    theses = [
        {"id": t.id, "text": t.text}
        for t in session.scalars(
            select(Thesis).where(Thesis.story_id == story_id).order_by(Thesis.id)
        )
    ]
    latest: dict[tuple[int, int], dict[str, Any]] = {}
    channels: dict[int, tuple[str, str | None]] = {}
    if theses:
        for thesis_id, stance, post, channel in session.execute(
            select(ThesisClaim.thesis_id, ThesisClaim.stance, Post, Channel)
            .join(Post, Post.id == ThesisClaim.post_id)
            .join(Channel, Channel.id == ThesisClaim.channel_id)
            .where(ThesisClaim.thesis_id.in_([t["id"] for t in theses]))
            .order_by(ThesisClaim.digest_id, ThesisClaim.id)
        ):
            # Ascending order: a later row overwrites an earlier one.
            latest[(thesis_id, channel.id)] = {"stance": stance, "url": _post_link(post)[0]}
            channels[channel.id] = (
                _channel_name(channel.id, channel.title, channel.username),
                channel.side_code,
            )
    by_side: dict[str | None, list[dict[str, Any]]] = defaultdict(list)
    for channel_id, (name, side_code) in channels.items():
        cells = [latest.get((t["id"], channel_id), {"stance": None, "url": None}) for t in theses]
        by_side[side_code].append({"channel_id": channel_id, "channel_name": name, "cells": cells})
    groups = [
        {
            "code": code,
            "label": code or NO_SIDE_LABEL,
            "rows": sorted(
                by_side[code], key=lambda r: (r["channel_name"].lower(), r["channel_id"])
            ),
        }
        for code in sorted(by_side, key=_side_key)
    ]
    return {"theses": theses, "groups": groups}
