from datetime import UTC, date, datetime, timedelta

import pytest

from core.db.models import Channel, Extraction, Forecast, Post, PromptSnapshot
from core.forecasts import (
    MIN_RATED,
    all_forecasts,
    brier,
    channel_ratings,
    check_status,
    count_forecasts,
    due,
    forecast_status,
    local_today,
    set_outcome,
    smoothed,
    unverifiable,
)

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)  # 15 June in Tbilisi
TODAY = date(2026, 6, 15)


def make_channel(db, tg_id, username=None) -> Channel:
    channel = Channel(tg_id=tg_id, username=username or f"fc{tg_id}", status="active")
    db.add(channel)
    db.flush()
    return channel


def make_extraction(db, channel, n, is_current=True) -> tuple[Post, Extraction]:
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=NOW - timedelta(days=30),
        text="текст",
        url=f"https://t.me/{channel.username}/{n}",
        status="done",
    )
    db.add(post)
    db.flush()
    if db.get(PromptSnapshot, "fc-snap") is None:
        db.add(PromptSnapshot(hash="fc-snap", text="p"))
        db.flush()
    extraction = Extraction(
        post_id=post.id,
        snapshot_hash="fc-snap",
        model="m",
        data={"claims": []},
        is_current=is_current,
    )
    db.add(extraction)
    db.flush()
    return post, extraction


def add_forecast(db, post, extraction, local_id, **kw) -> Forecast:
    forecast = Forecast(
        post_id=post.id,
        extraction_id=extraction.id,
        claim_local_id=local_id,
        text=kw.pop("text", f"Прогноз {local_id}"),
        **kw,
    )
    db.add(forecast)
    db.flush()
    return forecast


def rated_channel(db, tg_id, outcomes, is_current=True):
    """Channel with one forecast per (outcome, probability) pair, one post each."""
    channel = make_channel(db, tg_id)
    for i, (outcome, probability) in enumerate(outcomes):
        post, extraction = make_extraction(db, channel, i + 1, is_current=is_current)
        add_forecast(db, post, extraction, "c1", outcome=outcome, probability=probability)
    return channel


# --- pure functions ---


def test_forecast_status():
    assert forecast_status(None, date(2026, 6, 15), TODAY) == "open"
    assert forecast_status(None, date(2026, 12, 1), TODAY) == "open"
    assert forecast_status(None, date(2026, 6, 14), TODAY) == "due"
    assert forecast_status(None, None, TODAY) == "unverifiable"
    for outcome in ("yes", "no", "void"):
        assert forecast_status(outcome, date(2026, 6, 14), TODAY) == "resolved"
        assert forecast_status(outcome, None, TODAY) == "resolved"


def test_local_today_uses_app_time_zone():
    # 21:00 UTC on 14 June is already 15 June in Tbilisi (UTC+4).
    assert local_today(datetime(2026, 6, 14, 21, tzinfo=UTC)) == date(2026, 6, 15)
    assert local_today(datetime(2026, 6, 14, 19, tzinfo=UTC)) == date(2026, 6, 14)


def test_check_status():
    assert check_status(None) is None
    assert check_status("  ") is None
    assert check_status(" Due ") == "due"
    with pytest.raises(ValueError, match="Статус прогноза"):
        check_status("bogus")


def test_brier():
    assert brier([]) is None
    assert brier([(0.9, 1), (0.9, 0)]) == pytest.approx((0.01 + 0.81) / 2)
    assert brier([(0.5, 1.0)]) == pytest.approx(0.25)
    assert brier([(1.0, 1), (0.0, 0)]) == 0.0


def test_smoothed():
    assert smoothed(10, 0.2, 0.3) == pytest.approx((10 * 0.2 + 10 * 0.3) / 20)
    assert smoothed(30, 0.1, 0.3) == pytest.approx((30 * 0.1 + 10 * 0.3) / 40)
    assert smoothed(10, 0.2, 0.3, k=30) == pytest.approx((10 * 0.2 + 30 * 0.3) / 40)
    assert smoothed(10, None, 0.3) is None
    assert smoothed(10, 0.2, None) is None
    # With no data the smoothed value equals the mean of all channels.
    assert smoothed(0, 0.0, 0.3) == pytest.approx(0.3)


# --- set_outcome ---


def test_set_outcome_all_values_and_reset(db):
    channel = make_channel(db, 1)
    post, extraction = make_extraction(db, channel, 1)
    forecast = add_forecast(db, post, extraction, "c1")
    for outcome in ("yes", "no", "void"):
        before = datetime.now(UTC)
        result = set_outcome(db, forecast.id, outcome)
        assert result.id == forecast.id
        assert forecast.outcome == outcome
        assert forecast.resolved_at is not None and forecast.resolved_at >= before
    set_outcome(db, forecast.id, None)
    assert forecast.outcome is None
    assert forecast.resolved_at is None


def test_set_outcome_errors(db):
    channel = make_channel(db, 1)
    post, extraction = make_extraction(db, channel, 1)
    forecast = add_forecast(db, post, extraction, "c1")
    with pytest.raises(LookupError, match="не найден"):
        set_outcome(db, 999999, "yes")
    with pytest.raises(ValueError, match="Исход прогноза"):
        set_outcome(db, forecast.id, "maybe")
    assert forecast.outcome is None


