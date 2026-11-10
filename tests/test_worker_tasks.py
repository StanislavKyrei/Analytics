import asyncio
import logging
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import func, select
from telethon.errors import UsernameInvalidError, UsernameNotOccupiedError

from core.collector import worker_tasks
from core.collector.telegram import TelegramCollector
from core.collector.worker_tasks import (
    poll_interval,
    resolve_step,
    run_tick,
    session_file_exists,
)
from core.config import Settings
from core.db.models import Channel, Post
from tests.test_telegram import FakeClient, msg

NOW = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _reset_telegram_warnings():
    worker_tasks._warned_telegram.clear()


async def _no_sleep(_):
    pass


def messages(ids, base=NOW):
    """One message per id, one hour apart (the bigger the id, the newer)."""
    return [msg(i, date=base - timedelta(hours=100 - i)) for i in ids]


class Env:
    """Settings with an existing session file plus a collector factory over a fake client."""

    def __init__(self, tmp_path, client):
        session_file = tmp_path / "collector.session"
        session_file.write_text("x")
        self.settings = Settings(
            database_url="postgresql://x",
            tg_api_id=1,
            tg_api_hash="h",
            tg_session_path=str(session_file),
        )
        self.client = client
        self.connects = 0

    def collector_factory(self, settings, pause):
        self.connects += 1
        return TelegramCollector(self.client, pause=0, sleep=_no_sleep)


def tick_result(db, env, now=NOW, **kw):
    return asyncio.run(
        run_tick(lambda: nullcontext(db), env.collector_factory, env.settings, now, **kw)
    )


def tick(db, env, now=NOW, **kw):
    """The four counters as a plain tuple (the Telegram status is checked separately)."""
    return tuple(tick_result(db, env, now, **kw)[:4])


def add_channel(db, tg_id=1, username="chan", status="backfill", since=None, **kw):
    ch = Channel(
        tg_id=tg_id,
        username=username,
        status=status,
        backfill_since=since or NOW - timedelta(days=365),
        **kw,
    )
    db.add(ch)
    db.commit()
    return ch


def count_posts(db, channel):
    return db.scalar(select(func.count()).select_from(Post).where(Post.channel_id == channel.id))


def test_backfill_over_several_ticks_reaches_active(db, tmp_path):
    env = Env(tmp_path, FakeClient(messages(range(1, 26))))
    ch = add_channel(db)

    r1 = tick(db, env, backfill_limit=10)
    assert r1 == (0, 1, 0, 0)
    db.refresh(ch)
    assert (ch.status, ch.backfill_offset_id, ch.backfill_done, ch.last_msg_id) == (
        "backfill",
        16,
        10,
        25,
    )
    tick(db, env, backfill_limit=10)
    tick(db, env, backfill_limit=10)  # ids 5..1: short batch, still not finished
    db.refresh(ch)
    assert ch.status == "backfill"
    assert (ch.backfill_offset_id, ch.backfill_done) == (1, 25)

    tick(db, env, backfill_limit=10)  # empty batch: history is over
    db.refresh(ch)
    assert ch.status == "active"
    assert ch.last_msg_id == 25
    assert ch.last_polled_at == NOW
    assert count_posts(db, ch) == 25
    assert db.scalar(select(func.count()).select_from(Post).where(Post.is_backfill.is_(False))) == 0


def test_backfill_stops_at_since_and_does_not_save_older_posts(db, tmp_path):
    # id i is dated NOW - (100 - i) hours; since = 20 hours before the newest (id 20)
    env = Env(tmp_path, FakeClient(messages(range(1, 21))))
    since = NOW - timedelta(hours=100 - 12)  # posts with id >= 12 are inside the period
    ch = add_channel(db, since=since)

    tick(db, env, backfill_limit=500)
    db.refresh(ch)
    assert ch.status == "active"
    assert ch.last_msg_id == 20
    ids = sorted(db.scalars(select(Post.tg_msg_id).where(Post.channel_id == ch.id)))
    assert ids == list(range(12, 21))


