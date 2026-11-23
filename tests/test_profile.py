import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

import worker.main as worker_main
from core.db.models import Channel, Extraction, Post, Prompt, PromptSnapshot
from core.db.settings import set_setting
from core.llm_gateway import (
    BudgetExceeded,
    LLMAuthError,
    LLMBadResponse,
    LLMRejected,
    LLMResult,
    PeakHoursDeferred,
)
from core.profile.profile import (
    SAMPLE_SIZE,
    build_profile,
    clean_answer,
    profile_step,
    sample_posts,
)

ROLES = ["Аналитик", "Инсайдер"]
T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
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
    if db.scalar(select(Prompt).where(Prompt.kind == "profile", Prompt.is_active)) is None:
        db.add(Prompt(kind="profile", version=9001, text="ПРОМПТ ПРОФИЛЯ", is_active=True))
    if db.get(PromptSnapshot, "profile-test") is None:
        db.add(PromptSnapshot(hash="profile-test", text="p"))
    set_setting(db, "roles", ROLES)
    db.flush()
    return db


def _channel(db, status="active", **kwargs) -> Channel:
    _counter["n"] += 1
    kwargs.setdefault("role_main", "Аналитик")
    channel = Channel(
        username=f"prf{_counter['n']}",
        status=status,
        title="Канал",
        description="Описание",
        **kwargs,
    )
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, n, *, status="done", extracted=True, summary=None) -> Post:
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=T0 + timedelta(hours=n),
        text=f"текст поста {n}" + " я" * 400,
        url=f"https://t.me/x/{n}",
        status=status,
    )
    db.add(post)
    db.flush()
    if extracted:
        db.add(
            Extraction(
                post_id=post.id,
                snapshot_hash="profile-test",
                model="fake",
                data={"post_id": post.id, "summary": summary or f"итог {n}"},
                is_current=True,
            )
        )
        db.flush()
    return post


def _posts(db, channel, count) -> list[Post]:
    return [_post(db, channel, n) for n in range(1, count + 1)]


def _answer(post_ids=(), **kwargs) -> dict:
    data = {
        "actual_role": "Пересказывает новости",
        "verdict": "partial",
        "suggested_role": "Инсайдер",
        "text": "Вывод о канале.",
        "strengths": ["много цифр"],
        "weaknesses": ["реклама"],
        "examples": [{"post_id": p, "note": f"пример {p}"} for p in post_ids],
    }
    data.update(kwargs)
    return data


# --- clean_answer -----------------------------------------------------------------------------

SAMPLE = [{"id": 1, "url": "u1"}, {"id": 2, "url": None}]


def test_clean_keeps_valid_answer():
    cleaned = clean_answer(_answer([1, 2]), ROLES, SAMPLE)

    assert cleaned["verdict"] == "partial" and cleaned["suggested_role"] == "Инсайдер"
    assert cleaned["text"] == "Вывод о канале."
    assert cleaned["strengths"] == ["много цифр"] and cleaned["weaknesses"] == ["реклама"]
    assert cleaned["examples"] == [
        {"post_id": 1, "url": "u1", "note": "пример 1"},
        {"post_id": 2, "url": None, "note": "пример 2"},
    ]


def test_clean_drops_role_outside_list_and_normalizes_case():
    assert clean_answer(_answer(suggested_role="Блогер"), ROLES, SAMPLE)["suggested_role"] is None
    assert (
        clean_answer(_answer(suggested_role=" аналитик "), ROLES, SAMPLE)["suggested_role"]
        == "Аналитик"
    )


def test_clean_invalid_verdict_becomes_none():
    assert clean_answer(_answer(verdict="maybe"), ROLES, SAMPLE)["verdict"] is None
    assert clean_answer(_answer(verdict=5), ROLES, SAMPLE)["verdict"] is None
    assert clean_answer(_answer(verdict=" Confirmed "), ROLES, SAMPLE)["verdict"] == "confirmed"


def test_clean_drops_examples_outside_sample_and_repeats():
    answer = _answer(
        examples=[
            {"post_id": 1, "note": "a"},
            {"post_id": 999, "note": "вне выборки"},
            {"post_id": 1, "note": "повтор"},
            {"post_id": True, "note": "bool"},
            {"post_id": "2", "note": "строка"},
            "мусор",
            {"note": "без id"},
        ]
    )

    examples = clean_answer(answer, ROLES, SAMPLE)["examples"]

    assert [e["post_id"] for e in examples] == [1]


