"""Read-only LLM spending statistics: monthly spend, averages, price estimates."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.config import get_settings
from core.db.models import Extraction, LlmUsage, Prompt, PromptSnapshot
from core.llm_gateway.pricing import month_start
from core.llm_gateway.purposes import base_purpose
from core.llm_gateway.registry import routed_model_id

# Fallback price (USD) of one post when there is no usage history yet.
FALLBACK_COST_EXTRACTION = 0.0005
FALLBACK_COST_METRIC_ONLY = 0.0001
FALLBACK_COST_DIGEST = 0.0005  # per input post of a digest


def fallback_cost(purpose: str) -> float:
    """Price per item without history: metric_only runs are cheaper than extraction;
    a channel view is priced as a digest."""
    if base_purpose(purpose) == "metric_run":
        return FALLBACK_COST_METRIC_ONLY
    if base_purpose(purpose) in ("digest", "channel_view"):
        return FALLBACK_COST_DIGEST
    return FALLBACK_COST_EXTRACTION


def _in_month(now: datetime):
    """SQL condition: the call happened in the calendar month (UTC) containing `now`."""
    start = month_start(now)
    end = (start + timedelta(days=32)).replace(day=1)
    return (LlmUsage.ts >= start) & (LlmUsage.ts < end)


def month_spent(session: Session, now: datetime | None = None) -> float:
    """Spent in USD in the calendar month (UTC) containing `now`."""
    now = now or datetime.now(UTC)
    total = session.execute(
        select(func.coalesce(func.sum(LlmUsage.cost_usd), 0.0)).where(_in_month(now))
    ).scalar_one()
    return float(total)


def spent_by_purpose(session: Session, now: datetime | None = None) -> dict[str, float]:
    """This month's spend per purpose, the biggest first."""
    now = now or datetime.now(UTC)
    total = func.sum(LlmUsage.cost_usd)
    rows = session.execute(
        select(LlmUsage.purpose, total)
        .where(_in_month(now))
        .group_by(LlmUsage.purpose)
        .order_by(total.desc(), LlmUsage.purpose)
    ).all()
    return {purpose: float(cost or 0.0) for purpose, cost in rows}


def spent_by_day(session: Session, now: datetime | None = None) -> list[tuple[date, float]]:
    """This month's spend per calendar day in the app time zone (only days with calls)."""
    now = now or datetime.now(UTC)
    tz = get_settings().app_tz
    day = func.date(func.timezone(tz, LlmUsage.ts))
    rows = session.execute(
        select(day, func.sum(LlmUsage.cost_usd)).where(_in_month(now)).group_by(day).order_by(day)
    ).all()
    return [(d, float(cost or 0.0)) for d, cost in rows]


def avg_cost_per_item(session: Session, purpose: str, model_id: int | None = None) -> float | None:
    """sum(cost_usd) / sum(items) over successful calls of the purpose; None without data.

    With `model_id` only the calls of that model count.
    """
    query = select(func.sum(LlmUsage.cost_usd), func.sum(LlmUsage.items)).where(
        LlmUsage.purpose == base_purpose(purpose),
        LlmUsage.ok.is_(True),
        LlmUsage.items > 0,
    )
    if model_id is not None:
        query = query.where(LlmUsage.model_id == model_id)
    cost, items = session.execute(query).one()
    if not items:
        return None
    return float(cost or 0.0) / float(items)


def estimate_cost(
    session: Session, purpose: str, n_posts: int, model_id: int | None = None
) -> float:
    """Estimated cost of processing `n_posts`: average post price or the fallback price.

    The price comes from the history of `model_id`; without it, of the model assigned to the
    purpose. A model without history gets the fallback price (another model's history is not used).
    """
    if model_id is None:
        model_id = routed_model_id(session, purpose)
    avg = avg_cost_per_item(session, purpose, model_id) if model_id is not None else None
    if avg is None:
        avg = fallback_cost(purpose)
    return max(n_posts, 0) * avg


