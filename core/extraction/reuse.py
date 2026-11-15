"""Extraction copy without an LLM call for reposts (P10, item 5.3).

A repost (`posts.origin_post_id` is set) of a post that already has a current extraction gets a
copy of that extraction instead of a paid call. The copy keeps the prompt hash and the model of
the original (rule 7), costs nothing, and its quotes are re-checked against the text of the
repost itself. Forecasts are not copied: the original owns them.
"""

from __future__ import annotations

import copy
import logging

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, MetricValue, Post
from core.extraction.quotes import annotate_quotes
from core.metrics import store as metric_store

log = logging.getLogger(__name__)


def _current(session: Session, post_id: int) -> Extraction | None:
    return session.scalar(
        select(Extraction).where(Extraction.post_id == post_id, Extraction.is_current)
    )


def _copy_metric_values(session: Session, post: Post, original: Extraction, copy_id: int) -> int:
    """Copy the original's metric values to the repost.

    Only metrics that apply to the repost's channel and are active, and only values of the
    current version of the metric, are copied; the rest are left out.
    """
    channel = session.get(Channel, post.channel_id)
    if channel is None:
        return 0
    metrics = metric_store.active_metrics_for(session, channel)
    if not metrics:
        return 0
    by_id = {m.id: m for m in metrics}
    rows = session.scalars(
        select(MetricValue).where(
            MetricValue.post_id == original.post_id,
            MetricValue.extraction_id == original.id,
            MetricValue.metric_id.in_(list(by_id)),
        )
    )
    values = {
        by_id[row.metric_id].code: row.value
        for row in rows
        if row.metric_version == by_id[row.metric_id].version
    }
    return metric_store.save_values(session, post, values, copy_id, metrics=metrics)


def reuse_extraction(session: Session, post: Post) -> Extraction | None:
    """Give a repost a copy of the current extraction of its original; flush only.

    Returns the new current extraction, or None if the post is not a repost or the original
    has no current extraction (the post then takes the ordinary path: pre-filter, LLM).
    The previous current extraction of the post is reset like in `save_results`. `data` is
    the original's data copy with `post_id` of the repost, `quote_ok` recomputed against the
    repost's own text, `warnings` kept as they were, and `reused_from` added after
    the check (the schema models would drop it). A `skip` original gives `skipped`, otherwise
    `done`. Idempotent: a repost whose current extraction already is a copy of the same
    original extraction gets no second copy.
    """
    if post.origin_post_id is None:
        return None
    original = _current(session, post.origin_post_id)
    if original is None:
        return None

    existing = _current(session, post.id)
    if existing is not None:
        reused = (existing.data or {}).get("reused_from") or {}
        if reused.get("extraction_id") == original.id:
            post.status = "skipped" if (existing.data or {}).get("skip") else "done"
            post.error = None
            return existing

    data = copy.deepcopy(original.data)
    data["post_id"] = post.id
    share = annotate_quotes(data, post.text or "")
    data["reused_from"] = {"post_id": original.post_id, "extraction_id": original.id}
    skip = bool(data.get("skip"))

    # reset the old current first: a partial unique index allows one current per post
    session.execute(
        update(Extraction)
        .where(Extraction.post_id == post.id, Extraction.is_current)
        .values(is_current=False)
    )
    session.flush()
    extraction = Extraction(
        post_id=post.id,
        snapshot_hash=original.snapshot_hash,
        model=original.model,
        data=data,
        quote_ok_share=share,
        cost_usd=0,
        is_current=True,
    )
    session.add(extraction)
    session.flush()
    if not skip:
        _copy_metric_values(session, post, original, extraction.id)
    post.status = "skipped" if skip else "done"
    post.error = None
    session.flush()
    log.debug("post %s: extraction copied from post %s", post.id, original.post_id)
    return extraction
