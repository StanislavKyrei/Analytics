from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from core.db.models import Extraction, QuestionEdge
from core.questions.graph import (
    EXCLUDES_SUM_MAX,
    add_edge,
    apply_condition_void,
    author_consistency,
    cause_edges,
    confirm_edge,
    consequences,
    implies_cycle,
    neighborhood,
    reject_edge,
    void_offer,
)
from core.questions.store import (
    create_question,
    link_forecast,
    merge_questions,
    set_question_outcome,
)
from tests.test_forecasts import add_forecast, make_channel, make_extraction

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)


def questions(db, count):
    return [create_question(db, f"Вопрос {i}") for i in range(count)]


def all_edges(db):
    return list(db.scalars(select(QuestionEdge).order_by(QuestionEdge.id)))


def test_add_logic_edge_is_suggested_and_has_no_post(db):
    a, b = questions(db, 2)
    edge = add_edge(db, a.id, b.id, "implies")
    assert (edge.from_id, edge.to_id, edge.kind) == (a.id, b.id, "implies")
    assert (edge.status, edge.post_id, edge.channel_id, edge.decided_at) == (
        "suggested",
        None,
        None,
        None,
    )


def test_add_author_edge_is_confirmed(db):
    a, b = questions(db, 2)
    channel = make_channel(db, 3000)
    post, _ = make_extraction(db, channel, 1)
    edge = add_edge(db, a.id, b.id, "condition", channel.id, post.id, now=NOW)
    assert (edge.status, edge.channel_id, edge.post_id, edge.decided_at) == (
        "confirmed",
        channel.id,
        post.id,
        NOW,
    )
    with pytest.raises(ValueError, match="канал и пост"):
        add_edge(db, b.id, a.id, "cause")


def test_add_edge_duplicate_returns_none_and_rejected_stays_rejected(db):
    a, b = questions(db, 2)
    assert add_edge(db, a.id, b.id, "excludes") is not None
    assert add_edge(db, a.id, b.id, "excludes") is None
    edge = db.scalars(select(QuestionEdge)).one()
    reject_edge(db, edge, now=NOW)
    assert add_edge(db, a.id, b.id, "excludes") is None
    assert db.scalars(select(QuestionEdge)).one().status == "rejected"
    # Another kind between the same questions is another edge.
    assert add_edge(db, a.id, b.id, "refines") is not None


def test_add_edge_errors(db):
    a, b = questions(db, 2)
    with pytest.raises(ValueError, match="Вид ребра"):
        add_edge(db, a.id, b.id, "likes")
    with pytest.raises(ValueError, match="в него же"):
        add_edge(db, a.id, a.id, "implies")
    with pytest.raises(ValueError, match="не найден"):
        add_edge(db, a.id, 999999, "implies")
    with pytest.raises(ValueError, match="не бывает поста"):
        add_edge(db, a.id, b.id, "implies", post_id=1)
    b.merged_into_id = a.id
    with pytest.raises(ValueError, match="слит"):
        add_edge(db, a.id, b.id, "implies")
    assert all_edges(db) == []


def test_confirm_and_reject_set_status_and_time(db):
    a, b, c = questions(db, 3)
    e1 = add_edge(db, a.id, b.id, "excludes")
    e2 = add_edge(db, b.id, c.id, "refines")
    confirm_edge(db, e1, now=NOW)
    reject_edge(db, e2, now=NOW)
    assert (e1.status, e1.decided_at) == ("confirmed", NOW)
    assert (e2.status, e2.decided_at) == ("rejected", NOW)


def test_decided_edge_cannot_be_decided_again(db):
    a, b = questions(db, 2)
    edge = add_edge(db, a.id, b.id, "excludes")
    confirm_edge(db, edge, now=NOW)
    with pytest.raises(ValueError, match="уже обработано"):
        confirm_edge(db, edge)
    with pytest.raises(ValueError, match="уже обработано"):
        reject_edge(db, edge)
    assert (edge.status, edge.decided_at) == ("confirmed", NOW)


def test_confirm_implies_cycle_refused_and_nothing_changes(db):
    a, b, c = questions(db, 3)
    ab = add_edge(db, a.id, b.id, "implies")
    bc = add_edge(db, b.id, c.id, "implies")
    ca = add_edge(db, c.id, a.id, "implies")
    confirm_edge(db, ab)
    confirm_edge(db, bc)
    assert implies_cycle(db, c.id, a.id) is True
    with pytest.raises(ValueError, match="цикл"):
        confirm_edge(db, ca, now=NOW)
    assert (ca.status, ca.decided_at) == ("suggested", None)


