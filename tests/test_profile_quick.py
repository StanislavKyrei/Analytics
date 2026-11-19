import json

import pytest
from sqlalchemy import select

import worker.main as worker_main
from core.db.models import Channel, Prompt
from core.db.settings import set_setting
from core.llm_gateway import (
    BudgetExceeded,
    LLMAuthError,
    LLMBadResponse,
    LLMRejected,
    LLMResult,
    PeakHoursDeferred,
)
from core.profile.quick import analyze_quick, clean_suggestion, quick_analysis_step
from core.topics import DEFAULT_TOPICS, topic_codes

ROLES = ["Аналитик", "Инсайдер"]
_counter = {"n": 0}


class FakeLLM:
    """Returns scripted answers (dict, or an exception to raise) one per call."""

    def __init__(self, *script, cost=0.002):
        self.script = list(script)
        self.cost = cost
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        self.calls.append(kwargs)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return LLMResult(text="", data=item, cost_usd=self.cost, model="fake")


@pytest.fixture
def ready(db):
    if db.scalar(select(Prompt).where(Prompt.kind == "channel_quick", Prompt.is_active)) is None:
        db.add(Prompt(kind="channel_quick", version=9001, text="ПРОМПТ БЫСТРОГО", is_active=True))

    set_setting(db, "roles", ROLES)
    db.flush()
    return db


def _channel(db, status="review", quick="default", **kwargs):
    _counter["n"] += 1
    if quick == "default":
        sample = [
            {"id": i, "date": "2026-11-01T10:00:00+00:00", "text": f"пост {i}"} for i in range(3)
        ]
        quick = {
            "counts": {"1": 3, "3": 9, "6": 18, "12": 30},
            "sample": sample,
            "suggestion": None,
        }
    channel = Channel(
        username=f"qch{_counter['n']}",
        status=status,
        analyze_only=True,
        title="Канал",
        description="Описание канала",
        quick=quick,
        **kwargs,
    )
    db.add(channel)
    db.flush()
    return channel


GOOD = {
    "role": "Аналитик",
    "topics": ["politics", "war_security"],
    "side": "нейтральный",
    "purpose": "мнения и разбор",
    "comment": "пояснение",
}


# --- clean_suggestion -------------------------------------------------------------------------


def test_clean_drops_role_outside_list():
    assert clean_suggestion({**GOOD, "role": "Блогер"}, ROLES, DEFAULT_TOPICS)["role"] is None


def test_clean_role_matches_case_insensitive_and_returns_canonical():
    assert (
        clean_suggestion({**GOOD, "role": " аналитик "}, ROLES, DEFAULT_TOPICS)["role"]
        == "Аналитик"
    )


def test_clean_topics_filtered_deduped_limited():
    data = {
        **GOOD,
        "topics": ["politics", "бред", "politics", *topic_codes(DEFAULT_TOPICS), 5, None],
    }
    topics = clean_suggestion(data, ROLES, DEFAULT_TOPICS)["topics"]
    assert topics[0] == "politics"
    assert len(topics) == 5 and len(set(topics)) == 5
    assert all(t in topic_codes(DEFAULT_TOPICS) for t in topics)


def test_clean_clips_strings_and_ignores_wrong_types():
    result = clean_suggestion(
        {"side": "я" * 500, "purpose": 5, "comment": "  ", "topics": "x"}, ROLES, DEFAULT_TOPICS
    )
    assert len(result["side"]) == 200
    assert result["purpose"] is None and result["comment"] is None
    assert result["topics"] == [] and result["role"] is None


# --- analyze_quick ----------------------------------------------------------------------------


def test_analyze_saves_suggestion(ready):
    channel = _channel(ready)
    llm = FakeLLM(GOOD)

    suggestion = analyze_quick(ready, channel, llm)

    assert suggestion["role"] == "Аналитик"
    assert suggestion["topics"] == ["politics", "war_security"]
    assert suggestion["side"] == "нейтральный"
    assert suggestion["cost_usd"] == 0.002
    ready.refresh(channel)
    assert channel.quick["suggestion"] == suggestion
    assert channel.quick["counts"]["12"] == 30 and len(channel.quick["sample"]) == 3
    (call,) = llm.calls
    assert call["purpose"] == "channel_quick" and call["priority"] == "daily"
    assert call["system"] == "ПРОМПТ БЫСТРОГО"


