import json
import logging
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select

from core.db.models import Channel, Forecast, Post, Prompt, Question, QuestionEdge, Setting
from core.db.settings import set_setting
from core.llm_gateway import (
    BudgetExceeded,
    LLMAuthError,
    LLMBadResponse,
    LLMError,
    LLMRejected,
    LLMResult,
    PeakHoursDeferred,
)
from core.questions.candidates import MAX_LINK_ATTEMPTS
from core.questions.link import (
    FORECAST_LINK_BATCH,
    FORECAST_LINK_CALLS_PER_TICK,
    LinkSchemaError,
    apply_links,
    build_link_input,
    forecast_link_step,
    parse_links,
)
from core.questions.store import create_question, link_forecast, set_question_outcome
from tests.test_forecasts import add_forecast, make_channel, make_extraction

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)
TEXT = "Курс доллара превысит 100 рублей"
_counter = {"n": 0}


class FakeLLM:
    """`script` items are used in turn: an answer dict, an exception, a callable taking the
    parsed input and returning an answer, or None (an answer without links)."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0) if self.script else None
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(json.loads(kwargs["user"]))
        if item is None:
            item = {"links": []}
        return LLMResult(text="", data=item, cost_usd=0.01, model="fake")


def _bad():
    return LLMBadResponse("не JSON")


def _prompt(db):
    if db.scalar(select(Prompt).where(Prompt.kind == "forecast_link", Prompt.is_active)) is None:
        db.add(
            Prompt(kind="forecast_link", version=9001, text="ПРОМПТ ПРИВЯЗКИ JSON", is_active=True)
        )
        db.flush()


@pytest.fixture
def on(db):
    set_setting(db, "forecast_link_enabled", True)
    _prompt(db)


def _forecast(db, n, days_ago=1, backfill=False, text=TEXT, **kw) -> Forecast:
    _counter["n"] += 1
    channel = make_channel(db, 70000 + _counter["n"])
    post, extraction = make_extraction(db, channel, n)
    post.date = NOW - timedelta(days=days_ago)
    post.is_backfill = backfill
    db.flush()
    return add_forecast(db, post, extraction, "c1", text=text, **kw)


def _question(db, text=TEXT, deadline=None) -> Question:
    return create_question(db, text, deadline=deadline)


def _link(forecast_id, match=None, polarity="same", new=None):
    return {"forecast_id": forecast_id, "match": match, "polarity": polarity, "new": new}


def _new(text="Доллар превысит 100 рублей", criterion=None, deadline=None):
    return {"text": text, "criterion": criterion, "deadline": deadline}


def _count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def _by_ids(links):
    """A script item answering with `links` built from the input forecast ids in order."""
    return lambda data: {"links": links(data["forecasts"])}


# --- switch ------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["missing", False, "yes", 1])
def test_disabled_step_makes_no_call_and_changes_nothing(db, value):
    _prompt(db)
    if value == "missing":
        db.execute(delete(Setting).where(Setting.key == "forecast_link_enabled"))
    else:
        set_setting(db, "forecast_link_enabled", value)
    f = _forecast(db, 1)
    llm = FakeLLM(_by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=_new())]))

    assert forecast_link_step(db, llm, now=NOW) == 0

    assert llm.calls == []
    db.refresh(f)
    assert f.question_id is None and f.link_attempts == 0
    assert _count(db, Question) == 0


# --- input -------------------------------------------------------------------------------------


def test_input_has_forecast_fields_and_candidates(db):
    q = _question(db, deadline=date(2026, 12, 31))
    f = _forecast(db, 1, deadline=date(2026, 12, 31), criterion="Курс ЦБ")
    _question(db, "Выборы президента состоятся в марте")

    data = build_link_input(db, [f], NOW)

    assert data == {
        "forecasts": [
            {
                "forecast_id": f.id,
                "text": TEXT,
                "criterion": "Курс ЦБ",
                "deadline": "2026-12-31",
                "candidates": [
                    {
                        "question_id": q.id,
                        "text": TEXT,
                        "criterion": None,
                        "deadline": "2026-12-31",
                    }
                ],
            }
        ]
    }


def test_step_sends_json_as_user_and_prompt_as_system(db, on):
    f = _forecast(db, 1)
    llm = FakeLLM(None)

    forecast_link_step(db, llm, now=NOW)

    call = llm.calls[0]
    assert call["purpose"] == "forecast_link" and call["priority"] == "daily"
    assert call["system"] == "ПРОМПТ ПРИВЯЗКИ JSON" and call["items"] == 1
    assert json.loads(call["user"])["forecasts"][0]["forecast_id"] == f.id


# --- linking -----------------------------------------------------------------------------------


def test_match_links_to_the_candidate_with_polarity(db, on):
    q = _question(db)
    f = _forecast(db, 1)
    llm = FakeLLM(_by_ids(lambda fs: [_link(fs[0]["forecast_id"], q.id, "opposite")]))

    assert forecast_link_step(db, llm, now=NOW) == 1

    db.refresh(f)
    assert (f.question_id, f.polarity, f.link_attempts) == (q.id, "opposite", 0)
    assert _count(db, Question) == 1


def test_new_creates_a_question_and_links(db, on):
    f = _forecast(db, 1)
    new = _new("Доллар превысит 100 рублей", "Курс ЦБ", "2026-12-31")
    llm = FakeLLM(_by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=new)]))

    assert forecast_link_step(db, llm, now=NOW) == 1

    db.refresh(f)
    q = db.get(Question, f.question_id)
    assert (q.text, q.criterion, q.deadline) == (
        "Доллар превысит 100 рублей",
        "Курс ЦБ",
        date(2026, 12, 31),
    )
    assert f.polarity == "same"


def test_match_is_taken_when_match_and_new_come_together(db, on):
    q = _question(db)
    f = _forecast(db, 1)
    llm = FakeLLM(_by_ids(lambda fs: [_link(fs[0]["forecast_id"], q.id, new=_new())]))

    forecast_link_step(db, llm, now=NOW)

    db.refresh(f)
    assert f.question_id == q.id
    assert _count(db, Question) == 1


def test_match_not_among_candidates_is_dropped(db, on, caplog):
    stranger = _question(db, "Выборы президента состоятся в марте")
    f = _forecast(db, 1)
    llm = FakeLLM(_by_ids(lambda fs: [_link(fs[0]["forecast_id"], stranger.id)]))

    with caplog.at_level(logging.WARNING):
        assert forecast_link_step(db, llm, now=NOW) == 0

    db.refresh(f)
    assert f.question_id is None and f.link_attempts == 1
    assert "not its candidate" in caplog.text


def test_foreign_match_with_a_valid_new_uses_the_new_question(db, on):
    stranger = _question(db, "Выборы президента состоятся в марте")
    f = _forecast(db, 1)
    llm = FakeLLM(_by_ids(lambda fs: [_link(fs[0]["forecast_id"], stranger.id, new=_new())]))

    assert forecast_link_step(db, llm, now=NOW) == 1

    db.refresh(f)
    assert f.question_id not in (None, stranger.id)


def test_candidate_of_another_forecast_is_not_accepted(db, on):
    q = _question(db, "Выборы президента состоятся в марте")
    a = _forecast(db, 1, text="Выборы президента состоятся в марте")
    b = _forecast(db, 2, text="Нефть подорожает до 120 долларов за баррель")

    def answer(fs):
        return [_link(f["forecast_id"], q.id) for f in fs]

    forecast_link_step(db, FakeLLM(_by_ids(answer)), now=NOW)

    db.refresh(a)
    db.refresh(b)
    assert a.question_id == q.id
    assert b.question_id is None and b.link_attempts == 1


def test_foreign_forecast_id_is_dropped(db, on, caplog):
    f = _forecast(db, 1)
    other = _forecast(db, 2, backfill=True)  # a history forecast: not in the first (flow) batch
    answer = _by_ids(
        lambda fs: [
            _link(other.id, new=_new()),
            _link(10**9, new=_new()),
            _link(fs[0]["forecast_id"], new=_new()),
        ]
    )

    with caplog.at_level(logging.WARNING):
        assert forecast_link_step(db, FakeLLM(answer, None), now=NOW) == 1

    db.refresh(f)
    db.refresh(other)
    assert f.question_id is not None
    assert other.question_id is None
    assert _count(db, Question) == 1
    assert "not in the input" in caplog.text


def test_two_equal_new_questions_make_one_question(db, on):
    a = _forecast(db, 1)
    b = _forecast(db, 2)
    answer = _by_ids(
        lambda fs: [
            _link(
                fs[0]["forecast_id"],
                new=_new("Доллар  превысит 100 рублей", deadline="2026-12-31"),
            ),
            _link(
                fs[1]["forecast_id"],
                polarity="opposite",
                new=_new("доллар превысит 100 рублей", deadline="2026-12-31"),
            ),
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 2

    db.refresh(a)
    db.refresh(b)
    assert a.question_id == b.question_id and _count(db, Question) == 1
    assert {a.polarity, b.polarity} == {"same", "opposite"}


def test_new_questions_with_different_deadlines_stay_two(db, on):
    _forecast(db, 1)
    _forecast(db, 2)
    answer = _by_ids(
        lambda fs: [
            _link(fs[0]["forecast_id"], new=_new(deadline="2026-12-31")),
            _link(fs[1]["forecast_id"], new=_new(deadline="2027-12-31")),
        ]
    )

    forecast_link_step(db, FakeLLM(answer), now=NOW)

    assert _count(db, Question) == 2


def test_empty_new_text_and_unknown_polarity_are_dropped(db, on):
    a = _forecast(db, 1)
    b = _forecast(db, 2)
    answer = _by_ids(
        lambda fs: [
            _link(fs[0]["forecast_id"], new=_new("   ")),
            _link(fs[1]["forecast_id"], polarity="maybe", new=_new()),
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 0

    db.refresh(a)
    db.refresh(b)
    assert a.question_id is None and b.question_id is None
    assert (a.link_attempts, b.link_attempts) == (1, 1)
    assert _count(db, Question) == 0


def test_bad_deadline_of_a_new_question_becomes_empty(db, on):
    f = _forecast(db, 1)
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=_new(deadline="к концу года"))])

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    db.refresh(f)
    assert db.get(Question, f.question_id).deadline is None


def test_question_outcome_goes_to_the_forecast_with_polarity(db, on):
    q = _question(db)
    set_question_outcome(db, q, "yes", now=NOW)
    f = _forecast(db, 1)
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], q.id, "opposite")])

    forecast_link_step(db, FakeLLM(answer), now=NOW)

    db.refresh(f)
    assert (f.question_id, f.outcome) == (q.id, "no")


def test_forecast_outcome_goes_to_the_new_question(db, on):
    f = _forecast(db, 1, outcome="yes", resolved_at=NOW)
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=_new())])

    forecast_link_step(db, FakeLLM(answer), now=NOW)

    db.refresh(f)
    assert db.get(Question, f.question_id).outcome == "yes"


def test_forecast_the_model_did_not_answer_gets_an_attempt(db, on):
    a = _forecast(db, 1, days_ago=1)
    b = _forecast(db, 2, days_ago=2)
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=_new())])

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    db.refresh(a)
    db.refresh(b)
    assert (a.link_attempts, b.link_attempts) == (0, 1)


def test_linked_forecasts_are_not_picked_again(db, on):
    _forecast(db, 1)
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=_new())])
    llm = FakeLLM(answer)

    assert forecast_link_step(db, llm, now=NOW) == 1
    assert forecast_link_step(db, llm, now=NOW) == 0

    assert len(llm.calls) == 1


def test_parse_rejects_a_wrong_shape():
    for data in (None, [], {"links": "x"}, {"other": []}):
        with pytest.raises(LinkSchemaError):
            parse_links(data, {"forecasts": []})


def test_apply_links_skips_a_forecast_outside_the_batch(db):
    f = _forecast(db, 1)
    other = _forecast(db, 2)
    parsed = parse_links(
        {"links": [_link(f.id, new=_new()), _link(other.id, new=_new("Другое событие"))]},
        {
            "forecasts": [
                {"forecast_id": f.id, "candidates": []},
                {"forecast_id": other.id, "candidates": []},
            ]
        },
    )

    assert apply_links(db, parsed, [f]) == {f.id}
    assert other.question_id is None


# --- batches, priority, limits -----------------------------------------------------------------


def test_flow_goes_first_with_daily_then_history_with_backfill(db, on):
    flow = _forecast(db, 1, days_ago=5)
    hist = _forecast(db, 2, days_ago=1, backfill=True)
    llm = FakeLLM(None, None)

    forecast_link_step(db, llm, now=NOW)

    assert [c["priority"] for c in llm.calls] == ["daily", "backfill"]
    assert [f["forecast_id"] for f in json.loads(llm.calls[0]["user"])["forecasts"]] == [flow.id]
    assert [f["forecast_id"] for f in json.loads(llm.calls[1]["user"])["forecasts"]] == [hist.id]


def test_at_most_two_calls_of_fifteen_forecasts_per_tick(db, on):
    forecasts = [_forecast(db, n, days_ago=1 + n // 100) for n in range(1, 41)]
    llm = FakeLLM(None, None, None)

    forecast_link_step(db, llm, now=NOW)

    assert len(llm.calls) == FORECAST_LINK_CALLS_PER_TICK == 2
    sent = [[f["forecast_id"] for f in json.loads(c["user"])["forecasts"]] for c in llm.calls]
    assert [len(s) for s in sent] == [FORECAST_LINK_BATCH, FORECAST_LINK_BATCH]
    assert not set(sent[0]) & set(sent[1])  # the second call takes other forecasts
    untouched = [f for f in forecasts if f.id not in sent[0] + sent[1]]
    for f in untouched:
        db.refresh(f)
        assert f.link_attempts == 0


def test_second_call_sees_the_question_the_first_one_created(db, on):
    for n in range(1, FORECAST_LINK_BATCH + 2):
        _forecast(db, n, days_ago=1 + n)
    first = _by_ids(lambda fs: [_link(f["forecast_id"], new=_new(TEXT)) for f in fs])
    seen: list[dict] = []

    def second(data):
        seen.append(data)
        return {"links": []}

    forecast_link_step(db, FakeLLM(first, second), now=NOW)

    candidates = seen[0]["forecasts"][0]["candidates"]
    assert len(candidates) == 1 and candidates[0]["text"] == TEXT


# --- failures ----------------------------------------------------------------------------------


def test_two_unusable_answers_count_an_attempt_for_all_and_stop_paying(db, on):
    fs = [_forecast(db, n, days_ago=n) for n in range(1, 4)]
    llm = FakeLLM(_bad(), {"no": "links"}, _bad(), _bad(), _bad())

    # Tick 1: two unusable answers (one retry) -> one attempt for every forecast; the same
    # forecasts are not offered again in this tick.
    assert forecast_link_step(db, llm, now=NOW) == 0
    assert len(llm.calls) == 2
    for f in fs:
        db.refresh(f)
        assert f.link_attempts == 1

    # Tick 2: the second failure exhausts the attempts.
    assert forecast_link_step(db, llm, now=NOW) == 0
    assert len(llm.calls) == 4
    for f in fs:
        db.refresh(f)
        assert f.link_attempts == MAX_LINK_ATTEMPTS

    # Tick 3: nothing is picked, no call.
    assert forecast_link_step(db, llm, now=NOW) == 0
    assert len(llm.calls) == 4
    assert _count(db, Question) == 0


def test_rejected_request_counts_an_attempt_without_retry(db, on):
    f = _forecast(db, 1)
    llm = FakeLLM(LLMRejected("Запрос отклонён (HTTP 400): x"))

    assert forecast_link_step(db, llm, now=NOW) == 0

    assert len(llm.calls) == 1
    db.refresh(f)
    assert f.link_attempts == 1


@pytest.mark.parametrize(
    "error",
    [BudgetExceeded("лимит"), PeakHoursDeferred("пик"), LLMAuthError("ключ"), LLMError("сеть")],
)
def test_gateway_errors_propagate_nothing_written_and_not_counted(db, on, error):
    f = _forecast(db, 1)
    llm = FakeLLM(error)

    with pytest.raises(type(error)):
        forecast_link_step(db, llm, now=NOW)

    db.refresh(f)
    assert f.question_id is None and f.link_attempts == 0
    assert _count(db, Question) == 0


def test_budget_after_an_unusable_answer_does_not_count_either(db, on):
    f = _forecast(db, 1)
    llm = FakeLLM(_bad(), BudgetExceeded("лимит"))

    with pytest.raises(BudgetExceeded):
        forecast_link_step(db, llm, now=NOW)

    db.refresh(f)
    assert f.link_attempts == 0


def test_budget_on_history_keeps_the_flow_already_linked(db, on):
    flow = _forecast(db, 1, days_ago=5)
    hist = _forecast(db, 2, days_ago=1, backfill=True)
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=_new())])
    llm = FakeLLM(answer, BudgetExceeded("лимит"))

    with pytest.raises(BudgetExceeded):
        forecast_link_step(db, llm, now=NOW)

    assert [c["priority"] for c in llm.calls] == ["daily", "backfill"]
    db.refresh(flow)
    db.refresh(hist)
    assert flow.question_id is not None and flow.link_attempts == 0
    assert hist.question_id is None and hist.link_attempts == 0


def test_history_is_linked_with_backfill_priority(db, on):
    hist = _forecast(db, 1, backfill=True)
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=_new())])
    llm = FakeLLM(answer)

    assert forecast_link_step(db, llm, now=NOW) == 1

    assert llm.calls[0]["priority"] == "backfill"
    db.refresh(hist)
    assert hist.question_id is not None


def test_forecasts_of_rejected_channel_are_not_sent(db, on):
    f = _forecast(db, 1)
    db.get(Channel, db.get(Post, f.post_id).channel_id).status = "rejected"
    db.flush()
    llm = FakeLLM(None)

    assert forecast_link_step(db, llm, now=NOW) == 0
    assert llm.calls == []


# --- v2: conditions and relations --------------------------------------------------------------

CONDITION = "Иран закроет Ормузский пролив"
CAUSE_CLAIMS = {
    "claims": [
        {"id": "c1", "kind": "forecast", "because": []},
        {"id": "c2", "kind": "forecast", "because": ["c1"]},
    ]
}


def _edges(db, kind=None) -> list[QuestionEdge]:
    stmt = select(QuestionEdge).order_by(QuestionEdge.id)
    if kind:
        stmt = stmt.where(QuestionEdge.kind == kind)
    return list(db.scalars(stmt))


def _with_condition(link, condition):
    return {**link, "condition": condition}


def _because_post(db, tg_id):
    """A post with forecasts c1 and c2, where c2 relies on c1 (`because`)."""
    channel = make_channel(db, tg_id)
    post, extraction = make_extraction(db, channel, 1)
    extraction.data = CAUSE_CLAIMS
    db.flush()
    f1 = add_forecast(db, post, extraction, "c1", text="Иран закроет Ормузский пролив")
    f2 = add_forecast(db, post, extraction, "c2", text="Нефть подорожает")
    return channel, post, f1, f2


def test_input_has_condition_and_its_candidates_only_for_forecasts_with_condition(db):
    cq = _question(db, CONDITION)
    plain = _forecast(db, 1)
    conditional = _forecast(db, 2, text="Нефть подорожает", condition=CONDITION)

    data = build_link_input(db, [plain, conditional], NOW)

    first, second = data["forecasts"]
    assert "condition" not in first and "condition_candidates" not in first
    assert second["condition"] == CONDITION
    assert [c["question_id"] for c in second["condition_candidates"]] == [cq.id]
    assert set(second["condition_candidates"][0]) == {
        "question_id",
        "text",
        "criterion",
        "deadline",
    }
    # The candidates of the forecast text and of the condition text are separate lists.
    assert second["candidates"] == []


def test_condition_matched_to_a_candidate_makes_a_confirmed_edge(db, on):
    cq = _question(db, CONDITION)
    f = _forecast(db, 1, text="Нефть подорожает", condition=CONDITION)
    answer = _by_ids(
        lambda fs: [
            _with_condition(
                _link(fs[0]["forecast_id"], new=_new("Нефть подорожает")),
                {"match": fs[0]["condition_candidates"][0]["question_id"], "new": None},
            )
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    db.refresh(f)
    (edge,) = _edges(db)
    assert (edge.from_id, edge.to_id, edge.kind) == (cq.id, f.question_id, "condition")
    assert edge.status == "confirmed" and edge.decided_at is not None
    assert edge.post_id == f.post_id
    assert edge.channel_id == db.get(Post, f.post_id).channel_id
    assert _count(db, Question) == 2


def test_condition_without_a_match_creates_a_new_question(db, on):
    f = _forecast(db, 1, text="Нефть подорожает", condition=CONDITION)
    answer = _by_ids(
        lambda fs: [
            _with_condition(
                _link(fs[0]["forecast_id"], new=_new("Нефть подорожает")),
                {"match": None, "new": _new(CONDITION, deadline="2026-09-01")},
            )
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    db.refresh(f)
    cq = db.scalar(select(Question).where(Question.text == CONDITION))
    assert cq is not None and cq.deadline == date(2026, 9, 1) and cq.outcome is None
    (edge,) = _edges(db)
    assert (edge.from_id, edge.to_id, edge.kind, edge.status) == (
        cq.id,
        f.question_id,
        "condition",
        "confirmed",
    )
    # The forecast itself is linked to its own question, not to the condition question.
    assert f.question_id != cq.id


def test_condition_match_of_a_foreign_question_is_dropped(db, on, caplog):
    own = _question(db, "Нефть подорожает")  # a candidate of the forecast text only
    other = _question(db, "Выборы президента состоятся в марте")
    f = _forecast(db, 1, text="Нефть подорожает", condition=CONDITION)
    assert build_link_input(db, [f], NOW)["forecasts"][0]["condition_candidates"] == []
    caplog.set_level(logging.WARNING)
    for bad in (own.id, other.id, "5", True, 99999):
        answer = _by_ids(
            lambda fs, bad=bad: [
                _with_condition(
                    _link(fs[0]["forecast_id"], match=own.id),
                    {"match": bad, "new": None},
                )
            ]
        )
        f.question_id = None
        f.polarity = None
        db.flush()

        assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    assert _edges(db) == []
    assert "condition match" in caplog.text
    db.refresh(f)
    assert f.question_id == own.id


def test_bad_condition_match_falls_back_to_a_valid_new(db, on):
    _question(db, CONDITION)
    other = _question(db, "Выборы президента состоятся в марте")
    f = _forecast(db, 1, text="Нефть подорожает", condition=CONDITION)
    answer = _by_ids(
        lambda fs: [
            _with_condition(
                _link(fs[0]["forecast_id"], new=_new("Нефть подорожает")),
                {"match": other.id, "new": _new("Иран перекроет пролив")},
            )
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    (edge,) = _edges(db)
    assert db.get(Question, edge.from_id).text == "Иран перекроет пролив"
    db.refresh(f)
    assert edge.to_id == f.question_id


def test_condition_answer_for_a_forecast_without_condition_is_ignored(db, on, caplog):
    cq = _question(db, CONDITION)
    f = _forecast(db, 1, text="Нефть подорожает")
    caplog.set_level(logging.WARNING)
    answer = _by_ids(
        lambda fs: [
            _with_condition(
                _link(fs[0]["forecast_id"], new=_new("Нефть подорожает")),
                {"match": cq.id, "new": None},
            )
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    assert _edges(db) == []
    assert "condition not expected" in caplog.text
    db.refresh(f)
    assert f.question_id is not None


@pytest.mark.parametrize("condition", [{"match": None, "new": None}, {"new": _new("")}, "да", 5])
def test_unusable_condition_keeps_the_link(db, on, condition):
    _question(db, CONDITION)
    f = _forecast(db, 1, text="Нефть подорожает", condition=CONDITION)
    answer = _by_ids(
        lambda fs: [
            _with_condition(_link(fs[0]["forecast_id"], new=_new("Нефть подорожает")), condition)
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    assert _edges(db) == []
    db.refresh(f)
    assert f.question_id is not None and f.link_attempts == 0


def test_condition_equal_to_the_forecast_question_makes_no_edge_and_keeps_the_link(db, on):
    f = _forecast(db, 1, text="Нефть подорожает", condition="Нефть подорожает")
    answer = _by_ids(
        lambda fs: [
            _with_condition(
                _link(fs[0]["forecast_id"], new=_new("Нефть подорожает")),
                {"match": None, "new": _new("нефть  подорожает")},
            )
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    assert _edges(db) == []
    db.refresh(f)
    assert f.question_id is not None and _count(db, Question) == 1


def test_condition_edge_is_not_doubled_by_a_second_forecast_of_the_post(db, on):
    cq = _question(db, CONDITION)
    channel = make_channel(db, 79001)
    post, extraction = make_extraction(db, channel, 1)
    a = add_forecast(db, post, extraction, "c1", text="Нефть подорожает", condition=CONDITION)
    b = add_forecast(db, post, extraction, "c2", text="Нефть подорожает", condition=CONDITION)
    answer = _by_ids(
        lambda fs: [
            _with_condition(
                _link(f["forecast_id"], new=_new("Нефть подорожает")),
                {"match": f["condition_candidates"][0]["question_id"], "new": None},
            )
            for f in fs
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 2

    db.refresh(a)
    db.refresh(b)
    assert a.question_id == b.question_id
    (edge,) = _edges(db)  # same ends, kind and post: one edge
    assert (edge.from_id, edge.to_id) == (cq.id, a.question_id)


def test_relations_of_a_new_question_become_suggested_edges_to_candidates(db, on):
    similar = _question(db, "Курс доллара превысит 90 рублей")
    f = _forecast(db, 1)
    for kind in ("implies", "excludes", "refines"):
        f.question_id = None
        f.polarity = None
        db.flush()
        answer = _by_ids(
            lambda fs, kind=kind: [
                _link(
                    fs[0]["forecast_id"],
                    new={
                        **_new(f"Доллар превысит 100 рублей ({kind})"),
                        "relations": [{"question_id": similar.id, "kind": kind}],
                    },
                )
            ]
        )
        assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    edges = _edges(db)
    assert [e.kind for e in edges] == ["implies", "excludes", "refines"]
    for edge in edges:
        assert edge.status == "suggested" and edge.to_id == similar.id
        assert edge.post_id is None and edge.decided_at is None
    assert len({e.from_id for e in edges}) == 3  # from the new questions, not from the candidate


def test_foreign_question_and_kind_cause_in_relations_are_dropped(db, on, caplog):
    similar = _question(db, "Курс доллара превысит 90 рублей")
    stranger = _question(db, "Выборы президента состоятся в марте")
    f = _forecast(db, 1)
    caplog.set_level(logging.WARNING)
    relations = [
        {"question_id": stranger.id, "kind": "implies"},  # not a candidate of this forecast
        {"question_id": similar.id, "kind": "cause"},  # author's kind, not allowed
        {"question_id": similar.id, "kind": "condition"},
        {"question_id": similar.id, "kind": "bogus"},
        {"question_id": "x", "kind": "implies"},
        {"question_id": True, "kind": "implies"},
        "text",
        {"question_id": similar.id, "kind": "excludes"},
        {"question_id": similar.id, "kind": "excludes"},  # repeated
    ]
    new = {**_new("Доллар превысит 100 рублей"), "relations": relations}
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=new)])

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    (edge,) = _edges(db)
    assert (edge.kind, edge.to_id, edge.status) == ("excludes", similar.id, "suggested")
    assert "relation" in caplog.text
    db.refresh(f)
    assert f.question_id is not None


def test_relations_that_is_not_a_list_is_dropped_with_the_link_kept(db, on):
    _question(db, "Курс доллара превысит 90 рублей")
    new = {**_new("Доллар превысит 100 рублей"), "relations": "implies"}
    f = _forecast(db, 1)
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=new)])

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    assert _edges(db) == []
    db.refresh(f)
    assert f.question_id is not None


def test_relations_of_a_condition_question_use_the_condition_candidates(db, on):
    own = _question(db, "Нефть подорожает")  # candidate of the forecast, not of the condition
    ccand = _question(db, "Иран перекроет Ормузский пролив")
    f = _forecast(db, 1, text="Нефть подорожает", condition=CONDITION)
    new = {
        **_new(CONDITION),
        "relations": [
            {"question_id": own.id, "kind": "implies"},
            {"question_id": ccand.id, "kind": "refines"},
        ],
    }
    answer = _by_ids(
        lambda fs: [
            _with_condition(_link(fs[0]["forecast_id"], match=own.id), {"match": None, "new": new})
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    cq = db.scalar(select(Question).where(Question.text == CONDITION))
    assert [(e.from_id, e.to_id, e.status) for e in _edges(db, "refines")] == [
        (cq.id, ccand.id, "suggested")
    ]
    assert [e.kind for e in _edges(db)] == ["refines", "condition"]
    db.refresh(f)
    assert f.question_id == own.id


def test_relation_to_a_merged_question_is_skipped_without_failing(db):
    f = _forecast(db, 1)
    target = _question(db, "Курс доллара превысит 90 рублей")
    target.merged_into_id = _question(db, "Другой").id
    db.flush()
    new = {
        **_new("Доллар превысит 100 рублей"),
        "relations": [{"question_id": target.id, "kind": "implies"}],
    }
    link_input = {"forecasts": [{"forecast_id": f.id, "candidates": [{"question_id": target.id}]}]}
    parsed = parse_links({"links": [_link(f.id, new=new)]}, link_input)
    assert parsed[0].new.relations  # the parser keeps it: the candidate list is the check

    assert apply_links(db, parsed, [f]) == {f.id}

    assert _edges(db) == []


def test_v1_answer_without_new_fields_is_accepted():
    link_input = {"forecasts": [{"forecast_id": 1, "candidates": [{"question_id": 7}]}]}

    (link,) = parse_links({"links": [_link(1, match=7, polarity="opposite")]}, link_input)
    assert (link.match, link.polarity, link.new, link.condition) == (7, "opposite", None, None)
    (link,) = parse_links({"links": [_link(1, new=_new())]}, link_input)
    assert link.new.relations == () and link.condition is None


def test_cause_edges_are_made_for_the_posts_of_the_batch(db, on):
    channel, post, f1, f2 = _because_post(db, 79002)
    answer = _by_ids(
        lambda fs: [
            _link(fs[0]["forecast_id"], new=_new("Иран закроет Ормузский пролив")),
            _link(fs[1]["forecast_id"], new=_new("Нефть подорожает")),
        ]
    )

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 2

    db.refresh(f1)
    db.refresh(f2)
    (edge,) = _edges(db)
    assert (edge.from_id, edge.to_id, edge.kind, edge.status) == (
        f1.question_id,
        f2.question_id,
        "cause",
        "confirmed",
    )
    assert (edge.channel_id, edge.post_id) == (channel.id, post.id)


def test_cause_edge_appears_when_the_second_forecast_is_linked_in_a_later_batch(db, on):
    _, _, f1, f2 = _because_post(db, 79003)
    q1 = _question(db, "Иран закроет Ормузский пролив")
    link_forecast(db, f1, q1, "same")
    answer = _by_ids(lambda fs: [_link(fs[0]["forecast_id"], new=_new("Нефть подорожает"))])

    assert forecast_link_step(db, FakeLLM(answer), now=NOW) == 1

    db.refresh(f2)
    (edge,) = _edges(db)
    assert (edge.from_id, edge.to_id, edge.kind) == (q1.id, f2.question_id, "cause")


def test_no_cause_edges_when_nothing_is_linked(db, on):
    _because_post(db, 79004)

    assert forecast_link_step(db, FakeLLM(None), now=NOW) == 0

    assert _edges(db) == []
