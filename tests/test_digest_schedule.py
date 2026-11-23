from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from core.bot import BotError
from core.config import Settings
from core.db.models import (
    Channel,
    Digest,
    Extraction,
    Forecast,
    Post,
    Prompt,
    PromptSnapshot,
    TgBot,
)
from core.db.settings import get_setting, set_setting
from core.digest import schedule
from core.digest.build import DIGEST_LOCK_KEY, digest_lock
from core.digest.schedule import (
    DIGEST_RETRY_PAUSE,
    MAX_TITLES,
    digest_step,
    due_slot,
    format_notification,
    last_digest_error,
)
from core.llm_gateway import BudgetExceeded, LLMAuthError, LLMError, LLMRejected, LLMResult
from core.questions.store import create_question, link_forecast
from core.telegram_setup import create_bot, create_target, set_notify_route
from worker import main as worker_main

TBILISI = ZoneInfo("Asia/Tbilisi")
TIMES = ["08:30", "19:00"]
_counter = {"n": 0}


def utc(day, hour, minute=0):
    """A UTC moment in November 2026."""
    return datetime(2026, 11, day, hour, minute, tzinfo=UTC)


# --- due_slot --------------------------------------------------------------------------------
# Asia/Tbilisi is UTC+4: 08:30 local = 04:30 UTC, 19:00 local = 15:00 UTC.


def test_due_slot_before_first_slot_of_the_day_gives_previous_evening():
    assert due_slot(utc(5, 4, 29), TIMES, TBILISI, None) == utc(4, 15)


def test_due_slot_morning_slot():
    assert due_slot(utc(5, 4, 30), TIMES, TBILISI, None) == utc(5, 4, 30)
    assert due_slot(utc(5, 14, 59), TIMES, TBILISI, None) == utc(5, 4, 30)


def test_due_slot_evening_slot():
    assert due_slot(utc(5, 15, 0), TIMES, TBILISI, None) == utc(5, 15)


def test_due_slot_uses_local_date_near_midnight():
    # 21:00 UTC is 01:00 next day in Tbilisi; the latest slot is still the evening one.
    assert due_slot(utc(5, 21, 0), TIMES, TBILISI, None) == utc(5, 15)
    assert due_slot(utc(5, 23, 59), ["00:30"], TBILISI, None) == utc(5, 20, 30)


def test_due_slot_covered_by_last_digest():
    assert due_slot(utc(5, 5, 0), TIMES, TBILISI, utc(5, 4, 31)) is None
    assert due_slot(utc(5, 5, 0), TIMES, TBILISI, utc(5, 4, 30)) is None


def test_due_slot_not_covered_by_digest_before_slot():
    assert due_slot(utc(5, 5, 0), TIMES, TBILISI, utc(5, 4, 29)) == utc(5, 4, 30)
    assert due_slot(utc(5, 15, 1), TIMES, TBILISI, utc(5, 4, 31)) == utc(5, 15)


def test_due_slot_after_downtime_is_the_latest_slot_only():
    # Three slots were missed; one (the latest) is returned.
    assert due_slot(utc(8, 5, 0), TIMES, TBILISI, utc(5, 4, 31)) == utc(8, 4, 30)


def test_due_slot_invalid_and_empty_times():
    invalid = ["", "25:00", "8", "ab:cd", "08:60", "1:2:3", None, 7]
    assert due_slot(utc(5, 5, 0), [], TBILISI, None) is None
    assert due_slot(utc(5, 5, 0), invalid, TBILISI, None) is None
    assert due_slot(utc(5, 5, 0), ["bad", "08:30"], TBILISI, None) == utc(5, 4, 30)


# --- digest_step ------------------------------------------------------------------------------


class FakeLLM:
    def __init__(self, stories=None, error=None):
        self.stories = stories
        self.error = error
        self.calls = 0

    def __call__(self, session, **kwargs):
        self.calls += 1
        if self.error:
            raise self.error
        return LLMResult(text="", data={"stories": self.stories or []}, cost_usd=0.01, model="m")