def test_analyze_role_outside_list_is_dropped(ready):
    channel = _channel(ready)

    suggestion = analyze_quick(ready, channel, FakeLLM({**GOOD, "role": "Блогер"}))

    assert suggestion["role"] is None
    assert channel.quick["suggestion"]["role"] is None
    assert channel.quick["suggestion"]["topics"] == ["politics", "war_security"]


def test_analyze_input_has_channel_roles_topics_and_clipped_posts(ready):
    sample = [{"id": i, "date": "d", "text": "я" * 900} for i in range(60)]
    channel = _channel(ready, quick={"counts": {}, "sample": sample, "suggestion": None})
    llm = FakeLLM(GOOD)

    analyze_quick(ready, channel, llm)

    payload = json.loads(llm.calls[0]["user"])
    assert payload["channel"] == {"title": "Канал", "description": "Описание канала"}
    assert payload["roles"] == ROLES and payload["topics"] == list(topic_codes(DEFAULT_TOPICS))
    assert len(payload["posts"]) == 50
    assert all(len(p["text"]) == 500 for p in payload["posts"])


def test_analyze_no_sample_makes_no_call(ready):
    channel = _channel(ready, quick={"counts": {}, "sample": [], "suggestion": None})
    llm = FakeLLM()

    suggestion = analyze_quick(ready, channel, llm)

    assert suggestion == {"no_sample": True}
    assert llm.calls == []
    assert channel.quick["suggestion"] == {"no_sample": True}


def test_analyze_retries_once_after_bad_answer(ready):
    channel = _channel(ready)
    llm = FakeLLM(LLMBadResponse("не JSON"), GOOD)

    assert analyze_quick(ready, channel, llm)["role"] == "Аналитик"
    assert len(llm.calls) == 2


def test_analyze_bad_answer_twice_raises_and_keeps_channel(ready):
    channel = _channel(ready)
    llm = FakeLLM(LLMBadResponse("не JSON"), LLMBadResponse("опять"))

    with pytest.raises(LLMBadResponse):
        analyze_quick(ready, channel, llm)

    assert channel.quick["suggestion"] is None


def test_analyze_non_object_answer_is_bad(ready):
    channel = _channel(ready)
    llm = FakeLLM(["список"], ["опять"])

    with pytest.raises(LLMBadResponse):
        analyze_quick(ready, channel, llm)

    assert len(llm.calls) == 2


@pytest.mark.parametrize("error", [BudgetExceeded("лимит"), PeakHoursDeferred("пик")])
def test_analyze_gateway_errors_propagate_without_retry(ready, error):
    channel = _channel(ready)
    llm = FakeLLM(error)

    with pytest.raises(type(error)):
        analyze_quick(ready, channel, llm)

    assert len(llm.calls) == 1 and channel.quick["suggestion"] is None


# --- quick_analysis_step ----------------------------------------------------------------------


def test_step_processes_only_review_channels_without_suggestion(ready):
    todo = _channel(ready)
    _channel(ready, status="new")
    _channel(ready, status="active", quick=None)
    _channel(ready, status="review", quick=None)
    done = _channel(
        ready,
        quick={
            "counts": {},
            "sample": [{"id": 1, "date": "d", "text": "t"}],
            "suggestion": {"a": 1},
        },
    )
    llm = FakeLLM(GOOD)

    assert quick_analysis_step(ready, llm=llm) == 1

    ready.refresh(todo)
    ready.refresh(done)
    assert todo.quick["suggestion"]["role"] == "Аналитик"
    assert done.quick["suggestion"] == {"a": 1}
    assert len(llm.calls) == 1


def test_step_skips_archived_channel_without_calling_the_model(ready):
    archived = _channel(ready, status="archived")  # archived from review before the analysis
    llm = FakeLLM()

    assert quick_analysis_step(ready, llm=llm) == 0

    ready.refresh(archived)
    assert archived.quick["suggestion"] is None and llm.calls == []


def test_step_repeat_does_nothing_and_no_sample_not_repeated(ready):
    _channel(ready)
    _channel(ready, quick={"counts": {}, "sample": [], "suggestion": None})
    llm = FakeLLM(GOOD)

    assert quick_analysis_step(ready, llm=llm) == 2
    assert quick_analysis_step(ready, llm=llm) == 0
    assert len(llm.calls) == 1


def test_step_respects_max_channels(ready):
    for _ in range(3):
        _channel(ready)

    assert quick_analysis_step(ready, max_channels=2, llm=FakeLLM(GOOD, GOOD)) == 2
    assert quick_analysis_step(ready, max_channels=2, llm=FakeLLM(GOOD, GOOD)) == 1