def test_poll_adds_new_posts_and_repeat_does_not_duplicate(db, tmp_path):
    client = FakeClient(messages(range(1, 6)))
    env = Env(tmp_path, client)
    ch = add_channel(db)
    tick(db, env)  # all 5 in one batch
    tick(db, env)  # empty batch -> active
    db.refresh(ch)
    assert ch.status == "active" and count_posts(db, ch) == 5

    # Not due yet: Telegram is not touched at all.
    connects = env.connects
    assert tick(db, env, now=NOW + timedelta(hours=1)) == (0, 0, 0, 0)
    assert env.connects == connects

    client.messages += messages([6, 7])
    later = NOW + timedelta(hours=4)
    assert tick(db, env, now=later) == (0, 0, 1, 0)
    db.refresh(ch)
    assert ch.last_msg_id == 7 and ch.last_polled_at == later
    assert count_posts(db, ch) == 7
    assert db.scalar(select(Post.is_backfill).where(Post.tg_msg_id == 7)) is False

    # Nothing new: no rows, but last_polled_at moves; force_poll ignores the interval.
    assert tick(db, env, now=later + timedelta(hours=4)) == (0, 0, 1, 0)
    assert tick(db, env, now=later + timedelta(hours=4, minutes=1), force_poll=True) == (0, 0, 1, 0)
    db.refresh(ch)
    assert ch.last_polled_at == later + timedelta(hours=4, minutes=1)
    assert count_posts(db, ch) == 7


def test_poll_interval_comes_from_settings_table(db):
    assert poll_interval(db) == timedelta(hours=3)


class RoutingClient(FakeClient):
    """Several channels in one fake client: the entity carries the channel name."""

    def __init__(self, by_name, broken=()):
        super().__init__([])
        self.by_name = by_name
        self.broken = set(broken)

    async def get_entity(self, name):
        return NS(id=1, name=name, broadcast=True)

    async def get_messages(self, entity, limit=None, offset_id=0, min_id=0, reverse=False, **kw):
        if entity.name in self.broken:
            raise RuntimeError("boom")
        self.messages = sorted(self.by_name[entity.name], key=lambda m: m.id)
        return await super().get_messages(entity, limit, offset_id, min_id, reverse, **kw)


def test_error_in_one_channel_does_not_stop_the_others(db, tmp_path, caplog):
    client = RoutingClient({"bad": messages([1, 2]), "good": messages([1, 2, 3])}, broken={"bad"})
    env = Env(tmp_path, client)
    bad = add_channel(db, tg_id=1, username="bad")
    good = add_channel(db, tg_id=2, username="good")

    with caplog.at_level(logging.ERROR):
        result = tick(db, env)
    assert result == (0, 1, 0, 1)
    assert "backfill failed for @bad" in caplog.text
    db.refresh(bad)
    db.refresh(good)
    assert bad.status == "backfill" and bad.backfill_done == 0
    assert count_posts(db, good) == 3 and good.backfill_done == 3


def test_poll_error_in_one_channel_does_not_stop_the_others(db, tmp_path):
    client = RoutingClient({"a": messages([1, 2, 3]), "b": messages([1, 2, 3])}, broken={"a"})
    env = Env(tmp_path, client)
    a = add_channel(db, tg_id=1, username="a", status="active", last_msg_id=1)
    b = add_channel(db, tg_id=2, username="b", status="active", last_msg_id=1)

    assert tick(db, env) == (0, 0, 1, 1)
    db.refresh(a)
    db.refresh(b)
    assert a.last_polled_at is None and a.last_msg_id == 1
    assert b.last_msg_id == 3 and b.last_polled_at == NOW and count_posts(db, b) == 2


def test_no_session_file_skips_telegram_with_warning(db, tmp_path, caplog):
    env = Env(tmp_path, FakeClient([]))
    env.settings = Settings(
        database_url="postgresql://x",
        tg_api_id=1,
        tg_api_hash="h",
        tg_session_path=str(tmp_path / "missing.session"),
    )
    ch = add_channel(db)

    with caplog.at_level(logging.WARNING):
        assert tick(db, env) == (0, 0, 0, 0)
    assert "session" in caplog.text
    assert env.connects == 0
    db.refresh(ch)
    assert ch.status == "backfill"


def test_no_channels_means_no_connection(db, tmp_path):
    env = Env(tmp_path, FakeClient([]))
    assert tick(db, env) == (0, 0, 0, 0)
    assert env.connects == 0


def test_not_authorized_session_is_skipped_without_error(db, tmp_path, caplog):
    client = FakeClient(messages([1]))
    client.authorized = False
    env = Env(tmp_path, client)
    add_channel(db)
    with caplog.at_level(logging.WARNING):
        assert tick(db, env) == (0, 0, 0, 0)
    assert "not authorized" in caplog.text