def test_clean_limits_lists_and_ignores_wrong_types():
    cleaned = clean_answer(
        {"strengths": [f"с{i}" for i in range(10)] + ["с1", 5, " "], "weaknesses": "x"},
        ROLES,
        SAMPLE,
    )

    assert len(cleaned["strengths"]) == 5
    assert cleaned["weaknesses"] == [] and cleaned["examples"] == [] and cleaned["text"] is None


# --- sample_posts -----------------------------------------------------------------------------


def test_sample_takes_only_done_posts_with_current_extraction(ready):
    channel = _channel(ready)
    good = _post(ready, channel, 1)
    _post(ready, channel, 2, status="skipped")
    _post(ready, channel, 3, status="new", extracted=False)
    _post(ready, channel, 4, status="done", extracted=False)
    other = _channel(ready)
    _post(ready, other, 5)

    sample = sample_posts(ready, channel)

    assert [item["id"] for item in sample] == [good.id]
    assert sample[0]["summary"] == "итог 1" and sample[0]["url"] == "https://t.me/x/1"
    assert len(sample[0]["text"]) == 300


def test_sample_is_limited_even_and_deterministic(ready):
    channel = _channel(ready)
    posts = _posts(ready, channel, 100)

    first = sample_posts(ready, channel)
    second = sample_posts(ready, channel)

    assert len(first) == SAMPLE_SIZE and first == second
    ids = [item["id"] for item in first]
    assert ids[0] == posts[0].id and ids == sorted(ids)
    assert ids[-1] >= posts[-1].id - 4  # reaches the end of the period


def test_sample_returns_all_when_few(ready):
    channel = _channel(ready)
    _posts(ready, channel, 7)

    assert len(sample_posts(ready, channel)) == 7


# --- build_profile ----------------------------------------------------------------------------


def test_build_saves_profile_and_columns(ready):
    channel = _channel(ready)
    posts = _posts(ready, channel, 5)
    ids = [p.id for p in posts]
    llm = FakeLLM(_answer([ids[0], ids[1], 123456]))

    profile = build_profile(ready, channel, llm)

    assert set(profile) == {"stats", "answer", "sample_ids", "model", "cost_usd"}
    assert profile["stats"]["posts"] == 5 and profile["stats"]["extracted_posts"] == 5
    assert profile["sample_ids"] == ids
    assert [e["post_id"] for e in profile["answer"]["examples"]] == [ids[0], ids[1]]
    assert profile["model"] == "fake" and profile["cost_usd"] == 0.002
    ready.refresh(channel)
    assert channel.profile == profile
    assert channel.profile_text == "Вывод о канале."
    assert channel.profile_verdict == "partial"
    assert channel.profile_updated_at is not None
    (call,) = llm.calls
    assert call["purpose"] == "profile" and call["priority"] == "daily"
    assert call["system"] == "ПРОМПТ ПРОФИЛЯ"


def test_build_user_has_stats_role_roles_and_posts(ready):
    channel = _channel(ready, role_extra="Инсайдер")
    _posts(ready, channel, 40)
    llm = FakeLLM(_answer())

    build_profile(ready, channel, llm)

    payload = json.loads(llm.calls[0]["user"])
    assert payload["channel"] == {
        "title": "Канал",
        "description": "Описание",
        "declared_role": "Аналитик",
        "extra_role": "Инсайдер",
    }
    assert payload["roles"] == ROLES and payload["stats"]["posts"] == 40
    assert len(payload["posts"]) == SAMPLE_SIZE
    assert set(payload["posts"][0]) == {"id", "date", "summary", "text"}


def test_build_rerun_overwrites_without_duplicates(ready):
    channel = _channel(ready)
    _posts(ready, channel, 3)

    build_profile(ready, channel, FakeLLM(_answer()))
    build_profile(ready, channel, FakeLLM(_answer(verdict="confirmed", text="Новый вывод")))

    ready.refresh(channel)
    assert channel.profile_verdict == "confirmed" and channel.profile_text == "Новый вывод"
    assert channel.profile["answer"]["verdict"] == "confirmed"
    assert len(ready.scalars(select(Channel).where(Channel.id == channel.id)).all()) == 1