class FakeSend:
    def __init__(self, error=None):
        self.error = error
        self.calls: list[tuple] = []

    def __call__(self, chat_id, text, *, token):
        self.calls.append((chat_id, text, token))
        if self.error:
            raise self.error
        return 1


@pytest.fixture
def conf(monkeypatch):
    values = SimpleNamespace(app_tz="Asia/Tbilisi", admin_url="http://admin.local:8000/")
    monkeypatch.setattr(schedule, "get_settings", lambda: values)
    return values


@pytest.fixture
def routed(db):
    """A notify target with a bot, set as the `digest` route."""
    bot = create_bot(db, title="Бот", token="1:bot-token-1", username=None)
    target = create_target(db, kind="notify", chat_id="42", title="Чат", bot_id=bot.id)
    set_notify_route(db, "digest", target.id)
    db.flush()
    return target


@pytest.fixture
def ready(db):
    """Times set, an active digest prompt."""
    set_setting(db, "digest_times", TIMES)
    if db.scalar(select(Prompt).where(Prompt.kind == "digest", Prompt.is_active)) is None:
        db.add(Prompt(kind="digest", version=9002, text="ПРОМПТ", is_active=True))
    db.flush()
    return db


def _channel(db):
    _counter["n"] += 1
    channel = Channel(status="active", username=f"sch{_counter['n']}", title=f"К{_counter['n']}")
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, date):
    _counter["n"] += 1
    post = Post(channel_id=channel.id, tg_msg_id=_counter["n"], date=date, text="t", status="done")
    db.add(post)
    db.flush()
    if db.get(PromptSnapshot, "digest-schedule-test") is None:
        db.add(PromptSnapshot(hash="digest-schedule-test", text="p"))
        db.flush()
    db.add(
        Extraction(
            post_id=post.id,
            snapshot_hash="digest-schedule-test",
            model="m",
            data={"summary": "Итог", "claims": []},
            is_current=True,
        )
    )
    db.flush()
    return post


def _story(key, channel, post, title=None):
    return {
        "key": key,
        "title": title or f"Сюжет {key}",
        "positions": [{"channel_id": channel.id, "post_ids": [post.id], "text": "поз"}],
    }


def _digests(db):
    return list(db.scalars(select(Digest).order_by(Digest.id)))


def test_step_before_any_slot_does_nothing(ready, conf):
    # 04:29 UTC on the 5th: slot of the 4th evening is the latest; covered by a digest at 15:30.
    db = ready
    db.add(
        Digest(
            created_at=utc(4, 15, 30),
            period_from=utc(3, 15),
            period_to=utc(4, 15, 30),
            content={"stories": []},
            cost_usd=0,
        )
    )
    db.flush()
    llm, send = FakeLLM(), FakeSend()

    assert digest_step(db, llm, send, now=utc(5, 4, 29)) == 0
    assert llm.calls == 0 and send.calls == []


def test_step_builds_digest_and_notifies(ready, conf, routed):
    db = ready
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    llm = FakeLLM([_story("a", channel, post, "Первый сюжет")])
    send = FakeSend()
    now = utc(5, 4, 35)

    assert digest_step(db, llm, send, now=now) == 1

    (digest,) = _digests(db)
    assert digest.sent_at == now
    assert send.calls == [
        (
            "42",
            f"Сводка 05.11 08:35\n\n• Первый сюжет\n\nhttp://admin.local:8000/digests/{digest.id}",
            "1:bot-token-1",
        )
    ]
    # The slot is covered now: the next tick does nothing.
    assert digest_step(db, llm, send, now=utc(5, 4, 36)) == 0
    assert llm.calls == 1 and len(send.calls) == 1