# --- Telegram status in the tick result ----------------------------------------------------


def _settings(tmp_path, **kw):
    return Settings(database_url="postgresql://x", **kw)


def test_status_no_credentials_does_not_build_the_collector(db, tmp_path, caplog):
    env = Env(tmp_path, FakeClient(messages([1])))
    env.settings = _settings(tmp_path, tg_session_path=str(tmp_path / "collector.session"))
    add_channel(db)

    with caplog.at_level(logging.WARNING):
        result = tick_result(db, env)
    assert result == (0, 0, 0, 0, "no_credentials")
    assert result.telegram == "no_credentials"
    assert env.connects == 0
    assert "TG_API_ID" in caplog.text


def test_status_no_credentials_when_only_the_hash_is_missing(db, tmp_path):
    env = Env(tmp_path, FakeClient([]))
    env.settings = _settings(
        tmp_path, tg_api_id=1, tg_session_path=str(tmp_path / "collector.session")
    )
    assert tick_result(db, env).telegram == "no_credentials"
    assert env.connects == 0


def test_status_no_credentials_is_checked_before_the_session_file(db, tmp_path):
    env = Env(tmp_path, FakeClient([]))
    env.settings = _settings(tmp_path, tg_session_path=str(tmp_path / "missing.session"))
    assert tick_result(db, env).telegram == "no_credentials"


def test_status_no_session(db, tmp_path):
    env = Env(tmp_path, FakeClient(messages([1])))
    env.settings = _settings(
        tmp_path, tg_api_id=1, tg_api_hash="h", tg_session_path=str(tmp_path / "missing.session")
    )
    add_channel(db)
    assert tick_result(db, env) == (0, 0, 0, 0, "no_session")
    assert env.connects == 0


def test_status_not_authorized(db, tmp_path):
    client = FakeClient(messages([1]))
    client.authorized = False
    env = Env(tmp_path, client)
    add_channel(db)
    assert tick_result(db, env) == (0, 0, 0, 0, "not_authorized")


def test_status_ok_with_work(db, tmp_path):
    env = Env(tmp_path, FakeClient(messages([1, 2])))
    add_channel(db)
    result = tick_result(db, env)
    assert result.telegram == "ok" and result.backfilled == 1


def test_status_ok_without_work_does_not_connect(db, tmp_path):
    env = Env(tmp_path, FakeClient([]))
    assert tick_result(db, env) == (0, 0, 0, 0, "ok")
    assert env.connects == 0


@pytest.mark.parametrize("code", ["no_credentials", "no_session", "not_authorized"])
def test_each_telegram_warning_is_logged_once_per_process(db, tmp_path, caplog, code):
    client = FakeClient(messages([1]))
    env = Env(tmp_path, client)
    if code == "no_credentials":
        env.settings = _settings(tmp_path, tg_session_path=env.settings.tg_session_path)
    elif code == "no_session":
        env.settings = _settings(
            tmp_path, tg_api_id=1, tg_api_hash="h", tg_session_path=str(tmp_path / "none")
        )
    else:
        client.authorized = False
    add_channel(db)

    with caplog.at_level(logging.WARNING):
        assert tick_result(db, env).telegram == code
        assert tick_result(db, env).telegram == code
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


def test_session_file_exists_accepts_path_without_suffix(tmp_path):
    (tmp_path / "collector.session").write_text("x")
    s = Settings(database_url="postgresql://x", tg_session_path=str(tmp_path / "collector"))
    assert session_file_exists(s)
    s = Settings(database_url="postgresql://x", tg_session_path=str(tmp_path / "other"))
    assert not session_file_exists(s)
    assert not session_file_exists(Settings(database_url="postgresql://x", tg_session_path=None))


class FailingEntityClient(FakeClient):
    """get_entity raises the given exception for the given names."""

    def __init__(self, messages, errors, entity=None):
        super().__init__(messages, entity=entity)
        self.errors = errors

    async def get_entity(self, name):
        if name in self.errors:
            raise self.errors[name]
        return await super().get_entity(name)


def new_channel(db, username="chan", months=3, **kw):
    ch = Channel(username=username, status="new", backfill_months=months, **kw)
    db.add(ch)
    db.commit()
    return ch