def test_set_outcome_works_for_non_current_extraction(db):
    channel = make_channel(db, 1)
    post, extraction = make_extraction(db, channel, 1, is_current=False)
    forecast = add_forecast(db, post, extraction, "c1")
    set_outcome(db, forecast.id, "no")
    assert forecast.outcome == "no"


# --- lists ---


def seed_statuses(db):
    channel = make_channel(db, 1, "alpha")
    post, extraction = make_extraction(db, channel, 1)
    ids = {
        "open_today": add_forecast(db, post, extraction, "a", deadline=TODAY).id,
        "open_late": add_forecast(db, post, extraction, "b", deadline=date(2026, 12, 1)).id,
        "due_old": add_forecast(db, post, extraction, "c", deadline=date(2026, 5, 1)).id,
        "due_new": add_forecast(db, post, extraction, "d", deadline=date(2026, 6, 14)).id,
        "unver": add_forecast(db, post, extraction, "e").id,
        "resolved": add_forecast(
            db, post, extraction, "f", deadline=date(2026, 6, 1), outcome="yes", resolved_at=NOW
        ).id,
    }
    return channel, ids


def test_all_forecasts_by_status(db):
    _, ids = seed_statuses(db)

    def got(status=None):
        return [r.forecast.id for r in all_forecasts(db, status=status, now=NOW)]

    assert got("due") == [ids["due_old"], ids["due_new"]]
    assert got("open") == [ids["open_today"], ids["open_late"]]
    assert got("unverifiable") == [ids["unver"]]
    assert got("resolved") == [ids["resolved"]]
    assert set(got()) == set(ids.values())
    assert [r.forecast.id for r in due(db, now=NOW)] == [ids["due_old"], ids["due_new"]]
    assert [r.forecast.id for r in unverifiable(db, now=NOW)] == [ids["unver"]]
    with pytest.raises(ValueError):
        all_forecasts(db, status="bogus")


def test_all_forecasts_row_fields(db):
    channel, ids = seed_statuses(db)
    (row,) = due(db, limit=1, now=NOW)
    assert row.forecast.id == ids["due_old"]
    assert row.channel_id == channel.id
    assert row.channel_username == "alpha"
    assert row.post.url == "https://t.me/alpha/1"
    assert row.status == "due"


def test_all_forecasts_due_uses_local_day(db):
    channel = make_channel(db, 1)
    post, extraction = make_extraction(db, channel, 1)
    add_forecast(db, post, extraction, "a", deadline=date(2026, 6, 15))
    # 19:00 UTC on 14 June is 23:00 on 14 June in Tbilisi: the deadline is not passed yet.
    assert due(db, now=datetime(2026, 6, 14, 19, tzinfo=UTC)) == []
    assert len(due(db, now=datetime(2026, 6, 15, 20, tzinfo=UTC))) == 1  # 16 June local


def test_all_forecasts_only_current_extractions(db):
    channel = make_channel(db, 1)
    post, old = make_extraction(db, channel, 1, is_current=False)
    add_forecast(db, post, old, "a", deadline=date(2026, 5, 1))
    post2, current = make_extraction(db, channel, 2)
    keep = add_forecast(db, post2, current, "a", deadline=date(2026, 5, 1))
    assert [r.forecast.id for r in all_forecasts(db, now=NOW)] == [keep.id]
    assert count_forecasts(db, now=NOW) == 1


def test_all_forecasts_channel_filter_and_pagination(db):
    ch1, ch2 = make_channel(db, 1), make_channel(db, 2)
    post1, ex1 = make_extraction(db, ch1, 1)
    post2, ex2 = make_extraction(db, ch2, 1)
    ids = [
        add_forecast(db, post1, ex1, f"c{i}", deadline=date(2026, 5, i + 1)).id for i in range(5)
    ]
    other = add_forecast(db, post2, ex2, "c1", deadline=date(2026, 5, 1)).id

    only1 = all_forecasts(db, channel_id=ch1.id, now=NOW)
    assert [r.forecast.id for r in only1] == ids
    assert [r.forecast.id for r in all_forecasts(db, channel_id=ch2.id, now=NOW)] == [other]
    page = all_forecasts(db, channel_id=ch1.id, limit=2, offset=2, now=NOW)
    assert [r.forecast.id for r in page] == ids[2:4]
    assert count_forecasts(db, channel_id=ch1.id, now=NOW) == 5
    assert count_forecasts(db, status="due", now=NOW) == 6
    assert count_forecasts(db, status="open", now=NOW) == 0


def test_resolved_newest_first(db):
    channel = make_channel(db, 1)
    post, extraction = make_extraction(db, channel, 1)
    first = add_forecast(db, post, extraction, "a", outcome="yes", resolved_at=NOW)
    second = add_forecast(
        db, post, extraction, "b", outcome="no", resolved_at=NOW + timedelta(hours=1)
    )
    rows = all_forecasts(db, status="resolved", now=NOW)
    assert [r.forecast.id for r in rows] == [second.id, first.id]


