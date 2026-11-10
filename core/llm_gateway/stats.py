"""Read-only LLM spending statistics: monthly spend, averages, price estimates."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.config import get_settings
from core.db.models import Extraction, LlmUsage, Prompt, PromptSnapshot
from core.llm_gateway.pricing import month_start

# Fallback price (USD) of one post when there is no usage history yet.
FALLBACK_COST_EXTRACTION = 0.0005
FALLBACK_COST_METRIC_ONLY = 0.0001
FALLBACK_COST_DIGEST = 0.0005  # per input post of a digest

# Trial calls are priced like the real ones: statistics use the base purpose.
BASE_PURPOSE = {
    "extraction_trial": "extraction",
    "metric_trial": "metric_run",
    "digest_trial": "digest",
    "profile_trial": "profile",
    "draft_trial": "draft",
}


def base_purpose(purpose: str) -> str:
    return BASE_PURPOSE.get(purpose, purpose)


def fallback_cost(purpose: str) -> float:
    """Price per post without history: metric_only runs are cheaper than extraction."""
    if base_purpose(purpose) == "metric_run":
        return FALLBACK_COST_METRIC_ONLY
    if base_purpose(purpose) == "digest":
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


def avg_cost_per_item(session: Session, purpose: str) -> float | None:
    """sum(cost_usd) / sum(items) over successful calls of the purpose; None without data."""
    cost, items = session.execute(
        select(func.sum(LlmUsage.cost_usd), func.sum(LlmUsage.items)).where(
            LlmUsage.purpose == base_purpose(purpose),
            LlmUsage.ok.is_(True),
            LlmUsage.items > 0,
        )
    ).one()
    if not items:
        return None
    return float(cost or 0.0) / float(items)


def estimate_cost(session: Session, purpose: str, n_posts: int) -> float:
    """Estimated cost of processing `n_posts`: average post price or the fallback price."""
    avg = avg_cost_per_item(session, purpose)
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


def cache_share(session: Session, purpose: str) -> float | None:
    """Share of cached input tokens (0..1) over calls of the purpose; None without input."""
    cached, fresh = session.execute(
        select(func.sum(LlmUsage.cached_tokens), func.sum(LlmUsage.input_tokens)).where(
            LlmUsage.purpose == base_purpose(purpose), LlmUsage.ok.is_(True)
        )
    ).one()
    total = (cached or 0) + (fresh or 0)
    if not total:
        return None
    return float(cached or 0) / float(total)
