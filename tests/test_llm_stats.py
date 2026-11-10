from datetime import UTC, date, datetime

import pytest

from core.db.models import LlmUsage
from core.llm_gateway.stats import (
    avg_cost_per_item,
    cache_share,
    estimate_cost,
    month_spent,
    spent_by_day,
    spent_by_purpose,
)

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


def add(db, *, purpose="extraction", cost=0.01, items=None, ts=NOW, ok=True, cached=0, fresh=0):
    db.add(
        LlmUsage(
            ts=ts,
            purpose=purpose,
            priority="daily",
            model="m",
            input_tokens=fresh,
            cached_tokens=cached,
            output_tokens=0,
            cost_usd=cost,
            ok=ok,
            items=items,
        )
    )
    db.commit()


def test_month_spent_counts_only_current_month(db):
    assert month_spent(db, NOW) == 0.0
    add(db, cost=1.5, ts=datetime(2026, 11, 1, 0, 0, tzinfo=UTC))
    add(db, cost=0.5, ts=datetime(2026, 11, 30, 23, 0, tzinfo=UTC))
    add(db, cost=100, ts=datetime(2026, 10, 31, 23, 59, tzinfo=UTC))  # previous month
    assert month_spent(db, NOW) == pytest.approx(2.0)
    assert month_spent(db, datetime(2026, 10, 5, tzinfo=UTC)) == pytest.approx(100)


def test_spent_by_purpose_sorted_desc(db):
    add(db, purpose="digest", cost=0.3)
    add(db, purpose="extraction", cost=0.2)
    add(db, purpose="extraction", cost=0.4)
    add(db, purpose="extraction", cost=9, ts=datetime(2026, 10, 1, tzinfo=UTC))
    result = spent_by_purpose(db, NOW)
    assert list(result) == ["extraction", "digest"]
    assert result["extraction"] == pytest.approx(0.6)
    assert result["digest"] == pytest.approx(0.3)


def test_spent_by_day_uses_app_time_zone(db):
    add(db, cost=0.1, ts=datetime(2026, 11, 2, 10, 0, tzinfo=UTC))
    add(db, cost=0.2, ts=datetime(2026, 11, 2, 11, 0, tzinfo=UTC))
    # 21:30 UTC is already the next day in Asia/Tbilisi (UTC+4).
    add(db, cost=0.4, ts=datetime(2026, 11, 3, 21, 30, tzinfo=UTC))
    result = spent_by_day(db, NOW)
    assert [d for d, _ in result] == [date(2026, 11, 2), date(2026, 11, 4)]
    assert result[0][1] == pytest.approx(0.3)
    assert result[1][1] == pytest.approx(0.4)


def test_avg_cost_per_item(db):
    assert avg_cost_per_item(db, "extraction") is None
    add(db, cost=0.02, items=4)
    add(db, cost=0.03, items=6)
    add(db, cost=0.0, items=8, ok=False)  # failed calls do not dilute the average
    add(db, cost=5, items=None)  # no item count: ignored
    add(db, purpose="digest", cost=7, items=1)
    assert avg_cost_per_item(db, "extraction") == pytest.approx(0.005)
    assert avg_cost_per_item(db, "digest") == pytest.approx(7)


def test_avg_cost_trial_purposes_use_base_purpose(db):
    add(db, purpose="extraction", cost=0.01, items=10)
    add(db, purpose="metric_run", cost=0.002, items=20)
    assert avg_cost_per_item(db, "extraction_trial") == pytest.approx(0.001)
    assert avg_cost_per_item(db, "metric_trial") == pytest.approx(0.0001)


def test_estimate_cost_fallback_and_history(db):
    assert estimate_cost(db, "extraction", 100) == pytest.approx(0.05)
    assert estimate_cost(db, "extraction_trial", 10) == pytest.approx(0.005)
    assert estimate_cost(db, "metric_run", 100) == pytest.approx(0.01)
    assert estimate_cost(db, "metric_trial", 10) == pytest.approx(0.001)
    assert estimate_cost(db, "digest", 2) == pytest.approx(0.001)  # default fallback
    assert estimate_cost(db, "extraction", 0) == 0.0

    add(db, cost=0.04, items=8)  # 0.005 per post
    assert estimate_cost(db, "extraction", 100) == pytest.approx(0.5)
    assert estimate_cost(db, "metric_run", 100) == pytest.approx(0.01)  # no own history


def test_cache_share(db):
    assert cache_share(db, "extraction") is None
    add(db, cached=300, fresh=100)
    add(db, cached=100, fresh=500)
    add(db, cached=999, fresh=0, ok=False)  # failed calls are ignored
    assert cache_share(db, "extraction") == pytest.approx(400 / 1000)
    assert cache_share(db, "digest") is None


def test_estimate_cost_digest_profile_draft_trials_use_base_purpose(db):
    assert estimate_cost(db, "digest_trial", 2) == pytest.approx(0.001)  # digest fallback
    assert estimate_cost(db, "profile_trial", 10) == pytest.approx(0.005)
    assert estimate_cost(db, "draft_trial", 10) == pytest.approx(0.005)

    add(db, purpose="digest", cost=0.4, items=100)  # 0.004 per post
    add(db, purpose="profile", cost=0.3, items=10)
    add(db, purpose="draft", cost=0.2, items=1)
    add(db, purpose="digest_trial", cost=99, items=1)  # trial rows are not statistics
    assert estimate_cost(db, "digest_trial", 50) == pytest.approx(0.2)
    assert estimate_cost(db, "profile_trial", 10) == pytest.approx(0.3)
    assert estimate_cost(db, "draft_trial", 1) == pytest.approx(0.2)
    assert estimate_cost(db, "digest", 50) == pytest.approx(0.2)