# --- rating ---


def test_channel_ratings_brier_and_hit_share(db):
    channel = rated_channel(db, 1, [("yes", 0.9), ("no", 0.9), ("yes", 0.5), ("no", 0.1)])
    (rating,) = channel_ratings(db)
    assert rating.channel_id == channel.id
    assert rating.username == channel.username
    assert rating.n == 4
    assert rating.brier == pytest.approx((0.01 + 0.81 + 0.25 + 0.01) / 4)
    assert rating.hit_share == 0.5
    assert rating.shown is False
    assert rating.smoothed is None


def test_channel_ratings_threshold_n(db):
    below = rated_channel(db, 1, [("yes", 0.8)] * (MIN_RATED - 1))
    at = rated_channel(db, 2, [("yes", 0.8)] * MIN_RATED)
    ratings = {r.channel_id: r for r in channel_ratings(db)}
    assert ratings[below.id].n == MIN_RATED - 1
    assert ratings[below.id].shown is False
    assert ratings[below.id].smoothed is None
    assert ratings[at.id].shown is True
    assert ratings[at.id].smoothed is not None


def test_channel_ratings_smoothing_to_mean_of_channels(db):
    # Channel A: 10 forecasts, Brier 0.01; channel B: 20 forecasts, Brier 0.25; C: n = 1.
    a = rated_channel(db, 1, [("yes", 0.9)] * 10)
    b = rated_channel(db, 2, [("yes", 0.5)] * 20)
    c = rated_channel(db, 3, [("no", 1.0)])  # Brier 1.0, counts in the mean (n >= 1)
    mean = (0.01 + 0.25 + 1.0) / 3
    ratings = {r.channel_id: r for r in channel_ratings(db)}
    assert ratings[a.id].smoothed == pytest.approx((10 * 0.01 + 10 * mean) / 20)
    assert ratings[b.id].smoothed == pytest.approx((20 * 0.25 + 10 * mean) / 30)
    assert ratings[c.id].smoothed is None
    assert ratings[c.id].brier == pytest.approx(1.0)


def test_channel_ratings_void_and_open_not_counted(db):
    rated_channel(db, 1, [("yes", 0.8)] * 10)
    channel = make_channel(db, 2)
    for i, outcome in enumerate(["void", "void", None, "yes"]):
        post, extraction = make_extraction(db, channel, i + 1)
        add_forecast(db, post, extraction, "c1", outcome=outcome, probability=0.7)
    ratings = {r.channel_id: r for r in channel_ratings(db)}
    assert ratings[channel.id].n == 1  # only the "yes"
    assert ratings[channel.id].hit_share == 1.0


def test_channel_ratings_void_only_channel_absent(db):
    channel = rated_channel(db, 1, [("void", 0.7), ("void", 0.3), (None, 0.5)])
    assert channel_ratings(db) == []
    assert channel.id is not None


def test_channel_ratings_without_probability(db):
    channel = rated_channel(db, 1, [("yes", None), ("no", None), ("yes", 0.8)])
    (rating,) = channel_ratings(db)
    assert rating.channel_id == channel.id
    assert rating.n == 1  # only the forecast with probability enters Brier
    assert rating.brier == pytest.approx(0.04)
    assert rating.hit_share == pytest.approx(2 / 3)  # yes / (yes + no) over all of them


def test_channel_ratings_no_probabilities_at_all(db):
    rated_channel(db, 1, [("yes", None), ("no", None)])
    (rating,) = channel_ratings(db)
    assert rating.n == 0
    assert rating.brier is None
    assert rating.smoothed is None
    assert rating.hit_share == 0.5
    assert rating.shown is False


def test_channel_ratings_ignore_non_current_extractions(db):
    old = rated_channel(db, 1, [("yes", 0.8)] * 12, is_current=False)
    current = rated_channel(db, 2, [("no", 0.8)] * 10)
    ratings = {r.channel_id: r for r in channel_ratings(db)}
    assert old.id not in ratings
    assert ratings[current.id].n == 10


def test_channel_ratings_replaced_extraction_does_not_double_count(db):
    channel = make_channel(db, 1)
    post, old = make_extraction(db, channel, 1, is_current=False)
    add_forecast(db, post, old, "c1", outcome="no", probability=0.9)
    new = Extraction(
        post_id=post.id, snapshot_hash="fc-snap", model="m", data={"claims": []}, is_current=True
    )
    db.add(new)
    db.flush()
    add_forecast(db, post, new, "c1", outcome="yes", probability=0.9)
    (rating,) = channel_ratings(db)
    assert rating.n == 1
    assert rating.hit_share == 1.0


def test_channel_ratings_order(db):
    worse = rated_channel(db, 1, [("no", 0.9)] * 10)
    better = rated_channel(db, 2, [("yes", 0.9)] * 10)
    small = rated_channel(db, 3, [("yes", 0.9)] * 3)
    assert [r.channel_id for r in channel_ratings(db)] == [better.id, worse.id, small.id]
