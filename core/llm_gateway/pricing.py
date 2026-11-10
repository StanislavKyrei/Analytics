"""Pure pricing and budget helpers for the LLM gateway (no database access)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from core.llm_gateway.errors import BudgetExceeded, PeakHoursDeferred

PRIORITIES = ("daily", "backfill")

__all__ = [
    "PRIORITIES",
    "BudgetExceeded",
    "PeakHoursDeferred",
    "call_cost",
    "check_budget",
    "is_peak",
    "month_start",
]


def _to_utc(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def is_peak(now_utc: datetime, peak_hours: Sequence[Sequence[int]]) -> bool:
    """True if the UTC hour of `now_utc` is inside any [start, end) interval.

    The start hour is inclusive, the end hour is exclusive. An interval with
    start > end wraps over midnight (e.g. [22, 2]).
    """
    hour = _to_utc(now_utc).hour
    for start, end in peak_hours:
        if start <= end:
            if start <= hour < end:
                return True
        elif hour >= start or hour < end:
            return True
    return False


def call_cost(
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    prices: dict[str, Any],
    peak: bool,
) -> float:
    """Cost in USD. Prices are USD per 1M tokens.

    `input_tokens` is the input WITHOUT cached tokens; cached tokens are billed
    at `prices["input_cached"]`. In peak hours the total is multiplied by
    `prices["peak_multiplier"]`.
    """
    cost = (
        input_tokens * float(prices["input"])
        + cached_tokens * float(prices["input_cached"])
        + output_tokens * float(prices["output"])
    ) / 1_000_000
    if peak:
        cost *= float(prices.get("peak_multiplier", 1))
    return cost


def check_budget(
    spent: float,
    limit: float,
    reserve: float,
    priority: str,
    peak: bool,
) -> None:
    """Raise if the call is not allowed.

    daily: allowed until the full monthly limit.
    backfill: allowed only while spent < limit - reserve and outside peak hours.
    The budget is checked first: deferring to off-peak would not help when the
    budget is already used up.
    """
    if priority == "daily":
        if spent >= limit:
            raise BudgetExceeded(f"Monthly limit reached: {spent:.4f} of {limit} USD")
        return
    if priority == "backfill":
        if spent >= limit - reserve:
            raise BudgetExceeded(
                f"Backfill limit reached: {spent:.4f} of {limit - reserve} USD (limit - reserve)"
            )
        if peak:
            raise PeakHoursDeferred("Backfill is not allowed during peak hours")
        return
    raise ValueError(f"Unknown priority: {priority!r}")


def month_start(now: datetime) -> datetime:
    """First instant of the calendar month (UTC) containing `now`."""
    utc = _to_utc(now)
    return utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
