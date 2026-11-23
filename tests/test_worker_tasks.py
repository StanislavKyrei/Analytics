import asyncio
import logging
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import func, select, update
from telethon.errors import (
    ChannelPrivateError,
    FloodWaitError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.tl.types import ChatInvite, InputPeerChannel

from core.collector import worker_tasks
from core.collector.channels import collect_concurrency, pause_channel, poll_interval
from core.collector.store import text_hash
from core.collector.subscriptions import SUB_ERR_PRIVATE, queue_invite_channel
from core.collector.telegram import TelegramCollector
from core.collector.worker_tasks import (
    ERROR_NOT_AUTHORIZED,
    ERROR_SECRET_UNREADABLE,
    backfill_step,
    recheck_interval,
    recheck_window,
    resolve_step,
    run_tick,
)
from core.db.models import Channel, Post, PostVersion
from core.db.settings import get_setting, set_setting
from core.secrets_box import encrypt
from core.telegram_setup import active_account, create_account, set_active_account
from tests.test_telegram import SECRET, FakeClient, PrivateClient, msg

NOW = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _reset_telegram_warnings():
    worker_tasks._warned_telegram.clear()


async def _no_sleep(_):
    pass


async def _get_me():
    return NS(first_name="Test", last_name=None, username="tester")


def messages(ids, base=NOW):
    """One message per id, one hour apart (the bigger the id, the newer)."""
    return [msg(i, date=base - timedelta(hours=100 - i)) for i in ids]


def add_account(db, *, title="Acc", api_id=1, api_hash="h", session="sess", active=True, **kw):
    """An account in the database; by default authorized and active, with an encrypted session."""
    account = create_account(
        db, title=title, api_id=api_id, api_hash=api_hash, phone=kw.pop("phone", None)
    )
    if session is not None:
        account.session_enc = encrypt(session)
    account.status = kw.pop("status", "authorized")
    for key, value in kw.items():
        setattr(account, key, value)
    db.flush()
    if active:
        account.is_active = True
        db.flush()
    db.commit()
    return account


class Env:
    """An active authorized account in the database plus a collector factory over a fake client.

    `params` collects the `ClientParams` the factory was called with.
    """

    def __init__(self, db, client, *, account=True):
        # a second Env in one test reuses the already active account
        self.account = (active_account(db) or add_account(db)) if account else None
        if not hasattr(client, "get_me"):
            client.get_me = _get_me
        self.client = client
        self.connects = 0
        self.params = []
        self.pauses = []

    def collector_factory(self, params, pause):
        self.connects += 1
        self.params.append(params)
        self.pauses.append(pause)
        return TelegramCollector(self.client, pause=0, sleep=_no_sleep)


def tick_result(db, env, now=NOW, **kw):
    kw.setdefault("concurrency", 1)  # one shared session: jobs must not overlap
    return asyncio.run(run_tick(lambda: nullcontext(db), env.collector_factory, now, **kw))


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


def history_reads(client):
    return len([c for c in client.calls if c[0] == "get_messages" and not c[4]])


def test_backfill_loads_the_whole_history_in_one_pass(db, caplog):
    client = FakeClient(messages(range(1, 26)))
    env = Env(db, client)
    ch = add_channel(db)

    with caplog.at_level(logging.INFO, logger="core.collector.worker_tasks"):
        assert tick(db, env, backfill_limit=10) == (0, 1, 0, 0)
    db.refresh(ch)
    # batches 25..16, 15..6, 5..1 (short: two pages, the second empty; not the end), then an
    # empty one: history is over
    assert history_reads(client) == 5
    assert (ch.status, ch.backfill_offset_id, ch.backfill_done, ch.last_msg_id) == (
        "active",
        1,
        25,
        25,
    )
    assert ch.last_polled_at == NOW
    assert count_posts(db, ch) == 25
    assert db.scalar(select(func.count()).select_from(Post).where(Post.is_backfill.is_(False))) == 0
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("backfill @")]
    assert lines == [
        "backfill @chan: 10 messages so far",
        "backfill @chan: 20 messages so far",
        "backfill @chan: 25 messages so far",
        "backfill @chan: 25 messages so far, done -> active",
    ]


class TimedClient(FakeClient):
    """Every `get_messages` takes `step` seconds of the fake clock `now()`."""

    def __init__(self, messages, step):
        super().__init__(messages)
        self.time = 0.0
        self.step = step

    def now(self):
        return self.time

    async def get_messages(self, *args, **kw):
        self.time += self.step
        return await super().get_messages(*args, **kw)


def test_backfill_stops_at_the_time_budget_and_resumes_next_pass(db):
    client = TimedClient(messages(range(1, 41)), step=100)
    env = Env(db, client)
    ch = add_channel(db)

    # BACKFILL_PASS_SECONDS = 300 from the job start: the third batch reaches it
    assert tick(db, env, backfill_limit=10, clock=client.now) == (0, 1, 0, 0)
    db.refresh(ch)
    assert history_reads(client) == 3
    assert (ch.status, ch.backfill_offset_id, ch.backfill_done) == ("backfill", 11, 30)
    assert count_posts(db, ch) == 30

    # the next pass has its own budget and goes on from the cursor
    assert tick(db, env, backfill_limit=10, clock=client.now) == (0, 1, 0, 0)
    db.refresh(ch)
    assert (ch.status, ch.backfill_offset_id, ch.backfill_done) == ("active", 1, 40)
    ids = db.scalars(select(Post.tg_msg_id).where(Post.channel_id == ch.id))
    assert sorted(ids) == list(range(1, 41))


class FailingReadClient(FakeClient):
    """`FakeClient` whose `get_messages` calls numbered in `fail_on` (from 1) raise a network
    error."""

    def __init__(self, messages, fail_on):
        super().__init__(messages)
        self.reads = 0
        self.fail_on = set(fail_on)

    async def get_messages(self, *args, **kw):
        self.reads += 1
        if self.reads in self.fail_on:
            raise ConnectionError("net down")
        return await super().get_messages(*args, **kw)


def test_network_error_in_the_third_batch_keeps_the_first_two(db, caplog):
    env = Env(db, FailingReadClient(messages(range(1, 26)), fail_on={3}))
    ch = add_channel(db)

    with caplog.at_level(logging.ERROR):
        assert tick(db, env, backfill_limit=10) == (0, 1, 0, 1)
    assert "backfill failed for @chan" in caplog.text
    db.refresh(ch)
    assert (ch.status, ch.backfill_offset_id, ch.backfill_done) == ("backfill", 6, 20)
    assert count_posts(db, ch) == 20

    # the next pass resumes from the cursor: no message is read or saved twice
    assert tick(db, env, backfill_limit=10) == (0, 1, 0, 0)
    db.refresh(ch)
    assert (ch.status, ch.backfill_done) == ("active", 25)
    ids = db.scalars(select(Post.tg_msg_id).where(Post.channel_id == ch.id))
    assert sorted(ids) == list(range(1, 26))


def test_should_stop_takes_no_next_history_batch(db):
    client = FakeClient(messages(range(1, 26)))
    env = Env(db, client)
    ch = add_channel(db)

    result = tick_result(db, env, backfill_limit=10, should_stop=lambda: history_reads(client) > 0)
    assert (result.backfilled, result.errors) == (1, 0)
    db.refresh(ch)
    assert (ch.status, ch.backfill_done) == ("backfill", 10)


def test_admin_pause_between_batches_stops_the_history(committed_factory):
    client = FakeClient(messages(range(1, 26)))
    with committed_factory() as session:
        env = Env(session, client)
        ch_id = add_channel(session).id

    def pause_from_the_admin():  # the heartbeat runs between two batches
        with committed_factory() as admin:
            channel = admin.get(Channel, ch_id)
            if channel.status == "backfill":
                pause_channel(admin, channel)
                admin.commit()

    result = committed_tick(
        committed_factory, env, backfill_limit=10, heartbeat=pause_from_the_admin
    )

    assert (result.backfilled, result.errors) == (1, 0)
    assert history_reads(client) == 1
    with committed_factory() as session:
        ch = session.get(Channel, ch_id)
        assert (ch.status, ch.backfill_offset_id, ch.backfill_done) == ("paused", 16, 10)
        assert count_posts(session, ch) == 10


