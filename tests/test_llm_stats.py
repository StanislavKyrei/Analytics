from datetime import UTC, date, datetime, timedelta

import pytest

from core.db.models import LlmUsage
from core.db.settings import get_setting, set_setting
from core.llm_gateway.stats import (
    FALLBACK_COST_DIGEST,
    FALLBACK_COST_EXTRACTION,
    avg_cost_per_item,
    cache_share,
    estimate_cost,
    fallback_cost,
    model_stats,
    month_spent,
    spent_by_day,
    spent_by_purpose,
)
from tests.test_llm_registry import new_model, new_provider, route

NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


def add(
    db,
    *,
    purpose="extraction",
    cost=0.01,
    items=None,
    ts=NOW,
    ok=True,
    cached=0,
    fresh=0,
    output=0,
    model_id="default",
):
    """One usage row; by default of the model assigned to everything (the seed model)."""
    if model_id == "default":
        model_id = get_setting(db, "llm_routes")["default"]
    db.add(
        LlmUsage(
            ts=ts,
            purpose=purpose,
            priority="daily",
            model="m",
            model_id=model_id,
            input_tokens=fresh,
            cached_tokens=cached,
            output_tokens=output,
            cost_usd=cost,
            ok=ok,
            items=items,
        )
    )
    db.commit()


def second_model(db):
    """A second enabled model; the seed model stays the default one."""
    return new_model(db, new_provider(db), name="other", label="Other")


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


# --- per-model estimate and statistics ------------------------------------------------------------


def test_estimate_cost_by_assigned_and_explicit_model(db):
    other = second_model(db)
    default_id = get_setting(db, "llm_routes")["default"]
    add(db, cost=0.04, items=8, model_id=default_id)  # 0.005 per post
    add(db, cost=0.16, items=8, model_id=other.id)  # 0.02 per post
    # Without model_id: the model assigned to the purpose (default -> seed model).
    assert estimate_cost(db, "extraction", 100) == pytest.approx(0.5)
    assert estimate_cost(db, "extraction", 100, model_id=other.id) == pytest.approx(2.0)
    assert avg_cost_per_item(db, "extraction") == pytest.approx(0.0125)  # all models
    assert avg_cost_per_item(db, "extraction", other.id) == pytest.approx(0.02)

    set_setting(db, "llm_routes", route(db, extraction=other.id))
    db.commit()
    assert estimate_cost(db, "extraction", 100) == pytest.approx(2.0)
    assert estimate_cost(db, "extraction_trial", 100) == pytest.approx(2.0)


def test_estimate_cost_model_without_history_uses_fallback(db):
    other = second_model(db)
    add(db, cost=0.04, items=8)  # history of the seed model only
    assert estimate_cost(db, "extraction", 100, model_id=other.id) == pytest.approx(
        100 * FALLBACK_COST_EXTRACTION
    )
    set_setting(db, "llm_routes", route(db, extraction=other.id))
    db.commit()
    assert estimate_cost(db, "extraction", 100) == pytest.approx(100 * FALLBACK_COST_EXTRACTION)
    assert avg_cost_per_item(db, "extraction", other.id) is None


def test_cache_share_by_model(db):
    other = second_model(db)
    add(db, cached=300, fresh=100)
    add(db, cached=0, fresh=100, model_id=other.id)
    assert cache_share(db, "extraction") == pytest.approx(300 / 500)
    assert cache_share(db, "extraction", other.id) == pytest.approx(0.0)
    assert cache_share(db, "digest", other.id) is None


def test_model_stats_values(db):
    other = second_model(db)
    default_id = get_setting(db, "llm_routes")["default"]
    add(db, cost=0.02, items=4, fresh=100, cached=300, output=50)
    add(db, cost=0.03, items=6, fresh=200, cached=0, output=150)
    add(db, cost=0.01, ok=False, fresh=10, output=1)  # failed: counts in calls and cost only
    add(db, purpose="digest", cost=0.5, items=1, fresh=1000, output=100)  # not an extraction
    add(db, cost=0.07, items=10, fresh=40, output=10, model_id=other.id)
    add(db, cost=1, model_id=None)  # no model: ignored

    stats = model_stats(db, NOW)
    assert set(stats) == {default_id, other.id}
    main = stats[default_id]
    assert main["calls"] == 4
    assert main["ok_share"] == pytest.approx(3 / 4)
    assert main["cost"] == pytest.approx(0.56)
    assert main["avg_post_cost"] == pytest.approx(0.005)  # (0.02 + 0.03) / (4 + 6)
    assert main["avg_input"] == pytest.approx((400 + 200 + 1000) / 3)
    assert main["avg_output"] == pytest.approx((50 + 150 + 100) / 3)
    assert stats[other.id] == {
        "calls": 1,
        "ok_share": 1.0,
        "cost": pytest.approx(0.07),
        "avg_post_cost": pytest.approx(0.007),
        "avg_input": pytest.approx(40),
        "avg_output": pytest.approx(10),
    }


def test_model_stats_window_and_missing_model(db):
    other = second_model(db)
    default_id = get_setting(db, "llm_routes")["default"]
    add(db, cost=1, ts=NOW - timedelta(days=31), model_id=other.id)  # too old
    add(db, cost=0.1, ts=NOW - timedelta(days=29), items=1)
    stats = model_stats(db, NOW)
    assert list(stats) == [default_id]  # the model without calls in the window is absent
    assert stats[default_id]["calls"] == 1
    assert set(model_stats(db, NOW, days=60)) == {default_id, other.id}


def test_model_stats_without_ok_calls_or_items(db):
    default_id = get_setting(db, "llm_routes")["default"]
    add(db, cost=0.01, ok=False, items=3)
    stats = model_stats(db, NOW)[default_id]
    assert stats["ok_share"] == 0.0
    assert stats["avg_post_cost"] is None
    assert stats["avg_input"] is None
    assert stats["avg_output"] is None


def test_channel_view_fallback_cost_is_the_digest_price(db):
    assert fallback_cost("channel_view") == FALLBACK_COST_DIGEST
    # No history: the estimate of one view uses the digest fallback.
    assert estimate_cost(db, "channel_view", 1) == pytest.approx(FALLBACK_COST_DIGEST)
