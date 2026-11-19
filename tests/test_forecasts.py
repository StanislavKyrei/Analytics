from datetime import UTC, date, datetime, timedelta

import pytest

from core.db.models import Channel, Extraction, Forecast, Post, PromptSnapshot
from core.forecasts import (
    CALIBRATION_MIN,
    MIN_RATED,
    all_forecasts,
    brier,
    calibration,
    carry_outcomes,
    channel_ratings,
    check_status,
    count_forecasts,
    due,
    forecast_status,
    local_today,
    recompute_probabilities,
    same_forecast,
    set_outcome,
    smoothed,
    unverifiable,
)
from core.questions.store import create_question, set_question_outcome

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


def test_recompute_probabilities(db):
    channel = make_channel(db, 900)
    post, current = make_extraction(db, channel, 1)
    _, old = make_extraction(db, channel, 2, is_current=False)
    a = add_forecast(db, post, current, "c1", confidence_level=3, probability=0.5)
    b = add_forecast(db, post, current, "c2", confidence_level=6, probability=0.9)
    c = add_forecast(db, post, current, "c3", confidence_level=9, probability=0.4)
    d = add_forecast(db, post, current, "c4", confidence_level=None, probability=0.4)
    e = add_forecast(db, post, old, "c1", confidence_level=3, probability=0.5, outcome="yes")
    scale = [
        {"level": 3, "hedges": [], "probability": 0.55},
        {"level": 6, "hedges": [], "probability": 0.5},
    ]
    assert recompute_probabilities(db, scale) == 5
    for row in (a, b, c, d, e):
        db.refresh(row)
    assert (a.probability, b.probability) == (0.55, 0.5)
    assert c.probability is None and d.probability is None  # level outside the scale / empty
    assert e.probability == 0.55  # a forecast of a replaced extraction with an outcome
    assert recompute_probabilities(db, scale) == 0  # repeat changes nothing
    assert recompute_probabilities(db, []) == 3
    db.refresh(a)
    assert a.probability is None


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


def test_all_forecasts_outcome_of_non_current_extraction_is_visible(db):
    channel = make_channel(db, 1)
    post, old = make_extraction(db, channel, 1, is_current=False)
    resolved = add_forecast(db, post, old, "a", outcome="yes", resolved_at=RESOLVED)
    add_forecast(db, post, old, "b", deadline=date(2026, 5, 1))  # no outcome: not visible
    post2, current = make_extraction(db, channel, 2)
    keep = add_forecast(db, post2, current, "a", deadline=date(2026, 5, 1))

    rows = {r.forecast.id: r for r in all_forecasts(db, status=None, now=NOW)}
    assert set(rows) == {resolved.id, keep.id}
    assert rows[resolved.id].from_previous is True
    assert rows[resolved.id].status == "resolved"
    assert rows[keep.id].from_previous is False
    assert count_forecasts(db, now=NOW) == 2

    (row,) = all_forecasts(db, status="resolved", now=NOW)
    assert row.forecast.id == resolved.id and row.from_previous is True
    assert [r.forecast.id for r in due(db, now=NOW)] == [keep.id]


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
    assert rating.hit_share == pytest.approx(2 / 3)  # 0.9/yes, 0.1/no hit; 0.9/no miss; 0.5 skipped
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
    # B_mean is over all 31 pairs, not over the three channel Briers.
    a = rated_channel(db, 1, [("yes", 0.9)] * 10)
    b = rated_channel(db, 2, [("yes", 0.5)] * 20)
    c = rated_channel(db, 3, [("no", 1.0)])  # Brier 1.0, counts in the mean (n >= 1)
    mean = (10 * 0.01 + 20 * 0.25 + 1.0) / 31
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
    assert rating.hit_share == pytest.approx(
        2 / 3
    )  # NULL probability counts as > 0.5: yes hit, no miss


def test_channel_ratings_no_probabilities_at_all(db):
    rated_channel(db, 1, [("yes", None), ("no", None)])
    (rating,) = channel_ratings(db)
    assert rating.n == 0
    assert rating.brier is None
    assert rating.smoothed is None
    assert rating.hit_share == 0.5
    assert rating.shown is False


def test_hit_share_unlikely_forecast_that_did_not_happen_is_correct(db):
    rated_channel(db, 1, [("no", 0.2)])
    (rating,) = channel_ratings(db)
    assert rating.hit_share == 1.0


