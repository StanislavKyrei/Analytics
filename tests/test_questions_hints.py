import json
import logging
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from core.db.models import Forecast, Prompt, Question, Setting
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
from core.questions.hints import (
    EVIDENCE_MAX,
    NO_EVIDENCE_REASON,
    HintSchemaError,
    hint_evidence,
    outcome_hint_step,
    parse_hint,
)
from core.questions.store import create_question, link_forecast
from tests.test_forecasts import add_forecast, make_channel, make_extraction

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)
DEADLINE = date(2026, 6, 1)
QUESTION = "Центробанк снизит ключевую ставку"
_counter = {"n": 0}


class FakeLLM:
    """`script` items are used in turn: an answer dict, an exception or a callable taking the
    parsed input and returning an answer (None -> an unclear answer)."""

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
            item = {"outcome": "unclear", "post_ids": [], "reason": "нет данных"}
        return LLMResult(text="", data=item, cost_usd=0.01, model="fake-model")


def _bad():
    return LLMBadResponse("не JSON")


def _prompt(db):
    if db.scalar(select(Prompt).where(Prompt.kind == "outcome_hint", Prompt.is_active)) is None:
        db.add(
            Prompt(kind="outcome_hint", version=9001, text="ПРОМПТ ПОДСКАЗКИ JSON", is_active=True)
        )
        db.flush()


@pytest.fixture
def on(db):
    set_setting(db, "outcome_hint_enabled", True)
    _prompt(db)


def _post(db, text, days_ago, data=None, status="done", current=True):
    """A post with an extraction of `data` (`days_ago` before NOW) in a fresh channel."""
    _counter["n"] += 1
    channel = make_channel(db, 80000 + _counter["n"])
    channel.title = f"Канал {_counter['n']}"
    post, extraction = make_extraction(db, channel, _counter["n"], is_current=current)
    post.text = text
    post.date = NOW - timedelta(days=days_ago)
    post.status = status
    extraction.data = data if data is not None else {"summary": "итог", "claims": []}
    db.flush()
    return post, extraction


def _question(db, deadline=DEADLINE, forecast_days_ago=30, text=QUESTION, **kw) -> Question:
    """A question with one forecast in a post `forecast_days_ago` days before NOW."""
    question = create_question(db, text, deadline=deadline, **kw)
    post, extraction = _post(db, "Прогноз канала про что-то иное", forecast_days_ago)
    forecast = add_forecast(db, post, extraction, "c1", text="прогноз", probability=0.5)
    link_forecast(db, forecast, question, "same")
    db.flush()
    return question


def _evidence_post(db, days_ago=10, text="ЦБ снизил ключевую ставку до 15 процентов", **kw):
    return _post(db, text, days_ago, **kw)[0]


def _ids(evidence):
    return [e["post_id"] for e in evidence]


# --- switch ------------------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["missing", False, "yes", 1])
def test_disabled_step_makes_no_call_and_changes_nothing(db, value):
    _prompt(db)
    if value == "missing":
        db.execute(delete(Setting).where(Setting.key == "outcome_hint_enabled"))
    else:
        set_setting(db, "outcome_hint_enabled", value)
    question = _question(db)
    _evidence_post(db)
    llm = FakeLLM()

    assert outcome_hint_step(db, llm, now=NOW) == 0

    assert llm.calls == []
    db.refresh(question)
    assert question.hint is None and question.hint_at is None


# --- evidence ----------------------------------------------------------------------------------


def test_search_finds_a_post_by_the_words_of_the_question(db):
    question = _question(db)
    found = _evidence_post(db)
    _evidence_post(db, text="Футбол: сборная выиграла матч")

    assert _ids(hint_evidence(db, question)) == [found.id]


def test_criterion_words_are_searched_too(db):
    question = _question(db, criterion="Решение совета директоров опубликовано")
    found = _evidence_post(db, text="Совет директоров принял решение о выплате")

    assert found.id in _ids(hint_evidence(db, question))


def test_short_words_are_not_searched(db):
    question = _question(db, text="ЦБ да нет")
    _evidence_post(db, text="ЦБ да нет да нет")

    assert hint_evidence(db, question) == []


def test_post_outside_the_date_window_is_not_taken(db):
    # Forecasts: 30 days before NOW (May 16); deadline June 1 -> window May 16 .. June 15 end.
    question = _question(db)
    inside = _evidence_post(db, days_ago=10)  # June 5
    last_day = _evidence_post(db, days_ago=0)  # June 15 12:00 = deadline + 14 days
    _evidence_post(db, days_ago=45)  # before the earliest forecast
    _evidence_post(db, days_ago=-3)  # June 18: after deadline + 14 days

    assert set(_ids(hint_evidence(db, question))) == {inside.id, last_day.id}


