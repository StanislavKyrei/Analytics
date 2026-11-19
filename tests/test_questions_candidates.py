from datetime import UTC, date, datetime, timedelta

import pytest

from core.db.models import Channel, Extraction, Post, Question
from core.questions.candidates import (
    CANDIDATE_LIMIT,
    MAX_LINK_ATTEMPTS,
    pending_forecasts,
    question_candidates,
)
from core.questions.store import create_question, set_question_outcome
from tests.test_forecasts import add_forecast, make_channel, make_extraction

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)
TEXT = "Курс доллара превысит 100 рублей"


def question(db, text=TEXT, deadline=None, **kw) -> Question:
    q = create_question(db, text, deadline=deadline)
    for key, value in kw.items():
        setattr(q, key, value)
    db.flush()
    return q


def ids(questions):
    return [q.id for q in questions]


# question_candidates


def test_similar_question_found_dissimilar_not(db):
    similar = question(db, "Курс доллара превысит 100 рублей до конца года")
    question(db, "Выборы президента состоятся в марте")
    found = question_candidates(db, TEXT, None, NOW)
    assert ids(found) == [similar.id]


def test_ordered_by_similarity_desc(db):
    far = question(db, "Курс доллара вырастет к концу года заметно выше")
    near = question(db, "Курс доллара превысит 100 рублей")
    assert ids(question_candidates(db, TEXT, None, NOW)) == [near.id, far.id]


def test_merged_question_not_a_candidate(db):
    target = question(db, "Совсем другой вопрос про выборы")
    question(db, TEXT, merged_into_id=target.id)
    assert question_candidates(db, TEXT, None, NOW) == []


def test_resolved_long_ago_not_taken_recent_taken(db):
    question(db, TEXT, outcome="yes", resolved_at=NOW - timedelta(days=40))
    recent = question(db, TEXT, outcome="no", resolved_at=NOW - timedelta(days=10))
    open_ = question(db, TEXT)
    assert set(ids(question_candidates(db, TEXT, None, NOW))) == {recent.id, open_.id}


def test_resolved_through_store_keeps_recent_candidate(db):
    q = question(db)
    set_question_outcome(db, q, "yes", now=NOW - timedelta(days=5))
    assert ids(question_candidates(db, TEXT, None, NOW)) == [q.id]


def test_deadline_within_45_days_or_null(db):
    base = date(2026, 12, 31)
    inside = question(db, TEXT, deadline=base + timedelta(days=45))
    outside = question(db, TEXT, deadline=base + timedelta(days=46))
    before = question(db, TEXT, deadline=base - timedelta(days=45))
    before_out = question(db, TEXT, deadline=base - timedelta(days=46))
    no_deadline = question(db, TEXT)
    found = set(ids(question_candidates(db, TEXT, base, NOW)))
    assert found == {inside.id, before.id, no_deadline.id}
    assert outside.id not in found and before_out.id not in found


def test_forecast_without_deadline_matches_any_deadline(db):
    a = question(db, TEXT, deadline=date(2026, 1, 1))
    b = question(db, TEXT, deadline=date(2030, 1, 1))
    assert set(ids(question_candidates(db, TEXT, None, NOW))) == {a.id, b.id}


def test_at_most_five(db):
    for _ in range(CANDIDATE_LIMIT + 3):
        question(db, TEXT)
    assert len(question_candidates(db, TEXT, None, NOW)) == CANDIDATE_LIMIT


def test_exclude(db):
    a = question(db, TEXT)
    b = question(db, TEXT)
    assert ids(question_candidates(db, TEXT, None, NOW, exclude=[a.id])) == [b.id]
    assert set(ids(question_candidates(db, TEXT, None, NOW, exclude=()))) == {a.id, b.id}


# pending_forecasts


def post_forecast(db, channel, n, days_ago, local_id="c1", backfill=False, **kw):
    post, extraction = make_extraction(db, channel, n)
    post.date = NOW - timedelta(days=days_ago)
    post.is_backfill = backfill
    db.flush()
    return add_forecast(db, post, extraction, local_id, **kw)


def test_pending_skips_linked_and_exhausted_attempts(db):
    channel = make_channel(db, 5001)
    free = post_forecast(db, channel, 1, 1)
    q = question(db)
    post_forecast(db, channel, 2, 2, question_id=q.id, polarity="same")
    post_forecast(db, channel, 3, 3, link_attempts=MAX_LINK_ATTEMPTS)
    tried_once = post_forecast(db, channel, 4, 4, link_attempts=MAX_LINK_ATTEMPTS - 1)
    assert ids(pending_forecasts(db, 10, False)) == [free.id, tried_once.id]


def test_pending_takes_only_current_extraction(db):
    channel = make_channel(db, 5002)
    current = post_forecast(db, channel, 1, 1)
    post, old = make_extraction(db, channel, 2, is_current=False)
    add_forecast(db, post, old, "c1")
    assert ids(pending_forecasts(db, 10, False)) == [current.id]


def test_pending_skips_rejected_channels(db):
    channel = make_channel(db, 5003)
    rejected = make_channel(db, 5004)
    rejected.status = "rejected"
    db.flush()
    keep = post_forecast(db, channel, 1, 1)
    post_forecast(db, rejected, 1, 1)
    assert ids(pending_forecasts(db, 10, False)) == [keep.id]


@pytest.mark.parametrize("status", ["paused", "archived"])
def test_pending_skips_paused_and_archived_channels(db, status):
    channel = make_channel(db, 5013)
    idle = make_channel(db, 5014)
    idle.status = status
    db.flush()
    keep = post_forecast(db, channel, 1, 1)
    post_forecast(db, idle, 1, 1)
    post_forecast(db, idle, 2, 1, backfill=True)
    assert ids(pending_forecasts(db, 10, False)) == [keep.id]
    assert ids(pending_forecasts(db, 10, True)) == []


def test_pending_flow_and_history_are_separate(db):
    channel = make_channel(db, 5005)
    flow = post_forecast(db, channel, 1, 5)
    history = post_forecast(db, channel, 2, 1, backfill=True)
    assert ids(pending_forecasts(db, 10, False)) == [flow.id]
    assert ids(pending_forecasts(db, 10, True)) == [history.id]


def test_pending_newest_posts_first_then_forecast_id_desc(db):
    channel = make_channel(db, 5006)
    old = post_forecast(db, channel, 1, 10)
    new_a = post_forecast(db, channel, 2, 1, local_id="c1")
    other = Channel(tg_id=5007, username="fc5007", status="active")
    db.add(other)
    db.flush()
    middle = post_forecast(db, other, 1, 5)
    post = db.get(Post, new_a.post_id)
    new_b = add_forecast(db, post, db.get(Extraction, new_a.extraction_id), "c2")
    assert ids(pending_forecasts(db, 10, False)) == [new_b.id, new_a.id, middle.id, old.id]


def test_pending_limit(db):
    channel = make_channel(db, 5008)
    newest = post_forecast(db, channel, 1, 1)
    post_forecast(db, channel, 2, 2)
    post_forecast(db, channel, 3, 3)
    assert ids(pending_forecasts(db, 1, False)) == [newest.id]
    assert len(pending_forecasts(db, 2, False)) == 2