def test_hit_share_unlikely_forecast_that_happened_is_a_miss(db):
    rated_channel(db, 1, [("yes", 0.2), ("yes", 0.8)])
    (rating,) = channel_ratings(db)
    assert rating.hit_share == 0.5


def test_hit_share_half_probability_not_counted(db):
    rated_channel(db, 1, [("yes", 0.5), ("no", 0.5), ("yes", 0.9)])
    (rating,) = channel_ratings(db)
    assert rating.hit_share == 1.0  # only the 0.9 forecast is counted
    assert rating.n == 3  # but all three still enter Brier


def test_hit_share_none_when_only_half_probabilities(db):
    rated_channel(db, 1, [("yes", 0.5), ("no", 0.5)])
    (rating,) = channel_ratings(db)
    assert rating.hit_share is None
    assert rating.n == 2


def test_hit_share_null_probability_yes_is_correct_no_is_a_miss(db):
    rated_channel(db, 1, [("yes", None)])
    rated_channel(db, 2, [("no", None)])
    ratings = {r.channel_id: r.hit_share for r in channel_ratings(db)}
    assert sorted(ratings.values()) == [0.0, 1.0]


def test_b_mean_weights_channels_by_forecasts(db):
    # 1 forecast with Brier 1.0 against 100 with Brier 0.0: mean over pairs is 1/101.
    small = rated_channel(db, 1, [("no", 1.0)])
    big = rated_channel(db, 2, [("yes", 1.0)] * 100)
    ratings = {r.channel_id: r for r in channel_ratings(db)}
    mean = 1 / 101
    assert ratings[big.id].smoothed == pytest.approx((100 * 0.0 + 10 * mean) / 110)
    assert ratings[small.id].smoothed is None  # n < MIN_RATED


def test_channel_ratings_count_outcomes_of_non_current_extractions(db):
    old = rated_channel(db, 1, [("yes", 0.8)] * 12, is_current=False)
    current = rated_channel(db, 2, [("no", 0.8)] * 10)
    ratings = {r.channel_id: r for r in channel_ratings(db)}
    assert ratings[old.id].n == 12
    assert ratings[current.id].n == 10


def test_channel_ratings_ignore_non_current_without_outcome(db):
    channel = make_channel(db, 1)
    post, old = make_extraction(db, channel, 1, is_current=False)
    add_forecast(db, post, old, "c1", probability=0.9)
    assert channel_ratings(db) == []


def test_channel_ratings_replaced_extraction_one_pair_after_carry(db):
    channel = make_channel(db, 1)
    post, old = make_extraction(db, channel, 1)
    old_forecast = add_forecast(
        db, post, old, "c1", text="Нефть подорожает", outcome="yes", probability=0.9
    )
    new = second_extraction(db, post, old)
    new_forecast = add_forecast(db, post, new, "c1", text="Нефть подорожает", probability=0.9)
    carry_outcomes(db, post.id, [new_forecast])
    assert old_forecast.outcome is None
    (rating,) = channel_ratings(db)
    assert rating.n == 1
    assert rating.hit_share == 1.0


def test_channel_ratings_order(db):
    worse = rated_channel(db, 1, [("no", 0.9)] * 10)
    better = rated_channel(db, 2, [("yes", 0.9)] * 10)
    small = rated_channel(db, 3, [("yes", 0.9)] * 3)
    assert [r.channel_id for r in channel_ratings(db)] == [better.id, worse.id, small.id]


# --- carrying outcomes to a new extraction ---

RESOLVED = datetime(2026, 5, 1, 8, tzinfo=UTC)


def second_extraction(db, post, old_extraction) -> Extraction:
    """A newer current extraction of the same post (the old one becomes not current)."""
    old_extraction.is_current = False
    db.flush()
    extraction = Extraction(
        post_id=post.id, snapshot_hash="fc-snap", model="m", data={"claims": []}, is_current=True
    )
    db.add(extraction)
    db.flush()
    return extraction


def test_same_forecast():
    assert same_forecast("Нефть подорожает до 100 долларов", "«нефть» подорожает до 100  долларов")
    assert same_forecast("Ёлка вырастет", "елка вырастет")
    assert not same_forecast("Нефть подорожает до 100 долларов", "Золото упадёт ниже 2000")
    # whole texts are compared: a fragment of the other text is not the same forecast
    assert not same_forecast("нефть подорожает", "Аналитик считает, что нефть подорожает до 100")
    assert not same_forecast("", "нефть")


