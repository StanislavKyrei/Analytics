"""Recomputing a metric over channel history (`metric_runs`, P2.md section "Метрики").

`create_run` registers a request; `metric_runs_step` (called from the worker tick) works through
`pending`/`running` runs in batches of `METRIC_ONLY_BATCH` posts with the `backfill` priority.
All state lives in the database, so a restarted worker simply continues: the set of posts still to
do is "posts of the run without a value of this metric version".

Posts for a run: posts of the run's channels (empty `channel_ids` = all channels that are not
rejected), `status = 'done'`, with a current extraction, dated not earlier than `since` (`None` =
the whole history), newest first.

Simplification (there is no cursor column): a post for which the model returned no value stays
"without value" and may be sent again on a later tick. Within one step call such posts are not
re-sent. A run is finished (`done`) when no posts without a value are left, or when a batch
brought no new value at all (this is what prevents an endless loop on posts the model skips).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time

from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, Metric, MetricRun, MetricValue, Post
from core.llm_gateway import BudgetExceeded, LLMError, LLMResult, PeakHoursDeferred, call_llm
from core.metrics.only import METRIC_ONLY_BATCH, run_metric_only
from core.metrics.store import save_values

log = logging.getLogger(__name__)

DEFAULT_MAX_BATCHES = 10


def _remaining_posts(metric_id: int, version: int, channel_ids: Sequence[int], since: date | None):
    """Select of posts that still need a value of (metric, version), newest first."""
    stmt = (
        select(Post)
        .join(Channel, Channel.id == Post.channel_id)
        .where(
            Post.status == "done",
            exists().where(Extraction.post_id == Post.id, Extraction.is_current),
            ~exists().where(
                MetricValue.post_id == Post.id,
                MetricValue.metric_id == metric_id,
                MetricValue.metric_version == version,
            ),
        )
    )
    if channel_ids:
        stmt = stmt.where(Post.channel_id.in_(list(channel_ids)))
    else:
        stmt = stmt.where(Channel.status != "rejected")
    if since is not None:
        stmt = stmt.where(Post.date >= datetime.combine(since, time.min, tzinfo=UTC))
    return stmt


def count_pending(
    session: Session, metric: Metric, channel_ids: Sequence[int], since: date | None
) -> int:
    """Posts that still have no value of the current version of `metric` (the future `total`)."""
    stmt = _remaining_posts(metric.id, metric.version, channel_ids, since)
    return session.scalar(select(func.count()).select_from(stmt.subquery())) or 0


def create_run(
    session: Session, metric: Metric, channel_ids: Sequence[int], since: date | None
) -> MetricRun:
    """Create a `pending` run for the current version of an active metric.

    `channel_ids` empty = all channels that are not rejected; `since` None = the whole history.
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


def _next_batch(session: Session, run: MetricRun, tried: set[int]) -> list[Post]:
    stmt = _remaining_posts(run.metric_id, run.metric_version, run.channel_ids or [], run.since)
    if tried:
        stmt = stmt.where(Post.id.not_in(tried))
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
    at the next batch. `BudgetExceeded`, `PeakHoursDeferred` (all work here is backfill) and any
    other `LLMError` end the step; the run stays `running` and continues on a later tick.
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
        tried: set[int] = set()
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
            posts = _next_batch(session, run, tried)
            if not posts:
                run.status = "done"
                session.commit()
                log.info("metric run %s done: no posts without a value", run.id)
                break
            batches += 1
            try:
                # The LLM call goes first: the gateway commits the session after llm_usage.
                result = run_metric_only(session, metric, posts, "backfill", "metric_run", llm=llm)
            except PeakHoursDeferred:
                log.info("metric runs: deferred (peak hours)")
                return processed
            except BudgetExceeded as exc:
                log.warning("metric runs stopped: %s", exc)
                return processed
            except LLMError as exc:
                log.error("metric runs stopped by an LLM error: %s", exc)
                return processed
            tried.update(p.id for p in posts)
            saved = 0
            for post in posts:
                if post.id in result.values:
                    saved += save_values(
                        session, post, {metric.code: result.values[post.id]}, None, metrics=[metric]
                    )
            run.done = min(run.total, run.done + saved)
            run.cost_usd = (run.cost_usd or 0.0) + result.cost_usd
            processed += saved
            if saved == 0:
                run.status = "done"
                log.warning(
                    "metric run %s finished: a batch of %s posts brought no values",
                    run.id,
                    len(posts),
                )
            session.commit()
            if run.status == "done":
                break
    return processed