def test_confirm_implies_without_cycle(db):
    a, b, c = questions(db, 3)
    ab = add_edge(db, a.id, b.id, "implies")
    bc = add_edge(db, b.id, c.id, "implies")
    ac = add_edge(db, a.id, c.id, "implies")
    confirm_edge(db, ab)
    confirm_edge(db, bc)
    assert implies_cycle(db, a.id, c.id) is False
    confirm_edge(db, ac)
    assert ac.status == "confirmed"


def test_implies_cycle_counts_only_confirmed_implies(db):
    a, b, c = questions(db, 3)
    add_edge(db, a.id, b.id, "implies")  # suggested: does not count
    confirm_edge(db, add_edge(db, b.id, c.id, "excludes"))  # other kind: does not count
    assert implies_cycle(db, b.id, a.id) is False
    assert implies_cycle(db, c.id, b.id) is False


def test_confirm_non_implies_edges_skip_cycle_check(db):
    a, b = questions(db, 2)
    confirm_edge(db, add_edge(db, a.id, b.id, "implies"))
    back = add_edge(db, b.id, a.id, "refines")
    confirm_edge(db, back)
    assert back.status == "confirmed"


def test_neighborhood_depth_two_both_directions_without_rejected(db):
    q = questions(db, 6)  # q0 is the centre
    add_edge(db, q[0].id, q[1].id, "implies")  # outgoing, depth 1
    add_edge(db, q[2].id, q[0].id, "excludes")  # incoming, depth 1
    add_edge(db, q[1].id, q[3].id, "refines")  # depth 2
    add_edge(db, q[3].id, q[4].id, "refines")  # depth 3: out
    rejected = add_edge(db, q[0].id, q[5].id, "implies")
    reject_edge(db, rejected)
    result = neighborhood(db, q[0].id)
    assert result.depths == {q[0].id: 0, q[1].id: 1, q[2].id: 1, q[3].id: 2}
    assert len(result.edges) == 3
    assert all(e.status != "rejected" for e in result.edges)
    assert neighborhood(db, q[0].id, depth=1).depths == {q[0].id: 0, q[1].id: 1, q[2].id: 1}
    assert neighborhood(db, q[0].id, depth=0).depths == {q[0].id: 0}
    assert neighborhood(db, q[0].id, depth=3).depths[q[4].id] == 3


def test_neighborhood_survives_cycles_and_isolated_question(db):
    a, b, c, lone = questions(db, 4)
    add_edge(db, a.id, b.id, "implies")
    add_edge(db, b.id, c.id, "implies")
    add_edge(db, c.id, a.id, "implies")
    result = neighborhood(db, a.id, depth=10)
    assert result.depths == {a.id: 0, b.id: 1, c.id: 1}
    assert len(result.edges) == 3
    alone = neighborhood(db, lone.id)
    assert (alone.depths, alone.edges) == ({lone.id: 0}, [])


def cause_fixture(db, because_of_c2=("c1",), link_c1=True, link_c2=True, same_question=False):
    channel = make_channel(db, 3100)
    post, extraction = make_extraction(db, channel, 1)
    extraction.data = {
        "claims": [
            {"id": "c1", "kind": "forecast", "because": []},
            {"id": "c2", "kind": "forecast", "because": list(because_of_c2)},
        ]
    }
    db.flush()
    f1 = add_forecast(db, post, extraction, "c1", probability=0.7)
    f2 = add_forecast(db, post, extraction, "c2", probability=0.6)
    qb, qa = questions(db, 2)
    if link_c1:
        link_forecast(db, f1, qb, "same")
    if link_c2:
        link_forecast(db, f2, qb if same_question else qa, "same")
    return channel, post, qb, qa


def test_cause_edge_from_because_between_two_forecasts_with_questions(db):
    channel, post, qb, qa = cause_fixture(db)
    created = cause_edges(db, [post.id])
    assert len(created) == 1
    edge = created[0]
    assert (edge.from_id, edge.to_id, edge.kind) == (qb.id, qa.id, "cause")
    assert (edge.status, edge.channel_id, edge.post_id) == ("confirmed", channel.id, post.id)
    # Repeat: no duplicate and nothing new.
    assert cause_edges(db, [post.id]) == []
    assert len(all_edges(db)) == 1


def test_cause_edges_need_questions_on_both_sides(db):
    _, post, _, _ = cause_fixture(db, link_c1=False)
    assert cause_edges(db, [post.id]) == []
    assert all_edges(db) == []