def test_build_trial_returns_profile_and_does_not_touch_channel(ready):
    channel = _channel(ready)
    _posts(ready, channel, 4)
    trial_prompt = Prompt(kind="profile", version=9002, text="ПРОБНЫЙ ПРОМПТ", is_active=False)
    llm = FakeLLM(_answer())

    profile = build_profile(
        ready, channel, llm, prompt=trial_prompt, purpose="profile_trial", store=False
    )

    assert profile["answer"]["text"] == "Вывод о канале." and profile["model"] == "fake"
    ready.refresh(channel)
    assert channel.profile is None and channel.profile_text is None
    assert channel.profile_verdict is None and channel.profile_updated_at is None
    (call,) = llm.calls
    assert call["purpose"] == "profile_trial" and call["priority"] == "daily"
    assert call["system"] == "ПРОБНЫЙ ПРОМПТ"


def test_build_trial_keeps_existing_profile(ready):
    channel = _channel(ready)
    _posts(ready, channel, 3)
    stored = build_profile(ready, channel, FakeLLM(_answer()))

    trial = build_profile(
        ready, channel, FakeLLM(_answer(text="Другой вывод")), purpose="profile_trial", store=False
    )

    assert trial["answer"]["text"] == "Другой вывод"
    ready.refresh(channel)
    assert channel.profile == stored and channel.profile_text == "Вывод о канале."


def test_build_without_posts_makes_no_call(ready):
    channel = _channel(ready)
    llm = FakeLLM()

    profile = build_profile(ready, channel, llm)

    assert llm.calls == []
    assert profile["answer"] is None and profile["sample_ids"] == []
    assert profile["stats"]["posts"] == 0
    assert channel.profile == profile
    assert channel.profile_text is None and channel.profile_verdict is None
    assert channel.profile_updated_at is not None


def test_build_without_declared_role_allows_empty_verdict(ready):
    channel = _channel(ready, role_main=None)
    _posts(ready, channel, 2)
    llm = FakeLLM(_answer(verdict=None))

    build_profile(ready, channel, llm)

    assert len(llm.calls) == 1
    assert channel.profile_verdict is None and channel.profile_text == "Вывод о канале."


def test_build_retries_after_bad_answer(ready):
    channel = _channel(ready)
    _posts(ready, channel, 2)
    llm = FakeLLM(LLMBadResponse("не JSON"), _answer())

    profile = build_profile(ready, channel, llm)

    assert len(llm.calls) == 2 and profile["answer"]["verdict"] == "partial"


def test_build_retries_when_verdict_invalid_and_sums_cost(ready):
    channel = _channel(ready)
    _posts(ready, channel, 2)
    llm = FakeLLM(_answer(verdict="наверное"), _answer())

    profile = build_profile(ready, channel, llm)

    assert len(llm.calls) == 2
    assert profile["cost_usd"] == pytest.approx(0.004)


def test_build_unusable_answer_twice_raises_and_keeps_channel(ready):
    channel = _channel(ready)
    _posts(ready, channel, 2)
    llm = FakeLLM(["список"], _answer(text=" "))

    with pytest.raises(LLMBadResponse):
        build_profile(ready, channel, llm)

    assert len(llm.calls) == 2 and channel.profile is None and channel.profile_updated_at is None


@pytest.mark.parametrize("error", [BudgetExceeded("лимит"), PeakHoursDeferred("пик")])
def test_build_gateway_errors_propagate_without_retry(ready, error):
    channel = _channel(ready)
    _posts(ready, channel, 2)
    llm = FakeLLM(error)

    with pytest.raises(type(error)):
        build_profile(ready, channel, llm)

    assert len(llm.calls) == 1 and channel.profile is None


# --- profile_step -----------------------------------------------------------------------------


def _ready_channel(db, **kwargs) -> Channel:
    channel = _channel(db, **kwargs)
    _posts(db, channel, 3)
    return channel


