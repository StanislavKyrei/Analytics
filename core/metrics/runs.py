"""Recomputing a metric over channel history (`metric_runs`).

`create_run` registers a request; `metric_runs_step` (called from the worker tick) works through
`pending`/`running` runs in batches of `METRIC_ONLY_BATCH` posts with the `backfill` priority.
All state lives in the database, so a restarted worker simply continues: the set of posts still to
do is "posts of the run without a value of this metric version".

Posts for a run: posts of the run's channels that the metric applies to (`applicable_channel_ids`;
empty `channel_ids` = all channels that are not idle; idle ones, `CHANNEL_IDLE_STATUSES`, are
skipped even when chosen or idled after the run was created), `status = 'done'`, with a current
extraction, dated not earlier than `since` (`None` = the whole history), without a value of this
metric version, newest first: order `(Post.date desc, Post.id desc)`.

Cursor: `metric_runs.cursor_date` / `cursor_post_id` hold the last post sent to the model. The next
batch is taken strictly after the cursor in that order, so a post is sent at most once per run, even
if the model gave it no value. The cursor moves after every saved part of a batch, `done` counts
posts sent, `values_saved` counts values saved. A run is `done` when there are no posts after the
cursor; an empty answer of the model does not finish it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time

from sqlalchemy import exists, func, select, tuple_
from sqlalchemy.orm import Session

from core.db.models import (
    CHANNEL_IDLE_STATUSES,
    Channel,
    Extraction,
    Metric,
    MetricRun,
    MetricValue,
    Post,
)
from core.llm_gateway import (
    BudgetExceeded,
    LLMAuthError,
    LLMBadResponse,
    LLMError,
    LLMResult,
    PeakHoursDeferred,
    call_llm,
    split_on_reject,
)
from core.metrics.only import METRIC_ONLY_BATCH, MetricOnlyResult, run_metric_only
from core.metrics.store import save_values
from core.metrics.types import applies

log = logging.getLogger(__name__)

DEFAULT_MAX_BATCHES = 10


def applicable_channel_ids(
    session: Session, metric: Metric, channel_ids: Sequence[int]
) -> list[int]:
    """Channels of a run that the metric applies to (`core.metrics.types.applies`), sorted by id.

    `channel_ids` empty = all channels that are not idle; idle channels (`CHANNEL_IDLE_STATUSES`:
    `paused`, `archived`, `rejected`) are left out even when chosen explicitly.
    """
    stmt = select(Channel).where(Channel.status.notin_(CHANNEL_IDLE_STATUSES)).order_by(Channel.id)
    if channel_ids:
        stmt = stmt.where(Channel.id.in_([int(i) for i in channel_ids]))
    return [ch.id for ch in session.scalars(stmt) if applies(metric, ch)]


def _remaining_posts(metric_id: int, version: int, channel_ids: Sequence[int], since: date | None):
    """Select of posts of the given channels that still need a value of (metric, version).

    Posts of idle channels are left out too: a run created earlier skips a channel paused or
    archived since.
    """
    stmt = select(Post).where(
        Post.channel_id.in_(list(channel_ids)),
        exists().where(Channel.id == Post.channel_id, Channel.status.notin_(CHANNEL_IDLE_STATUSES)),
        Post.status == "done",
        exists().where(Extraction.post_id == Post.id, Extraction.is_current),
        ~exists().where(
            MetricValue.post_id == Post.id,
            MetricValue.metric_id == metric_id,
            MetricValue.metric_version == version,
        ),
    )
    if since is not None:
        stmt = stmt.where(Post.date >= datetime.combine(since, time.min, tzinfo=UTC))
    return stmt


def count_pending(
    session: Session, metric: Metric, channel_ids: Sequence[int], since: date | None
) -> int:
    """Posts that still have no value of the current version of `metric` (the future `total`).

    Only channels the metric applies to are counted.
    """
    ids = applicable_channel_ids(session, metric, channel_ids)
    if not ids:
        return 0
    stmt = _remaining_posts(metric.id, metric.version, ids, since)
    return session.scalar(select(func.count()).select_from(stmt.subquery())) or 0


def create_run(
    session: Session, metric: Metric, channel_ids: Sequence[int], since: date | None
) -> MetricRun:
    """Create a `pending` run for the current version of an active metric.

    `channel_ids` empty = all channels that are not idle; `since` None = the whole history.
    `total` = posts that have no value of this metric version yet. Flushes, the caller commits.
    """
    if metric.status != "active":
        raise ValueError("Пересчитать по истории можно только включённую метрику")
    ids = sorted({int(i) for i in channel_ids})
    if ids:
        found = set(session.scalars(select(Channel.id).where(Channel.id.in_(ids))))
        missing = [i for i in ids if i not in found]
        if missing:
            raise ValueError(f"Каналы не найдены: {', '.join(map(str, missing))}")
    total = count_pending(session, metric, ids, since)
    run = MetricRun(
        metric_id=metric.id,
        metric_version=metric.version,
        channel_ids=ids,
        since=since,
        status="pending",
        done=0,
        total=total,
        cost_usd=0.0,
    )
    session.add(run)
    session.flush()
    return run


def _next_batch(session: Session, run: MetricRun, metric: Metric) -> list[Post]:
    """Next posts strictly after the run cursor (newest first); none = the run is finished.

    Applicable channels are read on every batch, so a changed role or scope acts from the next one.
    """
    ids = applicable_channel_ids(session, metric, run.channel_ids or [])
    if not ids:
        return []
    stmt = _remaining_posts(run.metric_id, run.metric_version, ids, run.since)
    if run.cursor_date is not None and run.cursor_post_id is not None:
        stmt = stmt.where(
            tuple_(Post.date, Post.id) < tuple_(run.cursor_date, run.cursor_post_id),
        )
    stmt = stmt.order_by(Post.date.desc(), Post.id.desc()).limit(METRIC_ONLY_BATCH)
    return list(session.scalars(stmt))


def _runnable(session: Session, run: MetricRun) -> Metric | None:
    """The metric of a run that may continue now, else None (with a reason in the log).

    A run whose metric was disabled is skipped (it stays as it is and continues after the metric
    is enabled again). A run of an outdated metric version is stopped: its values would be saved
    under the new version, and the admin can start a new run.
    """
    metric = session.get(Metric, run.metric_id)
    if metric is None:
        return None
    session.refresh(metric)
    if metric.status != "active":
        log.info("metric run %s skipped: metric %s is not active", run.id, metric.code)
        return None
    if metric.version != run.metric_version:
        log.warning(
            "metric run %s stopped: metric %s is now version %s, the run was for %s",
            run.id,
            metric.code,
            metric.version,
            run.metric_version,
        )
        run.status = "stopped"
        session.commit()
        return None
    return metric


def metric_runs_step(
    session: Session,
    max_batches: int = DEFAULT_MAX_BATCHES,
    llm: Callable[..., LLMResult] = call_llm,
) -> int:
    """Process `pending`/`running` runs (by id), at most `max_batches` LLM batches in total.

    Returns the number of posts that received a value. `stopped` runs are not touched. The status
    is re-read from the database before every batch, so a stop from the admin panel takes effect
    at the next batch. Batches go after the run cursor; the run is `done` when no posts are left
    after it (a batch without values does not finish it). `BudgetExceeded`, `PeakHoursDeferred`
    (all work here is backfill) and any other `LLMError` end the step; the run stays `running` and
    continues on a later tick.
    `LLMAuthError` (key not accepted) propagates to the worker. A bad answer (`LLMBadResponse`)
    is retried once at once; a second one skips the batch (cursor forward, `done` grows, no
    values, warning), as for a rejected post. A batch rejected by the API
    (`LLMRejected`) is halved (`split_on_reject`): a rejected post is skipped, the values of the
    other posts are saved part by part.
    """
    processed = 0
    batches = 0
    run_ids = list(
        session.scalars(
            select(MetricRun.id)
            .where(MetricRun.status.in_(["pending", "running"]))
            .order_by(MetricRun.id)
        )
    )
    for run_id in run_ids:
        run = session.get(MetricRun, run_id)
        while batches < max_batches:
            session.refresh(run)
            if run.status not in ("pending", "running"):
                break
            metric = _runnable(session, run)
            if metric is None:
                break
            if run.status == "pending":
                run.status = "running"
                session.commit()
            posts = _next_batch(session, run, metric)
            if not posts:
                run.status = "done"
                session.commit()
                log.info("metric run %s done: no posts after the cursor", run.id)
                break
            batches += 1

            def call(part: list[Post], metric: Metric = metric):
                # The LLM call goes first: the gateway commits the session after llm_usage.
                # A bad answer (`LLMBadResponse`, also a truncated one) is retried once at once;
                # a second one skips the part like a rejected post: `on_result` moves the cursor
                # and counts it as sent, with no values. Otherwise the same batch would be paid
                # for again on every tick.
                for attempt in (1, 2):
                    try:
                        return run_metric_only(
                            session, metric, part, "backfill", "metric_run", llm=llm
                        )
                    except LLMBadResponse as exc:
                        if attempt == 1:
                            continue
                        log.warning(
                            "metric %s: bad response twice, %s posts skipped: %s",
                            metric.code,
                            len(part),
                            exc,
                        )
                return MetricOnlyResult()

            def on_result(part: list[Post], result, metric: Metric = metric, run: MetricRun = run):
                """Save the values of a finished part, move the cursor, commit (a later failure
                keeps it). Parts come in batch order, so the cursor only moves forward."""
                nonlocal processed
                part_saved = 0
                for post in part:
                    if post.id in result.values:
                        part_saved += save_values(
                            session,
                            post,
                            {metric.code: result.values[post.id]},
                            None,
                            metrics=[metric],
                        )
                processed += part_saved
                run.done = (run.done or 0) + len(part)
                run.values_saved = (run.values_saved or 0) + part_saved
                run.cost_usd = (run.cost_usd or 0.0) + result.cost_usd
                run.cursor_date, run.cursor_post_id = part[-1].date, part[-1].id
                session.commit()

            def on_reject(
                post: Post, reason: str, metric: Metric = metric, run: MetricRun = run
            ) -> None:
                """A post rejected by the API counts as sent and is skipped (its status stays)."""
                log.warning(
                    "metric %s: post %s rejected by the API, skipped: %s",
                    metric.code,
                    post.id,
                    reason,
                )
                run.done = (run.done or 0) + 1
                run.cursor_date, run.cursor_post_id = post.date, post.id
                session.commit()

            try:
                split_on_reject(posts, call, on_result, on_reject)
            except PeakHoursDeferred:
                log.info("metric runs: deferred (peak hours)")
                return processed
            except BudgetExceeded as exc:
                log.warning("metric runs stopped: %s", exc)
                return processed
            except LLMAuthError:
                raise  # the worker stops all LLM steps of the tick
            except LLMError as exc:
                log.error("metric runs stopped by an LLM error: %s", exc)
                return processed
    return processed