def test_step_missed_slots_build_one_digest(ready, conf):
    db = ready
    channel = _channel(db)
    post = _post(db, channel, utc(7, 10, 0))
    llm, send = FakeLLM([_story("a", channel, post)]), FakeSend()

    # The worker was down for two days: one digest, not four.
    assert digest_step(db, llm, send, now=utc(7, 16, 0)) == 1
    assert digest_step(db, llm, send, now=utc(7, 16, 1)) == 0
    assert llm.calls == 1 and len(_digests(db)) == 1


def test_step_no_posts_no_digest_no_notification(ready, conf):
    db = ready
    llm, send = FakeLLM(), FakeSend()

    assert digest_step(db, llm, send, now=utc(5, 4, 35)) == 0
    assert _digests(db) == []
    assert llm.calls == 0 and send.calls == []
    # The slot stays uncovered: posts that appear later are picked up on a later tick.
    channel = _channel(db)
    post = _post(db, channel, utc(5, 4, 40))
    llm = FakeLLM([_story("a", channel, post)])
    assert digest_step(db, llm, send, now=utc(5, 4, 50)) == 1


def test_step_bot_error_keeps_digest(ready, conf, routed, caplog):
    db = ready
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    llm = FakeLLM([_story("a", channel, post)])
    send = FakeSend(error=BotError("Bot API: chat not found"))

    assert digest_step(db, llm, send, now=utc(5, 4, 35)) == 1

    (digest,) = _digests(db)
    assert digest.sent_at is None
    assert "chat not found" in caplog.text
    assert "token" not in caplog.text
    # No retry of the notification.
    assert digest_step(db, llm, send, now=utc(5, 4, 36)) == 0
    assert len(send.calls) == 1


def test_step_without_route_only_logs(ready, conf, caplog):
    db = ready
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    llm, send = FakeLLM([_story("a", channel, post)]), FakeSend()

    with caplog.at_level("INFO", logger="core.digest.schedule"):
        assert digest_step(db, llm, send, now=utc(5, 4, 35)) == 1

    (digest,) = _digests(db)
    assert digest.sent_at is None
    assert send.calls == []
    assert "no notification route" in caplog.text


def test_step_urgent_route_does_not_notify_about_digest(ready, conf, routed):
    db = ready
    set_notify_route(db, "digest", None)
    set_notify_route(db, "urgent", routed.id)
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    llm, send = FakeLLM([_story("a", channel, post)]), FakeSend()

    assert digest_step(db, llm, send, now=utc(5, 4, 35)) == 1

    assert send.calls == []
    assert _digests(db)[0].sent_at is None


def test_step_unreadable_bot_token_keeps_digest(ready, conf, routed, caplog):
    db = ready
    db.get(TgBot, routed.bot_id).token_enc = "not-a-valid-token"
    db.flush()
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    llm, send = FakeLLM([_story("a", channel, post)]), FakeSend()

    assert digest_step(db, llm, send, now=utc(5, 4, 35)) == 1

    (digest,) = _digests(db)
    assert digest.sent_at is None
    assert send.calls == []
    assert "Токен бота не читается" in caplog.text


def test_step_llm_error_propagates_without_digest(ready, conf):
    db = ready
    channel = _channel(db)
    _post(db, channel, utc(5, 3, 0))
    send = FakeSend()

    with pytest.raises(BudgetExceeded):
        digest_step(db, FakeLLM(error=BudgetExceeded("limit")), send, now=utc(5, 4, 35))
    assert _digests(db) == []
    assert send.calls == []


def test_step_auth_error_propagates_without_digest(ready, conf):
    db = ready
    channel = _channel(db)
    _post(db, channel, utc(5, 3, 0))
    send = FakeSend()
    error = LLMAuthError("Ключ DeepSeek не принят (HTTP 401)")

    with pytest.raises(LLMAuthError):
        digest_step(db, FakeLLM(error=error), send, now=utc(5, 4, 35))
    assert _digests(db) == []
    assert send.calls == []


# --- attempts per slot ------------------------------------------------------------------------


class BadAnswerLLM(FakeLLM):
    """Answers with data that is not a digest: `build_digest` raises DigestFailed."""

    def __call__(self, session, **kwargs):
        self.calls += 1
        return LLMResult(text="", data=["not an object"], cost_usd=0.01, model="m")


