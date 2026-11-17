from datetime import date, timedelta

import pytest
from sqlalchemy import update

from core.db.models import Post
from core.questions.stats import (
    check_question_sort,
    check_question_status,
    question_rows,
    question_stats,
)
from core.questions.store import create_question, link_forecast, merge_questions
from tests.test_forecasts import NOW, add_forecast, make_channel, make_extraction

TODAY = date(2026, 6, 15)


def position(db, channel, n, question, probability, polarity="same", days_ago=0, **kw):
    """A forecast of a new post of `channel` linked to `question`."""
    post, extraction = make_extraction(db, channel, n, is_current=kw.pop("is_current", True))
    post.date = NOW - timedelta(days=days_ago)
    forecast = add_forecast(db, post, extraction, "f1", probability=probability, **kw)
    link_forecast(db, forecast, question, polarity)
    return forecast


def stats_of(db, question):
    return question_stats(db, [question.id])[question.id]


def test_empty_question_and_no_ids(db):
    q = create_question(db, "Вопрос")
    assert question_stats(db, []) == {}
    s = stats_of(db, q)
    assert (s.channels, s.consensus, s.spread, s.sides) == (0, None, None, [])


def test_consensus_and_spread_of_channels(db):
    q = create_question(db, "Вопрос")
    position(db, make_channel(db, 1), 1, q, 0.2)
    position(db, make_channel(db, 2), 1, q, 0.6)
    s = stats_of(db, q)
    assert s.channels == 2
    assert s.consensus == pytest.approx(0.4)
    assert s.spread == pytest.approx(0.2)  # population deviation of 0.2 and 0.6


def test_single_position_has_zero_spread(db):
    q = create_question(db, "Вопрос")
    position(db, make_channel(db, 1), 1, q, 0.7)
    s = stats_of(db, q)
    assert (s.channels, s.spread) == (1, 0.0)
    assert s.consensus == pytest.approx(0.7)


def test_repeated_forecasts_of_one_post_count_once(db):
    q = create_question(db, "Вопрос")
    post, extraction = make_extraction(db, make_channel(db, 1), 1)
    for local_id in ("f1", "f2"):
        link_forecast(db, add_forecast(db, post, extraction, local_id, probability=0.9), q, "same")
    position(db, make_channel(db, 2), 1, q, 0.5)
    s = stats_of(db, q)
    assert s.channels == 2
    assert s.consensus == pytest.approx(0.7)


def test_latest_forecast_of_a_channel_wins(db):
    q = create_question(db, "Вопрос")
    channel = make_channel(db, 1)
    position(db, channel, 1, q, 0.9, days_ago=10)
    position(db, channel, 2, q, 0.3, days_ago=1)
    position(db, channel, 3, q, 0.5, days_ago=20)
    s = stats_of(db, q)
    assert s.channels == 1
    assert s.consensus == pytest.approx(0.3)


def test_forecast_without_probability_is_not_a_position(db):
    q = create_question(db, "Вопрос")
    channel = make_channel(db, 1)
    position(db, channel, 1, q, 0.8, days_ago=10)
    position(db, channel, 2, q, None, days_ago=1)  # the later one has no probability
    position(db, make_channel(db, 2), 1, q, None)
    s = stats_of(db, q)
    assert s.channels == 1
    assert s.consensus == pytest.approx(0.8)


def test_opposite_polarity_uses_one_minus_p(db):
    q = create_question(db, "Вопрос")
    position(db, make_channel(db, 1), 1, q, 0.8, polarity="opposite")
    position(db, make_channel(db, 2), 1, q, 0.6, polarity="same")
    s = stats_of(db, q)
    assert s.consensus == pytest.approx(0.4)  # (0.2 + 0.6) / 2
    assert s.spread == pytest.approx(0.2)


def test_reposts_are_not_counted(db):
    q = create_question(db, "Вопрос")
    origin = position(db, make_channel(db, 1), 1, q, 0.2)
    repost = position(db, make_channel(db, 2), 1, q, 0.9)
    db.execute(update(Post).where(Post.id == repost.post_id).values(origin_post_id=origin.post_id))
    s = stats_of(db, q)
    assert s.channels == 1
    assert s.consensus == pytest.approx(0.2)


def test_replaced_extraction_visible_only_with_outcome(db):
    q = create_question(db, "Вопрос")
    position(db, make_channel(db, 1), 1, q, 0.2, is_current=False)  # ignored
    visible = position(db, make_channel(db, 2), 1, q, 0.6, is_current=False)
    visible.outcome = "yes"  # set after linking: the question itself stays without an outcome
    db.flush()
    s = stats_of(db, q)
    assert s.channels == 1
    assert s.consensus == pytest.approx(0.6)


def test_sides_split_channels_and_put_unset_last(db):
    q = create_question(db, "Вопрос")
    for tg_id, side, probability in (
        (1, "west", 0.2),
        (2, "west", 0.4),
        (3, "east", 0.9),
        (4, None, 0.5),
    ):
        channel = make_channel(db, tg_id)
        channel.side_code = side
        position(db, channel, 1, q, probability)
    s = stats_of(db, q)
    assert [(x.code, x.label, x.channels) for x in s.sides] == [
        ("east", "east", 1),
        ("west", "west", 2),
        (None, "не задана", 1),
    ]
    assert s.sides[0].consensus == pytest.approx(0.9)
    assert s.sides[1].consensus == pytest.approx(0.3)
    assert s.sides[2].consensus == pytest.approx(0.5)