def test_backfill_stops_at_since_and_does_not_save_older_posts(db):
    # id i is dated NOW - (100 - i) hours; since = 20 hours before the newest (id 20)
    env = Env(db, FakeClient(messages(range(1, 21))))
    since = NOW - timedelta(hours=100 - 12)  # posts with id >= 12 are inside the period
    ch = add_channel(db, since=since)

    tick(db, env, backfill_limit=500)
    db.refresh(ch)
    assert ch.status == "active"
    assert ch.last_msg_id == 20
    ids = sorted(db.scalars(select(Post.tg_msg_id).where(Post.channel_id == ch.id)))
    assert ids == list(range(12, 21))


def test_backfill_step_does_not_override_pause_set_during_batch(db):
    # The admin pauses the channel after the step read it but before the batch ends:
    # the row is changed in SQL, the loaded object still says 'backfill'.
    channel = add_channel(db)
    db.refresh(channel)
    assert channel.status == "backfill"
    db.execute(
        update(Channel)
        .where(Channel.id == channel.id)
        .values(status="paused")
        .execution_options(synchronize_session=False)
    )
    assert channel.status == "backfill"  # stale on purpose

    collector = TelegramCollector(FakeClient([]), pause=0, sleep=_no_sleep)
    finished = asyncio.run(backfill_step(db, collector, channel, now=NOW))
    db.expire_all()

    assert finished is True
    assert channel.status == "paused"
    assert channel.last_polled_at is None


def test_poll_adds_new_posts_and_repeat_does_not_duplicate(db):
    client = FakeClient(messages(range(1, 6)))
    env = Env(db, client)
    ch = add_channel(db)
    tick(db, env)  # all 5 in one batch, then an empty one -> active
    db.refresh(ch)
    assert ch.status == "active" and count_posts(db, ch) == 5

    # Not due yet (default 20 minutes): Telegram is not touched at all.
    connects = env.connects
    assert tick(db, env, now=NOW + timedelta(minutes=19)) == (0, 0, 0, 0)
    assert env.connects == connects

    client.messages += messages([6, 7])
    later = NOW + timedelta(minutes=20)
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
    assert poll_interval(db) == timedelta(minutes=20)
    set_setting(db, "poll_interval_minutes", 45)
    assert poll_interval(db) == timedelta(minutes=45)
    set_setting(db, "poll_interval_minutes", 2)
    assert poll_interval(db) == timedelta(minutes=5)
    for junk in ("x", 0, -1, True, None, [20]):
        set_setting(db, "poll_interval_minutes", junk)
        assert poll_interval(db) == timedelta(minutes=20)


def test_poll_waits_for_the_interval_in_minutes(db):
    set_setting(db, "poll_interval_minutes", 7)
    client = FakeClient(messages([1, 2, 3]))
    env = Env(db, client)
    ch = add_channel(db, status="active", last_msg_id=1, last_polled_at=NOW - timedelta(minutes=6))

    assert tick(db, env) == (0, 0, 0, 0)
    assert tick(db, env, now=NOW + timedelta(minutes=1)) == (0, 0, 1, 0)
    db.refresh(ch)
    assert ch.last_msg_id == 3 and ch.last_polled_at == NOW + timedelta(minutes=1)


def test_collect_concurrency_defaults_and_bounds(db):
    assert collect_concurrency(db) == 3
    set_setting(db, "collect_concurrency", 4)
    assert collect_concurrency(db) == 4
    for value, expected in ((0, 1), (-2, 1), (9, 5), (1, 1), (5, 5)):
        set_setting(db, "collect_concurrency", value)
        assert collect_concurrency(db) == expected
    for junk in ("x", "4", 2.5, True, None):
        set_setting(db, "collect_concurrency", junk)
        assert collect_concurrency(db) == 3


@pytest.mark.parametrize("run", [1, 2])
def test_committed_factory_sessions_see_commits_and_each_test_starts_clean(committed_factory, run):
    # both runs check the clean start: whichever goes second sees the state after the other
    with committed_factory() as session:
        assert session.scalar(select(func.count()).select_from(Channel)) == 0
        assert collect_concurrency(session) == 3
        env = Env(session, FakeClient(messages(range(1, 6))))
        ch = add_channel(session)
        assert (env.account.id, ch.id) == (1, 1)  # RESTART IDENTITY
        set_setting(session, "collect_concurrency", 5)
        session.commit()

    result = asyncio.run(run_tick(committed_factory, env.collector_factory, NOW))

    assert result.backfilled == 1
    with committed_factory() as other:
        assert count_posts(other, ch) == 5
        assert collect_concurrency(other) == 5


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


def test_error_in_one_channel_does_not_stop_the_others(db, caplog):
    client = RoutingClient({"bad": messages([1, 2]), "good": messages([1, 2, 3])}, broken={"bad"})
    env = Env(db, client)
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


def test_poll_error_in_one_channel_does_not_stop_the_others(db):
    client = RoutingClient({"a": messages([1, 2, 3]), "b": messages([1, 2, 3])}, broken={"a"})
    env = Env(db, client)
    a = add_channel(db, tg_id=1, username="a", status="active", last_msg_id=1)
    b = add_channel(db, tg_id=2, username="b", status="active", last_msg_id=1)

    assert tick(db, env) == (0, 0, 1, 1)
    db.refresh(a)
    db.refresh(b)
    assert a.last_polled_at is None and a.last_msg_id == 1
    assert b.last_msg_id == 3 and b.last_polled_at == NOW and count_posts(db, b) == 2


def test_jobs_one_per_channel_in_order():
    jobs = worker_tasks._build_jobs([1], [2, 1], [3, 4], [4, 5])
    assert [(j.channel_id, j.kinds) for j in jobs] == [
        (1, ("resolve", "backfill")),
        (3, ("poll",)),
        (4, ("poll", "recheck")),
        (2, ("backfill",)),
        (5, ("recheck",)),
    ]


class OrderClient(RoutingClient):
    """`RoutingClient` that records (channel, read kind) for every `get_messages`."""

    def __init__(self, by_name):
        super().__init__(by_name)
        self.reads = []

    async def get_messages(self, entity, limit=None, offset_id=0, min_id=0, reverse=False, **kw):
        if kw.get("ids") is not None:
            kind = "recheck"
        elif limit == 0:
            kind = "total"
        else:
            kind = "poll" if reverse else "backfill"
        self.reads.append((entity.name, kind))
        return await super().get_messages(entity, limit, offset_id, min_id, reverse, **kw)


def test_each_channel_is_one_job_with_its_own_session(db):
    client = OrderClient(
        {"n": recent([1, 2]), "p": recent([1, 2]), "b": recent([1]), "r": recent([1])}
    )
    env = Env(db, client)
    add_channel(db, tg_id=3, username="b")
    r = active_channel(db, tg_id=4, username="r")  # polled just now, re-check due
    p = add_channel(db, tg_id=2, username="p", status="active", last_msg_id=1)
    new_channel(db, username="n")
    add_post(db, p, 1, 1)
    add_post(db, r, 1, 1)
    opened = []

    def factory():
        opened.append(1)
        return nullcontext(db)

    result = asyncio.run(run_tick(factory, env.collector_factory, NOW, concurrency=1))

    assert tuple(result[:4]) == (1, 2, 1, 0) and result.rechecked == 3  # p: 1, 2; r: 1
    assert len(opened) == 1 + 4  # the main session plus one per channel job
    assert list(dict.fromkeys(client.reads)) == [  # a history batch may read several pages
        ("n", "total"),  # resolve, then the first history batch in the same job
        ("n", "backfill"),
        ("p", "poll"),  # poll, then the re-check of the same channel
        ("p", "recheck"),
        ("b", "backfill"),
        ("r", "recheck"),
    ]