def _bad_answer_llm():
    return BadAnswerLLM()


def _attempts(db):
    return get_setting(db, "digest_attempts")


def test_step_failed_digest_gets_three_attempts_with_pause(ready, conf, caplog):
    db = ready
    channel = _channel(db)
    _post(db, channel, utc(5, 3, 0))
    llm, send = _bad_answer_llm(), FakeSend()
    start = utc(5, 4, 35)

    for i in range(3):
        assert digest_step(db, llm, send, now=start + i * DIGEST_RETRY_PAUSE) == 0
    assert llm.calls == 3 * 2  # each build asks the model twice (one retry of an unusable answer)
    record = _attempts(db)
    assert record["count"] == 3
    assert record["slot"] == utc(5, 4, 30).isoformat()
    assert record["last_at"] == (start + 2 * DIGEST_RETRY_PAUSE).isoformat()
    assert "Не удалось получить сводку" in record["error"]
    assert "attempt 3 of 3" in caplog.text

    # The fourth attempt does not happen, however much time passes within the slot.
    assert digest_step(db, llm, send, now=start + timedelta(hours=3)) == 0
    assert llm.calls == 6
    assert _digests(db) == [] and send.calls == []


def test_step_waits_fifteen_minutes_after_a_failure(ready, conf):
    db = ready
    channel = _channel(db)
    _post(db, channel, utc(5, 3, 0))
    llm, send = _bad_answer_llm(), FakeSend()

    digest_step(db, llm, send, now=utc(5, 4, 35))
    calls = llm.calls
    assert digest_step(db, llm, send, now=utc(5, 4, 45)) == 0
    assert digest_step(db, llm, send, now=utc(5, 4, 49)) == 0
    assert llm.calls == calls
    assert _attempts(db)["count"] == 1

    digest_step(db, llm, send, now=utc(5, 4, 50))
    assert llm.calls > calls
    assert _attempts(db)["count"] == 2


def test_step_new_slot_gives_three_attempts_again(ready, conf):
    db = ready
    channel = _channel(db)
    _post(db, channel, utc(5, 3, 0))
    llm, send = _bad_answer_llm(), FakeSend()
    for i in range(4):
        digest_step(db, llm, send, now=utc(5, 4, 35) + i * DIGEST_RETRY_PAUSE)
    assert _attempts(db)["count"] == 3
    calls = llm.calls

    # 15:00 UTC is the evening slot.
    assert digest_step(db, llm, send, now=utc(5, 15, 5)) == 0

    assert llm.calls > calls
    record = _attempts(db)
    assert record["slot"] == utc(5, 15).isoformat() and record["count"] == 1


def test_step_rejected_request_counts_as_attempt_and_is_not_raised(ready, conf):
    db = ready
    channel = _channel(db)
    _post(db, channel, utc(5, 3, 0))
    llm = FakeLLM(error=LLMRejected("Запрос отклонён DeepSeek (HTTP 400): content risk"))

    assert digest_step(db, llm, FakeSend(), now=utc(5, 4, 35)) == 0

    record = _attempts(db)
    assert record["count"] == 1 and "HTTP 400" in record["error"]
    assert llm.calls == 1  # a rejection is not retried inside the build


@pytest.mark.parametrize(
    "error", [BudgetExceeded("limit"), LLMAuthError("Ключ не принят"), LLMError("network")]
)
def test_step_other_errors_propagate_and_are_not_counted(ready, conf, error):
    db = ready
    channel = _channel(db)
    _post(db, channel, utc(5, 3, 0))

    with pytest.raises(type(error)):
        digest_step(db, FakeLLM(error=error), FakeSend(), now=utc(5, 4, 35))

    assert _attempts(db) is None


