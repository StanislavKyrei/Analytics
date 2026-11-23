import logging
import re
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from core.config import Settings
from core.db.models import Channel, Extraction, LlmModel, Post, Prompt
from core.extraction.step import BATCH_SIZE, _live_posts, extraction_step, retry_errors
from core.llm_gateway import (
    BudgetExceeded,
    LLMAuthError,
    LLMError,
    LLMRejected,
    LLMResult,
    PeakHoursDeferred,
)
from core.llm_gateway import registry as reg
from tests.test_llm_registry import new_model, new_provider, route, seed_model_id
from worker import main as worker_main

LONG = "Министр сообщил, что поставки нефти в регионе вырастут на пять процентов."
BASE = datetime(2026, 11, 1, tzinfo=UTC)
_POST_RE = re.compile(r'\{"id": (\d+), "date"')  # posts go to the model as a JSON array


class FakeLLM:
    """Answers every post of the call; `script` items (answer or exception) are used first."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, session, **kwargs):
        ids = [int(i) for i in _POST_RE.findall(kwargs["user"])]
        self.calls.append({"priority": kwargs["priority"], "ids": ids})
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, Exception):
                raise item
            if item is not None:
                return LLMResult(text="", data=item, cost_usd=0.01, model="fake")
        data = {
            "posts": [{"post_id": i, "skip": False, "summary": "итог", "claims": []} for i in ids]
        }
        return LLMResult(text="", data=data, cost_usd=0.01, model="fake")


def _prompt(db):
    if db.scalar(select(Prompt).where(Prompt.kind == "extraction", Prompt.is_active)) is None:
        db.add(Prompt(kind="extraction", version=9001, text="ПРОМПТ", is_active=True))
        db.flush()


def _channel(db, tg_id, status="active"):
    channel = Channel(tg_id=tg_id, username=f"ch{tg_id}", status=status)
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, n, day=0, backfill=False, text=LONG, status="new"):
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=BASE + timedelta(days=day, minutes=n),
        text=text,
        is_backfill=backfill,
        status=status,
    )
    db.add(post)
    db.flush()
    return post


def _statuses(db, posts):
    return [db.get(Post, p.id).status for p in posts]


def test_daily_before_backfill_newest_first_batches_of_eight(db):
    _prompt(db)
    a = _channel(db, 9101)
    old_daily = [_post(db, a, n, day=1) for n in range(1, 11)]  # 10 posts, day 1
    new_daily = [_post(db, a, n, day=5) for n in range(11, 14)]  # 3 posts, day 5 (newer)
    hist = [_post(db, a, n, day=-30, backfill=True) for n in range(20, 22)]
    llm = FakeLLM()

    processed = extraction_step(db, llm=llm)

    assert processed == 15
    assert [c["priority"] for c in llm.calls] == ["daily", "daily", "backfill"]
    first, second, third = (c["ids"] for c in llm.calls)
    assert len(first) == BATCH_SIZE
    # newest first: the three day-5 posts open the first batch (newest message first)
    assert first[:3] == [p.id for p in reversed(new_daily)]
    assert set(first[3:]) <= {p.id for p in old_daily}
    assert len(second) == 5 and set(first) | set(second) == {p.id for p in old_daily + new_daily}
    assert set(third) == {p.id for p in hist}
    assert set(_statuses(db, old_daily + new_daily + hist)) == {"done"}


def test_batch_has_posts_of_one_channel(db):
    _prompt(db)
    a, b = _channel(db, 9201), _channel(db, 9202)
    posts = []
    for n in range(1, 7):  # interleaved dates: a, b, a, b, ...
        posts.append(_post(db, a if n % 2 else b, n, day=n))
    llm = FakeLLM()

    extraction_step(db, llm=llm)

    owners = {p.id: p.channel_id for p in posts}
    assert len(llm.calls) == 2
    for call in llm.calls:
        assert len({owners[i] for i in call["ids"]}) == 1
    # the channel of the newest post (b, n=6) goes first
    assert owners[llm.calls[0]["ids"][0]] == b.id


def _added(db, tg_id, days_ago):
    channel = _channel(db, tg_id)
    channel.created_at = BASE - timedelta(days=days_ago)
    db.flush()
    return channel


def test_fresh_post_of_old_channel_goes_before_history_of_new_channel(db):
    _prompt(db)
    old, new = _added(db, 9251, days_ago=100), _added(db, 9252, days_ago=0)
    hist = [_post(db, new, n, day=-1, backfill=True) for n in range(1, 3)]
    fresh = _post(db, old, 1, day=-10)  # older than the history posts, still goes first
    llm = FakeLLM()

    extraction_step(db, llm=llm)

    assert [c["priority"] for c in llm.calls] == ["daily", "backfill"]
    assert llm.calls[0]["ids"] == [fresh.id]
    assert set(llm.calls[1]["ids"]) == {p.id for p in hist}


def test_history_of_recently_added_channel_goes_before_older_channel(db):
    _prompt(db)
    old, new = _added(db, 9261, days_ago=100), _added(db, 9262, days_ago=0)
    old_hist = [_post(db, old, n, day=-1, backfill=True) for n in range(1, 3)]
    new_hist = [_post(db, new, n, day=-60, backfill=True) for n in range(1, 4)]
    llm = FakeLLM()

    extraction_step(db, llm=llm)

    assert [c["priority"] for c in llm.calls] == ["backfill", "backfill"]
    # the new channel first, its posts newest first, although the old channel's posts are newer
    assert llm.calls[0]["ids"] == [p.id for p in reversed(new_hist)]
    assert set(llm.calls[1]["ids"]) == {p.id for p in old_hist}


def test_prefilter_skips_without_llm_and_batch_is_filled_with_the_rest(db):
    _prompt(db)
    a = _channel(db, 9301)
    ads = [_post(db, a, n, day=9, text="Купите курс! #реклама erid: abc") for n in range(1, 4)]
    tiny = _post(db, a, 4, day=9, text="ок")
    good = [_post(db, a, n, day=1) for n in range(5, 7)]
    only_ads = _channel(db, 9302)
    ad_only_posts = [_post(db, only_ads, n, day=20, text="реклама") for n in range(1, 3)]
    llm = FakeLLM()

    processed = extraction_step(db, llm=llm)

    assert processed == 3 + 1 + 2 + 2
    assert len(llm.calls) == 1
    assert set(llm.calls[0]["ids"]) == {p.id for p in good}
    assert set(_statuses(db, ads + [tiny] + ad_only_posts)) == {"skipped"}
    assert set(_statuses(db, good)) == {"done"}


def test_model_skip_marks_post_skipped(db):
    _prompt(db)
    a = _channel(db, 9401)
    post = _post(db, a, 1)
    answer = {"posts": [{"post_id": post.id, "skip": True, "summary": "", "claims": []}]}

    assert extraction_step(db, llm=FakeLLM(answer)) == 1

    assert db.get(Post, post.id).status == "skipped"
    assert db.scalar(select(Extraction).where(Extraction.post_id == post.id)) is not None


def test_error_after_two_failures_then_next_batch_continues(db):
    _prompt(db)
    a, b = _channel(db, 9501), _channel(db, 9502)
    bad = [_post(db, a, n, day=9) for n in range(1, 3)]  # newest channel goes first
    good = [_post(db, b, n, day=1) for n in range(1, 3)]
    broken = {"posts": "not a list"}
    llm = FakeLLM(broken, broken)  # two attempts for the first batch

    processed = extraction_step(db, llm=llm)

    assert processed == 4
    assert len(llm.calls) == 3
    assert set(_statuses(db, bad)) == {"error"}
    assert set(_statuses(db, good)) == {"done"}
    assert db.scalar(select(Extraction).where(Extraction.post_id == bad[0].id)) is None
    assert db.get(Post, bad[0].id).error.startswith("Модель ответила неверно дважды: ")
    assert db.get(Post, good[0].id).error is None


class RejectingLLM(FakeLLM):
    """Rejects (HTTP 400) every call that contains the post `bad_id`."""

    def __init__(self, bad_id):
        super().__init__()
        self.bad_id = bad_id

    def __call__(self, session, **kwargs):
        ids = [int(i) for i in _POST_RE.findall(kwargs["user"])]
        if self.bad_id in ids:
            self.calls.append({"priority": kwargs["priority"], "ids": ids})
            raise LLMRejected("Запрос отклонён DeepSeek (HTTP 400): Content Exists Risk")
        return super().__call__(session, **kwargs)


def test_rejected_post_is_found_by_splitting_and_not_sent_again(db):
    _prompt(db)
    a = _channel(db, 9451)
    posts = [_post(db, a, n) for n in range(1, BATCH_SIZE + 1)]
    bad = posts[3]
    llm = RejectingLLM(bad.id)

    processed = extraction_step(db, llm=llm)

    assert processed == BATCH_SIZE
    assert db.get(Post, bad.id).status == "error"
    assert db.get(Post, bad.id).error == "Запрос отклонён DeepSeek (HTTP 400): Content Exists Risk"
    others = [p for p in posts if p.id != bad.id]
    assert set(_statuses(db, others)) == {"done"}
    assert {db.get(Post, p.id).error for p in others} == {None}
    calls_after_first_tick = len(llm.calls)

    assert extraction_step(db, llm=llm) == 0  # the rejected post is not picked again

    assert len(llm.calls) == calls_after_first_tick


def test_split_batch_counts_as_one_batch_of_the_limit(db):
    _prompt(db)
    a = _channel(db, 9452)
    posts = [_post(db, a, n) for n in range(1, BATCH_SIZE * 2 + 1)]
    llm = RejectingLLM(posts[0].id)  # the oldest post: in the second batch
    processed = extraction_step(db, max_batches=1, llm=llm)  # the first batch has no bad post

    assert processed == BATCH_SIZE
    assert _statuses(db, posts).count("new") == BATCH_SIZE

    bad_batch_calls = len(llm.calls)
    # one more tick with a limit of one batch: the second batch is split, yet it is one batch
    assert extraction_step(db, max_batches=1, llm=llm) == BATCH_SIZE
    assert len(llm.calls) - bad_batch_calls > 2  # the halving made several calls
    assert _statuses(db, posts).count("new") == 0
    assert db.get(Post, posts[0].id).status == "error"


def test_auth_error_leaves_the_step_and_posts_stay_new(db):
    _prompt(db)
    a = _channel(db, 9453)
    posts = [_post(db, a, n) for n in range(1, 4)]
    llm = FakeLLM(LLMAuthError("Ключ DeepSeek не принят (HTTP 401)"))

    with pytest.raises(LLMAuthError):
        extraction_step(db, llm=llm)

    assert len(llm.calls) == 1
    assert set(_statuses(db, posts)) == {"new"}


def test_retry_errors_returns_only_own_channel_errors_to_new(db):
    a, b = _channel(db, 9454), _channel(db, 9455)
    own_error = _post(db, a, 1, status="error")
    own_error.error = "причина"
    own_done = _post(db, a, 2, status="done")
    other_error = _post(db, b, 1, status="error")
    other_error.error = "чужая причина"
    db.flush()

    assert retry_errors(db, a.id) == 1
    db.flush()
    db.expire_all()

    assert (own_error.status, own_error.error) == ("new", None)
    assert own_done.status == "done"
    assert (other_error.status, other_error.error) == ("error", "чужая причина")
    assert retry_errors(db, a.id) == 0


def test_one_invalid_answer_is_retried(db):
    _prompt(db)
    a = _channel(db, 9551)
    posts = [_post(db, a, n) for n in range(1, 3)]
    llm = FakeLLM({"posts": "not a list"})

    assert extraction_step(db, llm=llm) == 2

    assert len(llm.calls) == 2
    assert set(_statuses(db, posts)) == {"done"}


def test_budget_exceeded_stops_the_step_and_keeps_posts_new(db):
    _prompt(db)
    a, b = _channel(db, 9601), _channel(db, 9602)
    first = [_post(db, a, n, day=9) for n in range(1, 3)]
    rest = [_post(db, b, n, day=1) for n in range(1, 3)]
    hist = [_post(db, b, n, day=1, backfill=True) for n in range(10, 12)]
    llm = FakeLLM(None, BudgetExceeded("limit"))

    processed = extraction_step(db, llm=llm)

    assert processed == 2
    assert len(llm.calls) == 2  # no attempts for the history either
    assert set(_statuses(db, first)) == {"done"}
    assert set(_statuses(db, rest + hist)) == {"new"}


def test_other_llm_error_stops_the_step(db):
    _prompt(db)
    a, b = _channel(db, 9651), _channel(db, 9652)
    first = [_post(db, a, 1, day=9)]
    second = [_post(db, b, 1, day=1)]
    llm = FakeLLM(LLMError("network"))

    assert extraction_step(db, llm=llm) == 0

    assert len(llm.calls) == 1
    assert set(_statuses(db, first + second)) == {"new"}


def test_peak_hours_skip_backfill_but_daily_is_processed(db):
    _prompt(db)
    a, b = _channel(db, 9701), _channel(db, 9702)
    daily = [_post(db, a, n, day=1) for n in range(1, 3)]
    hist_a = [_post(db, a, n, day=-30, backfill=True) for n in range(10, 12)]
    hist_b = [_post(db, b, n, day=-20, backfill=True) for n in range(10, 12)]
    llm = FakeLLM(None, PeakHoursDeferred("peak"))

    processed = extraction_step(db, llm=llm)

    assert processed == 2
    assert [c["priority"] for c in llm.calls] == ["daily", "backfill"]  # one backfill attempt only
    assert set(_statuses(db, daily)) == {"done"}
    assert set(_statuses(db, hist_a + hist_b)) == {"new"}


def test_max_batches_limits_the_step(db):
    _prompt(db)
    a = _channel(db, 9801)
    posts = [_post(db, a, n) for n in range(1, BATCH_SIZE * 3 + 1)]
    llm = FakeLLM()

    assert extraction_step(db, max_batches=2, llm=llm) == BATCH_SIZE * 2

    assert len(llm.calls) == 2
    assert _statuses(db, posts).count("new") == BATCH_SIZE
    assert extraction_step(db, max_batches=2, llm=llm) == BATCH_SIZE  # resumes where it stopped


def test_rejected_channels_and_done_posts_are_left_alone(db):
    _prompt(db)
    rejected = _channel(db, 9901, status="rejected")
    live = _channel(db, 9902)
    skipped_by_status = [_post(db, rejected, 1), _post(db, live, 1, status="done")]
    llm = FakeLLM()

    assert extraction_step(db, llm=llm) == 0

    assert llm.calls == []
    assert _statuses(db, skipped_by_status) == ["new", "done"]


@pytest.mark.parametrize("status", ["paused", "archived"])
def test_idle_channel_posts_are_not_extracted(db, status):
    _prompt(db)
    idle = _channel(db, 9903, status=status)
    posts = [_post(db, idle, 1), _post(db, idle, 2, backfill=True)]
    llm = FakeLLM()

    assert extraction_step(db, llm=llm) == 0

    assert llm.calls == []
    assert _statuses(db, posts) == ["new", "new"]


# --- worker: LLM steps -----------------------------------------------------------------------


def _settings(key):
    return Settings(deepseek_api_key=SecretStr(key) if key is not None else None)


def test_worker_skips_llm_steps_without_key(db, monkeypatch, caplog):
    monkeypatch.setattr(worker_main, "_warned", set())
    called = []
    steps = [("one", lambda s: called.append(1) or 1)]

    with caplog.at_level(logging.WARNING, logger="worker"):
        for _ in range(2):
            result = worker_main.run_llm_steps(_settings(None), lambda: nullcontext(db), steps)
            assert result == worker_main.LLMStepsResult({}, False, None)

    assert called == []
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1  # one warning per process
    assert "нет ключа" in warnings[0]


def test_worker_seed_model_with_env_key_runs_all_steps(db, monkeypatch):
    monkeypatch.setattr(worker_main, "_warned", set())
    steps = [(name, lambda s: 1) for name, _ in worker_main.LLM_STEPS]
    assert [name for name, _ in steps] == list(worker_main.STEP_ROUTES)

    result = worker_main.run_llm_steps(_settings("key"), lambda: nullcontext(db), steps)

    assert result.results == dict.fromkeys(worker_main.STEP_ROUTES, 1)


def test_worker_skips_only_the_step_whose_model_is_not_ready(db, monkeypatch, caplog):
    monkeypatch.setattr(worker_main, "_warned", set())
    provider = new_provider(db, name="NoKey")
    model = new_model(db, provider)
    reg.save_routes(db, route(db, extraction=model.id))
    provider.api_key_enc = None
    db.flush()
    called = []

    def step(name):
        return lambda s: called.append(name) or 1

    steps = [("extraction", step("extraction")), ("digest", step("digest"))]

    with caplog.at_level(logging.WARNING, logger="worker"):
        for _ in range(2):
            result = worker_main.run_llm_steps(_settings("key"), lambda: nullcontext(db), steps)
            assert result.results == {"digest": 1}  # digest uses the default (ready) model

    assert called == ["digest", "digest"]
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "extraction" in warnings[0] and "NoKey" in warnings[0]


def test_worker_new_reason_warns_again(db, monkeypatch, caplog):
    monkeypatch.setattr(worker_main, "_warned", set())
    steps = [("extraction", lambda s: 1)]
    model = db.get(LlmModel, seed_model_id(db))

    with caplog.at_level(logging.WARNING, logger="worker"):
        worker_main.run_llm_steps(_settings(None), lambda: nullcontext(db), steps)
        model.is_enabled = False
        db.flush()
        worker_main.run_llm_steps(_settings("key"), lambda: nullcontext(db), steps)

    assert sum(r.levelno == logging.WARNING for r in caplog.records) == 2


def test_worker_failed_model_check_skips_all_steps(monkeypatch, caplog):
    called = []

    class Broken:
        def __enter__(self):
            raise RuntimeError("no database")

        def __exit__(self, *exc):
            return False

    with caplog.at_level(logging.ERROR, logger="worker"):
        result = worker_main.run_llm_steps(
            _settings("key"), Broken, [("one", lambda s: called.append(1) or 1)]
        )

    assert called == []
    assert result == worker_main.LLMStepsResult({}, False, None)
    assert any("checking LLM models failed" in r.message for r in caplog.records)


def test_worker_step_errors_do_not_stop_other_steps(db):
    def budget(session):
        raise BudgetExceeded("limit")

    def peak(session):
        raise PeakHoursDeferred("peak")

    def broken(session):
        raise RuntimeError("boom")

    steps = [("a", budget), ("b", peak), ("c", broken), ("d", lambda s: 5)]

    result = worker_main.run_llm_steps(_settings("key"), lambda: nullcontext(db), steps)

    assert result.results == {"d": 5}
    assert result.auth_failed is False
    assert result.last_error == ("c", "boom")  # budget and peak deferral are not "errors"


def test_worker_last_error_is_the_latest_failed_step(db):
    def broken(text):
        def step(session):
            raise RuntimeError(text)

        return step

    steps = [("a", broken("first")), ("b", lambda s: 1), ("c", broken("second"))]

    result = worker_main.run_llm_steps(_settings("key"), lambda: nullcontext(db), steps)

    assert result.results == {"b": 1}
    assert result.last_error == ("c", "second")


def test_worker_auth_error_skips_remaining_steps(db, caplog):
    called = []

    def extraction(session):
        raise LLMAuthError("Ключ DeepSeek не принят (HTTP 401)")

    def later(session):
        called.append(1)
        return 1

    steps = [("quick", lambda s: 2), ("extraction", extraction), ("digest", later)]

    with caplog.at_level(logging.WARNING, logger="worker"):
        result = worker_main.run_llm_steps(_settings("key"), lambda: nullcontext(db), steps)

    assert called == []
    assert result.auth_failed is True
    assert result.results == {"quick": 2}
    assert result.last_error == ("extraction", "Ключ DeepSeek не принят (HTTP 401)")
    assert sum(r.levelno == logging.WARNING for r in caplog.records) == 1  # one warning


def test_worker_auth_error_does_not_stick_to_the_next_pass(db):
    state = {"fail": True}

    def step(session):
        if state["fail"]:
            raise LLMAuthError("Ключ DeepSeek не принят (HTTP 401)")
        return 3

    steps = [("a", step)]

    def factory():
        return nullcontext(db)

    assert worker_main.run_llm_steps(_settings("key"), factory, steps).auth_failed is True
    state["fail"] = False
    again = worker_main.run_llm_steps(_settings("key"), factory, steps)
    assert again.auth_failed is False and again.results == {"a": 3}


def test_worker_default_steps_have_extraction_after_quick_analysis():
    assert [name for name, _ in worker_main.LLM_STEPS[:2]] == ["channel_quick", "extraction"]
    assert worker_main.EXTRACTION_BATCHES_PER_TICK == 10


# ---- reposts: copy of the original's extraction without an LLM (P10, item 5.3) ----


def _repost(db, channel, n, root, text=LONG, status="new"):
    post = _post(db, channel, n, text=text, status=status)
    post.origin_post_id = root.id
    db.flush()
    return post


def _extracted_root(db, channel, n):
    from core.prompts import save_snapshot

    root = _post(db, channel, n, status="done")
    digest = save_snapshot(db, "PREFIX-step-reuse", None)
    db.add(
        Extraction(
            post_id=root.id,
            snapshot_hash=digest,
            model="orig-model",
            data={"post_id": root.id, "skip": False, "summary": "итог", "claims": []},
            quote_ok_share=None,
            cost_usd=0.03,
            is_current=True,
        )
    )
    db.flush()
    return root


def test_repost_gets_a_copy_and_the_llm_is_not_called(db):
    from core.db.models import LlmUsage

    _prompt(db)
    a, b = _channel(db, 9701), _channel(db, 9702)
    root = _extracted_root(db, a, 1)
    repost = _repost(db, b, 2, root)
    llm = FakeLLM()

    processed = extraction_step(db, llm=llm)

    assert processed == 1
    assert llm.calls == []
    assert db.get(Post, repost.id).status == "done"
    copy_ = db.scalar(
        select(Extraction).where(Extraction.post_id == repost.id, Extraction.is_current)
    )
    original = db.scalar(select(Extraction).where(Extraction.post_id == root.id))
    assert copy_.cost_usd == 0 and copy_.model == "orig-model"
    assert copy_.data["reused_from"] == {"post_id": root.id, "extraction_id": original.id}
    assert copy_.data["claims"] == []
    assert db.scalars(select(LlmUsage)).all() == []


def test_copies_do_not_take_places_in_the_batch(db):
    _prompt(db)
    a, b = _channel(db, 9711), _channel(db, 9712)
    root = _extracted_root(db, a, 1)
    reposts = [_repost(db, b, n, root) for n in range(10, 13)]
    plain = [_post(db, b, n) for n in range(20, 20 + BATCH_SIZE)]
    llm = FakeLLM()

    processed = extraction_step(db, llm=llm)

    assert processed == 3 + BATCH_SIZE
    assert [len(c["ids"]) for c in llm.calls] == [BATCH_SIZE]
    assert set(llm.calls[0]["ids"]) == {p.id for p in plain}
    assert set(_statuses(db, reposts)) == {"done"}


def test_repost_waits_for_the_original_and_is_then_copied(db):
    _prompt(db)
    a, b = _channel(db, 9721), _channel(db, 9722)
    root = _post(db, a, 1, day=-1)  # older, `new`
    repost = _repost(db, b, 2, root)
    assert [p.id for p in db.scalars(_live_posts(False))] == [root.id]  # the repost waits
    llm = FakeLLM()

    extraction_step(db, llm=llm)

    # the original went through the LLM first; the repost never did
    assert [c["ids"] for c in llm.calls] == [[root.id]]
    assert db.get(Post, root.id).status == "done"
    assert db.get(Post, repost.id).status == "done"
    copy_ = db.scalar(select(Extraction).where(Extraction.post_id == repost.id))
    assert copy_.cost_usd == 0 and "reused_from" in copy_.data


def test_repost_of_original_without_extraction_goes_the_ordinary_way(db):
    _prompt(db)
    a, b = _channel(db, 9741), _channel(db, 9742)
    root = _post(db, a, 1, status="skipped")  # no extraction
    repost = _repost(db, b, 2, root)
    llm = FakeLLM()

    extraction_step(db, llm=llm)

    assert [c["ids"] for c in llm.calls] == [[repost.id]]
    assert db.get(Post, repost.id).status == "done"
    assert db.scalar(select(Extraction).where(Extraction.post_id == repost.id)).cost_usd == 0.01


@pytest.mark.parametrize("status", ["rejected", "paused", "archived"])
def test_repost_of_original_in_idle_channel_does_not_wait(db, status):
    _prompt(db)
    a, b = _channel(db, 9751, status=status), _channel(db, 9752)
    root = _post(db, a, 1)  # stays `new`: its channel is idle
    repost = _repost(db, b, 2, root)
    llm = FakeLLM()

    extraction_step(db, llm=llm)

    assert [c["ids"] for c in llm.calls] == [[repost.id]]
    assert db.get(Post, root.id).status == "new"