def test_step_auth_error_propagates(ready):
    channel = _channel(ready)

    with pytest.raises(LLMAuthError):
        quick_analysis_step(ready, llm=FakeLLM(LLMAuthError("Ключ DeepSeek не принят (HTTP 401)")))

    ready.refresh(channel)
    assert channel.quick["suggestion"] is None


def test_step_budget_error_propagates_and_keeps_done_channels(ready):
    first, second = _channel(ready), _channel(ready)
    llm = FakeLLM(GOOD, BudgetExceeded("лимит"))

    with pytest.raises(BudgetExceeded):
        quick_analysis_step(ready, llm=llm)

    ready.refresh(first)
    ready.refresh(second)
    assert first.quick["suggestion"]["role"] == "Аналитик"
    assert second.quick["suggestion"] is None


# --- worker -----------------------------------------------------------------------------------


def test_worker_runs_quick_analysis_before_extraction(db, monkeypatch):
    names = [name for name, _ in worker_main.LLM_STEPS]
    assert names[0] == "channel_quick" and names[1] == "extraction"
    calls = []
    monkeypatch.setattr(worker_main, "quick_analysis_step", lambda s: calls.append(s) or 1)

    assert dict(worker_main.LLM_STEPS)["channel_quick"](db) == 1
    assert calls == [db]


# --- failures do not repeat forever -----------------------------------------------------------


def _bad_twice():
    return [LLMBadResponse("не JSON"), LLMBadResponse("опять не JSON")]


def test_step_bad_answer_marks_channel_and_goes_on(ready):
    first, second = _channel(ready), _channel(ready)
    llm = FakeLLM(*_bad_twice(), GOOD)

    assert quick_analysis_step(ready, llm=llm) == 2

    ready.refresh(first)
    ready.refresh(second)
    mark = first.quick["suggestion"]
    assert mark["error"] == "опять не JSON" and mark["failed_at"]
    assert first.quick["counts"]["12"] == 30 and len(first.quick["sample"]) == 3
    assert second.quick["suggestion"]["role"] == "Аналитик"
    assert len(llm.calls) == 3


def test_step_does_not_call_model_again_for_failed_channel(ready):
    first = _channel(ready)
    quick_analysis_step(ready, llm=FakeLLM(*_bad_twice()))
    llm = FakeLLM(GOOD)

    assert quick_analysis_step(ready, llm=llm) == 0

    ready.refresh(first)
    assert llm.calls == [] and "error" in first.quick["suggestion"]


def test_step_rejected_request_marks_channel_and_goes_on(ready):
    first, second = _channel(ready), _channel(ready)
    text = "Запрос отклонён DeepSeek (HTTP 400): bad"
    llm = FakeLLM(LLMRejected(text), GOOD)

    assert quick_analysis_step(ready, llm=llm) == 2
    assert quick_analysis_step(ready, llm=llm) == 0

    ready.refresh(first)
    ready.refresh(second)
    assert first.quick["suggestion"]["error"] == text
    assert second.quick["suggestion"]["role"] == "Аналитик"
    assert len(llm.calls) == 2  # the rejection is not retried inside the channel


def test_step_retry_after_clearing_mark_analyzes_again(ready):
    first = _channel(ready)
    quick_analysis_step(ready, llm=FakeLLM(LLMRejected("отказ")))
    ready.refresh(first)
    first.quick = {**first.quick, "suggestion": None}
    ready.flush()

    assert quick_analysis_step(ready, llm=FakeLLM(GOOD)) == 1

    ready.refresh(first)
    assert first.quick["suggestion"]["role"] == "Аналитик"


# --- topics from settings ---------------------------------------------------------------------

NEW_TOPIC = {"code": "ai_tech", "title": "ИИ и технологии", "hint": "модели"}


def test_clean_uses_given_topics():
    data = {**GOOD, "topics": ["ai_tech", "politics"]}

    assert clean_suggestion(data, ROLES, [NEW_TOPIC])["topics"] == ["ai_tech"]


def test_analyze_new_topic_from_settings_is_offered_and_accepted(ready):
    set_setting(ready, "topics", [*DEFAULT_TOPICS, NEW_TOPIC])
    channel = _channel(ready)
    llm = FakeLLM({**GOOD, "topics": ["ai_tech", "politics", "nope"]})

    suggestion = analyze_quick(ready, channel, llm)

    assert "ai_tech" in json.loads(llm.calls[0]["user"])["topics"]
    assert suggestion["topics"] == ["ai_tech", "politics"]