def test_new_channel_is_resolved_and_starts_backfill(db, tmp_path):
    env = Env(tmp_path, FakeClient(messages(range(1, 6))))
    ch = new_channel(db, role_main="news")

    # resolved and the first history batch in the same tick
    assert tick(db, env) == (1, 1, 0, 0)
    db.refresh(ch)
    assert ch.status == "backfill" and ch.error is None
    assert (ch.tg_id, ch.username, ch.title, ch.description) == (777, "Chan", "Title", "About text")
    assert ch.backfill_since == datetime(2025, 3, 1, 12, 0, tzinfo=UTC)  # NOW minus 3 months
    assert ch.backfill_total == 5
    assert ch.role_main == "news"
    assert count_posts(db, ch) == 5

    # Idempotent: the next tick does not resolve it again.
    assert tick(db, env) == (0, 1, 0, 0)


def test_unknown_username_is_rejected(db, tmp_path):
    client = FailingEntityClient([], {"ghost": ValueError('No user has "ghost" as username')})
    env = Env(tmp_path, client)
    ch = new_channel(db, "ghost")

    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(ch)
    assert (ch.status, ch.error, ch.tg_id) == ("rejected", "Канал не найден", None)
    assert tick(db, env) == (0, 0, 0, 0)  # rejected channels are left alone


def test_telethon_username_errors_are_rejected_as_not_found(db, tmp_path):
    errors = {
        "gone": UsernameNotOccupiedError(request=None),
        "bad_name": UsernameInvalidError(request=None),
    }
    env = Env(tmp_path, FailingEntityClient([], errors))
    a = new_channel(db, "gone")
    b = new_channel(db, "bad_name")

    assert tick(db, env) == (2, 0, 0, 0)
    db.refresh(a)
    db.refresh(b)
    assert (a.status, a.error) == ("rejected", "Канал не найден")
    assert (b.status, b.error) == ("rejected", "Канал не найден")


def test_chat_or_user_is_rejected(db, tmp_path):
    entity = NS(id=5, username="somechat", title="Chat", broadcast=False)
    env = Env(tmp_path, FakeClient([], entity=entity))
    ch = new_channel(db, "somechat")

    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(ch)
    assert (ch.status, ch.error) == ("rejected", "Это не канал (чат или пользователь)")
    assert ch.tg_id is None


def test_duplicate_tg_id_is_rejected_with_the_existing_username(db, tmp_path):
    env = Env(tmp_path, FakeClient(messages([1])))  # every name resolves to tg_id 777
    orig = add_channel(db, tg_id=777, username="orig", status="active", last_polled_at=NOW)
    dup = new_channel(db, "alias")

    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(dup)
    db.refresh(orig)
    assert (dup.status, dup.error, dup.tg_id) == ("rejected", "Уже добавлен как @orig", None)
    assert orig.status == "active"


def test_rejected_channel_with_same_tg_id_does_not_block(db, tmp_path):
    env = Env(tmp_path, FakeClient(messages([1])))
    add_channel(db, tg_id=778, username="old", status="rejected")
    ch = new_channel(db, "chan")
    tick(db, env)
    db.refresh(ch)
    assert ch.status == "backfill" and ch.tg_id == 777


def test_network_error_keeps_channel_new_and_does_not_stop_the_others(db, tmp_path, caplog):
    client = FailingEntityClient(messages([1, 2]), {"flaky": ConnectionError("net down")})
    env = Env(tmp_path, client)
    flaky = new_channel(db, "flaky")
    good = new_channel(db, "good")

    with caplog.at_level(logging.ERROR):
        assert tick(db, env) == (1, 1, 0, 1)
    assert "resolve failed for @flaky" in caplog.text
    db.refresh(flaky)
    db.refresh(good)
    assert (flaky.status, flaky.error, flaky.tg_id) == ("new", None, None)
    assert good.status == "backfill"

    # The next tick retries the failed channel (the fake client gives every name tg_id 777,
    # which `good` already holds, so it ends up rejected as a duplicate).
    client.errors.clear()
    assert tick(db, env)[0] == 1
    db.refresh(flaky)
    assert (flaky.status, flaky.error) == ("rejected", "Уже добавлен как @Chan")


# --- quick analysis (analyze_only) -------------------------------------------------------


def aged(ages_days, text="t"):
    """Messages `age` days before NOW; ids grow with the date."""
    ordered = sorted(ages_days, reverse=True)
    return [
        msg(i, f"{text}{i}", date=NOW - timedelta(days=age)) for i, age in enumerate(ordered, 1)
    ]