def test_failed_poll_still_rechecks_the_channel_in_the_same_job(db):
    client = RoutingClient({"a": recent([1])}, broken={"a"})
    env = Env(db, client)
    a = add_channel(db, tg_id=1, username="a", status="active", last_msg_id=1)
    beats = []

    result = tick_result(db, env, heartbeat=lambda: beats.append(1))
    assert (result.polled, result.errors) == (0, 1)
    assert len(beats) == 2  # poll failed, re-check (no posts to ask) done
    db.refresh(a)
    assert a.last_polled_at is None and a.last_recheck_at == NOW


# --- parallel jobs (real commits: `committed_factory`) -------------------------------------


class ParallelClient(RoutingClient):
    """`RoutingClient` whose reads take a few event-loop turns. `reads`: channel names in the
    order of `get_messages`; `peak`: most channels read at the same time. A `flood` channel
    raises a long FloodWait once `flood_when(client)` is true."""

    def __init__(self, by_name, flood=(), flood_when=lambda client: True):
        super().__init__(by_name)
        self.flood_names = set(flood)
        self.flood_when = flood_when
        self.reads = []
        self.in_flight = []
        self.peak = 0

    async def get_messages(self, entity, *args, **kw):
        name = entity.name
        self.reads.append(name)
        if name in self.flood_names:
            while not self.flood_when(self):
                await asyncio.sleep(0)
            raise FloodWaitError(request=None, capture=3600)
        self.in_flight.append(name)
        self.peak = max(self.peak, len(set(self.in_flight)))
        try:
            for _ in range(5):
                await asyncio.sleep(0)
        finally:
            self.in_flight.remove(name)
        return await super().get_messages(entity, *args, **kw)


def committed_tick(factory, env, **kw):
    return asyncio.run(run_tick(factory, env.collector_factory, NOW, **kw))


@pytest.mark.parametrize("concurrency", [1, 3])
def test_channels_are_read_in_parallel_up_to_concurrency(committed_factory, concurrency):
    names = ["a", "b", "c", "d", "e"]
    client = ParallelClient({name: messages([1, 2, 3]) for name in names})
    with committed_factory() as session:
        env = Env(session, client)
        for tg_id, name in enumerate(names, 1):
            add_channel(session, tg_id=tg_id, username=name)

    result = committed_tick(committed_factory, env, concurrency=concurrency)

    assert (result.backfilled, result.errors) == (5, 0)
    assert client.peak == concurrency
    with committed_factory() as session:
        assert session.scalar(select(func.count()).select_from(Post)) == 15


def test_setting_gives_the_concurrency_when_none_is_passed(committed_factory):
    names = ["a", "b", "c"]
    client = ParallelClient({name: messages([1]) for name in names})
    with committed_factory() as session:
        env = Env(session, client)
        set_setting(session, "collect_concurrency", 2)
        for tg_id, name in enumerate(names, 1):
            add_channel(session, tg_id=tg_id, username=name)

    assert committed_tick(committed_factory, env).backfilled == 3
    assert client.peak == 2


def test_poll_jobs_start_before_backfill_jobs(committed_factory):
    client = ParallelClient({name: messages([1, 2]) for name in ("b1", "b2", "b3", "p1", "p2")})
    with committed_factory() as session:
        env = Env(session, client)
        for tg_id, name in enumerate(("b1", "b2", "b3"), 1):  # lower ids than the polled ones
            add_channel(session, tg_id=tg_id, username=name)
        for tg_id, name in enumerate(("p1", "p2"), 4):
            add_channel(
                session,
                tg_id=tg_id,
                username=name,
                status="active",
                last_msg_id=1,
                last_recheck_at=NOW,
            )

    result = committed_tick(committed_factory, env, concurrency=2)

    assert (result.backfilled, result.polled, result.errors) == (3, 2, 0)
    assert list(dict.fromkeys(client.reads)) == ["p1", "p2", "b1", "b2", "b3"]


def test_long_flood_wait_in_one_job_cancels_the_others_without_commits(committed_factory):
    client = ParallelClient(
        {"q": [], "a": messages(range(1, 251)), "f": [], "d": messages([1])},
        flood={"f"},
        flood_when=lambda c: c.reads.count("q") >= 2,  # q has filled its fields in memory
    )
    with committed_factory() as session:
        env = Env(session, client)
        q_id = new_channel(session, username="q", analyze_only=True).id  # resolve jobs go first
        a_id = add_channel(session, tg_id=2, username="a").id  # three history pages
        add_channel(session, tg_id=3, username="f")
        d_id = add_channel(session, tg_id=4, username="d").id  # waits for a free slot

    result = committed_tick(committed_factory, env, concurrency=3)

    assert result == (0, 0, 0, 0, "flood_wait", 0, 0)
    assert {"q", "a", "f"} <= set(client.reads) and "d" not in client.reads
    with committed_factory() as session:
        until = get_setting(session, FLOOD_KEY)
        assert datetime.fromisoformat(until) == NOW + timedelta(seconds=3600 + 5)
        q, a, d = (session.get(Channel, i) for i in (q_id, a_id, d_id))
        assert (q.status, q.tg_id, q.title, q.quick) == ("new", None, None, None)
        assert (a.status, a.backfill_done, a.backfill_offset_id) == ("backfill", 0, 0)
        assert d.backfill_done == 0
        assert session.scalar(select(func.count()).select_from(Post)) == 0


def test_parallel_polls_and_a_repeat_pass_create_no_duplicate_posts(committed_factory):
    page = messages([1, 2, 2, 3])  # a repeated id in one page: deduplicated by `save_posts`
    client = ParallelClient({name: page for name in ("a", "b", "c")})
    with committed_factory() as session:
        env = Env(session, client)
        for tg_id, name in enumerate(("a", "b", "c"), 1):
            add_channel(session, tg_id=tg_id, username=name, status="active", last_recheck_at=NOW)

    for _ in range(2):
        result = committed_tick(committed_factory, env, concurrency=3, force_poll=True)
        assert (result.polled, result.errors) == (3, 0)
        assert client.peak == 3
        with committed_factory() as session:  # the next pass reads the same messages again
            session.execute(update(Channel).values(last_msg_id=0))
            session.commit()

    with committed_factory() as session:
        rows = session.execute(select(Post.channel_id, Post.tg_msg_id)).all()
    assert sorted(rows) == [(c, m) for c in (1, 2, 3) for m in (1, 2, 3)]


def test_no_active_account_skips_telegram_with_warning(db, caplog):
    env = Env(db, FakeClient([]), account=False)
    ch = add_channel(db)

    with caplog.at_level(logging.WARNING):
        assert tick(db, env) == (0, 0, 0, 0)
    assert "No active Telegram account" in caplog.text
    assert env.connects == 0
    db.refresh(ch)
    assert ch.status == "backfill"


def test_no_channels_means_no_connection(db):
    env = Env(db, FakeClient([]))
    assert tick(db, env) == (0, 0, 0, 0)
    assert env.connects == 0


def test_not_authorized_session_is_skipped_without_error(db, caplog):
    client = FakeClient(messages([1]))
    client.authorized = False
    env = Env(db, client)
    add_channel(db)
    with caplog.at_level(logging.WARNING):
        assert tick(db, env) == (0, 0, 0, 0)
    assert "not authorized" in caplog.text


# --- Telegram status in the tick result ----------------------------------------------------


def test_status_no_account_does_not_build_the_collector(db):
    env = Env(db, FakeClient(messages([1])), account=False)
    add_channel(db)
    result = tick_result(db, env)
    assert result == (0, 0, 0, 0, "no_account", 0, 0)
    assert env.connects == 0


def test_status_no_account_when_the_only_account_is_not_active(db):
    env = Env(db, FakeClient(messages([1])), account=False)
    add_account(db, active=False)
    add_channel(db)
    assert tick_result(db, env).telegram == "no_account"
    assert env.connects == 0


@pytest.mark.parametrize("status", ["new", "code_sent", "password_needed", "error", "disabled"])
def test_status_not_authorized_for_an_account_that_is_not_authorized(db, status):
    env = Env(db, FakeClient(messages([1])), account=False)
    account = add_account(db, status=status, last_error="old")
    add_channel(db)
    assert tick_result(db, env) == (0, 0, 0, 0, "not_authorized", 0, 0)
    assert env.connects == 0
    db.refresh(account)
    assert (account.status, account.last_error) == (status, "old")  # untouched


