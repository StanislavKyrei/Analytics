from datetime import UTC, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from core.bot import BotError
from core.db.models import Channel, Digest, Extraction, Post, Prompt, PromptSnapshot
from core.db.settings import set_setting
from core.digest import schedule
from core.digest.schedule import MAX_TITLES, digest_step, due_slot, format_notification
from core.llm_gateway import BudgetExceeded, LLMResult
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

    def __call__(self, chat_id, text):
        self.calls.append((chat_id, text))
        if self.error:
            raise self.error
        return 1


@pytest.fixture
def conf(monkeypatch):
    values = SimpleNamespace(
        app_tz="Asia/Tbilisi",
        bot_token=SecretStr("token"),
        notify_chat_id="42",
        admin_url="http://admin.local:8000/",
    )
    monkeypatch.setattr(schedule, "get_settings", lambda: values)
    return values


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


def test_step_builds_digest_and_notifies(ready, conf):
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


def test_step_bot_error_keeps_digest(ready, conf, caplog):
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


@pytest.mark.parametrize("field", ["bot_token", "notify_chat_id"])
def test_step_without_bot_settings_only_logs(ready, conf, field):
    db = ready
    setattr(conf, field, None)
    channel = _channel(db)
    post = _post(db, channel, utc(5, 3, 0))
    llm, send = FakeLLM([_story("a", channel, post)]), FakeSend()

    assert digest_step(db, llm, send, now=utc(5, 4, 35)) == 1

    (digest,) = _digests(db)
    assert digest.sent_at is None
    assert send.calls == []


def test_step_llm_error_propagates_without_digest(ready, conf):
    db = ready
    channel = _channel(db)
    _post(db, channel, utc(5, 3, 0))
    send = FakeSend()

    with pytest.raises(BudgetExceeded):
        digest_step(db, FakeLLM(error=BudgetExceeded("limit")), send, now=utc(5, 4, 35))
    assert _digests(db) == []
    assert send.calls == []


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
