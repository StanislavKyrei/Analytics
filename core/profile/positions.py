"""Latest positions of a channel by story (the "Позиции" tab of the channel page; read only).

A story belongs to the channel when one of its `story_posts` is a post of the channel; the
freshness of the pair is the latest `digests.created_at` among those links. The position text and
its posts come from that latest digest's `content` (old digests without `story_id` give `None`).
Stance changes come from the channel's `thesis_claims` on the story's theses (`stance_changes`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from core.db.models import Digest, Extraction, Post, Story, StoryPost, Thesis, ThesisClaim
from core.topics import load_topics

POSITIONS_PAGE_SIZE = 50


@dataclass
class StanceChange:
    """A thesis on which the channel's latest stance differs from an earlier one."""

    thesis_id: int
    thesis_text: str
    stance: str
    at: datetime
    prev_stance: str
    prev_at: datetime


@dataclass
class PositionRow:
    """The channel's latest position in a story; `text` is `None` when the digest has none."""

    story_id: int
    title: str
    text: str | None
    at: datetime
    posts: list[dict[str, Any]]
    changes: list[StanceChange] = field(default_factory=list)


def _is_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _position(content: Any, story_id: int, channel_id: int) -> tuple[str | None, list[int]]:
    """`(text, post_ids)` of the channel's position in the story entry of a digest `content`."""
    stories = content.get("stories") if isinstance(content, dict) else None
    for item in stories if isinstance(stories, list) else []:
        if not isinstance(item, dict) or not (
            _is_id(item.get("story_id")) and item["story_id"] == story_id
        ):
            continue
        positions = item.get("positions")
        for position in positions if isinstance(positions, list) else []:
            if not isinstance(position, dict) or not (
                _is_id(position.get("channel_id")) and position["channel_id"] == channel_id
            ):
                continue
            text = position.get("text")
            raw_ids = position.get("post_ids")
            post_ids = list(
                dict.fromkeys(pid for pid in raw_ids if _is_id(pid))
                if isinstance(raw_ids, list)
                else []
            )
            return (text.strip() or None) if isinstance(text, str) else None, post_ids
        break
    return None, []


def stance_changes(
    session: Session, channel_id: int, story_ids: list[int]
) -> dict[int, list[StanceChange]]:
    """Theses of the stories on which the channel changed its stance, by story (one query).

    Per (thesis, digest) the `thesis_claims` row with the larger `id` wins (as `thesis_matrix`);
    the current stance is that of the latest digest (`created_at`, then `id`), the previous one
    is the latest earlier digest with another stance; none → no change. Order: `thesis_id`.
    """
    if not story_ids:
        return {}
    # (story_id, thesis_id) -> {digest_id: (stance, at)}; ascending order, a later row wins.
    by_thesis: dict[tuple[int, int], dict[int, tuple[str, datetime]]] = {}
    texts: dict[int, str] = {}
    for story_id, thesis_id, text, stance, digest_id, at in session.execute(
        select(
            Thesis.story_id,
            ThesisClaim.thesis_id,
            Thesis.text,
            ThesisClaim.stance,
            Digest.id,
            Digest.created_at,
        )
        .join(Thesis, Thesis.id == ThesisClaim.thesis_id)
        .join(Digest, Digest.id == ThesisClaim.digest_id)
        .where(ThesisClaim.channel_id == channel_id, Thesis.story_id.in_(story_ids))
        .order_by(
            Thesis.story_id, ThesisClaim.thesis_id, Digest.created_at, Digest.id, ThesisClaim.id
        )
    ):
        by_thesis.setdefault((story_id, thesis_id), {})[digest_id] = (stance, at)
        texts[thesis_id] = text
    result: dict[int, list[StanceChange]] = {}
    for (story_id, thesis_id), digests in by_thesis.items():
        history = list(digests.values())  # chronological: dict keeps the first-insert order
        stance, at = history[-1]
        previous = next((h for h in reversed(history[:-1]) if h[0] != stance), None)
        if previous is None:
            continue
        result.setdefault(story_id, []).append(
            StanceChange(
                thesis_id=thesis_id,
                thesis_text=texts[thesis_id],
                stance=stance,
                at=at,
                prev_stance=previous[0],
                prev_at=previous[1],
            )
        )
    return result


def story_positions(
    session: Session, channel_id: int, topic: str | None = None, page: int = 1
) -> tuple[list[PositionRow], int]:
    """One page of the channel's stories with its latest position, and the total of them.

    Order: freshness desc, then `story_id` desc. `topic` (a code of `load_topics`; an unknown
    one is ignored) keeps a story if a current extraction of one of the channel's posts in it
    has the topic. Post links: `posts.url` (`None` without one), only posts of this channel.
    """
    if topic and topic not in {t["code"] for t in load_topics(session)}:
        topic = None
    page = max(page, 1)

    links = (
        select(
            StoryPost.story_id, StoryPost.post_id, Digest.id.label("digest_id"), Digest.created_at
        )
        .join(Post, Post.id == StoryPost.post_id)
        .join(Digest, Digest.id == StoryPost.digest_id)
        .where(Post.channel_id == channel_id)
    )
    if topic:
        topic_stories = (
            select(StoryPost.story_id)
            .join(Post, Post.id == StoryPost.post_id)
            .join(Extraction, Extraction.post_id == Post.id)
            .where(
                Post.channel_id == channel_id,
                Extraction.is_current,
                Extraction.data["topics"].contains([topic]),
            )
        )
        links = links.where(StoryPost.story_id.in_(topic_stories))
    links = links.subquery()

    # The latest digest of each story among the channel's links (created_at, then id).
    latest = (
        select(links.c.story_id, links.c.digest_id, links.c.created_at)
        .ext(distinct_on(links.c.story_id))
        .order_by(links.c.story_id, links.c.created_at.desc(), links.c.digest_id.desc())
        .subquery()
    )
    total = session.scalar(select(func.count()).select_from(latest)) or 0
    rows = session.execute(
        select(latest.c.story_id, latest.c.created_at, Story.title, Digest.content)
        .join(Story, Story.id == latest.c.story_id)
        .join(Digest, Digest.id == latest.c.digest_id)
        .order_by(latest.c.created_at.desc(), latest.c.story_id.desc())
        .limit(POSITIONS_PAGE_SIZE)
        .offset((page - 1) * POSITIONS_PAGE_SIZE)
    ).all()

    positions = {
        story_id: _position(content, story_id, channel_id) for story_id, _, _, content in rows
    }
    all_ids = {pid for _, post_ids in positions.values() for pid in post_ids}
    urls: dict[int, tuple[int, str | None]] = {}
    if all_ids:
        urls = {
            post_id: (tg_msg_id, url)
            for post_id, tg_msg_id, url in session.execute(
                select(Post.id, Post.tg_msg_id, Post.url).where(
                    Post.id.in_(all_ids), Post.channel_id == channel_id
                )
            )
        }
    changes = stance_changes(session, channel_id, [story_id for story_id, *_ in rows])
    result = []
    for story_id, at, title, _ in rows:
        text, post_ids = positions[story_id]
        posts = [
            {"post_id": pid, "label": f"пост {urls[pid][0]}", "url": urls[pid][1]}
            for pid in post_ids
            if pid in urls
        ]
        result.append(
            PositionRow(
                story_id=story_id,
                title=title,
                text=text,
                at=at,
                posts=posts,
                changes=changes.get(story_id, []),
            )
        )
    return result, total