def test_step_success_after_failure_clears_attempts(ready, conf):
    db = ready
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    send = FakeSend()
    digest_step(db, _bad_answer_llm(), send, now=utc(5, 4, 35))
    assert _attempts(db)["count"] == 1

    llm = FakeLLM([_story("a", channel, post)])
    assert digest_step(db, llm, send, now=utc(5, 4, 51)) == 1

    assert not _attempts(db)
    assert len(_digests(db)) == 1


def test_last_digest_error_for_current_open_slot(ready, conf):
    db = ready
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    assert last_digest_error(db, utc(5, 4, 40)) is None

    digest_step(
        db,
        FakeLLM(error=LLMRejected("Запрос отклонён DeepSeek (HTTP 400): x")),
        None,
        now=utc(5, 4, 35),
    )

    assert "HTTP 400" in last_digest_error(db, utc(5, 4, 40))
    assert "HTTP 400" in last_digest_error(db, utc(5, 10, 0))  # same slot, still open
    # A new slot has no error of its own.
    assert last_digest_error(db, utc(5, 15, 1)) is None
    # A digest closes the slot: the error is hidden.
    llm = FakeLLM([_story("a", channel, post)])
    digest_step(db, llm, FakeSend(), now=utc(5, 4, 51))
    assert last_digest_error(db, utc(5, 5, 0)) is None


def test_last_digest_error_hidden_when_slot_is_covered_by_manual_build(ready, conf):
    db = ready
    channel = _channel(db)
    _post(db, channel, utc(5, 3, 0))
    digest_step(db, FakeLLM(error=LLMRejected("400")), None, now=utc(5, 4, 35))
    db.add(
        Digest(
            created_at=utc(5, 4, 40),
            period_from=utc(4, 15),
            period_to=utc(5, 4, 40),
            content={"stories": []},
            cost_usd=0,
        )
    )
    db.flush()

    assert last_digest_error(db, utc(5, 4, 45)) is None


def test_step_without_digest_times_does_nothing(db, conf):
    set_setting(db, "digest_times", [])
    llm, send = FakeLLM(), FakeSend()
    assert digest_step(db, llm, send, now=utc(5, 4, 35)) == 0
    assert llm.calls == 0


# --- format_notification ----------------------------------------------------------------------


def _digest_with_titles(n):
    stories = [{"title": f"Сюжет {i}"} for i in range(n)]
    return Digest(id=7, created_at=utc(5, 15, 5), content={"stories": stories})


def test_notification_limits_titles():
    text = format_notification(_digest_with_titles(MAX_TITLES + 3), TBILISI, "http://h:1")
    lines = text.split("\n")
    assert lines[0] == "Сводка 05.11 19:05"
    assert lines[2] == "• Сюжет 0"
    assert lines[2 + MAX_TITLES - 1] == f"• Сюжет {MAX_TITLES - 1}"
    assert lines[2 + MAX_TITLES] == "… и ещё 3"
    assert lines[-1] == "http://h:1/digests/7"
    assert lines[-2] == ""


def test_notification_without_stories():
    text = format_notification(_digest_with_titles(0), TBILISI, "http://h:1")
    assert text == "Сводка 05.11 19:05\n\nhttp://h:1/digests/7"


# --- worker -----------------------------------------------------------------------------------


def test_worker_has_digest_step_after_metric_runs(db, monkeypatch):
    names = [name for name, _ in worker_main.LLM_STEPS]
    assert names.index("digest") == names.index("metric_runs") + 1
    calls = []
    monkeypatch.setattr(worker_main, "digest_step", lambda s: calls.append(s) or 1)

    assert dict(worker_main.LLM_STEPS)["digest"](db) == 1
    assert calls == [db]


# --- digest lock -------------------------------------------------------------------------------


@pytest.fixture
def other_connection(migrated_db_url):
    """A separate connection (as another process) to take or probe the digest lock."""
    engine = create_engine(migrated_db_url)
    connection = engine.connect()
    try:
        yield connection
    finally:
        connection.close()
        engine.dispose()