def test_only_done_posts_with_a_current_extraction_without_skip_are_taken(db):
    question = _question(db)
    good = _evidence_post(db)
    _evidence_post(db, status="skipped")
    _evidence_post(db, status="error")
    _evidence_post(db, current=False)
    _evidence_post(db, data={"skip": True, "summary": "реклама"})

    assert _ids(hint_evidence(db, question)) == [good.id]


def test_evidence_is_limited_and_ordered_by_rank(db):
    question = _question(db)
    weak = _evidence_post(db, text="ключевую " + "новости " * 3)
    strong = _evidence_post(db, text="Центробанк снизит ключевую ставку")
    for _ in range(EVIDENCE_MAX + 2):
        _evidence_post(db)

    evidence = hint_evidence(db, question)

    assert len(evidence) == EVIDENCE_MAX
    assert weak.id not in _ids(evidence)
    assert strong.id in _ids(evidence)


def test_evidence_item_has_summary_claims_events_and_numbers_with_quote_ok(db):
    question = _question(db)
    data = {
        "summary": "ЦБ снизил ставку",
        "claims": [
            {"id": "c1", "kind": "fact", "text": "Ставка снижена", "quote_ok": False},
            {"id": "c2", "kind": "forecast", "text": "Ставка упадёт ещё", "quote_ok": True},
        ],
        "events": [
            {"who": "ЦБ", "action": "снизил", "quote": "ЦБ снизил ставку", "quote_ok": True},
            {"who": "Минфин", "action": "молчит", "quote": "нет", "quote_ok": False},
        ],
        "numbers": [
            {"metric": "ставка", "value": 15.0, "unit": "%", "quote": "15%", "quote_ok": True},
            {"metric": "инфляция", "value": 9.0, "unit": "%", "quote": "9%", "quote_ok": False},
        ],
    }
    post = _evidence_post(db, data=data)

    (item,) = hint_evidence(db, question)

    assert item["post_id"] == post.id
    assert item["date"] == (NOW - timedelta(days=10)).date().isoformat()
    assert item["channel"].startswith("Канал")
    assert item["summary"] == "ЦБ снизил ставку"
    assert item["claims"] == [
        {"kind": "fact", "text": "Ставка снижена"},
    ]
    assert [e["who"] for e in item["events"]] == ["ЦБ"]
    assert [n["metric"] for n in item["numbers"]] == ["ставка"]
    assert set(item["numbers"][0]) == {"metric", "country", "period", "value", "unit", "quote"}
    assert set(item["events"][0]) == {"who", "action", "whom", "place", "event_date", "quote"}


# --- parse_hint --------------------------------------------------------------------------------


def test_parse_hint_keeps_known_post_ids_and_drops_foreign_ones(caplog):
    evidence = [{"post_id": 5}, {"post_id": 6}]
    data = {"outcome": "yes", "post_ids": [5, 99, True, "6", 5, 6], "reason": "  Принято. "}

    with caplog.at_level(logging.WARNING):
        result = parse_hint(data, evidence)

    assert result == {"outcome": "yes", "post_ids": [5, 6], "reason": "Принято."}
    assert "99" in caplog.text


@pytest.mark.parametrize(
    "data",
    [None, [], "yes", {}, {"outcome": "maybe"}, {"outcome": None}, {"outcome": ["yes"]}],
)
def test_parse_hint_rejects_an_unusable_answer(data):
    with pytest.raises(HintSchemaError):
        parse_hint(data, [])


def test_parse_hint_tolerates_missing_reason_and_bad_post_ids():
    assert parse_hint({"outcome": "unclear", "post_ids": "5"}, [{"post_id": 5}]) == {
        "outcome": "unclear",
        "post_ids": [],
        "reason": "",
    }


# --- step --------------------------------------------------------------------------------------


def test_step_sends_system_prompt_and_json_input_and_saves_the_hint(db, on):
    question = _question(db, criterion="Решение опубликовано")
    post = _evidence_post(db)
    answer = {"outcome": "yes", "post_ids": [post.id], "reason": "ЦБ снизил ставку"}
    llm = FakeLLM(answer)

    assert outcome_hint_step(db, llm, now=NOW) == 1

    (call,) = llm.calls
    assert call["purpose"] == "outcome_hint" and call["priority"] == "daily"
    assert call["system"] == "ПРОМПТ ПОДСКАЗКИ JSON"
    sent = json.loads(call["user"])
    assert sent["question"] == {
        "text": QUESTION,
        "criterion": "Решение опубликовано",
        "deadline": "2026-06-01",
    }
    assert _ids(sent["evidence"]) == [post.id]
    db.refresh(question)
    assert question.hint == {**answer, "model": "fake-model", "at": NOW.isoformat()}
    assert question.hint_at == NOW