def test_status_not_authorized_without_a_session_string(db):
    env = Env(db, FakeClient(messages([1])), account=False)
    add_account(db, session=None)
    add_channel(db)
    assert tick_result(db, env).telegram == "not_authorized"
    assert env.connects == 0


def test_status_secret_unreadable_marks_the_account(db, caplog):
    env = Env(db, FakeClient(messages([1])), account=False)
    account = add_account(db, session="x")
    account.session_enc = "not-a-fernet-token"
    db.commit()
    add_channel(db)

    with caplog.at_level(logging.WARNING):
        assert tick_result(db, env) == (0, 0, 0, 0, "secret_unreadable", 0, 0)
    assert env.connects == 0
    assert "unreadable" in caplog.text
    db.refresh(account)
    assert account.status == "error"
    assert account.last_error == ERROR_SECRET_UNREADABLE
    assert account.is_active  # stays active: the alert holds until a human fixes it


def test_status_secret_unreadable_is_checked_before_the_work_check(db):
    env = Env(db, FakeClient([]), account=False)
    account = add_account(db)
    account.api_hash_enc = "garbage"
    db.commit()
    assert tick_result(db, env).telegram == "secret_unreadable"  # no channels at all


def test_status_not_authorized_on_connect_marks_the_account(db):
    client = FakeClient(messages([1]))
    client.authorized = False
    env = Env(db, client)
    add_channel(db)
    assert tick_result(db, env) == (0, 0, 0, 0, "not_authorized", 0, 0)
    assert env.connects == 1
    db.refresh(env.account)
    assert env.account.status == "error"
    assert env.account.last_error == ERROR_NOT_AUTHORIZED
    assert env.account.last_check_at is None

    # The account is now in 'error': the next tick does not even connect.
    assert tick_result(db, env).telegram == "not_authorized"
    assert env.connects == 1


def test_status_ok_with_work(db):
    env = Env(db, FakeClient(messages([1, 2])))
    add_channel(db)
    result = tick_result(db, env)
    assert result.telegram == "ok" and result.backfilled == 1


def test_status_ok_without_work_does_not_connect(db):
    env = Env(db, FakeClient([]))
    assert tick_result(db, env) == (0, 0, 0, 0, "ok", 0, 0)
    assert env.connects == 0
    db.refresh(env.account)
    assert env.account.last_check_at is None


@pytest.mark.parametrize("code", ["no_account", "secret_unreadable", "not_authorized"])
def test_each_telegram_warning_is_logged_once_per_process(db, caplog, code):
    client = FakeClient(messages([1]))
    env = Env(db, client, account=code != "no_account")
    if code == "secret_unreadable":
        env.account.session_enc = "garbage"
        db.commit()
    elif code == "not_authorized":
        client.authorized = False
    add_channel(db)

    with caplog.at_level(logging.WARNING):
        assert tick_result(db, env).telegram == code
        if code == "secret_unreadable":  # the first tick set 'error' -> now 'not_authorized'
            env.account.status = "authorized"
            db.commit()
        assert tick_result(db, env).telegram == code
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


# --- the active account comes from the database -------------------------------------------


def test_factory_gets_the_decrypted_params_of_the_active_account(db):
    env = Env(db, FakeClient(messages([1])), account=False)
    add_account(db, title="A", api_id=42, api_hash="hash-42", session="session-42")
    add_account(db, title="B", api_id=43, api_hash="hash-43", session="session-43", active=False)
    add_channel(db)

    tick_result(db, env)
    assert [tuple(p) for p in env.params] == [(42, "hash-42", "session-42")]


def test_active_account_change_applies_on_the_next_tick(db):
    env = Env(db, FakeClient(messages([1])), account=False)
    first = add_account(db, title="A", api_id=42, api_hash="hash-42", session="session-42")
    second = add_account(
        db, title="B", api_id=43, api_hash="hash-43", session="session-43", active=False
    )
    add_channel(db)

    tick_result(db, env)
    set_active_account(db, second.id)
    db.commit()
    tick_result(db, env, force_poll=True)  # same worker process, no restart

    assert [tuple(p) for p in env.params] == [
        (42, "hash-42", "session-42"),
        (43, "hash-43", "session-43"),
    ]
    db.refresh(first)
    db.refresh(second)
    assert first.last_check_at == NOW and second.last_check_at == NOW


def test_successful_connection_writes_last_check_at_and_me(db):
    env = Env(db, FakeClient(messages([1])))
    add_channel(db)
    later = NOW + timedelta(minutes=5)

    assert tick_result(db, env, now=later).telegram == "ok"
    db.refresh(env.account)
    assert env.account.last_check_at == later
    assert env.account.me == "Test (@tester)"
    assert env.account.status == "authorized"


def test_factory_gets_the_pause_as_a_number_read_once(db):
    set_setting(db, "request_pause_seconds", 2.5)
    db.commit()
    env = Env(db, FakeClient(messages([1])))
    add_channel(db)

    tick_result(db, env)
    assert env.pauses == [2.5]


def test_should_stop_takes_no_further_channels(db):
    client = RoutingClient({"a": messages([1, 2]), "b": messages([1, 2]), "c": messages([1])})
    env = Env(db, client)
    a = add_channel(db, tg_id=1, username="a")
    b = add_channel(db, tg_id=2, username="b")
    c = add_channel(db, tg_id=3, username="c", status="active")
    beats = []

    result = tick_result(
        db, env, should_stop=lambda: len(beats) >= 1, heartbeat=lambda: beats.append(1)
    )
    # poll jobs go before backfill jobs
    assert (result.backfilled, result.polled, result.errors) == (0, 1, 0)
    db.refresh(a)
    db.refresh(b)
    db.refresh(c)
    assert c.last_polled_at == NOW  # the started job ends with its commit
    assert c.last_recheck_at is None  # its next step is not started
    assert a.backfill_done == 0 and b.backfill_done == 0


def test_heartbeat_after_every_channel_including_failed(db):
    client = RoutingClient(
        {"bad": messages([1]), "good": messages([1]), "p": messages([1])}, broken={"bad"}
    )
    env = Env(db, client)
    add_channel(db, tg_id=1, username="bad")
    add_channel(db, tg_id=2, username="good")
    add_channel(db, tg_id=3, username="p", status="active", last_msg_id=1)
    beats = []

    result = tick_result(db, env, heartbeat=lambda: beats.append(1))
    assert (result.backfilled, result.polled, result.errors) == (1, 1, 1)
    # backfill bad; backfill good: between its two batches and after the step; poll p,
    # recheck p (never rechecked)
    assert len(beats) == 5


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (worker_tasks.TickResult(0, 0, 0, 0), False),
        (worker_tasks.TickResult(0, 0, 0, 3, "flood_wait"), False),
        (worker_tasks.TickResult(1, 0, 0, 0), True),
        (worker_tasks.TickResult(0, 1, 0, 0), True),
        (worker_tasks.TickResult(0, 0, 1, 0), True),
        (worker_tasks.TickResult(0, 0, 0, 0, rechecked=1), True),
        (worker_tasks.TickResult(0, 0, 0, 0, subscribed=1), True),
    ],
)
def test_did_work(result, expected):
    assert result.did_work is expected


def test_collect_line_is_logged_only_for_a_pass_with_work(db, caplog):
    env = Env(db, FakeClient(messages([1, 2])))
    with caplog.at_level(logging.INFO, logger="core.collector.worker_tasks"):
        tick_result(db, env)
        assert "collect:" not in caplog.text
        add_channel(db)
        tick_result(db, env)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("collect:")]
    assert len(lines) == 1
    assert lines[0].startswith(
        "collect: resolved=0 backfill=1 polled=0 rechecked=0 subscribed=0 errors=0 telegram=ok in "
    )
    assert lines[0].endswith(" s")


def test_existing_me_is_not_overwritten_and_whoami_is_not_called(db):
    client = FakeClient(messages([1]))
    calls = []

    async def get_me():
        calls.append(1)
        return NS(first_name="Other", last_name=None, username=None)

    client.get_me = get_me
    env = Env(db, client)
    env.account.me = "Saved (@saved)"
    db.commit()
    add_channel(db)

    tick_result(db, env)
    db.refresh(env.account)
    assert env.account.me == "Saved (@saved)"
    assert calls == []
    assert env.account.last_check_at == NOW


