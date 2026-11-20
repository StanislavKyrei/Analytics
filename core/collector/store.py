"""Saving collected messages as posts: one idempotent upsert per batch."""

import hashlib
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from rapidfuzz import fuzz
from sqlalchemy import case, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core.collector.origins import link_origins
from core.db.models import Channel, Post, PostVersion
from core.extraction.quotes import normalize

# A done post whose edited text is less similar to the old one (fuzz.ratio, 0..100) is re-extracted.
TEXT_CHANGE_THRESHOLD = 95


def text_hash(body: str | None) -> str | None:
    """sha256 (hex) of the normalized text; None when nothing is left after normalizing.

    Migration 0019 keeps a copy of this logic (`migration_text_hash`): keep them identical.
    """
    normalized = normalize(body)
    if not normalized:
        return None
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def post_url(username: str | None, tg_msg_id: int, tg_id: int | None = None) -> str | None:
    """Link to a post: public `https://t.me/<username>/<id>`; a private channel (no username)
    `https://t.me/c/<tg_id>/<id>` (opens only for members); None when neither is known."""
    if username:
        return f"https://t.me/{username}/{tg_msg_id}"
    if tg_id is not None:
        return f"https://t.me/c/{tg_id}/{tg_msg_id}"
    return None


def apply_text_change(
    session: Session,
    post: Post,
    new_text: str | None,
    edit_date: datetime | None,
    now: datetime,
) -> bool:
    """Record an edit of the post text; return True when the text hash changed.

    Same hash (after normalization): nothing happens. Otherwise the old text goes to
    `post_versions` (with the old `edit_date`; an empty old text gets no version), the post gets
    the new text, hash, `text_changed_at = now` and `edit_date`. A `done` post whose similarity
    to the old text is below TEXT_CHANGE_THRESHOLD returns to `new`; `skipped` with text becomes
    `new`; `error` is never reset. Only flush; the caller commits.
    """
    new_hash = text_hash(new_text)
    if new_hash == post.text_hash:
        return False
    old_text = post.text
    if old_text and old_text.strip():
        session.add(PostVersion(post_id=post.id, text=old_text, edit_date=post.edit_date))
    similarity = fuzz.ratio(normalize(old_text), normalize(new_text)) if new_hash else 0
    post.text = new_text
    post.text_hash = new_hash
    post.text_changed_at = now
    if edit_date is not None:
        post.edit_date = edit_date
    if post.status == "done" and similarity < TEXT_CHANGE_THRESHOLD:
        post.status = "new"
    elif post.status == "skipped" and new_hash:
        post.status = "new"
    session.flush()
    return True


def save_posts(
    session: Session,
    channel: Channel,
    messages: Iterable[dict[str, Any]],
    is_backfill: bool,
    now: datetime | None = None,
) -> int:
    """Upsert messages into posts by (channel_id, tg_msg_id); return the number of NEW rows.

    On conflict text, text_hash, edit_date, views, forwards, reply_to_msg_id, grouped_id,
    media_kind and reactions are refreshed; is_backfill and created_at stay as they were.
    A changed text goes through `apply_text_change` first (version, `text_changed_at`, a done
    post may return to new); `error` is never reset. Empty text -> status 'skipped'.
    New rows and rows with a changed text go to `link_origins` (`posts.origin_post_id`).
    The caller commits.
    """
    # Duplicate ids inside one INSERT make ON CONFLICT DO UPDATE fail: keep the last one.
    unique: dict[int, dict[str, Any]] = {}
    for msg in messages:
        unique[msg["tg_msg_id"]] = msg
    if not unique:
        return 0

    now = now or datetime.now(UTC)
    existing = list(
        session.scalars(
            select(Post)
            .where(Post.channel_id == channel.id, Post.tg_msg_id.in_(list(unique)))
            .execution_options(populate_existing=True)
        )
    )
    to_link: set[int] = set()
    for post in existing:
        msg = unique[post.tg_msg_id]
        if apply_text_change(session, post, msg.get("text"), msg.get("edit_date"), now):
            to_link.add(post.id)

    rows = []
    for msg_id, msg in unique.items():
        body = msg.get("text")
        has_text = bool(body and body.strip())
        rows.append(
            {
                "channel_id": channel.id,
                "tg_msg_id": msg_id,
                "date": msg["date"],
                "edit_date": msg.get("edit_date"),
                "text": body,
                "text_hash": text_hash(body),
                "views": msg.get("views"),
                "forwards": msg.get("forwards"),
                "fwd_from_chat_id": msg.get("fwd_from_chat_id"),
                "fwd_from_msg_id": msg.get("fwd_from_msg_id"),
                "reply_to_msg_id": msg.get("reply_to_msg_id"),
                "grouped_id": msg.get("grouped_id"),
                "media_kind": msg.get("media_kind"),
                "reactions": msg.get("reactions"),
                "url": post_url(channel.username, msg_id, channel.tg_id),
                "is_backfill": is_backfill,
                "status": "new" if has_text else "skipped",
            }
        )

    stmt = insert(Post).values(rows)
    excluded = stmt.excluded
    stmt = stmt.on_conflict_do_update(
        constraint="uq_posts_channel_msg",
        set_={
            "text": excluded.text,
            "text_hash": excluded.text_hash,
            "edit_date": excluded.edit_date,
            "views": excluded.views,
            "forwards": excluded.forwards,
            "reply_to_msg_id": excluded.reply_to_msg_id,
            "grouped_id": excluded.grouped_id,
            "media_kind": excluded.media_kind,
            "reactions": excluded.reactions,
            # Only a skipped post that got text later becomes new; a done post that returned
            # to new in apply_text_change keeps it; error never resets.
            "status": case(
                (Post.status == "skipped", excluded.status),
                else_=Post.status,
            ),
        },
    ).returning(Post.id, text("(xmax = 0) AS inserted"))
    result = session.execute(stmt)
    inserted_count = 0
    for post_id, inserted in result:
        if inserted:
            inserted_count += 1
            to_link.add(post_id)
    for post in existing:
        session.expire(post)  # the upsert changed the row behind the ORM object
    link_origins(session, to_link)
    return inserted_count