def test_step_never_sets_an_outcome(db, on):
    question = _question(db)
    post = _evidence_post(db)
    llm = FakeLLM({"outcome": "yes", "post_ids": [post.id], "reason": "да"})

    outcome_hint_step(db, llm, now=NOW)

    db.refresh(question)
    assert question.outcome is None and question.resolved_at is None
    assert db.scalar(select(Forecast.outcome).where(Forecast.question_id == question.id)) is None


def test_foreign_post_id_in_the_answer_is_dropped(db, on, caplog):
    question = _question(db)
    post = _evidence_post(db)
    llm = FakeLLM({"outcome": "no", "post_ids": [post.id, post.id + 1000], "reason": "нет"})

    with caplog.at_level(logging.WARNING):
        assert outcome_hint_step(db, llm, now=NOW) == 1

    db.refresh(question)
    assert question.hint["post_ids"] == [post.id]
    assert "outcome_hint" in caplog.text


def test_no_evidence_gives_unclear_without_a_call(db, on):
    question = _question(db)
    _evidence_post(db, text="Футбол")
    llm = FakeLLM()

    assert outcome_hint_step(db, llm, now=NOW) == 1

    assert llm.calls == []
    db.refresh(question)
    assert question.hint["outcome"] == "unclear"
    assert question.hint["post_ids"] == []
    assert question.hint["reason"] == NO_EVIDENCE_REASON
    assert question.hint_at == NOW
    # Not taken again on the next tick.
    assert outcome_hint_step(db, llm, now=NOW + timedelta(minutes=1)) == 0
    assert llm.calls == []


def test_unusable_answer_is_retried_once(db, on):
    question = _question(db)
    post = _evidence_post(db)
    llm = FakeLLM(_bad(), {"outcome": "no", "post_ids": [post.id], "reason": "нет"})

    assert outcome_hint_step(db, llm, now=NOW) == 1

    assert len(llm.calls) == 2
    db.refresh(question)
    assert question.hint["outcome"] == "no"


@pytest.mark.parametrize(
    "script",
    [
        [_bad(), _bad()],
        [{"outcome": "maybe"}, {"no": "outcome"}],
        [_bad(), {"outcome": "perhaps", "post_ids": []}],
    ],
)
def test_two_unusable_answers_write_the_error_and_stop_paying(db, on, script):
    question = _question(db)
    _evidence_post(db)
    llm = FakeLLM(*script)

    assert outcome_hint_step(db, llm, now=NOW) == 0

    assert len(llm.calls) == 2
    db.refresh(question)
    assert set(question.hint) == {"error"} and question.hint["error"]
    assert question.hint_at == NOW
    assert question.outcome is None
    # The next ticks do not repeat the call.
    assert outcome_hint_step(db, llm, now=NOW + timedelta(minutes=1)) == 0
    assert outcome_hint_step(db, llm, now=NOW + timedelta(days=6)) == 0
    assert len(llm.calls) == 2


def test_rejected_request_writes_the_error_without_retry(db, on):
    question = _question(db)
    _evidence_post(db)
    llm = FakeLLM(LLMRejected("Запрос отклонён (HTTP 400): x"))

    assert outcome_hint_step(db, llm, now=NOW) == 0

    assert len(llm.calls) == 1
    db.refresh(question)
    assert "HTTP 400" in question.hint["error"]
    assert question.hint_at == NOW


def test_error_hint_is_tried_again_after_seven_days(db, on):
    question = _question(db)
    post = _evidence_post(db)
    llm = FakeLLM(_bad(), _bad(), {"outcome": "yes", "post_ids": [post.id], "reason": "да"})

    outcome_hint_step(db, llm, now=NOW)
    assert outcome_hint_step(db, llm, now=NOW + timedelta(days=8)) == 1

    db.refresh(question)
    assert question.hint["outcome"] == "yes"
    assert question.hint_at == NOW + timedelta(days=8)


@pytest.mark.parametrize(
    "error",
    [BudgetExceeded("лимит"), PeakHoursDeferred("пик"), LLMAuthError("ключ"), LLMError("сеть")],
)
def test_gateway_errors_propagate_and_nothing_is_written(db, on, error):
    question = _question(db)
    _evidence_post(db)
    llm = FakeLLM(error)

    with pytest.raises(type(error)):
        outcome_hint_step(db, llm, now=NOW)

    db.refresh(question)
    assert question.hint is None and question.hint_at is None


def test_budget_after_an_unusable_answer_writes_nothing(db, on):
    question = _question(db)
    _evidence_post(db)
    llm = FakeLLM(_bad(), BudgetExceeded("лимит"))

    with pytest.raises(BudgetExceeded):
        outcome_hint_step(db, llm, now=NOW)

    db.refresh(question)
    assert question.hint is None and question.hint_at is None


# --- selection ---------------------------------------------------------------------------------


