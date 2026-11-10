from datetime import UTC, datetime, timedelta, timezone

import pytest

from core.llm_gateway.pricing import (
    BudgetExceeded,
    PeakHoursDeferred,
    call_cost,
    check_budget,
    is_peak,
    month_start,
)

PRICES = {"input": 0.15, "input_cached": 0.003, "output": 0.60, "peak_multiplier": 2}
PEAK = [[1, 4], [6, 10]]


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, 10, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (0, 59, False),
        (1, 0, True),  # start is inclusive
        (3, 59, True),
        (4, 0, False),  # end is exclusive
        (5, 30, False),
        (6, 0, True),
        (9, 59, True),
        (10, 0, False),
        (15, 0, False),
        (23, 59, False),
    ],
)
def test_is_peak_boundaries(hour, minute, expected):
    assert is_peak(at(hour, minute), PEAK) is expected


def test_is_peak_empty_and_wrap():
    assert is_peak(at(2), []) is False
    assert is_peak(at(23), [[22, 2]]) is True
    assert is_peak(at(1), [[22, 2]]) is True
    assert is_peak(at(2), [[22, 2]]) is False


def test_is_peak_converts_timezone_and_naive():
    tbilisi = timezone(timedelta(hours=4))
    # 05:00 in UTC+4 is 01:00 UTC -> peak
    assert is_peak(datetime(2026, 11, 10, 5, 0, tzinfo=tbilisi), PEAK) is True
    # naive datetime is treated as UTC
    assert is_peak(datetime(2026, 11, 10, 7, 0), PEAK) is True


def test_call_cost_with_cache():
    # 1M uncached input + 1M cached + 1M output
    cost = call_cost(1_000_000, 1_000_000, 1_000_000, PRICES, peak=False)
    assert cost == pytest.approx(0.15 + 0.003 + 0.60)
    # cache is much cheaper than uncached input
    cached = call_cost(0, 10_000, 0, PRICES, peak=False)
    uncached = call_cost(10_000, 0, 0, PRICES, peak=False)
    assert cached == pytest.approx(0.00003)
    assert uncached == pytest.approx(0.0015)


def test_call_cost_peak_doubles():
    normal = call_cost(2000, 8000, 500, PRICES, peak=False)
    peak = call_cost(2000, 8000, 500, PRICES, peak=True)
    assert normal == pytest.approx((2000 * 0.15 + 8000 * 0.003 + 500 * 0.60) / 1e6)
    assert peak == pytest.approx(normal * 2)


def test_call_cost_zero_and_missing_multiplier():
    assert call_cost(0, 0, 0, PRICES, peak=True) == 0
    prices = {"input": 0.15, "input_cached": 0.003, "output": 0.60}
    assert call_cost(1_000_000, 0, 0, prices, peak=True) == pytest.approx(0.15)


def test_daily_allowed_until_full_limit():
    check_budget(0, 20, 8, "daily", peak=False)
    check_budget(19.99, 20, 8, "daily", peak=False)
    # daily is not deferred in peak hours and ignores the reserve
    check_budget(15, 20, 8, "daily", peak=True)


def test_daily_stops_at_limit():
    with pytest.raises(BudgetExceeded):
        check_budget(20, 20, 8, "daily", peak=False)
    with pytest.raises(BudgetExceeded):
        check_budget(25, 20, 8, "daily", peak=True)


def test_backfill_allowed_off_peak_below_reserve_line():
    check_budget(0, 20, 8, "backfill", peak=False)
    check_budget(11.99, 20, 8, "backfill", peak=False)


def test_backfill_denied_in_peak():
    with pytest.raises(PeakHoursDeferred):
        check_budget(1, 20, 8, "backfill", peak=True)


def test_backfill_denied_beyond_reserve():
    with pytest.raises(BudgetExceeded):
        check_budget(12, 20, 8, "backfill", peak=False)
    with pytest.raises(BudgetExceeded):
        check_budget(19, 20, 8, "backfill", peak=False)
    # budget wins over peak deferral: waiting for off-peak would not help
    with pytest.raises(BudgetExceeded):
        check_budget(12, 20, 8, "backfill", peak=True)


def test_unknown_priority():
    with pytest.raises(ValueError):
        check_budget(0, 20, 8, "urgent", peak=False)


def test_month_start():
    assert month_start(datetime(2026, 11, 10, 15, 30, 5, tzinfo=UTC)) == datetime(
        2026, 11, 1, tzinfo=UTC
    )
    assert month_start(datetime(2026, 12, 31, 23, 59, tzinfo=UTC)) == datetime(
        2026, 12, 1, tzinfo=UTC
    )
    # 2026-12-01 02:00 in UTC+4 is still 2026-11-30 UTC
    tbilisi = timezone(timedelta(hours=4))
    assert month_start(datetime(2026, 12, 1, 2, 0, tzinfo=tbilisi)) == datetime(
        2026, 11, 1, tzinfo=UTC
    )
    # naive is treated as UTC
    assert month_start(datetime(2026, 1, 1, 0, 0)) == datetime(2026, 1, 1, tzinfo=UTC)
