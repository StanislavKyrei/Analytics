"""Worker step: extraction of new posts.

Order of work: first posts of the current flow (`is_backfill = false`, newest first), then
history (`is_backfill = true`): channel by channel, the most recently added channel first
(`Channel.created_at`), its posts newest first. A batch is up to `BATCH_SIZE` posts of one channel
and one priority; the prefix includes the active metrics of the channel, read on every batch (a
metric enabled in the admin panel applies to the next batch). The pre-filter runs lazily while a
batch is being collected: posts it rejects become `skipped` without an LLM call, so only posts
that are about to be sent are scanned. A repost of a post with a current extraction gets a copy
of it before the pre-filter (`core/extraction/reuse.py`), without the LLM; a repost waits while
its original is still `new`.

A post the model or the API cannot handle becomes `error` with the reason in `posts.error` and is
not sent again until `retry_errors` (button in the admin panel) puts it back to `new`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session, aliased

from core.db.models import CHANNEL_IDLE_STATUSES, Channel, Post
from core.extraction.prefilter import skip_reason
from core.extraction.reuse import reuse_extraction
from core.extraction.run import ExtractionBatch, ExtractionFailed, extract_posts, save_results
from core.llm_gateway import (
    BudgetExceeded,
    LLMAuthError,
    LLMError,
    LLMResult,
    PeakHoursDeferred,
    call_llm,
    split_on_reject,
)

log = logging.getLogger(__name__)

ERROR_MAX_LEN = 1000  # a stored reason is cut to this length
BATCH_SIZE = 8
DEFAULT_MAX_BATCHES = 10

_NEWEST_FIRST = (Post.date.desc(), Post.id.desc())
# history: a just added channel goes before older ones, even if their posts are newer
_RECENT_CHANNEL_FIRST = (Channel.created_at.desc(), Channel.id.desc())


def _live_posts(is_backfill: bool, *columns):
    """Posts waiting for extraction in channels that are not idle (`CHANNEL_IDLE_STATUSES`).

    A repost whose original is still `new` waits for it (otherwise it would reach the LLM
    before the original, whose extraction it can copy). An original in an idle channel (paused,
    archived, rejected) is not waited for: it is not processed while the channel sleeps.
    """
    root = aliased(Post)
    root_channel = aliased(Channel)
    root_waits = exists().where(
        root.id == Post.origin_post_id,
        root.status == "new",
        root_channel.id == root.channel_id,
        root_channel.status.notin_(CHANNEL_IDLE_STATUSES),
    )
    return (
        select(*(columns or (Post,)))
        .select_from(Post)
        .join(Channel, Channel.id == Post.channel_id)
        .where(
            Post.status == "new",
            Post.is_backfill == is_backfill,
            Channel.status.notin_(CHANNEL_IDLE_STATUSES),
            ~root_waits,
        )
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
    """Collect the next batch of one channel, up to BATCH_SIZE posts, newest first.

    The channel: for the current flow, the one of the newest waiting post; for history, the most
    recently added channel with waiting posts (`_RECENT_CHANNEL_FIRST`).

    Before the pre-filter every repost is offered to `reuse_extraction`: a copy of the original's
    extraction makes it `done`/`skipped` without the LLM, and it takes no place in the batch (the
    batch is filled up with the following posts).

    Returns (posts, number of posts that left `new` on the way without the LLM: skipped by the
    pre-filter or given a copy). An empty list means there is nothing to extract.
    """
    channel_order = _RECENT_CHANNEL_FIRST if is_backfill else _NEWEST_FIRST
    skipped_total = 0
    while True:
        channel_id = session.scalar(
            _live_posts(is_backfill, Post.channel_id).order_by(*channel_order).limit(1)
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
            candidates: list[Post] = []
            for post in rows:
                if post.origin_post_id is not None and reuse_extraction(session, post) is not None:
                    skipped_total += 1
                else:
                    candidates.append(post)
            kept, skipped = _prefilter(session, candidates)
            skipped_total += skipped
            session.flush()  # copied and skipped posts leave `new`, so the next query moves on
            batch.extend(kept)  # every row was copied, kept or skipped: the loop progresses
        if batch:
            return batch, skipped_total
        # the whole channel was filtered out: look for the next one


def _mark_error(session: Session, posts: list[Post], reason: str) -> None:
    """Set `status='error'` and the reason on posts (the caller commits)."""
    session.execute(
        update(Post)
        .where(Post.id.in_([p.id for p in posts]))
        .values(status="error", error=reason[:ERROR_MAX_LEN])
    )


def retry_errors(session: Session, channel_id: int) -> int:
    """Put the `error` posts of a channel back to `new` and clear their reason.

    Returns the number of posts changed. The caller commits.
    """
    result = session.execute(
        update(Post)
        .where(Post.channel_id == channel_id, Post.status == "error")
        .values(status="new", error=None)
    )
    return result.rowcount or 0


def extraction_step(
    session: Session,
    max_batches: int = DEFAULT_MAX_BATCHES,
    llm: Callable[..., LLMResult] = call_llm,
) -> int:
    """Extract waiting posts, at most `max_batches` LLM batches. Returns the number of posts
    that left the `new` status (done + skipped + error, pre-filter included).

    A batch together with all its halves (see below) counts as one batch of the limit.

    - `LLMRejected` (the API rejected the request, e.g. HTTP 400): the batch is halved
      (`split_on_reject`) until the rejected post is found; it becomes `error` with the API text,
      the other posts are saved and committed part by part.
    - `ExtractionFailed` (the model answered unusably twice): the posts of that part become
      `error` with the reason "Модель ответила неверно дважды: ...".
    - posts the model did not return a result for after a re-ask: `error` (see `save_results`).
    - `LLMAuthError` (key not accepted): propagates; the posts stay `new`.
    - `BudgetExceeded`: the step stops (the posts stay `new`).
    - `PeakHoursDeferred`: only history is skipped; the current flow is processed first.
    - any other `LLMError` (network etc.): the step stops, the posts stay `new`.
    `error` posts are not picked again until `retry_errors`.
    """
    counter = [0]  # posts that left `new`; a list so the callbacks can update it

    def on_result(part: list[Post], result: ExtractionBatch | ExtractionFailed) -> None:
        if isinstance(result, ExtractionFailed):
            log.warning("extraction failed for %s posts, marked as error: %s", len(part), result)
            _mark_error(session, part, f"Модель ответила неверно дважды: {result}")
        else:
            save_results(session, result)
        session.commit()
        counter[0] += len(part)

    def on_reject(post: Post, reason: str) -> None:
        log.warning("post %s rejected by the API, marked as error: %s", post.id, reason)
        _mark_error(session, [post], reason)
        session.commit()
        counter[0] += 1

    batches = 0
    for is_backfill in (False, True):
        priority = "backfill" if is_backfill else "daily"

        def call(part: list[Post], priority: str = priority) -> ExtractionBatch | ExtractionFailed:
            try:
                return extract_posts(session, part, priority, "extraction", llm=llm)
            except ExtractionFailed as exc:
                return exc

        while batches < max_batches:
            posts, skipped = _take_batch(session, is_backfill)
            counter[0] += skipped
            session.commit()  # pre-filter results; no LLM involved
            if not posts:
                break
            batches += 1
            try:
                split_on_reject(posts, call, on_result, on_reject)
            except PeakHoursDeferred:
                log.info("extraction: backfill deferred (peak hours)")
                break  # no more history in this tick
            except BudgetExceeded as exc:
                log.warning("extraction stopped: %s", exc)
                return counter[0]
            except LLMAuthError:
                raise
            except LLMError as exc:
                log.error("extraction stopped by an LLM error: %s", exc)
                return counter[0]
    return counter[0]