def test_cause_edges_need_question_on_the_claim_itself(db):
    _, post, _, _ = cause_fixture(db, link_c2=False)
    assert cause_edges(db, [post.id]) == []


def test_cause_edges_same_question_makes_no_edge(db):
    _, post, _, _ = cause_fixture(db, same_question=True)
    assert cause_edges(db, [post.id]) == []
    assert all_edges(db) == []


def test_cause_edges_ignore_unknown_ids_and_bad_because(db):
    _, post, _, _ = cause_fixture(db, because_of_c2=("c9", 5, None, "c1"))
    assert len(cause_edges(db, [post.id])) == 1


def test_cause_edges_only_current_extraction_and_only_asked_posts(db):
    channel, post, qb, qa = cause_fixture(db)
    other_post, other = make_extraction(db, channel, 2, is_current=False)
    other.data = {"claims": [{"id": "c2", "kind": "forecast", "because": ["c1"]}]}
    db.flush()
    f1 = add_forecast(db, other_post, other, "c1", probability=0.5)
    f2 = add_forecast(db, other_post, other, "c2", probability=0.5)
    link_forecast(db, f1, qa, "same")
    link_forecast(db, f2, qb, "same")
    assert cause_edges(db, [other_post.id]) == []  # not current
    assert cause_edges(db, []) == []
    assert len(cause_edges(db, [post.id, other_post.id])) == 1


def test_cause_edges_do_not_bring_back_rejected_edge(db):
    _, post, qb, qa = cause_fixture(db)
    (edge,) = cause_edges(db, [post.id])
    edge.status = "rejected"
    db.flush()
    assert cause_edges(db, [post.id]) == []
    assert all_edges(db)[0].status == "rejected"


def logic_edge(db, a, b, kind, confirm=True):
    edge = add_edge(db, a.id, b.id, kind)
    if confirm:
        confirm_edge(db, edge)
    return edge


def targets(db, question):
    return sorted((c.question.id, c.outcome) for c in consequences(db, question) if c.question)


def test_implies_yes_goes_forward_and_no_goes_back(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "implies")
    set_question_outcome(db, a, "yes")
    assert targets(db, a) == [(b.id, "yes")]
    set_question_outcome(db, a, "no")
    assert targets(db, a) == []  # A = no says nothing about B
    set_question_outcome(db, a, None)
    set_question_outcome(db, b, "no")
    assert targets(db, b) == [(a.id, "no")]
    set_question_outcome(db, b, "yes")
    assert targets(db, b) == []  # B = yes says nothing about A
    set_question_outcome(db, b, "void")
    assert targets(db, b) == []


def test_excludes_yes_gives_no_on_the_other_side_both_ways(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "excludes")
    set_question_outcome(db, a, "yes")
    assert targets(db, a) == [(b.id, "no")]
    set_question_outcome(db, a, None)
    set_question_outcome(db, b, "yes")
    assert targets(db, b) == [(a.id, "no")]
    set_question_outcome(db, b, "no")
    assert targets(db, b) == []


def test_unconfirmed_edges_give_no_consequences(db):
    a, b, c = questions(db, 3)
    logic_edge(db, a, b, "implies", confirm=False)
    rejected = logic_edge(db, a, c, "excludes", confirm=False)
    reject_edge(db, rejected)
    set_question_outcome(db, a, "yes")
    assert consequences(db, a) == []


def test_target_with_outcome_is_not_suggested(db):
    a, b, c = questions(db, 3)
    logic_edge(db, a, b, "implies")
    logic_edge(db, a, c, "implies")
    set_question_outcome(db, b, "yes")  # already applied
    set_question_outcome(db, c, "no")  # another outcome: a conflict is not forced
    set_question_outcome(db, a, "yes")
    assert consequences(db, a) == []


def test_question_without_outcome_or_merged_has_no_consequences(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "implies")
    assert consequences(db, a) == []
    set_question_outcome(db, a, "yes")
    a.merged_into_id = b.id
    assert consequences(db, a) == []


def test_same_target_and_outcome_is_suggested_once(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "implies")
    logic_edge(db, a, b, "excludes")  # yes -> no for B: the opposite suggestion stays too
    set_question_outcome(db, a, "yes")
    assert targets(db, a) == [(b.id, "no"), (b.id, "yes")]


