import asyncio
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from telethon.errors import FloodWaitError, UsernameInvalidError, UsernameNotOccupiedError

from core.collector.telegram import (
    ChannelNotFound,
    NotAChannel,
    TelegramCollector,
    TelegramNotAuthorized,
    normalize_message,
    normalize_username,
)


def msg(id, text="hi", **kw):
    base = dict(
        id=id,
        date=datetime(2025, 1, 1, 12, 0, tzinfo=UTC),
        edit_date=None,
        message=text,
        views=10,
        forwards=1,
        fwd_from=None,
        action=None,
    )
    base.update(kw)
    return NS(**base)


class Page(list):
    total = None


class FakeClient:
    """Mimics the few Telethon client methods the wrapper uses."""

    def __init__(self, messages, entity=None, flood=None):
        self.messages = sorted(messages, key=lambda m: m.id)
        self.entity = entity or NS(id=777, username="Chan", title="Title", broadcast=True)
        self.flood = list(flood or [])  # FloodWait seconds to raise on the next get_messages
        self.calls = []
        self.connected = False
        self.authorized = True

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def is_user_authorized(self):
        return self.authorized

    async def get_entity(self, name):
        self.calls.append(("get_entity", name))
        return self.entity

    async def __call__(self, request):
        self.calls.append(("full", None))
        return NS(full_chat=NS(about="About text"))

    async def get_messages(
        self, entity, limit=None, offset_id=0, min_id=0, reverse=False, offset_date=None
    ):
        self.calls.append(("get_messages", limit, offset_id, min_id, reverse))
        if self.flood:
            raise FloodWaitError(request=None, capture=self.flood.pop(0))
        if limit == 0:
            page = Page()
            # like Telegram: with offset_date only the messages older than the date are counted
            page.total = len(
                [m for m in self.messages if offset_date is None or m.date < offset_date]
            )
            return page
        if reverse:
            found = [m for m in self.messages if m.id > min_id][:limit]
        else:
            found = [m for m in reversed(self.messages) if not offset_id or m.id < offset_id]
            found = found[:limit]
        return Page(found)


def make(client, pause=1.0):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    return TelegramCollector(client, pause=pause, sleep=fake_sleep), sleeps


async def collect(agen):
    return [x async for x in agen]


def test_normalize_username():
    assert normalize_username("@Foo") == "Foo"
    assert normalize_username("https://t.me/foo/123") == "foo"
    assert normalize_username("t.me/foo") == "foo"
    assert normalize_username(" foo ") == "foo"


def test_normalize_message_fields_and_utc():
    tbilisi = timezone(timedelta(hours=4))
    m = msg(
        5,
        "text",
        date=datetime(2025, 3, 1, 15, 0, tzinfo=tbilisi),
        edit_date=datetime(2025, 3, 1, 16, 0),  # naive -> treated as UTC
        fwd_from=NS(from_id=NS(channel_id=42), channel_post=9),
    )
    d = normalize_message(m)
    assert d == {
        "tg_msg_id": 5,
        "date": datetime(2025, 3, 1, 11, 0, tzinfo=UTC),
        "edit_date": datetime(2025, 3, 1, 16, 0, tzinfo=UTC),
        "text": "text",
        "views": 10,
        "forwards": 1,
        "fwd_from_chat_id": 42,
        "fwd_from_msg_id": 9,
    }


def test_normalize_message_no_text_and_forward_from_user():
    d = normalize_message(msg(1, "", fwd_from=NS(from_id=NS(user_id=3), channel_post=None)))
    assert d["text"] is None
    assert d["fwd_from_chat_id"] is None and d["fwd_from_msg_id"] is None


def test_normalize_message_skips_service_and_empty():
    assert normalize_message(msg(1, action=object())) is None
    assert normalize_message(NS(id=2)) is None  # MessageEmpty-like: no date


def test_get_channel_info():
    client = FakeClient([msg(i) for i in range(1, 8)])
    col, _ = make(client)
    info = asyncio.run(col.get_channel_info("@Chan"))
    assert info == {
        "tg_id": 777,
        "username": "Chan",
        "title": "Title",
        "description": "About text",
        "total_messages": 7,
    }


def test_get_channel_info_rejects_non_channel():
    client = FakeClient([], entity=NS(id=1, username="u", title="User", broadcast=False))
    col, _ = make(client)
    with pytest.raises(NotAChannel):
        asyncio.run(col.get_channel_info("u"))
    assert issubclass(NotAChannel, ValueError)


class RaisingClient(FakeClient):
    def __init__(self, exc):
        super().__init__([])
        self.exc = exc

    async def get_entity(self, name):
        raise self.exc


@pytest.mark.parametrize(
    "exc",
    [
        ValueError("No user has x as username"),
        UsernameInvalidError(request=None),
        UsernameNotOccupiedError(request=None),
    ],
)
def test_get_channel_info_unknown_username_is_channel_not_found(exc):
    col, _ = make(RaisingClient(exc))
    with pytest.raises(ChannelNotFound):
        asyncio.run(col.get_channel_info("ghost"))
    assert issubclass(ChannelNotFound, ValueError)