def test_whoami_failure_does_not_stop_the_tick(db, caplog):
    client = FakeClient(messages([1, 2]))

    async def get_me():
        raise RuntimeError("secret-looking text")

    client.get_me = get_me
    env = Env(db, client)
    add_channel(db)

    with caplog.at_level(logging.WARNING):
        result = tick_result(db, env)
    assert result.telegram == "ok" and result.backfilled == 1
    assert "secret-looking text" not in caplog.text
    db.refresh(env.account)
    assert env.account.me is None and env.account.last_check_at == NOW


FLOOD_KEY = "telegram_flood_until"


class FloodClient(FakeClient):
    """get_messages raises a FloodWait of `seconds` until `seconds` is set to None."""

    def __init__(self, messages, seconds=3600):
        super().__init__(messages)
        self.seconds = seconds

    async def get_messages(self, *args, **kwargs):
        if self.seconds is not None:
            self.calls.append(("get_messages", "flood"))
            raise FloodWaitError(request=None, capture=self.seconds)
        return await super().get_messages(*args, **kwargs)


def test_long_flood_wait_sets_the_key_and_stops_the_tick(db):
    client = FloodClient(messages([1, 2]))
    env = Env(db, client)
    first = add_channel(db, tg_id=1, username="one")
    second = add_channel(db, tg_id=2, username="two")

    result = tick_result(db, env)
    assert result == (0, 0, 0, 0, "flood_wait", 0, 0)
    until = get_setting(db, FLOOD_KEY)
    assert datetime.fromisoformat(until) == NOW + timedelta(seconds=3600 + 5)
    requests = [c for c in client.calls if c[0] == "get_messages"]
    assert len(requests) == 1  # the second channel was not tried
    for channel in (first, second):
        db.refresh(channel)
        assert channel.status == "backfill" and channel.backfill_done == 0


def test_flood_until_in_the_future_skips_telegram_without_connecting(db):
    client = FloodClient(messages([1, 2]))
    env = Env(db, client)
    add_channel(db)
    assert tick_result(db, env).telegram == "flood_wait"
    assert env.connects == 1
    calls = len(client.calls)

    later = NOW + timedelta(minutes=30)
    assert tick_result(db, env, later) == (0, 0, 0, 0, "flood_wait", 0, 0)
    assert env.connects == 1  # no collector was created
    assert len(client.calls) == calls  # and no request was made


def test_work_resumes_after_the_flood_until_time(db):
    client = FloodClient(messages([1, 2]))
    env = Env(db, client)
    channel = add_channel(db)
    assert tick_result(db, env).telegram == "flood_wait"

    client.seconds = None
    after = NOW + timedelta(seconds=3600 + 6)
    result = tick_result(db, env, after)
    assert result == (0, 1, 0, 0, "ok", 0, 0)
    assert env.connects == 2
    db.refresh(channel)
    assert channel.backfill_done == 2


def test_short_flood_wait_is_waited_out_inside_the_tick(db):
    client = FakeClient(messages([1, 2]), flood=[10])
    env = Env(db, client)
    add_channel(db)
    result = tick_result(db, env)
    assert result == (0, 1, 0, 0, "ok", 0, 0)
    assert get_setting(db, FLOOD_KEY) is None


@pytest.mark.parametrize("junk", ["not a date", 123, ["x"], "", None])
def test_garbage_flood_key_is_ignored(db, junk):
    set_setting(db, FLOOD_KEY, junk)
    db.commit()
    env = Env(db, FakeClient(messages([1, 2])))
    add_channel(db)
    assert tick_result(db, env) == (0, 1, 0, 0, "ok", 0, 0)


def test_flood_until_without_timezone_is_read_as_utc(db):
    set_setting(db, FLOOD_KEY, (NOW + timedelta(minutes=5)).replace(tzinfo=None).isoformat())
    db.commit()
    env = Env(db, FakeClient(messages([1, 2])))
    add_channel(db)
    assert tick_result(db, env).telegram == "flood_wait"
    assert env.connects == 0


def test_flood_until_is_checked_after_the_account_checks(db):
    set_setting(db, FLOOD_KEY, (NOW + timedelta(hours=1)).isoformat())
    db.commit()
    env = Env(db, FakeClient([]), account=False)
    assert tick_result(db, env).telegram == "no_account"


def test_long_flood_wait_while_resolving_a_new_channel(db):
    env = Env(db, FloodClient([]))
    channel = add_channel(db, status="new")
    assert tick_result(db, env) == (0, 0, 0, 0, "flood_wait", 0, 0)
    db.refresh(channel)
    assert channel.status == "new"
    assert get_setting(db, FLOOD_KEY) is not None


def test_long_flood_wait_while_polling(db):
    env = Env(db, FloodClient([]))
    channel = add_channel(db, status="active", last_msg_id=5)
    assert tick_result(db, env) == (0, 0, 0, 0, "flood_wait", 0, 0)
    db.refresh(channel)
    assert channel.last_polled_at is None
    assert get_setting(db, FLOOD_KEY) is not None


def test_long_flood_wait_in_whoami_also_sets_the_key(db):
    client = FakeClient(messages([1, 2]))

    async def get_me():
        raise FloodWaitError(request=None, capture=900)

    client.get_me = get_me
    env = Env(db, client)
    add_channel(db)
    assert tick_result(db, env).telegram == "flood_wait"
    assert datetime.fromisoformat(get_setting(db, FLOOD_KEY)) == NOW + timedelta(seconds=905)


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


def test_new_channel_is_resolved_and_its_history_loaded_in_one_tick(db):
    env = Env(db, FakeClient(messages(range(1, 6))))
    ch = new_channel(db, role_main="news")

    # resolved and the whole history (two batches: 5 messages, then empty) in the same tick
    assert tick(db, env) == (1, 1, 0, 0)
    db.refresh(ch)
    assert ch.status == "active" and ch.error is None
    assert (ch.tg_id, ch.username, ch.title, ch.description) == (777, "Chan", "Title", "About text")
    assert ch.backfill_since == datetime(2025, 3, 1, 12, 0, tzinfo=UTC)  # NOW minus 3 months
    assert ch.backfill_total == 5
    assert ch.role_main == "news"
    assert count_posts(db, ch) == 5

    # Idempotent: the next tick does not resolve it again (nothing is due either).
    assert tick(db, env) == (0, 0, 0, 0)


def test_unknown_username_is_rejected(db):
    client = FailingEntityClient([], {"ghost": ValueError('No user has "ghost" as username')})
    env = Env(db, client)
    ch = new_channel(db, "ghost")

    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(ch)
    assert (ch.status, ch.error, ch.tg_id) == ("rejected", "Канал не найден", None)
    assert tick(db, env) == (0, 0, 0, 0)  # rejected channels are left alone


def test_telethon_username_errors_are_rejected_as_not_found(db):
    errors = {
        "gone": UsernameNotOccupiedError(request=None),
        "bad_name": UsernameInvalidError(request=None),
    }
    env = Env(db, FailingEntityClient([], errors))
    a = new_channel(db, "gone")
    b = new_channel(db, "bad_name")

    assert tick(db, env) == (2, 0, 0, 0)
    db.refresh(a)
    db.refresh(b)
    assert (a.status, a.error) == ("rejected", "Канал не найден")
    assert (b.status, b.error) == ("rejected", "Канал не найден")


def test_chat_or_user_is_rejected(db):
    entity = NS(id=5, username="somechat", title="Chat", broadcast=False)
    env = Env(db, FakeClient([], entity=entity))
    ch = new_channel(db, "somechat")

    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(ch)
    assert (ch.status, ch.error) == ("rejected", "Это не канал (чат или пользователь)")
    assert ch.tg_id is None