def _hold(connection):
    connection.execute(text("SELECT pg_advisory_lock(:k)"), {"k": DIGEST_LOCK_KEY})


def _release(connection):
    connection.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": DIGEST_LOCK_KEY})


def _can_take(connection) -> bool:
    got = connection.execute(
        text("SELECT pg_try_advisory_lock(:k)"), {"k": DIGEST_LOCK_KEY}
    ).scalar()
    if got:
        _release(connection)
    return bool(got)


def test_step_does_nothing_while_the_lock_is_held_elsewhere(ready, conf, other_connection, caplog):
    db = ready
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    llm = FakeLLM([_story("a", channel, post)])
    _hold(other_connection)

    with caplog.at_level("INFO", logger="core.digest.schedule"):
        assert digest_step(db, llm, FakeSend(), now=utc(5, 5, 0)) == 0

    assert llm.calls == 0 and _digests(db) == []
    assert "already being built" in caplog.text
    _release(other_connection)

    assert digest_step(db, llm, FakeSend(), now=utc(5, 5, 0)) == 1
    assert llm.calls == 1 and len(_digests(db)) == 1


def test_step_twice_gives_one_digest(ready, conf):
    db = ready
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    llm = FakeLLM([_story("a", channel, post)])

    assert digest_step(db, llm, FakeSend(), now=utc(5, 5, 0)) == 1
    assert digest_step(db, llm, FakeSend(), now=utc(5, 5, 1)) == 0

    assert llm.calls == 1 and len(_digests(db)) == 1


def test_lock_is_released_after_an_exception_in_the_block(db, other_connection):
    with pytest.raises(RuntimeError):
        with digest_lock(db) as got:
            assert got is True
            assert not _can_take(other_connection)  # held inside the block
            raise RuntimeError("boom")

    assert _can_take(other_connection)


def test_lock_not_taken_is_not_released_by_the_loser(db, other_connection):
    _hold(other_connection)
    with digest_lock(db) as got:
        assert got is False
    # the holder still owns the lock: the loser must not have unlocked it
    assert not _can_take_from_session(db)
    _release(other_connection)
    assert _can_take_from_session(db)


def _can_take_from_session(db) -> bool:
    with digest_lock(db) as got:
        return got


def test_lock_with_engine_bind_uses_own_connection_and_closes_it(migrated_db_url, other_connection):
    engine = create_engine(migrated_db_url, pool_size=2, max_overflow=0)
    try:
        with Session(engine) as session:
            with digest_lock(session) as got:
                assert got is True
                assert not _can_take(other_connection)
                assert engine.pool.checkedout() == 1  # the lock's own connection
            assert engine.pool.checkedout() == 0
        assert _can_take(other_connection)  # unlocked on the same connection
    finally:
        engine.dispose()


def test_worker_has_theses_step_after_digest(db, monkeypatch):
    names = [name for name, _ in worker_main.LLM_STEPS]
    assert names.index("theses") == names.index("digest") + 1
    assert worker_main.STEP_ROUTES["theses"] == "theses"
    calls = []
    monkeypatch.setattr(worker_main, "theses_step", lambda s: calls.append(s) or 1)

    assert dict(worker_main.LLM_STEPS)["theses"](db) == 1
    assert calls == [db]


def test_worker_has_forecast_link_step_after_extraction(db, monkeypatch):
    names = [name for name, _ in worker_main.LLM_STEPS]
    assert names.index("forecast_link") == names.index("extraction") + 1
    assert worker_main.STEP_ROUTES["forecast_link"] == "forecast_link"
    calls = []
    monkeypatch.setattr(worker_main, "forecast_link_step", lambda s: calls.append(s) or 3)

    assert dict(worker_main.LLM_STEPS)["forecast_link"](db) == 3
    assert calls == [db]


