from datetime import UTC, date, datetime

import pytest
from sqlalchemy import select

from core.db.models import Question, QuestionEdge
from core.questions.graph import add_edge
from core.questions.store import (
    adjusted,
    create_question,
    link_forecast,
    merge_questions,
    outcome_for,
    set_question_outcome,
    unlink_forecast,
)
from tests.test_forecasts import add_forecast, make_channel, make_extraction

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)


def make_forecasts(db, tg_id, count):
    channel = make_channel(db, tg_id)
    post, extraction = make_extraction(db, channel, 1)
    return [
        add_forecast(db, post, extraction, f"c{i}", probability=0.8) for i in range(1, count + 1)
    ]


def test_adjusted():
    assert adjusted(0.8, "same") == 0.8
    assert adjusted(0.8, "opposite") == pytest.approx(0.2)
    assert adjusted(None, "opposite") is None


def test_outcome_for():
    assert outcome_for("yes", "same") == "yes"
    assert outcome_for("yes", "opposite") == "no"
    assert outcome_for("no", "opposite") == "yes"
    assert outcome_for("void", "opposite") == "void"
    assert outcome_for(None, "opposite") is None


def test_create_question(db):
    q = create_question(db, "  Будет ли X?  ", criterion=" ", deadline=date(2026, 12, 1))
    assert q.id is not None
    assert (q.text, q.criterion, q.deadline) == ("Будет ли X?", None, date(2026, 12, 1))
    with pytest.raises(ValueError, match="Текст вопроса"):
        create_question(db, "   ")


def test_set_question_outcome_applies_polarity_to_all_forecasts(db):
    same, opposite, other = make_forecasts(db, 1000, 3)
    q = create_question(db, "Вопрос")
    link_forecast(db, same, q, "same")
    link_forecast(db, opposite, q, "opposite")
    set_question_outcome(db, q, "yes", now=NOW)
    assert (q.outcome, q.resolved_at) == ("yes", NOW)
    assert (same.outcome, same.resolved_at) == ("yes", NOW)
    assert (opposite.outcome, opposite.resolved_at) == ("no", NOW)
    assert other.outcome is None

    set_question_outcome(db, q, "no", now=NOW)
    assert (same.outcome, opposite.outcome) == ("no", "yes")


def test_set_question_outcome_void_stays_void(db):
    same, opposite = make_forecasts(db, 1001, 2)
    q = create_question(db, "Вопрос")
    link_forecast(db, same, q, "same")
    link_forecast(db, opposite, q, "opposite")
    set_question_outcome(db, q, "void")
    assert (same.outcome, opposite.outcome) == ("void", "void")


def test_set_question_outcome_skips_condition_void_forecasts(db):
    same, voided = make_forecasts(db, 1010, 2)
    q = create_question(db, "Вопрос")
    link_forecast(db, same, q, "same")
    link_forecast(db, voided, q, "opposite")
    voided.condition_void = True
    voided.outcome = "void"
    voided.resolved_at = NOW

    set_question_outcome(db, q, "yes", now=NOW)
    assert (same.outcome, voided.outcome) == ("yes", "void")
    assert voided.condition_void is True and voided.resolved_at == NOW

    set_question_outcome(db, q, None)
    assert (same.outcome, same.resolved_at) == (None, None)
    assert (voided.outcome, voided.condition_void) == ("void", True)


def test_set_question_outcome_none_clears_everything(db):
    (forecast,) = make_forecasts(db, 1002, 1)
    q = create_question(db, "Вопрос")
    link_forecast(db, forecast, q, "opposite")
    set_question_outcome(db, q, "yes")
    set_question_outcome(db, q, None)
    assert (q.outcome, q.resolved_at) == (None, None)
    assert (forecast.outcome, forecast.resolved_at) == (None, None)


def test_set_question_outcome_errors(db):
    q = create_question(db, "Вопрос")
    with pytest.raises(ValueError, match="Исход вопроса"):
        set_question_outcome(db, q, "maybe")
    q.merged_into_id = create_question(db, "Другой").id
    with pytest.raises(ValueError, match="слит"):
        set_question_outcome(db, q, "yes")