def test_carry_outcome_moves_to_same_text(db):
    post, old_extraction = make_extraction(db, make_channel(db, 8001), 1)
    old = add_forecast(
        db, post, old_extraction, "c1", text="Нефть подорожает до 100 долларов",
        outcome="yes", resolved_at=RESOLVED,
    )  # fmt: skip
    new_extraction = second_extraction(db, post, old_extraction)
    new = add_forecast(db, post, new_extraction, "c1", text="«нефть» ПОДОРОЖАЕТ до 100 долларов")

    assert carry_outcomes(db, post.id, [new]) == 1

    assert new.outcome == "yes" and new.resolved_at == RESOLVED
    assert old.outcome is None and old.resolved_at is None


def test_carry_outcome_keeps_old_when_text_differs(db):
    post, old_extraction = make_extraction(db, make_channel(db, 8002), 1)
    old = add_forecast(
        db, post, old_extraction, "c1", text="Нефть подорожает до 100 долларов",
        outcome="no", resolved_at=RESOLVED,
    )  # fmt: skip
    new_extraction = second_extraction(db, post, old_extraction)
    new = add_forecast(db, post, new_extraction, "c1", text="Золото упадёт ниже 2000 долларов")

    assert carry_outcomes(db, post.id, [new]) == 0

    assert new.outcome is None and new.resolved_at is None
    assert old.outcome == "no" and old.resolved_at == RESOLVED


def test_carry_outcomes_matches_one_to_one(db):
    post, old_extraction = make_extraction(db, make_channel(db, 8003), 1)
    oil = add_forecast(
        db, post, old_extraction, "c1", text="Нефть подорожает до 100 долларов к весне",
        outcome="yes", resolved_at=RESOLVED,
    )  # fmt: skip
    gold = add_forecast(
        db, post, old_extraction, "c2", text="Золото упадёт ниже 2000 долларов к лету",
        outcome="no", resolved_at=RESOLVED + timedelta(days=1),
    )  # fmt: skip
    new_extraction = second_extraction(db, post, old_extraction)
    # new ones come in the opposite order
    new_gold = add_forecast(
        db, post, new_extraction, "c1", text="Золото упадёт ниже 2000 долларов к лету"
    )
    new_oil = add_forecast(
        db, post, new_extraction, "c2", text="Нефть подорожает до 100 долларов к весне"
    )

    assert carry_outcomes(db, post.id, [new_gold, new_oil]) == 2

    assert (new_oil.outcome, new_oil.resolved_at) == ("yes", RESOLVED)
    assert (new_gold.outcome, new_gold.resolved_at) == ("no", RESOLVED + timedelta(days=1))
    assert oil.outcome is None and gold.outcome is None


def test_carry_outcomes_two_old_one_similar_new_takes_best_only(db):
    post, old_extraction = make_extraction(db, make_channel(db, 8004), 1)
    exact = add_forecast(
        db, post, old_extraction, "c1", text="Нефть подорожает до 100 долларов",
        outcome="yes", resolved_at=RESOLVED,
    )  # fmt: skip
    close = add_forecast(
        db, post, old_extraction, "c2", text="Нефть подорожает до 100 долларов!",
        outcome="no", resolved_at=RESOLVED,
    )  # fmt: skip
    new_extraction = second_extraction(db, post, old_extraction)
    new = add_forecast(db, post, new_extraction, "c1", text="Нефть подорожает до 100 долларов")

    assert carry_outcomes(db, post.id, [new]) == 1

    assert new.outcome == "yes"
    assert exact.outcome is None
    assert close.outcome == "no"  # no second new forecast: stays with the old one


def test_carry_outcomes_ignores_other_posts_and_unresolved(db):
    channel = make_channel(db, 8005)
    post, old_extraction = make_extraction(db, channel, 1)
    other_post, other_extraction = make_extraction(db, channel, 2)
    unresolved = add_forecast(db, post, old_extraction, "c1", text="Нефть подорожает до 100")
    foreign = add_forecast(
        db, other_post, other_extraction, "c1", text="Нефть подорожает до 100", outcome="yes"
    )
    new_extraction = second_extraction(db, post, old_extraction)
    new = add_forecast(db, post, new_extraction, "c1", text="Нефть подорожает до 100")

    assert carry_outcomes(db, post.id, [new]) == 0

    assert new.outcome is None and unresolved.outcome is None and foreign.outcome == "yes"


