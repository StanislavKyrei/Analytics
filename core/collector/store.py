"""Saving collected messages as posts: one idempotent upsert per batch."""

from collections.abc import Iterable
from typing import Any

from sqlalchemy import case, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from core.db.models import Channel, Post


def post_url(username: str | None, tg_msg_id: int) -> str | None:
    """Public link to a post; None when the channel has no username."""
    if not username:
        return None
    return f"https://t.me/{username}/{tg_msg_id}"


def save_posts(
    session: Session,
    channel: Channel,
    messages: Iterable[dict[str, Any]],
    is_backfill: bool,
) -> int:
    """Upsert messages into posts by (channel_id, tg_msg_id); return the number of NEW rows.

    On conflict only text, edit_date, views and forwards are refreshed: status, is_backfill
    and created_at stay as they were (a done post stays done). Empty text -> status 'skipped'.
    The caller commits.
    """
    # Duplicate ids inside one INSERT make ON CONFLICT DO UPDATE fail: keep the last one.
    unique: dict[int, dict[str, Any]] = {}
    for msg in messages:
        unique[msg["tg_msg_id"]] = msg
    if not unique:
        return 0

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
                "views": msg.get("views"),
                "forwards": msg.get("forwards"),
                "fwd_from_chat_id": msg.get("fwd_from_chat_id"),
                "fwd_from_msg_id": msg.get("fwd_from_msg_id"),
                "url": post_url(channel.username, msg_id),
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
            "edit_date": excluded.edit_date,
            "views": excluded.views,
            "forwards": excluded.forwards,
            # Only a skipped post that got text later becomes new; done/error never reset.
            "status": case(
                (Post.status == "skipped", excluded.status),
                else_=Post.status,
            ),
        },
    ).returning(text("(xmax = 0) AS inserted"))
    result = session.execute(stmt)
    return sum(1 for (inserted,) in result if inserted)
