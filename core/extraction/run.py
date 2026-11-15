"""Extraction of a batch of posts: LLM call, validation, quotes (`extract_posts`, no database
writes of results) and saving (`save_results`).

Order matters: the LLM gateway commits the session after writing `llm_usage`, so the call is
made before any change of extraction data. The prompt snapshot is therefore saved in
`save_results` together with the results; `ExtractionBatch` carries everything needed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from core.db.models import Channel, Extraction, Forecast, Metric, Post
from core.db.settings import get_setting
from core.extraction.build import build_prefix, build_user, prefix_hash
from core.extraction.quotes import annotate_quotes
from core.extraction.schema import ExtractionSchemaError, ParsedBatch, parse_batch
from core.forecasts import carry_outcomes, probability_for
from core.llm_gateway import LLMBadResponse, LLMResult, call_llm
from core.metrics import store as metric_store
from core.prompts import active_prompt, save_snapshot
from core.topics import load_topics, topic_codes

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 2  # the first call and one retry
POST_NOT_RETURNED = "Модель не вернула результат по посту"


class ExtractionFailed(Exception):
    """The model answered unusably (invalid JSON or schema) twice in a row."""


@dataclass
class ExtractionItem:
    """Result for one post: `data` is the extraction dict with `quote_ok` on every element."""

    post_id: int
    data: dict[str, Any]
    quote_ok_share: float | None
    skip: bool
    cost_usd: float


@dataclass
class ExtractionBatch:
    prompt_id: int | None
    prefix: str
    snapshot_hash: str
    model: str
    cost_usd: float  # total cost of all calls made for the batch (including the retry)
    items: list[ExtractionItem] = field(default_factory=list)
    # metrics that were put into the prompt prefix: only their codes are saved from the answer
    metrics: list[Metric] = field(default_factory=list)
    # post_id -> Russian reason: posts the model did not return a usable result for
    failed: dict[int, str] = field(default_factory=dict)


def metrics_for_posts(session: Session, posts: Sequence[Post]) -> tuple[list[Metric], str]:
    """Active metrics of the batch channel and their prompt block.

    A batch consists of posts of one channel, so the channel of the first post decides. Read from
    the database on every call (no process-level cache): a metric enabled in the admin panel takes
    effect with the next batch.
    """
    channel = session.get(Channel, posts[0].channel_id) if posts else None
    metrics = metric_store.active_metrics_for(session, channel) if channel else []
    return metrics, metric_store.metrics_block(metrics)


def _call_and_parse(
    session: Session,
    posts: Sequence[Post],
    prefix: str,
    priority: str,
    purpose: str,
    llm: Callable[..., LLMResult],
    codes: Sequence[str],
    attempts: int = MAX_ATTEMPTS,
) -> tuple[LLMResult, ParsedBatch, float]:
    """Call the model, at most `attempts` times, while the answer is not JSON of the right shape.

    Returns (last result, parsed batch, total cost). Posts without a usable element are in
    `ParsedBatch.missing`; the caller decides what to do with them.
    """
    user = build_user(posts)
    expected = [post.id for post in posts]
    total_cost = 0.0
    last_error = ""
    for attempt in range(1, attempts + 1):
        try:
            result = llm(
                session,
                purpose=purpose,
                priority=priority,
                system=prefix,
                user=user,
                items=len(posts),
            )
        except LLMBadResponse as exc:
            # the failed call is paid and recorded in llm_usage, but its cost is not returned
            last_error = str(exc)
        else:
            total_cost += result.cost_usd
            try:
                return result, parse_batch(result.data, expected, codes), total_cost
            except ExtractionSchemaError as exc:
                last_error = str(exc)
        log.warning("extraction attempt %s/%s failed: %s", attempt, attempts, last_error)
    raise ExtractionFailed(last_error)


def extract_posts(
    session: Session,
    posts: Sequence[Post],
    priority: str,
    purpose: str,
    prompt: Any = None,
    llm: Callable[..., LLMResult] = call_llm,
    *,
    metrics_block: str | None = None,
) -> ExtractionBatch:
    """Extract a batch of posts (one channel). Nothing is saved; see `save_results`.

    `prompt` is any object with `id` and `text` (default: the active `extraction` prompt).
    `metrics_block=None` (default): the block is built from the active metrics of the channel
    (they become `batch.metrics`). An explicit string (a trial run) is used as is and the batch
    has no metrics, so no metric values are saved from it.
    One retry on invalid JSON or a wrong structure of the answer; a second failure raises
    `ExtractionFailed`. A bad element of the answer is dropped softly (see `parse_batch`); posts
    without a usable element are sent once more in a separate batch, and those still missing
    end up in `ExtractionBatch.failed`. Other gateway errors (budget, peak hours, ...) propagate.
    """
    if prompt is None:
        prompt = active_prompt(session, "extraction")
    batch_metrics: list[Metric] = []
    if metrics_block is None:
        batch_metrics, metrics_block = metrics_for_posts(session, posts)
    topics = load_topics(session)
    prefix = build_prefix(prompt.text, metrics_block, topics, getattr(prompt, "version", 1))
    codes = topic_codes(topics)
    result, parsed, cost = _call_and_parse(session, posts, prefix, priority, purpose, llm, codes)
    parsed_items = list(parsed.items)
    warnings = dict(parsed.warnings)
    failed: dict[int, str] = {}

    if parsed.missing:
        by_id = {post.id: post for post in posts}
        retry_posts = [by_id[post_id] for post_id in parsed.missing]
        log.warning("extraction: %s posts missing in the answer, asking again", len(retry_posts))
        try:
            result, retried, retry_cost = _call_and_parse(
                session, retry_posts, prefix, priority, purpose, llm, codes, attempts=1
            )
        except ExtractionFailed as exc:
            # the retry answered unusably: the other posts of the batch are still good
            log.warning("extraction: retry of missing posts failed: %s", exc)
            retried = ParsedBatch(missing=list(parsed.missing))
            retry_cost = 0.0
        cost += retry_cost
        parsed_items.extend(retried.items)
        warnings.update(retried.warnings)
        failed = {post_id: POST_NOT_RETURNED for post_id in retried.missing}

    order = {post.id: i for i, post in enumerate(posts)}
    parsed_items.sort(key=lambda parsed_item: order[parsed_item.post_id])
    texts = {post.id: post.text or "" for post in posts}
    per_post = cost / len(parsed_items) if parsed_items else 0.0
    items = []
    for parsed_item in parsed_items:
        data = parsed_item.model_dump(mode="json")
        share = annotate_quotes(data, texts[parsed_item.post_id])
        if warnings.get(parsed_item.post_id):
            data["warnings"] = warnings[parsed_item.post_id]
        items.append(
            ExtractionItem(
                post_id=parsed_item.post_id,
                data=data,
                quote_ok_share=share,
                skip=parsed_item.skip,
                cost_usd=per_post,
            )
        )
    return ExtractionBatch(
        prompt_id=getattr(prompt, "id", None),
        prefix=prefix,
        snapshot_hash=prefix_hash(prefix),
        model=result.model,
        cost_usd=cost,
        items=items,
        metrics=batch_metrics,
        failed=failed,
    )


def _parse_deadline(value: Any) -> date | None:
    if isinstance(value, str) and value:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _text_or_none(value: Any) -> str | None:
    """A non-empty string as is, anything else (None, blank, not a string) as None."""
    if isinstance(value, str) and value.strip():
        return value
    return None


def _forecast_rows(
    extraction: Extraction, data: dict[str, Any], scale: list[dict[str, Any]]
) -> list[Forecast]:
    """Forecasts of an extraction: claims `kind = forecast` with a found quote.

    `condition` comes from `claim.forecast.condition`, `hedge` from `claim.hedge`.
    """
    rows = []
    for claim in data.get("claims") or []:
        if claim.get("kind") != "forecast" or not claim.get("quote_ok"):
            continue
        info = claim.get("forecast") or {}
        level = claim.get("confidence")
        rows.append(
            Forecast(
                post_id=extraction.post_id,
                extraction_id=extraction.id,
                claim_local_id=claim["id"],
                text=claim.get("text") or "",
                deadline=_parse_deadline(info.get("deadline")),
                deadline_text=info.get("deadline_text"),
                criterion=info.get("criterion"),
                condition=_text_or_none(info.get("condition")),
                hedge=_text_or_none(claim.get("hedge")),
                confidence_level=level,
                probability=probability_for(level, scale),
            )
        )
    return rows


def save_results(session: Session, batch: ExtractionBatch) -> list[Extraction]:
    """Save the snapshot, extractions, forecasts and post statuses. The caller commits.

    The new extraction becomes `is_current`; the previous current one of the post is kept
    with `is_current = false` (together with its forecasts). Post status: `skipped` if the
    model answered `skip: true`, otherwise `done` (`error` is cleared); posts in `batch.failed`
    become `error` with the reason in `posts.error`.
    """
    save_snapshot(session, batch.prefix, batch.prompt_id)
    scale = get_setting(session, "confidence_scale", []) or []
    saved: list[Extraction] = []
    for item in batch.items:
        post = session.get(Post, item.post_id)
        if post is None:
            raise LookupError(f"post {item.post_id} not found")
        # reset the old current first: a partial unique index allows one current per post
        session.execute(
            update(Extraction)
            .where(Extraction.post_id == item.post_id, Extraction.is_current)
            .values(is_current=False)
        )
        session.flush()
        extraction = Extraction(
            post_id=item.post_id,
            snapshot_hash=batch.snapshot_hash,
            model=batch.model,
            data=item.data,
            quote_ok_share=item.quote_ok_share,
            cost_usd=item.cost_usd,
            is_current=True,
        )
        session.add(extraction)
        session.flush()
        if not item.skip:
            forecasts = _forecast_rows(extraction, item.data, scale)
            session.add_all(forecasts)
            carry_outcomes(session, item.post_id, forecasts)
            if batch.metrics:
                # `data["metrics"]` keeps the raw answer; only valid values of requested codes
                # go to metric_values
                metric_store.save_values(
                    session,
                    post,
                    item.data.get("metrics") or {},
                    extraction.id,
                    metrics=batch.metrics,
                )
        post.status = "skipped" if item.skip else "done"
        post.error = None
        saved.append(extraction)
    for post_id, reason in batch.failed.items():
        post = session.get(Post, post_id)
        if post is None:
            raise LookupError(f"post {post_id} not found")
        post.status = "error"
        post.error = reason
    session.flush()
    return saved