def test_duplicate_tg_id_is_rejected_with_the_existing_username(db):
    env = Env(db, FakeClient(messages([1])))  # every name resolves to tg_id 777
    orig = add_channel(db, tg_id=777, username="orig", status="active", last_polled_at=NOW)
    dup = new_channel(db, "alias")

    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(dup)
    db.refresh(orig)
    assert (dup.status, dup.error, dup.tg_id) == ("rejected", "Уже добавлен как @orig", None)
    assert orig.status == "active"


def test_rejected_channel_with_same_tg_id_does_not_block(db):
    env = Env(db, FakeClient(messages([1])))
    add_channel(db, tg_id=778, username="old", status="rejected")
    ch = new_channel(db, "chan")
    tick(db, env)
    db.refresh(ch)
    assert ch.status == "active" and ch.tg_id == 777


def test_network_error_keeps_channel_new_and_does_not_stop_the_others(db, caplog):
    client = FailingEntityClient(messages([1, 2]), {"flaky": ConnectionError("net down")})
    env = Env(db, client)
    flaky = new_channel(db, "flaky")
    good = new_channel(db, "good")

    with caplog.at_level(logging.ERROR):
        assert tick(db, env) == (1, 1, 0, 1)
    assert "resolve failed for @flaky" in caplog.text
    db.refresh(flaky)
    db.refresh(good)
    assert (flaky.status, flaky.error, flaky.tg_id) == ("new", None, None)
    assert good.status == "active"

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


def test_quick_fetch_counts_sample_and_review_status(db):
    env = Env(db, FakeClient(aged([5, 60, 150, 300, 500])))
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


def test_quick_fetch_sample_is_limited_to_50(db):
    env = Env(db, FakeClient(aged(range(1, 121))))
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


def test_resolve_marks_a_public_channel_for_joining(db):
    collector = TelegramCollector(FakeClient(messages([1])), pause=0, sleep=_no_sleep)
    ch = new_channel(db)
    assert ch.subscription == "none"
    assert asyncio.run(resolve_step(db, collector, ch, NOW)) == "backfill"
    assert (ch.subscription, ch.subscription_error) == ("want_join", None)


def private_channel(db, status="new", **kw):
    """A private channel joined by the active account: no username, read by tg_id +
    access_hash."""
    account = active_account(db)
    fields = {
        "tg_id": 555,
        "access_hash": 999,
        "backfill_months": 3,
        "subscription": "joined",
        "subscribed_account_id": account.id if account else None,
    }
    ch = Channel(username=None, status=status, **(fields | kw))
    db.add(ch)
    db.commit()
    return ch


def test_joined_private_channel_is_resolved_and_backfilled_by_ref(db):
    client = PrivateClient(messages(range(1, 4)))
    env = Env(db, client)
    ch = private_channel(db)

    assert tick(db, env) == (1, 1, 0, 0)
    db.refresh(ch)
    assert ch.status == "active" and ch.error is None
    assert (ch.tg_id, ch.username, ch.title, ch.description) == (555, None, "Secret", "Hidden")
    assert (ch.subscription, ch.access_hash) == ("joined", 999)
    assert ch.backfill_total == 3
    assert not [c for c in client.calls if c[0] == "get_entity"]
    assert client.entities and all(e == InputPeerChannel(555, 999) for e in client.entities)
    urls = db.scalars(select(Post.url).where(Post.channel_id == ch.id).order_by(Post.tg_msg_id))
    assert list(urls) == [f"https://t.me/c/555/{i}" for i in (1, 2, 3)]


def test_private_channel_with_a_username_in_telegram_keeps_username_null(db):
    chat = NS(id=555, username="leaked", title="Secret", broadcast=True, access_hash=999)
    env = Env(db, PrivateClient(messages([1]), chat=chat))
    ch = private_channel(db)
    tick(db, env)
    db.refresh(ch)
    assert (ch.status, ch.username, ch.title) == ("active", None, "Secret")


def test_joined_private_channel_is_polled_and_rechecked_by_ref(db):
    client = PrivateClient(recent([1, 2, 3]))
    env = Env(db, client)
    ch = private_channel(db, status="active", last_msg_id=2)
    add_post(db, ch, 1, 1)
    add_post(db, ch, 2, 2)

    result = tick_result(db, env)
    assert (result.polled, result.rechecked, result.errors) == (1, 3, 0)
    assert asked_ids(client) == [[1, 2, 3]]
    assert not [c for c in client.calls if c[0] == "get_entity"]
    assert client.entities and all(e == InputPeerChannel(555, 999) for e in client.entities)
    db.refresh(ch)
    assert ch.last_msg_id == 3
    new_post = db.scalars(select(Post).where(Post.channel_id == ch.id, Post.tg_msg_id == 3)).one()
    assert new_post.url == "https://t.me/c/555/3"


def test_quick_fetch_of_a_private_channel_uses_the_ref(db):
    client = PrivateClient(aged([5, 60]))
    env = Env(db, client)
    ch = private_channel(db, analyze_only=True)
    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(ch)
    assert (ch.status, ch.username, ch.subscription) == ("review", None, "joined")
    assert ch.quick["counts"]["12"] == 2
    assert not [c for c in client.calls if c[0] == "get_entity"]


@pytest.mark.parametrize("subscription", ["want_join", "pending", "error", "want_leave"])
def test_private_channel_not_joined_is_not_read(db, subscription):
    set_setting(db, "subscribe_per_tick", 0)  # the subscription queue is not work either
    db.commit()
    client = PrivateClient(messages([1]))
    env = Env(db, client)
    ch = private_channel(db, subscription=subscription, tg_id=None, access_hash=None)
    active = private_channel(db, status="active", subscription=subscription, tg_id=556)
    assert tick_result(db, env) == (0, 0, 0, 0, "ok", 0, 0)
    assert env.connects == 0 and client.calls == []
    db.refresh(ch)
    db.refresh(active)
    assert (ch.status, ch.subscription, ch.error) == ("new", subscription, None)
    assert active.last_polled_at is None and active.last_recheck_at is None


def test_private_channel_joined_by_another_account_is_not_read(db):
    other = add_account(db, title="Old", active=False)
    set_setting(db, "subscribe_per_tick", 0)
    db.commit()
    env = Env(db, PrivateClient(recent([1])))
    ch = private_channel(db, status="active", subscribed_account_id=other.id)
    assert tick_result(db, env).polled == 0
    assert env.connects == 0
    db.refresh(ch)
    assert ch.subscription == "want_join" and ch.last_polled_at is None


# Subscriptions in the tick.


class JoiningClient(PrivateClient):
    """`PrivateClient` that also answers write requests by class name (`answers`): a result,
    an exception, or a FloodWait of `flood` seconds for every write."""

    def __init__(self, messages, answers=None, flood=None):
        super().__init__(messages)
        self.answers = dict(answers or {})
        self.write_flood = flood
        self.writes = []

    async def __call__(self, request):
        name = type(request).__name__
        if name not in self.answers and name != "JoinChannelRequest":
            return await super().__call__(request)
        self.writes.append(name)
        if self.write_flood:
            raise FloodWaitError(request=None, capture=self.write_flood)
        answer = self.answers.get(name, NS(chats=[self.entity]))
        if isinstance(answer, Exception):
            raise answer
        return answer


INVITE = "SecretInviteHash42"


def test_account_change_rebinds_subscriptions_to_want_join(db):
    old = add_account(db, title="Old", active=False)
    set_setting(db, "subscribe_per_tick", 0)
    db.commit()
    env = Env(db, JoiningClient([]))
    mine = add_channel(
        db,
        tg_id=1,
        username="mine",
        status="paused",
        subscription="joined",
        subscribed_account_id=env.account.id,
    )
    theirs = add_channel(
        db,
        tg_id=2,
        username="theirs",
        status="paused",
        subscription="joined",
        subscribed_account_id=old.id,
    )
    asked = private_channel(db, tg_id=3, subscription="pending", subscribed_account_id=old.id)
    gone = add_channel(
        db,
        tg_id=4,
        username="gone",
        status="archived",
        subscription="joined",
        subscribed_account_id=old.id,
    )
    in_review = add_channel(
        db,
        tg_id=5,
        username="fresh",
        status="review",
        subscription="pending",
        subscribed_account_id=old.id,
    )

    assert tick_result(db, env) == (0, 0, 0, 0, "ok", 0, 0)
    assert env.connects == 0  # no Telegram for the rebinding
    for ch in (mine, theirs, asked, gone, in_review):
        db.refresh(ch)
    assert mine.subscription == "joined"
    assert (theirs.subscription, asked.subscription) == ("want_join", "want_join")
    assert (gone.subscription, in_review.subscription) == ("joined", "pending")  # not wanted