def test_check_status_and_sort():
    assert check_question_status(" Due ") == "due"
    assert check_question_status("") is None
    with pytest.raises(ValueError, match="Статус вопроса"):
        check_question_status("unverifiable")
    assert check_question_sort("") == "deadline"
    assert check_question_sort("disputed") == "disputed"
    with pytest.raises(ValueError, match="Сортировка"):
        check_question_sort("x")


def seeded(db):
    """Open, due, resolved and deadline-less questions, each with one position."""
    questions = [
        create_question(db, "Открытый", deadline=date(2026, 7, 1)),
        create_question(db, "Просроченный", deadline=date(2026, 6, 1)),
        create_question(db, "Закрытый", deadline=date(2026, 5, 1)),
        create_question(db, "Без срока"),
    ]
    questions[2].outcome = "yes"
    questions[2].resolved_at = NOW
    for i, q in enumerate(questions, start=1):
        position(db, make_channel(db, i), 1, q, 0.5)
    db.flush()


def texts(rows):
    return [r.question.text for r in rows]


def test_status_filters_follow_deadline_and_outcome(db):
    seeded(db)

    def got(status):
        rows, total = question_rows(db, status, now=NOW)
        assert total == len(rows)
        return texts(rows)

    assert got(None) == ["Закрытый", "Просроченный", "Открытый", "Без срока"]
    assert got("open") == ["Открытый"]
    assert got("due") == ["Просроченный"]
    assert got("resolved") == ["Закрытый"]
    rows, _ = question_rows(db, None, now=NOW)
    assert [r.status for r in rows] == ["resolved", "due", "open", "unverifiable"]


def test_deadline_today_is_open_by_local_day(db):
    q = create_question(db, "Сегодня", deadline=TODAY)
    position(db, make_channel(db, 1), 1, q, 0.5)
    assert texts(question_rows(db, "open", now=NOW)[0]) == ["Сегодня"]
    assert texts(question_rows(db, "due", now=NOW)[0]) == []


def test_merged_and_foreign_only_questions_are_hidden(db):
    keep = create_question(db, "Остаётся", deadline=date(2026, 7, 1))
    gone = create_question(db, "Слитый", deadline=date(2026, 7, 1))
    create_question(db, "Без прогнозов")
    only_repost = create_question(db, "Только репост")
    origin = position(db, make_channel(db, 1), 1, keep, 0.5)
    position(db, make_channel(db, 2), 1, gone, 0.5)
    repost = position(db, make_channel(db, 3), 1, only_repost, 0.5)
    db.execute(update(Post).where(Post.id == repost.post_id).values(origin_post_id=origin.post_id))
    merge_questions(db, gone, keep)
    rows, total = question_rows(db, now=NOW)
    assert (texts(rows), total) == (["Остаётся"], 1)
    assert rows[0].stats.channels == 2  # its own channel and the one of the merged question


def test_disputed_sort_by_spread_then_channels(db):
    n = 0
    for text, deadline, probabilities in (
        ("Спокойный", date(2026, 7, 1), (0.5, 0.5)),
        ("Резкий", date(2026, 8, 1), (0.0, 1.0)),
        ("Широкий", date(2026, 9, 1), (0.1, 0.9, 0.5)),
        ("Средний", date(2026, 6, 20), (0.3, 0.7)),
        ("Один канал", date(2026, 6, 25), (0.5,)),
    ):
        q = create_question(db, text, deadline=deadline)
        for p in probabilities:
            n += 1
            position(db, make_channel(db, n), 1, q, p)
    rows, total = question_rows(db, sort="disputed", now=NOW)
    assert total == 5
    # Spread: 0.5, 0.33, 0.2, then two questions with 0 - more channels first.
    assert texts(rows) == ["Резкий", "Широкий", "Средний", "Спокойный", "Один канал"]
    by_deadline, _ = question_rows(db, sort="deadline", now=NOW)
    assert texts(by_deadline) == ["Средний", "Один канал", "Спокойный", "Резкий", "Широкий"]


@pytest.mark.parametrize("sort", ["deadline", "disputed"])
def test_pagination(db, sort):
    for i in range(1, 6):
        q = create_question(db, f"Вопрос {i}", deadline=date(2026, 7, i))
        position(db, make_channel(db, i), 1, q, 0.5)
    first, total = question_rows(db, sort=sort, page=1, now=NOW, page_size=2)
    second, _ = question_rows(db, sort=sort, page=2, now=NOW, page_size=2)
    last, _ = question_rows(db, sort=sort, page=3, now=NOW, page_size=2)
    assert total == 5
    assert texts(first + second + last) == [f"Вопрос {i}" for i in range(1, 6)]
    assert (len(first), len(second), len(last)) == (2, 2, 1)
    assert question_rows(db, sort=sort, page=4, now=NOW, page_size=2)[0] == []


def test_unknown_filter_values_raise(db):
    with pytest.raises(ValueError):
        question_rows(db, "bogus", now=NOW)
    with pytest.raises(ValueError):
        question_rows(db, None, "bogus", now=NOW)