def test_carry_outcomes_repeated_call_does_not_move_again(db):
    post, old_extraction = make_extraction(db, make_channel(db, 8006), 1)
    old = add_forecast(
        db, post, old_extraction, "c1", text="Нефть подорожает до 100",
        outcome="yes", resolved_at=RESOLVED,
    )  # fmt: skip
    new_extraction = second_extraction(db, post, old_extraction)
    new = add_forecast(db, post, new_extraction, "c1", text="Нефть подорожает до 100")

    assert carry_outcomes(db, post.id, [new]) == 1
    assert carry_outcomes(db, post.id, [new]) == 0  # the new one already has an outcome

    assert (new.outcome, new.resolved_at) == ("yes", RESOLVED) and old.outcome is None


def test_carry_outcomes_moves_question_and_polarity_with_outcome(db):
    post, old_extraction = make_extraction(db, make_channel(db, 8007), 1)
    question = create_question(db, "Подорожает ли нефть до 100")
    old = add_forecast(
        db, post, old_extraction, "c1", text="Нефть подорожает до 100",
        outcome="no", resolved_at=RESOLVED, question_id=question.id, polarity="opposite",
    )  # fmt: skip
    new_extraction = second_extraction(db, post, old_extraction)
    new = add_forecast(db, post, new_extraction, "c1", text="Нефть подорожает до 100")

    assert carry_outcomes(db, post.id, [new]) == 1

    assert (new.outcome, new.resolved_at) == ("no", RESOLVED)
    assert (new.question_id, new.polarity) == (question.id, "opposite")
    assert (old.outcome, old.resolved_at, old.question_id, old.polarity) == (None,) * 4


def test_carry_outcomes_moves_question_without_outcome(db):
    post, old_extraction = make_extraction(db, make_channel(db, 8008), 1)
    question = create_question(db, "Подорожает ли нефть до 100")
    old = add_forecast(
        db, post, old_extraction, "c1", text="Нефть подорожает до 100",
        question_id=question.id, polarity="same",
    )  # fmt: skip
    new_extraction = second_extraction(db, post, old_extraction)
    new = add_forecast(db, post, new_extraction, "c1", text="Нефть подорожает до 100")

    assert carry_outcomes(db, post.id, [new]) == 1

    assert (new.question_id, new.polarity, new.outcome) == (question.id, "same", None)
    assert (old.question_id, old.polarity) == (None, None)


def test_carry_outcomes_keeps_question_on_old_when_text_differs(db):
    post, old_extraction = make_extraction(db, make_channel(db, 8009), 1)
    question = create_question(db, "Подорожает ли нефть до 100")
    old = add_forecast(
        db, post, old_extraction, "c1", text="Нефть подорожает до 100",
        question_id=question.id, polarity="same",
    )  # fmt: skip
    new_extraction = second_extraction(db, post, old_extraction)
    new = add_forecast(db, post, new_extraction, "c1", text="Золото упадёт ниже 2000 долларов")

    assert carry_outcomes(db, post.id, [new]) == 0

    assert new.question_id is None and new.polarity is None
    assert (old.question_id, old.polarity) == (question.id, "same")


# --- rating by questions ---


def question_forecast(db, post, extraction, local_id, question, polarity="same", **kw):
    return add_forecast(
        db, post, extraction, local_id, question_id=question.id, polarity=polarity, **kw
    )


def test_channel_ratings_three_forecasts_one_question_is_one_entry(db):
    channel = make_channel(db, 1)
    question = create_question(db, "Нефть выше 100?")
    for i, p in enumerate((0.9, 0.7, 0.5)):
        post, extraction = make_extraction(db, channel, i + 1)
        question_forecast(db, post, extraction, "c1", question, outcome="yes", probability=p)
    (rating,) = channel_ratings(db)
    assert rating.n == 1
    assert rating.brier == pytest.approx((0.01 + 0.09 + 0.25) / 3)
    assert rating.hit_share == 1.0  # mean probability 0.7 and the question came true