def test_one_question_per_tick_oldest_deadline_first(db, on):
    newer = _question(db, deadline=date(2026, 6, 10), text="Нефть подорожает выше сто долларов")
    older = _question(db, deadline=date(2026, 6, 1))
    _evidence_post(db, text="Нефть подорожает выше сто долларов, ЦБ снизил ключевую ставку")
    llm = FakeLLM()

    assert outcome_hint_step(db, llm, now=NOW) == 1
    assert len(llm.calls) == 1
    db.refresh(older)
    db.refresh(newer)
    assert older.hint_at == NOW and newer.hint_at is None

    assert outcome_hint_step(db, llm, now=NOW + timedelta(minutes=1)) == 1
    db.refresh(newer)
    assert newer.hint_at is not None


def test_questions_that_do_not_qualify_are_skipped(db, on):
    today_q = _question(db, deadline=date(2026, 6, 15))
    future_q = _question(db, deadline=date(2026, 7, 1))
    no_deadline = _question(db, deadline=None)
    resolved = _question(db)
    resolved.outcome = "yes"
    merged = _question(db)
    merged.merged_into_id = resolved.id
    no_forecasts = create_question(db, QUESTION, deadline=DEADLINE)
    _evidence_post(db)
    db.flush()
    llm = FakeLLM()

    assert outcome_hint_step(db, llm, now=NOW) == 0

    assert llm.calls == []
    for question in (today_q, future_q, no_deadline, resolved, merged, no_forecasts):
        db.refresh(question)
        assert question.hint_at is None


def test_today_is_taken_by_the_app_time_zone(db, on):
    # 23:30 UTC June 15 is already June 16 in Asia/Tbilisi (UTC+4): a deadline of June 15 is due.
    question = _question(db, deadline=date(2026, 6, 15), forecast_days_ago=40)
    llm = FakeLLM()
    late = datetime(2026, 6, 15, 23, 30, tzinfo=UTC)

    assert outcome_hint_step(db, llm, now=NOW) == 0
    assert outcome_hint_step(db, llm, now=late) == 1

    db.refresh(question)
    assert question.hint_at == late


def test_fresh_hint_is_not_taken_and_week_old_one_is(db, on):
    question = _question(db)
    post = _evidence_post(db)
    question.hint = {"outcome": "unclear", "post_ids": [], "reason": "x"}
    question.hint_at = NOW - timedelta(days=6, hours=23)
    db.flush()
    llm = FakeLLM({"outcome": "yes", "post_ids": [post.id], "reason": "да"})

    assert outcome_hint_step(db, llm, now=NOW) == 0
    assert llm.calls == []

    question.hint_at = NOW - timedelta(days=7, minutes=1)
    db.flush()
    assert outcome_hint_step(db, llm, now=NOW) == 1
    db.refresh(question)
    assert question.hint["outcome"] == "yes"
    assert question.hint_at == NOW


def test_rejected_hint_with_hint_at_kept_is_not_retaken(db, on):
    # "Отклонить" clears `hint` and keeps `hint_at`: the next hint comes in a week.
    question = _question(db)
    _evidence_post(db)
    question.hint = None
    question.hint_at = NOW - timedelta(days=2)
    db.flush()
    llm = FakeLLM()

    assert outcome_hint_step(db, llm, now=NOW) == 0
    assert llm.calls == []


def _hinted_today(db, count):
    for i in range(count):
        done = create_question(db, f"Уже с подсказкой {i}", deadline=DEADLINE)
        done.hint = {"outcome": "unclear", "post_ids": [], "reason": "x"}
        done.hint_at = NOW - timedelta(hours=23)
    db.flush()


def test_ten_hints_per_24_hours_by_default(db, on):
    question = _question(db)
    _evidence_post(db)
    _hinted_today(db, 10)
    llm = FakeLLM()

    assert outcome_hint_step(db, llm, now=NOW) == 0
    assert llm.calls == []
    db.refresh(question)
    assert question.hint_at is None

    # The window slides: a day later the hints no longer count.
    assert outcome_hint_step(db, llm, now=NOW + timedelta(hours=2)) == 1
    assert len(llm.calls) == 1


def test_nine_hints_leave_room_for_the_tenth(db, on):
    question = _question(db)
    _evidence_post(db)
    _hinted_today(db, 9)
    llm = FakeLLM()

    assert outcome_hint_step(db, llm, now=NOW) == 1

    db.refresh(question)
    assert question.hint_at == NOW


@pytest.mark.parametrize(("value", "expected"), [(2, 0), (3, 1), ("x", 1), (True, 1), (-1, 1)])
def test_limit_comes_from_settings_and_a_bad_value_means_the_default(db, on, value, expected):
    _question(db)
    _evidence_post(db)
    _hinted_today(db, 2)
    set_setting(db, "outcome_hints_per_day", value)
    llm = FakeLLM()

    assert outcome_hint_step(db, llm, now=NOW) == expected