def condition_fixture(db, outcome="no"):
    """Condition question C -> question Q; channel 1 has a conditional forecast on Q, channel 2
    has one, channel 1 also has a forecast without a condition."""
    c, q = questions(db, 2)
    channel = make_channel(db, 3200)
    other = make_channel(db, 3201)
    post, extraction = make_extraction(db, channel, 1)
    f_cond = add_forecast(db, post, extraction, "c1", probability=0.6, condition="если C")
    f_plain = add_forecast(db, post, extraction, "c2", probability=0.5)
    post2, extraction2 = make_extraction(db, other, 1)
    f_other = add_forecast(db, post2, extraction2, "c1", probability=0.4, condition="если C")
    for forecast in (f_cond, f_plain, f_other):
        link_forecast(db, forecast, q, "same")
    add_edge(db, c.id, q.id, "condition", channel_id=channel.id, post_id=post.id)
    if outcome:
        set_question_outcome(db, c, outcome)
    return c, q, f_cond, f_plain, f_other


def test_failed_condition_suggests_void_only_for_the_channel_of_the_edge(db):
    c, q, f_cond, f_plain, f_other = condition_fixture(db)
    items = consequences(db, c)
    assert [(i.forecast.id, i.outcome) for i in items] == [(f_cond.id, "void")]
    assert items[0].question is None
    assert void_offer(db, f_cond) is not None
    assert void_offer(db, f_plain) is None
    assert void_offer(db, f_other) is None


def test_true_or_open_condition_suggests_nothing(db):
    c, q, f_cond, _, _ = condition_fixture(db, outcome="yes")
    assert consequences(db, c) == []
    assert void_offer(db, f_cond) is None
    set_question_outcome(db, c, None)
    assert consequences(db, c) == []


def test_applied_condition_void_is_not_suggested_again_and_survives_question_outcome(db):
    c, q, f_cond, f_plain, f_other = condition_fixture(db)
    apply_condition_void(db, f_cond, NOW)
    assert (f_cond.condition_void, f_cond.outcome, f_cond.resolved_at) == (True, "void", NOW)
    assert consequences(db, c) == []
    assert void_offer(db, f_cond) is None
    with pytest.raises(ValueError):
        apply_condition_void(db, f_cond)
    set_question_outcome(db, q, "yes")
    assert (f_cond.outcome, f_plain.outcome, f_other.outcome) == ("void", "yes", "yes")


def test_apply_condition_void_without_offer_changes_nothing(db):
    _, _, f_cond, f_plain, f_other = condition_fixture(db)
    for forecast in (f_plain, f_other):
        with pytest.raises(ValueError):
            apply_condition_void(db, forecast)
        assert (forecast.condition_void, forecast.outcome) == (False, None)


def test_condition_forecast_resolved_yes_no_or_hidden_is_not_offered(db):
    c, q, f_cond, _, _ = condition_fixture(db)
    f_cond.outcome = "yes"
    assert consequences(db, c) == []
    f_cond.outcome = None
    db.get(Extraction, f_cond.extraction_id).is_current = False
    db.flush()
    assert consequences(db, c) == []


def stance(db, channel, n, question, probability, polarity="same", days=0, **post_fields):
    """A forecast of `channel` on `question` in its own post `n`, `days` after the default date."""
    post, extraction = make_extraction(db, channel, n)
    post.date = post.date + timedelta(days=days)
    for key, value in post_fields.items():
        setattr(post, key, value)
    forecast = add_forecast(db, post, extraction, "c1", probability=probability)
    link_forecast(db, forecast, question, polarity)
    return forecast


def pair_report(db, channel):
    return [
        (i.kind, i.first.id, i.second.id, i.first_p, i.second_p)
        for i in author_consistency(db, channel.id)
    ]


def test_excludes_sum_above_limit_is_found_and_exactly_limit_is_not(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "excludes")
    bad = make_channel(db, 3300)
    stance(db, bad, 1, a, 0.7)
    stance(db, bad, 2, b, 0.6)
    edge_case = make_channel(db, 3301)
    stance(db, edge_case, 1, a, 0.6)
    stance(db, edge_case, 2, b, 0.6)  # 1.2 is not above 1.2
    assert pair_report(db, bad) == [("excludes", a.id, b.id, 0.7, 0.6)]
    found = author_consistency(db, bad.id)[0]
    assert (found.limit, found.excess) == (EXCLUDES_SUM_MAX, 0.1)
    assert (found.first.text, found.second.text) == (a.text, b.text)
    assert pair_report(db, edge_case) == []


def test_excludes_is_symmetric_and_reported_once(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "excludes")
    logic_edge(db, b, a, "excludes")
    channel = make_channel(db, 3302)
    stance(db, channel, 1, a, 0.9)
    stance(db, channel, 2, b, 0.8)
    assert pair_report(db, channel) == [("excludes", a.id, b.id, 0.9, 0.8)]