def test_channel_ratings_question_entry_weighs_as_one_forecast(db):
    channel = make_channel(db, 1)
    question = create_question(db, "Вопрос")
    for i, p in enumerate((1.0, 1.0, 1.0)):
        post, extraction = make_extraction(db, channel, i + 1)
        question_forecast(db, post, extraction, "c1", question, outcome="yes", probability=p)
    post, extraction = make_extraction(db, channel, 10)
    add_forecast(db, post, extraction, "c1", outcome="no", probability=1.0)  # no question
    (rating,) = channel_ratings(db)
    assert rating.n == 2
    assert rating.brier == pytest.approx(0.5)  # (0.0 + 1.0) / 2, not 1/4


def test_channel_ratings_same_question_different_channels_two_entries(db):
    question = create_question(db, "Вопрос")
    for tg_id in (1, 2):
        channel = make_channel(db, tg_id)
        post, extraction = make_extraction(db, channel, 1)
        question_forecast(db, post, extraction, "c1", question, outcome="yes", probability=0.8)
    assert sorted(r.n for r in channel_ratings(db)) == [1, 1]


def test_channel_ratings_opposite_polarity_uses_adjusted_probability(db):
    channel = make_channel(db, 1)
    question = create_question(db, "Вопрос")
    post1, extraction1 = make_extraction(db, channel, 1)
    post2, extraction2 = make_extraction(db, channel, 2)
    same = question_forecast(db, post1, extraction1, "c1", question, "same", probability=0.9)
    opposite = question_forecast(
        db, post2, extraction2, "c1", question, "opposite", probability=0.1
    )
    set_question_outcome(db, question, "yes")
    assert (same.outcome, opposite.outcome) == ("yes", "no")
    (rating,) = channel_ratings(db)
    assert rating.n == 1
    assert rating.brier == pytest.approx(0.01)  # both say 0.9 for the question
    assert rating.hit_share == 1.0


def test_channel_ratings_opposite_forecast_that_missed(db):
    channel = make_channel(db, 1)
    question = create_question(db, "Вопрос")
    post, extraction = make_extraction(db, channel, 1)
    question_forecast(db, post, extraction, "c1", question, "opposite", probability=0.8)
    set_question_outcome(db, question, "yes")  # the forecast said "no" with 0.8
    (rating,) = channel_ratings(db)
    assert rating.brier == pytest.approx(0.64)
    assert rating.hit_share == 0.0


def test_channel_ratings_question_without_probability_counts_only_in_hit_share(db):
    channel = make_channel(db, 1)
    question = create_question(db, "Вопрос")
    post, extraction = make_extraction(db, channel, 1)
    question_forecast(db, post, extraction, "c1", question, outcome="yes")
    (rating,) = channel_ratings(db)
    assert rating.n == 0
    assert rating.brier is None
    assert rating.hit_share == 1.0


def test_channel_ratings_question_void_or_open_not_counted(db):
    channel = make_channel(db, 1)
    question = create_question(db, "Вопрос")
    post, extraction = make_extraction(db, channel, 1)
    question_forecast(db, post, extraction, "c1", question, outcome="void", probability=0.8)
    post, extraction = make_extraction(db, channel, 2)
    question_forecast(db, post, extraction, "c1", question, probability=0.8)
    assert channel_ratings(db) == []


def test_carry_outcomes_moves_condition_void(db):
    post, old_extraction = make_extraction(db, make_channel(db, 8010), 1)
    old = add_forecast(
        db, post, old_extraction, "c1", text="Нефть подорожает до 100",
        outcome="void", resolved_at=RESOLVED, condition_void=True,
    )  # fmt: skip
    new_extraction = second_extraction(db, post, old_extraction)
    new = add_forecast(db, post, new_extraction, "c1", text="Нефть подорожает до 100")

    assert carry_outcomes(db, post.id, [new]) == 1

    assert (new.outcome, new.condition_void) == ("void", True)
    assert (old.outcome, old.condition_void) == (None, False)


# --- skill ---


def test_channel_ratings_skill_zero_for_base_rate_forecaster(db):
    # 5 of 10 came true, every forecast says 0.5: B = B_ref = 0.25
    rated_channel(db, 1, [("yes", 0.5)] * 5 + [("no", 0.5)] * 5)
    (rating,) = channel_ratings(db)
    assert rating.skill == pytest.approx(0.0)


