"""Worker step: extraction of new posts (P2.md, item 4).

Order of work: first posts of the current flow (`is_backfill = false`, newest first), then
history (`is_backfill = true`, newest first). A batch is up to `BATCH_SIZE` posts of one channel
and one priority; the prefix includes the active metrics of the channel, read on every batch (a
metric enabled in the admin panel applies to the next batch). The pre-filter runs lazily while a
batch is being collected: posts it rejects become `skipped` without an LLM call, so only posts
that are about to be sent are scanned.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from core.db.models import Channel, Post
from core.extraction.prefilter import skip_reason
from core.extraction.run import ExtractionFailed, extract_posts, save_results
from core.llm_gateway import BudgetExceeded, LLMError, LLMResult, PeakHoursDeferred, call_llm

log = logging.getLogger(__name__)

BATCH_SIZE = 8
DEFAULT_MAX_BATCHES = 10

_NEWEST_FIRST = (Post.date.desc(), Post.id.desc())


def _live_posts(is_backfill: bool, *columns):
    """Posts waiting for extraction in channels that were not rejected."""
    return (
        select(*(columns or (Post,)))
        .select_from(Post)
        .join(Channel, Channel.id == Post.channel_id)
        .where(Post.status == "new", Post.is_backfill == is_backfill, Channel.status != "rejected")
    )


def _prefilter(session: Session, posts: list[Post]) -> tuple[list[Post], int]:
    """Mark posts rejected by the pre-filter as `skipped`; return (kept posts, skipped count)."""
    kept: list[Post] = []
    skipped = 0
    for post in posts:
        reason = skip_reason(post.text)
        if reason is None:
            kept.append(post)
        else:
            post.status = "skipped"
            skipped += 1
            log.debug("post %s skipped by pre-filter: %s", post.id, reason)
    return kept, skipped


def _take_batch(session: Session, is_backfill: bool) -> tuple[list[Post], int]:
    """Collect the next batch: the channel of the newest waiting post, up to BATCH_SIZE posts.

    Returns (posts, number of posts skipped by the pre-filter on the way). An empty list means
    there is nothing to extract.
    """
    skipped_total = 0
    while True:
        channel_id = session.scalar(
            _live_posts(is_backfill, Post.channel_id).order_by(*_NEWEST_FIRST).limit(1)
        )
        if channel_id is None:
            return [], skipped_total
        batch: list[Post] = []
        while len(batch) < BATCH_SIZE:
            rows = list(
                session.scalars(
                    _live_posts(is_backfill)
                    .where(Post.channel_id == channel_id, Post.id.not_in([p.id for p in batch]))
                    .order_by(*_NEWEST_FIRST)
                    .limit(BATCH_SIZE - len(batch))
                )
            )
            if not rows:
                break
            kept, skipped = _prefilter(session, rows)
            skipped_total += skipped
            session.flush()  # skipped posts leave the `new` set, so the next query moves on
            batch.extend(kept)  # every row was either kept or skipped, so the loop progresses
        if batch:
            return batch, skipped_total
        # the whole channel was filtered out: look for the next one


def _mark_error(session: Session, posts: list[Post]) -> None:
    session.execute(update(Post).where(Post.id.in_([p.id for p in posts])).values(status="error"))


def extraction_step(
    session: Session,
    max_batches: int = DEFAULT_MAX_BATCHES,
    llm: Callable[..., LLMResult] = call_llm,
) -> int:
    """Extract waiting posts, at most `max_batches` LLM batches. Returns the number of posts
    that left the `new` status (done + skipped + error, pre-filter included).

    - `ExtractionFailed` (the model answered unusably twice): the posts become `error`.
    - `BudgetExceeded`: the step stops (the posts stay `new`).
    - `PeakHoursDeferred`: only history is skipped; the current flow is processed first.
    - any other `LLMError` (network etc.): the step stops, the posts stay `new`.
    """
    processed = 0
    batches = 0
    for is_backfill in (False, True):
        priority = "backfill" if is_backfill else "daily"
        while batches < max_batches:
            posts, skipped = _take_batch(session, is_backfill)
            processed += skipped
            session.commit()  # pre-filter results; no LLM involved
            if not posts:
                break
            batches += 1
            try:
                batch = extract_posts(session, posts, priority, "extraction", llm=llm)
            except ExtractionFailed as exc:
                log.warning("extraction failed for %s posts, marked as error: %s", len(posts), exc)
                _mark_error(session, posts)
                session.commit()
                processed += len(posts)
                continue
            except PeakHoursDeferred:
                log.info("extraction: backfill deferred (peak hours)")
                break  # no more history in this tick
            except BudgetExceeded as exc:
                log.warning("extraction stopped: %s", exc)
                return processed
            except LLMError as exc:
                log.error("extraction stopped by an LLM error: %s", exc)
                return processed
            save_results(session, batch)
            session.commit()
            processed += len(posts)
    return processed