def test_implies_gap_above_limit_is_found_and_below_is_not(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "implies")
    bad = make_channel(db, 3303)
    stance(db, bad, 1, a, 0.8)
    stance(db, bad, 2, b, 0.5)
    fine = make_channel(db, 3304)
    stance(db, fine, 1, a, 0.6)
    stance(db, fine, 2, b, 0.5)
    exact = make_channel(db, 3305)
    stance(db, exact, 1, a, 0.7)
    stance(db, exact, 2, b, 0.5)  # a gap of exactly 0.2 is not above 0.2
    reverse = make_channel(db, 3306)
    stance(db, reverse, 1, a, 0.3)
    stance(db, reverse, 2, b, 0.9)  # B likelier than A is consistent
    assert pair_report(db, bad) == [("implies", a.id, b.id, 0.8, 0.5)]
    for channel in (fine, exact, reverse):
        assert pair_report(db, channel) == []


def test_opposite_polarity_is_adjusted_before_comparing(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "excludes")
    channel = make_channel(db, 3307)
    stance(db, channel, 1, a, 0.7)
    stance(db, channel, 2, b, 0.4, polarity="opposite")  # p(B) = 0.6
    assert pair_report(db, channel) == [("excludes", a.id, b.id, 0.7, 0.6)]
    clean = make_channel(db, 3308)
    stance(db, clean, 1, a, 0.7)
    stance(db, clean, 2, b, 0.6, polarity="opposite")  # p(B) = 0.4
    assert pair_report(db, clean) == []


def test_only_the_latest_forecast_counts_and_repeats_do_not_add_up(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "excludes")
    channel = make_channel(db, 3309)
    stance(db, channel, 1, a, 0.9, days=0)
    stance(db, channel, 2, a, 0.3, days=5)  # the latest on A
    stance(db, channel, 3, b, 0.8, days=1)
    assert pair_report(db, channel) == []  # 0.3 + 0.8 is fine, 0.9 + 0.8 is not counted
    stance(db, channel, 4, a, 0.9, days=9)
    assert pair_report(db, channel) == [("excludes", a.id, b.id, 0.9, 0.8)]


def test_pairs_need_confirmed_edge_and_positions_on_both_questions(db):
    a, b, c = questions(db, 3)
    logic_edge(db, a, b, "excludes", confirm=False)
    rejected = logic_edge(db, a, c, "excludes", confirm=False)
    reject_edge(db, rejected)
    channel = make_channel(db, 3310)
    stance(db, channel, 1, a, 0.9)
    stance(db, channel, 2, b, 0.9)
    stance(db, channel, 3, c, 0.9)
    assert pair_report(db, channel) == []  # suggested and rejected edges are not checked
    lonely = make_channel(db, 3311)
    logic_edge(db, b, c, "excludes")
    stance(db, lonely, 1, b, 0.9)  # no position on c
    assert pair_report(db, lonely) == []


def test_other_channels_foreign_posts_and_hidden_forecasts_are_ignored(db):
    a, b = questions(db, 2)
    logic_edge(db, a, b, "excludes")
    channel, other = make_channel(db, 3312), make_channel(db, 3313)
    stance(db, channel, 1, a, 0.9)
    stance(db, other, 1, b, 0.9)  # another channel's position on B
    assert pair_report(db, channel) == []
    origin, _ = make_extraction(db, other, 2)
    stance(db, channel, 2, b, 0.9, origin_post_id=origin.id)  # a repost is not an own post
    assert pair_report(db, channel) == []
    post, old = make_extraction(db, channel, 3, is_current=False)
    hidden = add_forecast(db, post, old, "c1", probability=0.9)
    link_forecast(db, hidden, b, "same")  # not current and without an outcome: hidden
    assert pair_report(db, channel) == []
    hidden.outcome = "yes"  # with an outcome it is visible
    assert pair_report(db, channel) == [("excludes", a.id, b.id, 0.9, 0.9)]


def test_merged_question_edges_follow_the_target(db):
    a, b, c = questions(db, 3)
    logic_edge(db, a, c, "excludes")
    channel = make_channel(db, 3315)
    stance(db, channel, 1, a, 0.9)
    stance(db, channel, 2, c, 0.8)
    merge_questions(db, c, b)
    assert pair_report(db, channel) == [("excludes", a.id, b.id, 0.9, 0.8)]


def test_channel_without_questions_has_no_findings(db):
    channel = make_channel(db, 3314)
    assert author_consistency(db, channel.id) == []