def test_channel_ratings_skill_positive_and_negative(db):
    good = rated_channel(db, 1, [("yes", 0.9)] * 5 + [("no", 0.1)] * 5)
    bad = rated_channel(db, 2, [("yes", 0.1)] * 5 + [("no", 0.9)] * 5)
    ratings = {r.channel_id: r for r in channel_ratings(db)}
    # base rate over both channels is 0.5, B_ref = 0.25
    assert ratings[good.id].skill == pytest.approx(1 - 0.01 / 0.25)
    assert ratings[bad.id].skill == pytest.approx(1 - 0.81 / 0.25)


def test_channel_ratings_skill_none_when_base_rate_degenerate(db):
    rated_channel(db, 1, [("yes", 0.8)] * MIN_RATED)  # r = 1, B_ref = 0
    (rating,) = channel_ratings(db)
    assert rating.shown is True
    assert rating.skill is None


def test_channel_ratings_skill_none_below_min_rated(db):
    small = rated_channel(db, 1, [("yes", 0.8)] * 4 + [("no", 0.2)] * (MIN_RATED - 5))
    rated_channel(db, 2, [("yes", 0.8)] * 5 + [("no", 0.2)] * 5)
    ratings = {r.channel_id: r for r in channel_ratings(db)}
    assert ratings[small.id].n == MIN_RATED - 1
    assert ratings[small.id].skill is None


# --- calibration ---


def calibrated_channel(db, tg_id, items):
    """Channel with one closed forecast per (level, hedge, probability, outcome)."""
    channel = make_channel(db, tg_id)
    for i, (level, hedge, probability, outcome) in enumerate(items):
        post, extraction = make_extraction(db, channel, i + 1)
        add_forecast(
            db,
            post,
            extraction,
            "c1",
            confidence_level=level,
            hedge=hedge,
            probability=probability,
            outcome=outcome,
        )
    return channel


def test_calibration_row_appears_from_calibration_min(db):
    calibrated_channel(
        db,
        1,
        [(3, None, 0.6, "yes")] * CALIBRATION_MIN + [(5, None, 0.8, "yes")] * (CALIBRATION_MIN - 1),
    )
    rows = calibration(db)
    assert [r.level for r in rows] == [3]
    assert rows[0].n == CALIBRATION_MIN
    assert rows[0].hit_share == 1.0
    assert rows[0].mean_probability == pytest.approx(0.6)


def test_calibration_hit_share_mean_probability_and_order(db):
    calibrated_channel(
        db,
        1,
        [(7, None, 0.9, "yes")] * 3 + [(7, None, 0.7, "no")] * 2 + [(2, None, 0.3, "no")] * 5,
    )
    rows = calibration(db)
    assert [r.level for r in rows] == [2, 7]
    assert rows[0].hit_share == 0.0
    assert rows[1].hit_share == pytest.approx(0.6)
    assert rows[1].mean_probability == pytest.approx((0.9 * 3 + 0.7 * 2) / 5)


def test_calibration_plain_row_is_level_4_without_hedge_only(db):
    calibrated_channel(
        db,
        1,
        [(4, None, 0.7, "yes")] * 3
        + [(4, "  ", 0.7, "no")] * 2  # blank hedge is empty
        + [(4, "возможно", 0.7, "no")] * 5
        + [(6, None, 0.9, "yes")] * 5,  # other level without hedge is not "plain"
    )
    rows = {r.level: r for r in calibration(db)}
    assert set(rows) == {4, 6, None}
    assert rows[4].n == 10
    assert rows[None].label == "без оговорок"
    assert rows[None].n == 5
    assert rows[None].hit_share == pytest.approx(0.6)
    assert list(rows)[-1] is None  # the plain row goes last


def test_calibration_ignores_void_open_and_no_level(db):
    calibrated_channel(
        db,
        1,
        [(3, None, 0.6, "void")] * 5 + [(3, None, 0.6, None)] * 5 + [(None, None, 0.6, "yes")] * 5,
    )
    assert calibration(db) == []


def test_calibration_channel_filter_and_null_probability(db):
    first = calibrated_channel(db, 1, [(3, None, None, "yes")] * 5)
    calibrated_channel(db, 2, [(3, None, 0.6, "no")] * 5)
    (all_rows,) = calibration(db)
    assert all_rows.n == 10
    (row,) = calibration(db, first.id)
    assert row.n == 5 and row.hit_share == 1.0 and row.mean_probability is None