def test_step_selects_only_active_channels_without_profile_and_new_posts(ready):
    todo = _ready_channel(ready)
    _ready_channel(ready, status="backfill")
    _ready_channel(ready, status="paused")
    _ready_channel(ready, status="review")
    waiting = _ready_channel(ready)
    _post(ready, waiting, 50, status="new", extracted=False)
    has_profile = _ready_channel(ready, profile={"stats": {}, "answer": None})
    llm = FakeLLM(_answer())

    assert profile_step(ready, llm=llm) == 1

    for channel in (todo, waiting, has_profile):
        ready.refresh(channel)
    assert todo.profile["answer"]["verdict"] == "partial" and todo.profile_updated_at
    assert waiting.profile is None
    assert has_profile.profile == {"stats": {}, "answer": None}
    assert len(llm.calls) == 1


@pytest.mark.parametrize("status", ["paused", "archived", "rejected"])
def test_step_skips_idle_channels_without_calling_the_model(ready, status):
    idle = _ready_channel(ready, status=status)
    llm = FakeLLM()

    assert profile_step(ready, llm=llm) == 0

    ready.refresh(idle)
    assert idle.profile is None and llm.calls == []


def test_step_repeat_does_nothing_and_empty_channel_not_repeated(ready):
    _ready_channel(ready)
    _channel(ready)  # no posts: a profile with statistics only
    llm = FakeLLM(_answer())

    assert profile_step(ready, llm=llm) == 2
    assert profile_step(ready, llm=llm) == 0
    assert len(llm.calls) == 1


def test_step_respects_max_channels(ready):
    for _ in range(3):
        _ready_channel(ready)

    assert profile_step(ready, max_channels=2, llm=FakeLLM(_answer(), _answer())) == 2
    assert profile_step(ready, max_channels=2, llm=FakeLLM(_answer(), _answer())) == 1


def test_step_saves_error_profile_after_unusable_answer(ready):
    bad = _ready_channel(ready)
    good = _ready_channel(ready)
    llm = FakeLLM(LLMBadResponse("1"), LLMBadResponse("2"), _answer())

    assert profile_step(ready, llm=llm) == 2

    ready.refresh(bad)
    ready.refresh(good)
    assert bad.profile["answer"] is None and "error" in bad.profile
    assert bad.profile["stats"]["posts"] == 3
    assert bad.profile_text is None and bad.profile_verdict is None
    assert good.profile["answer"]["verdict"] == "partial"
    assert profile_step(ready, llm=FakeLLM()) == 0


def test_step_saves_error_profile_after_rejected_request_and_does_not_repeat(ready):
    channel = _ready_channel(ready)
    llm = FakeLLM(LLMRejected("Запрос отклонён DeepSeek (HTTP 400): content risk"))

    assert profile_step(ready, llm=llm) == 1

    ready.refresh(channel)
    assert channel.profile["answer"] is None
    assert "HTTP 400" in channel.profile["error"]
    assert channel.profile["stats"]["posts"] == 3
    assert channel.profile_text is None and channel.profile_verdict is None
    # Not retried on the next tick: no call (an empty script would fail on pop).
    assert profile_step(ready, llm=FakeLLM()) == 0
    assert len(llm.calls) == 1


def test_step_auth_error_propagates(ready):
    channel = _ready_channel(ready)

    with pytest.raises(LLMAuthError):
        profile_step(ready, llm=FakeLLM(LLMAuthError("Ключ DeepSeek не принят (HTTP 401)")))

    ready.refresh(channel)
    assert channel.profile is None


def test_step_budget_error_propagates_and_keeps_done_channels(ready):
    first, second = _ready_channel(ready), _ready_channel(ready)
    llm = FakeLLM(_answer(), BudgetExceeded("лимит"))

    with pytest.raises(BudgetExceeded):
        profile_step(ready, llm=llm)

    ready.refresh(first)
    ready.refresh(second)
    assert first.profile["answer"]["verdict"] == "partial"
    assert second.profile is None


# --- worker -----------------------------------------------------------------------------------


def test_worker_has_profile_step_before_channel_view(db, monkeypatch):
    assert [name for name, _ in worker_main.LLM_STEPS][-2:] == ["profile", "channel_view"]
    calls = []
    monkeypatch.setattr(worker_main, "profile_step", lambda s: calls.append(s) or 3)

    assert dict(worker_main.LLM_STEPS)["profile"](db) == 3
    assert calls == [db]