def test_only_subscription_work_connects_and_joins(db):
    client = JoiningClient([])
    env = Env(db, client)
    ch = add_channel(db, tg_id=777, username="chan", status="paused", subscription="want_join")

    result = tick_result(db, env)
    assert result == (0, 0, 0, 0, "ok", 0, 1)
    assert env.connects == 1 and client.writes == ["JoinChannelRequest"]
    db.refresh(ch)
    assert (ch.subscription, ch.subscribed_account_id) == ("joined", env.account.id)
    assert ch.subscription_at == NOW and ch.last_polled_at is None


@pytest.mark.parametrize("limit", [{"subscribe_per_tick": 0}, {"subscribe_per_hour": 1}])
def test_used_up_subscription_limit_is_no_work(db, limit):
    for key, value in limit.items():
        set_setting(db, key, value)
    db.commit()
    client = JoiningClient([])
    env = Env(db, client)
    add_channel(
        db,
        tg_id=1,
        username="done",
        status="paused",
        subscription="joined",
        subscribed_account_id=env.account.id,
        subscription_at=NOW - timedelta(minutes=10),
    )
    ch = add_channel(db, tg_id=2, username="chan", status="paused", subscription="want_join")

    assert tick_result(db, env) == (0, 0, 0, 0, "ok", 0, 0)
    assert env.connects == 0 and client.writes == []
    db.refresh(ch)
    assert ch.subscription == "want_join"


def test_private_new_channel_is_joined_and_resolved_in_one_tick(db):
    invite = ChatInvite(title="Secret", photo=None, participants_count=10, color=0, broadcast=True)
    client = JoiningClient(
        messages(range(1, 4)),
        {"CheckChatInviteRequest": invite, "ImportChatInviteRequest": NS(chats=[SECRET])},
    )
    env = Env(db, client)
    ch = queue_invite_channel(db, INVITE, 3)
    db.commit()

    result = tick_result(db, env)
    assert (result.subscribed, result.resolved, result.backfilled, result.errors) == (1, 1, 1, 0)
    assert client.writes == ["CheckChatInviteRequest", "ImportChatInviteRequest"]
    db.refresh(ch)
    assert (ch.subscription, ch.subscribed_account_id) == ("joined", env.account.id)
    assert (ch.status, ch.tg_id, ch.access_hash, ch.title) == ("active", 555, 999, "Secret")
    assert ch.backfill_done == 3


def test_long_flood_wait_while_joining(db):
    client = JoiningClient([], flood=3600)
    env = Env(db, client)
    ch = add_channel(db, tg_id=777, username="chan", status="paused", subscription="want_join")

    assert tick_result(db, env) == (0, 0, 0, 0, "flood_wait", 0, 0)
    assert client.writes == ["JoinChannelRequest"]
    assert datetime.fromisoformat(get_setting(db, FLOOD_KEY)) == NOW + timedelta(seconds=3605)
    db.refresh(ch)
    assert (ch.subscription, ch.subscription_at) == ("want_join", None)


def test_network_error_while_joining_is_rolled_back_and_counted(db):
    client = JoiningClient([], {"JoinChannelRequest": ConnectionError("down")})
    env = Env(db, client)
    ch = add_channel(db, tg_id=777, username="chan", status="paused", subscription="want_join")

    result = tick_result(db, env)
    assert (result.subscribed, result.errors, result.telegram) == (0, 1, "ok")
    db.refresh(ch)
    assert (ch.subscription, ch.subscription_at) == ("want_join", None)


@pytest.mark.parametrize("status", ["new", "backfill", "active"])
def test_lost_access_to_a_private_channel_marks_the_subscription(db, status):
    client = PrivateClient(recent([1]), error=ChannelPrivateError(request=None))
    env = Env(db, client)
    ch = private_channel(db, status=status, last_msg_id=0)
    add_post(db, ch, 1, 1)

    result = tick_result(db, env)
    assert (result.errors, result.telegram) == (1, "ok")  # one read, then the channel is skipped
    db.refresh(ch)
    assert (ch.subscription, ch.subscription_error) == ("error", SUB_ERR_PRIVATE)
    assert ch.status == status and ch.last_polled_at is None

    tick_result(db, env)
    assert env.connects == 1  # not readable any more: no work


def test_rejected_private_channel_is_marked_for_leaving(db):
    group = NS(id=555, username=None, title="Group", broadcast=False, access_hash=999)
    env = Env(db, PrivateClient([], chat=group))
    ch = private_channel(db)
    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(ch)
    assert (ch.status, ch.error) == ("rejected", "Это не канал (чат или пользователь)")
    assert ch.subscription == "want_leave"


def test_rejected_public_channel_drops_a_pending_join(db):
    client = FailingEntityClient([], {"ghost": ValueError("no such")})
    env = Env(db, client)
    ch = new_channel(db, "ghost", subscription="want_join")
    tick(db, env)
    db.refresh(ch)
    assert (ch.status, ch.subscription) == ("rejected", "none")


def test_quick_fetch_rejections(db):
    env = Env(db, FailingEntityClient([], {"ghost": ValueError("no such")}))
    ghost = new_channel(db, "ghost", analyze_only=True)
    assert tick(db, env) == (1, 0, 0, 0)
    db.refresh(ghost)
    assert (ghost.status, ghost.error, ghost.quick) == ("rejected", "Канал не найден", None)

    chat = NS(id=5, username="somechat", title="Chat", broadcast=False)
    env = Env(db, FakeClient([], entity=chat))
    room = new_channel(db, "somechat", analyze_only=True)
    tick(db, env)
    db.refresh(room)
    assert (room.status, room.error) == ("rejected", "Это не канал (чат или пользователь)")

    env = Env(db, FakeClient(messages([1])))
    add_channel(db, tg_id=777, username="orig", status="active", last_polled_at=NOW)
    dup = new_channel(db, "alias", analyze_only=True)
    tick(db, env)
    db.refresh(dup)
    assert (dup.status, dup.error, dup.tg_id) == ("rejected", "Уже добавлен как @orig", None)


def test_quick_fetch_network_error_keeps_channel_new(db, caplog):
    client = FailingEntityClient(messages([1, 2]), {"flaky": ConnectionError("net down")})
    env = Env(db, client)
    flaky = new_channel(db, "flaky", analyze_only=True)
    with caplog.at_level(logging.ERROR):
        assert tick(db, env) == (0, 0, 0, 1)
    assert "resolve failed for @flaky" in caplog.text
    db.refresh(flaky)
    assert (flaky.status, flaky.quick, flaky.tg_id) == ("new", None, None)


def test_normal_and_analyze_only_channels_in_one_tick(db):
    class Routing(RoutingClient):
        async def get_entity(self, name):
            return NS(id={"plain": 1, "quick": 2}[name], name=name, broadcast=True)

    env = Env(db, Routing({"plain": messages([1, 2]), "quick": messages([1, 2, 3])}))
    plain = new_channel(db, "plain")
    quick = new_channel(db, "quick", analyze_only=True)
    assert tick(db, env) == (2, 1, 0, 0)
    db.refresh(plain)
    db.refresh(quick)
    assert plain.status == "active" and count_posts(db, plain) == 2
    assert quick.status == "review" and count_posts(db, quick) == 0


# --- re-check pass -------------------------------------------------------------------------


def add_post(db, channel, msg_id, age_hours, text="old text", **kw):
    post = Post(
        channel_id=channel.id,
        tg_msg_id=msg_id,
        date=NOW - timedelta(hours=age_hours),
        text=text,
        text_hash=text_hash(text),
        views=1,
        forwards=0,
        **kw,
    )
    db.add(post)
    db.commit()
    return post


def recent(ids, text="old text", **kw):
    """Fake Telegram messages for the ids; id N is N hours old at NOW."""
    return [msg(i, text=text, date=NOW - timedelta(hours=i), **kw) for i in ids]