def test_get_channel_info_other_errors_pass_through():
    col, _ = make(RaisingClient(ConnectionError("net down")))
    with pytest.raises(ConnectionError):
        asyncio.run(col.get_channel_info("chan"))


def test_iter_history_newest_first_with_offset_and_limit():
    client = FakeClient([msg(i) for i in range(1, 251)])
    col, _ = make(client)
    ids = [m["tg_msg_id"] for m in asyncio.run(collect(col.iter_history("chan", 0, 150)))]
    assert ids == list(range(250, 100, -1))  # two pages: 100 + 50
    ids = [m["tg_msg_id"] for m in asyncio.run(collect(col.iter_history("chan", 101, 500)))]
    assert ids == list(range(100, 0, -1))  # stops when history ends


def test_iter_history_skips_service_messages():
    client = FakeClient([msg(1), msg(2, action=object()), msg(3, "")])
    col, _ = make(client)
    items = asyncio.run(collect(col.iter_history("chan", 0, 10)))
    assert [m["tg_msg_id"] for m in items] == [3, 1]
    assert items[0]["text"] is None


def test_iter_new_ascending_and_paged():
    client = FakeClient([msg(i) for i in range(1, 231)])
    col, _ = make(client)
    ids = [m["tg_msg_id"] for m in asyncio.run(collect(col.iter_new("chan", min_id=20)))]
    assert ids == list(range(21, 231))
    assert asyncio.run(collect(col.iter_new("chan", min_id=230))) == []


def test_pause_between_requests_not_before_first():
    client = FakeClient([msg(i) for i in range(1, 201)])
    col, sleeps = make(client, pause=lambda: 2.5)
    asyncio.run(collect(col.iter_history("chan", 0, 200)))
    # requests: get_entity, page 1, page 2 -> two pauses
    assert sleeps == [2.5, 2.5]


def test_flood_wait_waits_seconds_plus_5_and_retries():
    client = FakeClient([msg(1), msg(2)], flood=[30])
    col, sleeps = make(client, pause=0)
    ids = [m["tg_msg_id"] for m in asyncio.run(collect(col.iter_history("chan", 0, 10)))]
    assert ids == [2, 1]
    assert sleeps == [35]
    assert [c[0] for c in client.calls].count("get_messages") == 3  # fail, retry, empty page


def test_flood_wait_gives_up_after_retries():
    client = FakeClient([msg(1)], flood=[1] * 10)
    col, sleeps = make(client, pause=0)
    with pytest.raises(FloodWaitError):
        asyncio.run(collect(col.iter_history("chan", 0, 10)))
    assert sleeps == [6] * 5


def test_context_manager_connects_and_checks_authorization():
    client = FakeClient([])

    async def run():
        async with TelegramCollector(client) as col:
            assert client.connected
            assert col is not None
        assert not client.connected

    asyncio.run(run())

    client.authorized = False

    async def run_unauthorized():
        async with TelegramCollector(client):
            pass

    with pytest.raises(TelegramNotAuthorized):
        asyncio.run(run_unauthorized())
    assert not client.connected


def test_count_since_is_total_minus_older():
    base = datetime(2025, 6, 1, tzinfo=UTC)
    msgs = [msg(i, date=base + timedelta(days=i)) for i in range(1, 11)]  # days 1..10
    col, sleeps = make(FakeClient(msgs), pause=2.0)
    # messages on days 7..10 are at or after the cutoff
    assert asyncio.run(col.count_since("chan", base + timedelta(days=7))) == 4
    assert asyncio.run(col.count_since("chan", base)) == 10
    assert asyncio.run(col.count_since("chan", base + timedelta(days=30))) == 0
    assert sleeps  # requests go through the shared pause


def test_count_since_waits_out_flood_wait():
    client = FakeClient([msg(1)], flood=[10])
    col, sleeps = make(client, pause=0)
    assert asyncio.run(col.count_since("chan", datetime(2020, 1, 1, tzinfo=UTC))) == 1
    assert sleeps == [15]


def test_fetch_sample_latest_texts_with_dates_cut_and_no_empty():
    base = datetime(2025, 6, 1, tzinfo=UTC)
    msgs = [msg(i, f"post {i}", date=base + timedelta(hours=i)) for i in range(1, 81)]
    msgs.append(msg(81, "", date=base + timedelta(hours=81)))  # no text: skipped
    msgs.append(msg(82, "x" * 3000, date=base + timedelta(hours=82)))
    col, _ = make(FakeClient(msgs), pause=0)

    sample = asyncio.run(col.fetch_sample("chan"))

    assert len(sample) == 50
    assert [s["id"] for s in sample][:3] == [82, 80, 79]
    assert len(sample[0]["text"]) == 2000
    assert sample[1] == {
        "id": 80,
        "date": (base + timedelta(hours=80)).isoformat(),
        "text": "post 80",
    }
    assert asyncio.run(col.fetch_sample("chan", limit=2)) == sample[:2]


def test_fetch_sample_short_channel():
    col, _ = make(FakeClient([msg(1, "a"), msg(2, None)]), pause=0)
    assert [s["id"] for s in asyncio.run(col.fetch_sample("chan"))] == [1]
