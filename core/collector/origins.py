"""Linking forwards and reposts to the original post (`posts.origin_post_id`).

A post with `origin_post_id IS NULL` is an own post; P11/P12 rely on this definition.
`origin_post_id` always points to the chain root (the root itself has no origin).

Rules (same as migration 0020):
  (a) forward: `fwd_from_chat_id = channels.tg_id` and `fwd_from_msg_id = posts.tg_msg_id`
      (both are the bare Telethon channel id), the original is in another channel;
  (b) repost: for posts without (a) and with `len(btrim(text)) >= ORIGIN_MIN_TEXT`, the earliest
      post of ANOTHER channel, same `text_hash`, `0 < date - original.date <= ORIGIN_WINDOW`.
A post is never its own original and never the original of a post of its own channel.
Deleted originals (`deleted_at`) are NOT excluded: the original may be deleted later, the link
stays. Only flush-level SQL; the caller commits.
"""

from collections.abc import Iterable
from datetime import timedelta

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from core.db.models import Post

ORIGIN_WINDOW = timedelta(days=7)
ORIGIN_MIN_TEXT = 200

_IDS = bindparam("ids", expanding=True)
_PARAMS = {"days": ORIGIN_WINDOW.days, "min_chars": ORIGIN_MIN_TEXT}

# New posts: forward (a).
_FORWARD_A = text(
    "UPDATE posts p SET origin_post_id = COALESCE(o.origin_post_id, o.id) "
    "FROM channels oc, posts o "
    "WHERE p.id IN :ids AND p.origin_post_id IS NULL "
    "AND p.fwd_from_chat_id IS NOT NULL AND p.fwd_from_msg_id IS NOT NULL "
    "AND oc.tg_id = p.fwd_from_chat_id AND o.channel_id = oc.id "
    "AND o.tg_msg_id = p.fwd_from_msg_id AND o.channel_id <> p.channel_id "
    "AND (o.date, o.id) < (p.date, p.id) AND COALESCE(o.origin_post_id, o.id) <> p.id "
    "RETURNING p.id"
).bindparams(_IDS)

# New posts: repost (b), the earliest original of another channel.
_FORWARD_B = text(
    "UPDATE posts p SET origin_post_id = c.root FROM ("
    "SELECT DISTINCT ON (q.id) q.id AS pid, COALESCE(o.origin_post_id, o.id) AS root "
    "FROM posts q JOIN posts o ON o.channel_id <> q.channel_id AND o.text_hash = q.text_hash "
    "AND o.date < q.date AND q.date - o.date <= make_interval(days => :days) "
    "WHERE q.id IN :ids AND q.origin_post_id IS NULL AND q.text_hash IS NOT NULL "
    "AND length(btrim(q.text)) >= :min_chars AND COALESCE(o.origin_post_id, o.id) <> q.id "
    "ORDER BY q.id, o.date, o.id) c "
    "WHERE p.id = c.pid RETURNING p.id"
).bindparams(_IDS)

# Posts that pointed to a post which just got its own origin: move them to the new root.
_COMPRESS = text(
    "UPDATE posts c SET origin_post_id = o.origin_post_id FROM posts o "
    "WHERE o.id IN :ids AND c.origin_post_id = o.id "
    "AND o.origin_post_id IS NOT NULL AND o.origin_post_id <> c.id "
    "RETURNING c.id"
).bindparams(_IDS)

# Reverse: earlier-collected, still unlinked posts that forward a batch post.
_REVERSE_A = text(
    "UPDATE posts p SET origin_post_id = COALESCE(o.origin_post_id, o.id) "
    "FROM posts o JOIN channels oc ON oc.id = o.channel_id "
    "WHERE o.id IN :ids AND p.origin_post_id IS NULL "
    "AND p.fwd_from_chat_id = oc.tg_id AND p.fwd_from_msg_id = o.tg_msg_id "
    "AND p.channel_id <> o.channel_id AND (o.date, o.id) < (p.date, p.id) "
    "AND p.id <> COALESCE(o.origin_post_id, o.id) "
    "RETURNING p.id"
).bindparams(_IDS)

# Reverse: earlier-collected, still unlinked long reposts of a batch post (the earliest wins).
_REVERSE_B = text(
    "UPDATE posts p SET origin_post_id = c.root FROM ("
    "SELECT DISTINCT ON (q.id) q.id AS pid, COALESCE(o.origin_post_id, o.id) AS root "
    "FROM posts o JOIN posts q ON q.channel_id <> o.channel_id AND q.text_hash = o.text_hash "
    "AND q.date > o.date AND q.date - o.date <= make_interval(days => :days) "
    "WHERE o.id IN :ids AND q.origin_post_id IS NULL AND o.text_hash IS NOT NULL "
    "AND length(btrim(q.text)) >= :min_chars AND COALESCE(o.origin_post_id, o.id) <> q.id "
    "ORDER BY q.id, o.date, o.id) c "
    "WHERE p.id = c.pid RETURNING p.id"
).bindparams(_IDS)


def link_origins(session: Session, post_ids: Iterable[int]) -> int:
    """Link the given posts and the posts that repeat them; return how many posts changed.

    Forward: a post of `post_ids` without `origin_post_id` looks for its original by rule (a),
    then (b) (see the module docstring); the root of the original's chain is stored. A post that
    already has an origin keeps it (also after a big text edit: the link is not recomputed).
    Reverse: still unlinked posts that forward a post of `post_ids` (a), or repeat it later
    within ORIGIN_WINDOW (b), get that post's root; posts that pointed to a post of `post_ids`
    (or to a post linked in this call)
    that has just got its own origin move to the new root (chain compression).
    Batched queries, no per-post loop. Idempotent: a repeated call changes nothing and returns 0.
    Only flush; the caller commits.
    """
    ids = sorted({int(i) for i in post_ids})
    if not ids:
        return 0
    session.flush()
    params = {"ids": ids, **_PARAMS}
    changed: set[int] = set()
    for stmt in (_FORWARD_A, _FORWARD_B, _REVERSE_A, _REVERSE_B):
        changed.update(row[0] for row in session.execute(stmt, params))
    # Posts that pointed to a post which has just got its own origin move to the new root.
    compress = {"ids": sorted(set(ids) | changed), **_PARAMS}
    changed.update(row[0] for row in session.execute(_COMPRESS, compress))
    if changed:
        # Bulk SQL changed rows behind the ORM objects.
        for obj in list(session.identity_map.values()):
            if isinstance(obj, Post) and obj.id in changed:
                session.expire(obj, ["origin_post_id"])
    return len(changed)