def asked_ids(client):
    return [c[1] for c in client.calls if c[0] == "get_messages_ids"]


def active_channel(db, **kw):
    return add_channel(db, status="active", last_polled_at=NOW, last_msg_id=9, **kw)


def test_recheck_settings_defaults_and_garbage(db):
    assert recheck_interval(db) == timedelta(hours=24)
    assert recheck_window(db) == timedelta(days=3)
    set_setting(db, "recheck_interval_hours", 12)
    set_setting(db, "recheck_window_days", 1.5)
    assert recheck_interval(db) == timedelta(hours=12)
    assert recheck_window(db) == timedelta(days=1.5)
    for junk in ("x", 0, -1, True, None):
        set_setting(db, "recheck_interval_hours", junk)
        set_setting(db, "recheck_window_days", junk)
        assert recheck_interval(db) == timedelta(hours=24)
        assert recheck_window(db) == timedelta(days=3)


def test_recheck_runs_once_per_interval(db):
    client = FakeClient(recent([1, 2]))
    env = Env(db, client)
    channel = active_channel(db)
    add_post(db, channel, 1, 1)
    add_post(db, channel, 2, 2)

    result = tick_result(db, env)
    assert (result.polled, result.rechecked, result.errors) == (0, 2, 0)
    assert asked_ids(client) == [[1, 2]]
    db.refresh(channel)
    assert channel.last_recheck_at == NOW

    # Same day: not due, Telegram is not even connected.
    connects = env.connects
    assert tick(db, env, now=NOW + timedelta(minutes=10)) == (0, 0, 0, 0)
    assert env.connects == connects
    assert tick_result(db, env, now=NOW + timedelta(hours=23)).rechecked == 0
    assert len(asked_ids(client)) == 1  # (the 23 h tick connected only to poll)

    # A day later it runs again.
    later = NOW + timedelta(hours=24)
    assert tick_result(db, env, now=later).rechecked == 2
    db.refresh(channel)
    assert channel.last_recheck_at == later


def test_recheck_updates_counters(db):
    client = FakeClient(recent([1], views=500, forwards=7))
    env = Env(db, client)
    channel = active_channel(db)
    post = add_post(db, channel, 1, 1)
    tick_result(db, env)
    db.refresh(post)
    assert (post.views, post.forwards, post.reactions) == (500, 7, None)
    assert post.deleted_at is None and post.text_changed_at is None


def test_recheck_marks_missing_post_deleted_and_stops_asking(db):
    client = FakeClient(recent([2]))  # message 1 is gone
    env = Env(db, client)
    channel = active_channel(db)
    gone = add_post(db, channel, 1, 1)
    kept = add_post(db, channel, 2, 2)
    tick_result(db, env)
    db.refresh(gone)
    db.refresh(kept)
    assert gone.deleted_at == NOW and kept.deleted_at is None
    assert count_posts(db, channel) == 2  # the row stays

    tick_result(db, env, now=NOW + timedelta(hours=25))
    assert asked_ids(client)[-1] == [2]


def test_recheck_edit_creates_a_version_and_resets_extraction(db):
    edit = NOW - timedelta(minutes=5)
    client = FakeClient(recent([1], text="completely different words", edit_date=edit))
    env = Env(db, client)
    channel = active_channel(db)
    post = add_post(db, channel, 1, 1, status="done")
    tick_result(db, env)
    db.refresh(post)
    assert post.text == "completely different words"
    assert post.text_changed_at == NOW and post.edit_date == edit
    assert post.status == "new"
    versions = list(db.scalars(select(PostVersion).where(PostVersion.post_id == post.id)))
    assert [v.text for v in versions] == ["old text"]

    # The same text on the next pass: no second version.
    tick_result(db, env, now=NOW + timedelta(hours=25))
    assert db.scalar(select(func.count()).select_from(PostVersion)) == 1


def test_recheck_does_not_ask_about_posts_older_than_the_window(db):
    client = FakeClient(recent([1, 2]))
    env = Env(db, client)
    channel = active_channel(db)
    add_post(db, channel, 1, 1)
    old = add_post(db, channel, 50, 3 * 24 + 1)
    already_gone = add_post(db, channel, 2, 2, deleted_at=NOW - timedelta(hours=1))
    assert tick_result(db, env).rechecked == 1
    assert asked_ids(client) == [[1]]
    db.refresh(old)
    db.refresh(already_gone)
    assert old.deleted_at is None and already_gone.deleted_at == NOW - timedelta(hours=1)


def test_recheck_skips_channels_that_are_not_active(db):
    client = FakeClient(recent([1]))
    env = Env(db, client)
    paused = add_channel(db, status="paused")
    add_post(db, paused, 1, 1)
    assert tick_result(db, env).rechecked == 0
    assert asked_ids(client) == [] and env.connects == 0


@pytest.mark.parametrize("analyze_only", [False, True])
def test_archived_channels_are_not_resolved_backfilled_polled_or_rechecked(db, analyze_only):
    client = FakeClient(recent([1, 2]))
    env = Env(db, client)
    unresolved = new_channel(db, "ghost", analyze_only=analyze_only)
    unresolved.status = "archived"
    unfinished = add_channel(db, tg_id=2, username="unfinished", status="archived")
    stale = add_channel(db, tg_id=3, username="stale", status="archived", last_msg_id=1)
    add_post(db, stale, 1, 1)
    db.commit()

    result = tick_result(db, env, force_poll=True)

    assert result == (0, 0, 0, 0, "ok", 0, 0)
    assert env.connects == 0 and client.calls == []
    for channel in (unresolved, unfinished, stale):
        db.refresh(channel)
        assert channel.status == "archived"
        assert channel.last_polled_at is None and channel.last_recheck_at is None
    assert unresolved.tg_id is None and unfinished.backfill_done == 0
    assert count_posts(db, unfinished) == 0 and count_posts(db, stale) == 1


class NamedClient(RoutingClient):
    """`RoutingClient` that remembers which channels were looked up."""

    def __init__(self, by_name):
        super().__init__(by_name)
        self.names = []

    async def get_entity(self, name):
        self.names.append(name)
        return await super().get_entity(name)


def test_archived_channel_is_skipped_while_live_ones_are_collected(db):
    client = NamedClient({"live": recent([1, 2]), "gone": recent([1, 2, 3])})
    env = Env(db, client)
    live = active_channel(db, tg_id=1, username="live")
    gone = add_channel(
        db, tg_id=2, username="gone", status="archived", last_polled_at=None, last_msg_id=0
    )

    result = tick_result(db, env, force_poll=True)

    assert (result.polled, result.errors) == (1, 0)
    assert set(client.names) == {"live"}
    db.refresh(live)
    db.refresh(gone)
    assert live.last_polled_at == NOW and live.last_recheck_at == NOW
    assert gone.status == "archived" and gone.last_polled_at is None
    assert gone.last_recheck_at is None and count_posts(db, gone) == 0


def test_recheck_error_in_one_channel_does_not_stop_the_others(db):
    client = RoutingClient({"bad": [], "good": recent([1])}, broken=["bad"])
    env = Env(db, client)
    bad = active_channel(db, tg_id=1, username="bad")
    good = active_channel(db, tg_id=2, username="good")
    add_post(db, bad, 1, 1)
    post = add_post(db, good, 1, 1)
    result = tick_result(db, env)
    assert (result.errors, result.rechecked) == (1, 1)
    db.refresh(bad)
    db.refresh(good)
    db.refresh(post)
    assert bad.last_recheck_at is None and good.last_recheck_at == NOW
    assert post.views == 10


def test_long_flood_wait_while_rechecking(db):
    env = Env(db, FloodClient([]))
    channel = active_channel(db)
    post = add_post(db, channel, 1, 1)
    assert tick_result(db, env) == (0, 0, 0, 0, "flood_wait", 0, 0)
    db.refresh(channel)
    db.refresh(post)
    assert channel.status == "active" and channel.last_recheck_at is None
    assert post.deleted_at is None
    assert get_setting(db, FLOOD_KEY) is not None