def test_quick_fetch_counts_sample_and_review_status(db, tmp_path):
    env = Env(tmp_path, FakeClient(aged([5, 60, 150, 300, 500])))
    ch = new_channel(db, months=1, analyze_only=True, role_main="news")

    # one resolved channel, nothing backfilled: no history is loaded before "Add"
    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(ch)
    assert ch.status == "review" and ch.error is None
    assert (ch.tg_id, ch.username, ch.title, ch.description) == (777, "Chan", "Title", "About text")
    assert ch.backfill_since is None and ch.backfill_total is None
    assert ch.backfill_offset_id == 0 and ch.role_main == "news"
    assert ch.quick["counts"] == {"1": 1, "3": 2, "6": 3, "12": 4}
    assert ch.quick["suggestion"] is None
    sample = ch.quick["sample"]
    assert [s["id"] for s in sample] == [5, 4, 3, 2, 1]  # newest first
    assert sample[0]["text"] == "t5"
    assert sample[0]["date"] == (NOW - timedelta(days=5)).isoformat()
    assert count_posts(db, ch) == 0  # posts are not saved

    assert tick(db, env) == (0, 0, 0, 0)  # review is not touched by the worker


def test_quick_fetch_sample_is_limited_to_50(db, tmp_path):
    env = Env(tmp_path, FakeClient(aged(range(1, 121))))
    ch = new_channel(db, analyze_only=True)
    tick(db, env)
    db.refresh(ch)
    assert len(ch.quick["sample"]) == 50
    assert ch.quick["counts"]["12"] == 120


def test_resolve_step_skips_analyze_only_channels(db):
    collector = TelegramCollector(FakeClient(messages([1])), pause=0, sleep=_no_sleep)
    ch = new_channel(db, analyze_only=True)
    assert asyncio.run(resolve_step(db, collector, ch, NOW)) == "new"
    assert (ch.tg_id, ch.status) == (None, "new")


def test_quick_fetch_rejections(db, tmp_path):
    env = Env(tmp_path, FailingEntityClient([], {"ghost": ValueError("no such")}))
    ghost = new_channel(db, "ghost", analyze_only=True)
    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(ghost)
    assert (ghost.status, ghost.error, ghost.quick) == ("rejected", "Канал не найден", None)

    chat = NS(id=5, username="somechat", title="Chat", broadcast=False)
    env = Env(tmp_path, FakeClient([], entity=chat))
    room = new_channel(db, "somechat", analyze_only=True)
    tick(db, env)
    db.refresh(room)
    assert (room.status, room.error) == ("rejected", "Это не канал (чат или пользователь)")

    env = Env(tmp_path, FakeClient(messages([1])))
    add_channel(db, tg_id=777, username="orig", status="active", last_polled_at=NOW)
    dup = new_channel(db, "alias", analyze_only=True)
    tick(db, env)
    db.refresh(dup)
    assert (dup.status, dup.error, dup.tg_id) == ("rejected", "Уже добавлен как @orig", None)


def test_quick_fetch_network_error_keeps_channel_new(db, tmp_path, caplog):
    client = FailingEntityClient(messages([1, 2]), {"flaky": ConnectionError("net down")})
    env = Env(tmp_path, client)
    flaky = new_channel(db, "flaky", analyze_only=True)
    with caplog.at_level(logging.ERROR):
        assert tick(db, env) == (0, 0, 0, 1)
    assert "resolve failed for @flaky" in caplog.text
    db.refresh(flaky)
    assert (flaky.status, flaky.quick, flaky.tg_id) == ("new", None, None)


def test_normal_and_analyze_only_channels_in_one_tick(db, tmp_path):
    class Routing(RoutingClient):
        async def get_entity(self, name):
            return NS(id={"plain": 1, "quick": 2}[name], name=name, broadcast=True)

    env = Env(tmp_path, Routing({"plain": messages([1, 2]), "quick": messages([1, 2, 3])}))
    plain = new_channel(db, "plain")
    quick = new_channel(db, "quick", analyze_only=True)
    assert tick(db, env) == (2, 1, 0, 0)
    db.refresh(plain)
    db.refresh(quick)
    assert plain.status == "backfill" and count_posts(db, plain) == 2
    assert quick.status == "review" and count_posts(db, quick) == 0