def test_link_inherits_question_outcome(db):
    (forecast,) = make_forecasts(db, 1003, 1)
    q = create_question(db, "Вопрос")
    set_question_outcome(db, q, "yes", now=NOW)
    link_forecast(db, forecast, q, "opposite")
    assert (forecast.question_id, forecast.polarity) == (q.id, "opposite")
    assert (forecast.outcome, forecast.resolved_at) == ("no", NOW)


def test_link_question_wins_over_forecast_outcome(db):
    (forecast,) = make_forecasts(db, 1004, 1)
    forecast.outcome = "no"
    q = create_question(db, "Вопрос")
    set_question_outcome(db, q, "yes", now=NOW)
    link_forecast(db, forecast, q, "same")
    assert forecast.outcome == "yes"
    assert q.outcome == "yes"


def test_link_question_inherits_forecast_outcome(db):
    resolved, sibling, kept = make_forecasts(db, 1005, 3)
    q = create_question(db, "Вопрос")
    link_forecast(db, sibling, q, "opposite")
    link_forecast(db, kept, q, "same")
    kept.outcome = "void"
    resolved.outcome = "no"
    resolved.resolved_at = NOW
    link_forecast(db, resolved, q, "opposite")
    assert (q.outcome, q.resolved_at) == ("yes", NOW)
    assert sibling.outcome == "no"  # no outcome before: gets it with polarity
    assert kept.outcome == "void"  # had its own outcome: untouched


def test_link_without_outcomes_changes_no_outcome(db):
    (forecast,) = make_forecasts(db, 1006, 1)
    q = create_question(db, "Вопрос")
    link_forecast(db, forecast, q, "same")
    assert (q.outcome, forecast.outcome) == (None, None)


def test_link_errors(db):
    (forecast,) = make_forecasts(db, 1007, 1)
    q = create_question(db, "Вопрос")
    with pytest.raises(ValueError, match="Полярность"):
        link_forecast(db, forecast, q, "inverse")
    q.merged_into_id = create_question(db, "Другой").id
    with pytest.raises(ValueError, match="слит"):
        link_forecast(db, forecast, q, "same")
    assert forecast.question_id is None


def test_unlink_keeps_outcome(db):
    (forecast,) = make_forecasts(db, 1008, 1)
    q = create_question(db, "Вопрос")
    link_forecast(db, forecast, q, "same")
    set_question_outcome(db, q, "yes")
    unlink_forecast(db, forecast)
    assert (forecast.question_id, forecast.polarity) == (None, None)
    assert forecast.outcome == "yes"
    assert q.outcome == "yes"


def test_merge_moves_forecasts_and_marks_source(db):
    a, b = make_forecasts(db, 1009, 2)
    source, target = create_question(db, "Источник"), create_question(db, "Цель")
    link_forecast(db, a, source, "same")
    link_forecast(db, b, target, "opposite")
    assert merge_questions(db, source, target) is target
    assert (a.question_id, b.question_id) == (target.id, target.id)
    assert (a.polarity, b.polarity) == ("same", "opposite")
    assert source.merged_into_id == target.id
    assert target.merged_into_id is None
    assert (target.outcome, a.outcome) == (None, None)


def test_merge_source_outcome_goes_to_target_and_its_forecasts(db):
    a, b = make_forecasts(db, 1010, 2)
    source, target = create_question(db, "Источник"), create_question(db, "Цель")
    link_forecast(db, a, source, "same")
    link_forecast(db, b, target, "opposite")
    set_question_outcome(db, source, "yes", now=NOW)
    merge_questions(db, source, target)
    assert (target.outcome, target.resolved_at) == ("yes", NOW)
    assert (a.outcome, b.outcome) == ("yes", "no")