def version_stats(session: Session) -> list[dict]:
    """Quality of every extraction prompt version, the newest version first.

    Counts all extractions built from the version (current and replaced ones, via
    `prompt_snapshots.prompt_id`): `extractions`, `quote_ok_share_avg` (mean over extractions
    that have the share, None if none) and `wrong` (review = 'wrong'). Versions without
    extractions are included with zeros.
    """
    rows = session.execute(
        select(
            Prompt.id,
            Prompt.version,
            Prompt.is_active,
            Prompt.note,
            Prompt.created_at,
            func.count(Extraction.id),
            func.avg(Extraction.quote_ok_share),
            func.count(Extraction.id).filter(Extraction.review == "wrong"),
        )
        .select_from(Prompt)
        .outerjoin(PromptSnapshot, PromptSnapshot.prompt_id == Prompt.id)
        .outerjoin(Extraction, Extraction.snapshot_hash == PromptSnapshot.hash)
        .where(Prompt.kind == "extraction")
        .group_by(Prompt.id)
        .order_by(Prompt.version.desc())
    ).all()
    return [
        {
            "prompt_id": prompt_id,
            "version": version,
            "is_active": is_active,
            "note": note,
            "created_at": created_at,
            "extractions": total,
            "quote_ok_share_avg": None if avg is None else float(avg),
            "wrong": wrong,
        }
        for prompt_id, version, is_active, note, created_at, total, avg, wrong in rows
    ]


def cache_share(session: Session, purpose: str, model_id: int | None = None) -> float | None:
    """Share of cached input tokens (0..1) over calls of the purpose; None without input.

    With `model_id` only the calls of that model count.
    """
    query = select(func.sum(LlmUsage.cached_tokens), func.sum(LlmUsage.input_tokens)).where(
        LlmUsage.purpose == base_purpose(purpose), LlmUsage.ok.is_(True)
    )
    if model_id is not None:
        query = query.where(LlmUsage.model_id == model_id)
    cached, fresh = session.execute(query).one()
    total = (cached or 0) + (fresh or 0)
    if not total:
        return None
    return float(cached or 0) / float(total)


def model_stats(session: Session, now: datetime | None = None, days: int = 30) -> dict[int, dict]:
    """Usage of every model over the last `days` days, by `llm_usage.model_id`.

    Keys of a model: `calls`, `ok_share` (0..1), `cost` (USD, all calls), `avg_post_cost`
    (extraction only: cost / items over ok calls with items, else None), `avg_input`
    (`input_tokens + cached_tokens`) and `avg_output` per ok call (None without ok calls).
    Models without calls in the window and rows without `model_id` are absent.
    """
    now = now or datetime.now(UTC)
    ok = LlmUsage.ok.is_(True)
    extraction_ok = (LlmUsage.purpose == "extraction") & ok & (LlmUsage.items > 0)
    rows = session.execute(
        select(
            LlmUsage.model_id,
            func.count(),
            func.count().filter(ok),
            func.sum(LlmUsage.cost_usd),
            func.sum(LlmUsage.cost_usd).filter(extraction_ok),
            func.sum(LlmUsage.items).filter(extraction_ok),
            func.avg(LlmUsage.input_tokens + LlmUsage.cached_tokens).filter(ok),
            func.avg(LlmUsage.output_tokens).filter(ok),
        )
        .where(LlmUsage.model_id.is_not(None), LlmUsage.ts >= now - timedelta(days=days))
        .group_by(LlmUsage.model_id)
    ).all()
    return {
        model_id: {
            "calls": calls,
            "ok_share": ok_calls / calls,
            "cost": float(cost or 0.0),
            "avg_post_cost": float(post_cost or 0.0) / float(items) if items else None,
            "avg_input": None if avg_in is None else float(avg_in),
            "avg_output": None if avg_out is None else float(avg_out),
        }
        for model_id, calls, ok_calls, cost, post_cost, items, avg_in, avg_out in rows
    }