def test_worker_has_outcome_hint_step_between_theses_and_profile(db, monkeypatch):
    names = [name for name, _ in worker_main.LLM_STEPS]
    assert names == [
        "channel_quick",
        "extraction",
        "forecast_link",
        "metric_runs",
        "digest",
        "theses",
        "outcome_hint",
        "profile",
        "channel_view",
    ]
    assert worker_main.STEP_ROUTES["outcome_hint"] == "outcome_hint"
    calls = []
    monkeypatch.setattr(worker_main, "outcome_hint_step", lambda s: calls.append(s) or 1)

    assert dict(worker_main.LLM_STEPS)["outcome_hint"](db) == 1
    assert calls == [db]


def test_worker_has_channel_view_step_last_after_profile(db, monkeypatch):
    names = [name for name, _ in worker_main.LLM_STEPS]
    assert names[-1] == "channel_view"
    assert names.index("channel_view") == names.index("profile") + 1
    assert worker_main.STEP_ROUTES["channel_view"] == "channel_view"
    calls = []
    monkeypatch.setattr(worker_main, "channel_view_step", lambda s: calls.append(s) or 1)

    assert dict(worker_main.LLM_STEPS)["channel_view"](db) == 1
    assert calls == [db]


# --- the P11 steps are off by default ---------------------------------------------------------


class PurposeLLM:
    """Records the `purpose` of every call and answers with an empty valid result."""

    def __init__(self):
        self.purposes: list[str] = []

    def __call__(self, session, **kwargs):
        self.purposes.append(kwargs["purpose"])
        return LLMResult(text="", data={"links": []}, cost_usd=0.01, model="m")


def _p11_world(db):
    """Data on which every P11 step would call the model if it were switched on."""
    now = datetime.now(UTC)
    for kind in ("theses", "forecast_link", "outcome_hint"):
        if db.scalar(select(Prompt).where(Prompt.kind == kind, Prompt.is_active)) is None:
            db.add(Prompt(kind=kind, version=9003, text="ПРОМПТ JSON", is_active=True))
    channels = [_channel(db), _channel(db)]
    posts = [_post(db, channel, now - timedelta(days=2)) for channel in channels]
    positions = [
        {"channel_id": c.id, "post_ids": [p.id], "text": "поз"}
        for c, p in zip(channels, posts, strict=True)
    ]
    db.add(
        Digest(
            period_from=now - timedelta(days=1),
            period_to=now,
            content={"stories": [{"key": "s", "title": "Сюжет", "positions": positions}]},
        )
    )

    forecasts = []
    for post in posts:
        extraction = db.scalar(select(Extraction).where(Extraction.post_id == post.id))
        forecast = Forecast(
            post_id=post.id, extraction_id=extraction.id, claim_local_id="c1", text="Прогноз"
        )
        db.add(forecast)
        forecasts.append(forecast)
    db.flush()
    question = create_question(db, "Вопрос", deadline=datetime(2020, 1, 1).date())
    link_forecast(db, forecasts[0], question, "same")  # the second forecast stays unlinked
    db.flush()


def test_p11_steps_switched_off_make_no_llm_calls(db, monkeypatch):

    monkeypatch.setattr(worker_main, "_warned", set())
    _p11_world(db)
    llm = PurposeLLM()
    for name in ("theses_step", "forecast_link_step", "outcome_hint_step"):
        step = getattr(worker_main, name)
        monkeypatch.setattr(worker_main, name, lambda s, step=step: step(s, llm=llm))
    new_steps = [
        (name, fn)
        for name, fn in worker_main.LLM_STEPS
        if name in ("theses", "forecast_link", "outcome_hint")
    ]
    settings = Settings(deepseek_api_key=SecretStr("key"))

    result = worker_main.run_llm_steps(settings, lambda: nullcontext(db), new_steps)

    assert result.results == {"theses": 0, "forecast_link": 0, "outcome_hint": 0}
    assert llm.purposes == []

    # Control: the same data does reach the model once a switch is on.
    set_setting(db, "forecast_link_enabled", True)
    worker_main.run_llm_steps(settings, lambda: nullcontext(db), new_steps)
    assert llm.purposes == ["forecast_link"]