def test_merge_target_outcome_goes_to_moved_forecasts(db):
    a, b = make_forecasts(db, 1011, 2)
    source, target = create_question(db, "Источник"), create_question(db, "Цель")
    link_forecast(db, a, source, "opposite")
    link_forecast(db, b, target, "same")
    set_question_outcome(db, target, "yes")
    merge_questions(db, source, target)
    assert (a.outcome, b.outcome) == ("no", "yes")


def test_merge_equal_outcomes_ok(db):
    source, target = create_question(db, "Источник"), create_question(db, "Цель")
    set_question_outcome(db, source, "no")
    set_question_outcome(db, target, "no")
    merge_questions(db, source, target)
    assert source.merged_into_id == target.id


def test_merge_conflicting_outcomes_refused_and_nothing_changes(db):
    (a,) = make_forecasts(db, 1012, 1)
    source, target = create_question(db, "Источник"), create_question(db, "Цель")
    link_forecast(db, a, source, "same")
    set_question_outcome(db, source, "yes")
    set_question_outcome(db, target, "no")
    with pytest.raises(ValueError, match="расходятся"):
        merge_questions(db, source, target)
    assert a.question_id == source.id
    assert source.merged_into_id is None


def test_merge_errors(db):
    q, other, third = (create_question(db, t) for t in ("Один", "Два", "Три"))
    with pytest.raises(ValueError, match="самим собой"):
        merge_questions(db, q, q)
    merge_questions(db, q, other)
    with pytest.raises(ValueError, match="слит"):
        merge_questions(db, q, third)
    with pytest.raises(ValueError, match="слит"):
        merge_questions(db, third, q)


def edge_keys(db):
    return sorted((e.from_id, e.to_id, e.kind, e.status) for e in db.scalars(select(QuestionEdge)))


def test_merge_moves_edges_to_target(db):
    source, target, x, y = (create_question(db, t) for t in ("Источник", "Цель", "Икс", "Игрек"))
    add_edge(db, source.id, x.id, "implies")
    add_edge(db, y.id, source.id, "excludes")
    merge_questions(db, source, target)
    assert edge_keys(db) == sorted(
        [
            (target.id, x.id, "implies", "suggested"),
            (y.id, target.id, "excludes", "suggested"),
        ]
    )


def test_merge_deletes_loops_and_duplicate_edges(db):
    source, target, x = (create_question(db, t) for t in ("Источник", "Цель", "Икс"))
    add_edge(db, source.id, target.id, "implies")  # becomes a loop
    add_edge(db, target.id, source.id, "refines")  # becomes a loop
    add_edge(db, source.id, x.id, "implies")
    kept = add_edge(db, target.id, x.id, "implies")  # the same edge after the move
    kept.status = "rejected"
    channel = make_channel(db, 1100)
    post, _ = make_extraction(db, channel, 1)
    other_post, _ = make_extraction(db, channel, 2)
    add_edge(db, source.id, x.id, "cause", channel.id, post.id)
    add_edge(db, target.id, x.id, "cause", channel.id, other_post.id)  # another post: stays
    merge_questions(db, source, target)
    assert edge_keys(db) == sorted(
        [
            (target.id, x.id, "implies", "rejected"),
            (target.id, x.id, "cause", "confirmed"),
            (target.id, x.id, "cause", "confirmed"),
        ]
    )


def test_merge_refused_leaves_edges(db):
    source, target, x = (create_question(db, t) for t in ("Источник", "Цель", "Икс"))
    add_edge(db, source.id, x.id, "implies")
    set_question_outcome(db, source, "yes")
    set_question_outcome(db, target, "no")
    with pytest.raises(ValueError, match="расходятся"):
        merge_questions(db, source, target)
    assert edge_keys(db) == [(source.id, x.id, "implies", "suggested")]


def test_merge_repoints_questions_merged_into_source(db):
    old, source, target = (create_question(db, t) for t in ("Старый", "Источник", "Цель"))
    merge_questions(db, old, source)
    merge_questions(db, source, target)
    db.refresh(old)
    assert old.merged_into_id == target.id
    assert db.get(Question, source.id).merged_into_id == target.id
