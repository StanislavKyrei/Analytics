import ast
import asyncio
import inspect
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from telethon.crypto import AuthKey
from telethon.errors import (
    ApiIdInvalidError,
    ChannelInvalidError,
    ChannelPrivateError,
    ChannelsTooMuchError,
    FloodWaitError,
    InviteHashEmptyError,
    InviteHashExpiredError,
    InviteHashInvalidError,
    InviteRequestSentError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
    UserAlreadyParticipantError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
    UserNotParticipantError,
)
from telethon.sessions import SQLiteSession, StringSession
from telethon.tl.types import (
    ChatInvite,
    ChatInviteAlready,
    ChatInvitePeek,
    InputPeerChannel,
    MessageMediaDocument,
    MessageMediaGeo,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaWebPage,
)

from core.collector import telegram as telegram_module
from core.collector.subscriptions import ChannelRef, SubscriptionFailed
from core.collector.telegram import (
    FLOOD_WAIT_INLINE_MAX,
    RECHECK_CHUNK,
    ChannelAccessLost,
    ChannelNotFound,
    CodeExpired,
    CodeSent,
    FloodWaitTooLong,
    LoginError,
    LoginFloodWait,
    LoginResult,
    NotAChannel,
    TelegramCollector,
    TelegramNotAuthorized,
    describe_me,
    make_client,
    normalize_message,
    normalize_username,
    send_code,
    session_from_file,
    sign_in_code,
    sign_in_password,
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
        self, entity, limit=None, offset_id=0, min_id=0, reverse=False, offset_date=None, ids=None
    ):
        self.calls.append(("get_messages", limit, offset_id, min_id, reverse))
        if self.flood:
            raise FloodWaitError(request=None, capture=self.flood.pop(0))
        if ids is not None:
            self.calls[-1] = ("get_messages_ids", list(ids))
            by_id = {m.id: m for m in self.messages}
            return [by_id.get(i) for i in ids]  # like Telethon: None for a missing id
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


class FakeClock:
    """Virtual time: `sleep` records the delay, moves the clock and yields to other tasks."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def __call__(self):
        return self.now

    async def sleep(self, s):
        self.sleeps.append(s)
        self.now += s
        await asyncio.sleep(0)


def make(client, pause=1.0, clock=None):
    clock = clock or FakeClock()
    col = TelegramCollector(client, pause=pause, sleep=clock.sleep, clock=clock)
    return col, clock.sleeps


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
        "reply_to_msg_id": None,
        "grouped_id": None,
        "media_kind": None,
        "reactions": None,
    }


def test_normalize_message_new_fields():
    m = msg(
        7,
        "album",
        reply_to=NS(reply_to_msg_id=3),
        grouped_id=555,
        media=MessageMediaPhoto(),
        reactions=NS(results=[NS(count=4), NS(count=6)]),
    )
    d = normalize_message(m)
    assert d["reply_to_msg_id"] == 3
    assert d["grouped_id"] == 555
    assert d["media_kind"] == "photo"
    assert d["reactions"] == 10


@pytest.mark.parametrize(
    ("media", "extra", "kind"),
    [
        (None, {}, None),
        (MessageMediaPhoto(), {}, "photo"),
        (MessageMediaPoll(poll=None, results=None), {}, "poll"),
        (MessageMediaWebPage(webpage=None), {}, "webpage"),
        (MessageMediaDocument(), {}, "document"),
        (MessageMediaDocument(), {"video": object()}, "video"),
        (MessageMediaDocument(), {"audio": object()}, "audio"),
        (MessageMediaDocument(), {"voice": object()}, "voice"),
        (MessageMediaGeo(geo=None), {}, "other"),
    ],
)
def test_normalize_message_media_kind(media, extra, kind):
    assert normalize_message(msg(1, media=media, **extra))["media_kind"] == kind


def test_normalize_message_reactions_empty_is_none():
    assert normalize_message(msg(1, reactions=NS(results=[])))["reactions"] is None
    assert normalize_message(msg(1, reactions=None))["reactions"] is None
    assert normalize_message(msg(1, reply_to=NS(reply_to_msg_id=None)))["reply_to_msg_id"] is None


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
        "access_hash": None,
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


def _id_calls(client):
    return [c[1] for c in client.calls if c[0] == "get_messages_ids"]


def test_fetch_by_ids_chunks_with_pauses():
    client = FakeClient([msg(i) for i in range(1, 251)])
    col, sleeps = make(client, pause=2.0)
    result = asyncio.run(col.fetch_by_ids("chan", list(range(1, 251))))
    assert RECHECK_CHUNK == 100
    assert [len(c) for c in _id_calls(client)] == [100, 100, 50]
    assert sorted(result) == list(range(1, 251))
    assert result[250]["tg_msg_id"] == 250 and result[250]["edit_date"] is None
    assert sleeps == [2.0] * 3  # get_entity, then 3 chunks -> 3 pauses


def test_fetch_by_ids_missing_empty_and_service_are_none():
    client = FakeClient([msg(1), msg(3, action=object()), NS(id=4)])  # 2 is gone
    col, _ = make(client, pause=0)
    result = asyncio.run(col.fetch_by_ids("chan", [1, 2, 3, 4]))
    assert result[1]["tg_msg_id"] == 1
    assert result[2] is None and result[3] is None and result[4] is None


def test_fetch_by_ids_edit_date_and_new_fields():
    edited = datetime(2025, 1, 2, 9, 0, tzinfo=UTC)
    client = FakeClient([msg(1, edit_date=edited, grouped_id=9, media=MessageMediaPhoto())])
    col, _ = make(client, pause=0)
    item = asyncio.run(col.fetch_by_ids("chan", [1]))[1]
    assert item["edit_date"] == edited and item["grouped_id"] == 9
    assert item["media_kind"] == "photo"


def test_fetch_by_ids_empty_and_duplicates():
    client = FakeClient([msg(1)])
    col, _ = make(client, pause=0)
    assert asyncio.run(col.fetch_by_ids("chan", [])) == {}
    assert client.calls == []  # no requests at all
    result = asyncio.run(col.fetch_by_ids("chan", [1, 1, 1]))
    assert list(result) == [1]
    assert _id_calls(client) == [[1]]


def test_fetch_by_ids_flood_wait_inside_chunk_is_waited_out():
    client = FakeClient([msg(i) for i in range(1, 151)], flood=[10])
    col, sleeps = make(client, pause=0)
    # the flood hits the first chunk request (the entity lookup does not touch it)
    result = asyncio.run(col.fetch_by_ids("chan", list(range(1, 151))))
    assert len(result) == 150 and all(v is not None for v in result.values())
    assert sleeps == [15]
    assert [len(c) for c in _id_calls(client)] == [100, 50]


def test_fetch_by_ids_long_flood_wait_raises_without_sleeping():
    client = FakeClient([msg(1)], flood=[3600])
    col, sleeps = make(client, pause=0)
    with pytest.raises(FloodWaitTooLong):
        asyncio.run(col.fetch_by_ids("chan", [1]))
    assert sleeps == []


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
    assert sleeps == [6] * 2  # MAX_FLOOD_RETRIES = 2


def test_flood_wait_10_seconds_sleeps_15_once_and_succeeds():
    client = FakeClient([msg(1), msg(2)], flood=[10])
    col, sleeps = make(client, pause=0)
    ids = [m["tg_msg_id"] for m in asyncio.run(collect(col.iter_history("chan", 0, 10)))]
    assert ids == [2, 1]
    assert sleeps == [15]


def test_flood_wait_over_threshold_raises_without_sleeping():
    client = FakeClient([msg(1)], flood=[3600])
    col, sleeps = make(client, pause=0)
    with pytest.raises(FloodWaitTooLong) as info:
        asyncio.run(collect(col.iter_history("chan", 0, 10)))
    assert info.value.seconds == 3600
    assert sleeps == []
    assert [c[0] for c in client.calls].count("get_messages") == 1  # no retry


def test_flood_wait_just_over_threshold_raises():
    client = FakeClient([msg(1)], flood=[FLOOD_WAIT_INLINE_MAX + 1])
    col, sleeps = make(client, pause=0)
    with pytest.raises(FloodWaitTooLong):
        asyncio.run(collect(col.iter_history("chan", 0, 10)))
    assert sleeps == []


class StartsClient:
    """Records the start time of each request; `flood` maps a request name to FloodWait seconds
    raised once by its first attempt. Yields once, so other tasks run during the request."""

    def __init__(self, clock, flood=None):
        self.clock = clock
        self.flood = dict(flood or {})
        self.starts = []  # (name, start time)
        self.flood_at = None

    async def call(self, name):
        self.starts.append((name, self.clock.now))
        await asyncio.sleep(0)
        if name in self.flood:
            self.flood_at = self.clock.now
            raise FloodWaitError(request=None, capture=self.flood.pop(name))
        return name


def _run_tasks(col, client, tasks=3, requests=4):
    async def task(t):
        return [await col._request(client.call, f"{t}{i}") for i in range(requests)]

    async def main():
        return await asyncio.gather(*(task(t) for t in "abc"[:tasks]), return_exceptions=True)

    return asyncio.run(main())


def _gaps(starts):
    times = sorted(t for _, t in starts)
    return [b - a for a, b in zip(times, times[1:], strict=False)]


def test_limiter_spaces_starts_of_all_tasks_by_pause():
    clock = FakeClock()
    client = StartsClient(clock)
    col, sleeps = make(client, pause=1.5, clock=clock)
    results = _run_tasks(col, client)
    assert results == [[f"{t}{i}" for i in range(4)] for t in "abc"]
    assert client.starts[0] == ("a0", 0.0)  # the first request without a pause
    assert len(client.starts) == 12
    assert all(gap >= 1.5 for gap in _gaps(client.starts))
    assert {name[0] for name, _ in client.starts[:3]} == {"a", "b", "c"}  # tasks interleave
    assert sleeps == [1.5] * 11


def test_short_flood_wait_in_one_task_delays_the_others():
    clock = FakeClock()
    client = StartsClient(clock, flood={"a0": 10})
    col, _ = make(client, pause=1.0, clock=clock)
    results = _run_tasks(col, client, requests=2)
    assert results == [[f"{t}{i}" for i in range(2)] for t in "abc"]
    # a0 started at 0; b was already waiting for its slot at 1 when the FloodWait came
    assert client.flood_at == 1.0
    later = [(name, t) for name, t in client.starts if t > 0]
    assert later and all(t >= client.flood_at + 10 + 5 for _, t in later)
    assert [name for name, _ in client.starts].count("a0") == 2  # retried through the limiter
    assert all(gap >= 1.0 for gap in _gaps(client.starts))


def test_long_flood_wait_in_one_task_raises_without_sleeping():
    clock = FakeClock()
    client = StartsClient(clock, flood={"b0": 3600})
    col, sleeps = make(client, pause=1.0, clock=clock)
    results = _run_tasks(col, client, requests=2)
    assert isinstance(results[1], FloodWaitTooLong) and results[1].seconds == 3600
    assert results[0] == ["a0", "a1"] and results[2] == ["c0", "c1"]
    assert all(s == 1.0 for s in sleeps)  # only pauses, no FloodWait sleep
    assert [name for name, _ in client.starts].count("b0") == 1  # no retry


def test_make_client_turns_off_updates_and_flood_sleep(monkeypatch):
    seen = {}

    def fake_client(session, api_id, api_hash, **kwargs):
        seen.update(kwargs, api_id=api_id)
        return NS()

    monkeypatch.setattr(telegram_module, "TelegramClient", fake_client)
    make_client(1, "hash", "")
    assert seen == {"receive_updates": False, "flood_sleep_threshold": 0, "api_id": 1}


CLIENT_METHODS = {"_request", "_read", "_write", "_entity", "__aenter__", "__aexit__"}


def _is_client(node):
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "_client"
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
        and isinstance(node.ctx, ast.Load)  # `self._client = client` in __init__ is no use
    )


def test_client_is_used_only_through_request():
    """Static audit: outside CLIENT_METHODS `self._client` (or its method) is only handed to
    `self._request`/`_read`/`_write` as the function to call, never called directly."""
    tree = ast.parse(inspect.getsource(TelegramCollector))
    bad = []
    for func in ast.walk(tree):
        if not isinstance(func, ast.AsyncFunctionDef | ast.FunctionDef):
            continue
        if func.name in CLIENT_METHODS:
            continue
        allowed = set()
        for call in ast.walk(func):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr in {"_request", "_read", "_write"}
                and call.args
            ):
                first = call.args[0]
                allowed.add(id(first))
                if isinstance(first, ast.Attribute):
                    allowed.add(id(first.value))
        bad += [
            (func.name, node.lineno)
            for node in ast.walk(func)
            if _is_client(node) and id(node) not in allowed
        ]
    assert bad == []
    # iter_history / iter_new paginate: each page is one `_read`
    for name in ("iter_history", "iter_new", "fetch_by_ids"):
        assert "self._read(" in inspect.getsource(getattr(TelegramCollector, name))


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


# --- login without a console, string sessions -------------------------------------------


class LoginClient:
    """Fake client for the login steps: records calls, raises the queued exception."""

    def __init__(self, user=None, raises=None):
        self.user = user or NS(first_name="Ann", last_name="Lee", username="ann")
        self.raises = raises
        self.calls = []
        self.connected = False
        self.session = NS(save=lambda: "SESSION-STRING")

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    def _maybe_raise(self):
        if self.raises is not None:
            raise self.raises

    async def send_code_request(self, phone):
        self.calls.append(("send_code_request", phone))
        self._maybe_raise()
        return NS(phone_code_hash="HASH")

    async def sign_in(self, phone=None, code=None, *, password=None, phone_code_hash=None):
        self.calls.append(("sign_in", phone, code, password, phone_code_hash))
        self._maybe_raise()
        return self.user


def run(coro):
    return asyncio.run(coro)


def test_make_client_uses_string_session_without_connecting():
    client = make_client(1, "hash", "")
    assert isinstance(client.session, StringSession)
    assert not client.is_connected()


def test_send_code_returns_session_and_hash():
    c = LoginClient()
    result = run(send_code(1, "h", "+995555", client=c))
    assert result == CodeSent("SESSION-STRING", "HASH")
    assert c.calls == [("send_code_request", "+995555")]
    assert not c.connected


def test_sign_in_code_authorized():
    c = LoginClient()
    result = run(sign_in_code(1, "h", "S", "+995555", "12345", "HASH", client=c))
    assert result == LoginResult("authorized", "SESSION-STRING", "Ann Lee (@ann)")
    assert c.calls == [("sign_in", "+995555", "12345", None, "HASH")]
    assert not c.connected


def test_sign_in_code_password_needed():
    c = LoginClient(raises=SessionPasswordNeededError(request=None))
    result = run(sign_in_code(1, "h", "S", "+995555", "12345", "HASH", client=c))
    assert result == LoginResult("password_needed", "SESSION-STRING", None)
    assert not c.connected


def test_sign_in_password_authorized():
    c = LoginClient()
    result = run(sign_in_password(1, "h", "S", "pw", client=c))
    assert result == LoginResult("authorized", "SESSION-STRING", "Ann Lee (@ann)")
    assert c.calls == [("sign_in", None, None, "pw", None)]
    assert not c.connected


ERROR_CASES = [
    (PhoneNumberInvalidError(request=None), LoginError, "Неверный номер телефона"),
    (PhoneCodeInvalidError(request=None), LoginError, "Неверный код"),
    (PhoneCodeExpiredError(request=None), CodeExpired, "Код истёк — запросите новый"),
    (
        PasswordHashInvalidError(request=None),
        LoginError,
        "Неверный пароль двухфакторной защиты",
    ),
    (ApiIdInvalidError(request=None), LoginError, "Неверные api_id или api_hash"),
    (PhoneNumberBannedError(request=None), LoginError, "Ошибка Telegram: PhoneNumberBannedError"),
]


@pytest.mark.parametrize("exc, cls, text", ERROR_CASES)
@pytest.mark.parametrize("step", ["send_code", "sign_in_code", "sign_in_password"])
def test_login_errors_are_russian_without_telethon_text(step, exc, cls, text):
    c = LoginClient(raises=exc)
    if step == "send_code":
        coro = send_code(1, "h", "+995555", client=c)
    elif step == "sign_in_code":
        coro = sign_in_code(1, "h", "S", "+995555", "1", "HASH", client=c)
    else:
        coro = sign_in_password(1, "h", "S", "pw", client=c)
    with pytest.raises(LoginError) as info:
        run(coro)
    assert type(info.value) is cls
    assert str(info.value) == text
    assert str(exc) not in str(info.value)
    assert not c.connected


def test_flood_wait_has_seconds():
    c = LoginClient(raises=FloodWaitError(request=None, capture=42))
    with pytest.raises(LoginFloodWait) as info:
        run(send_code(1, "h", "+995555", client=c))
    assert info.value.seconds == 42
    assert str(info.value) == "Telegram просит подождать 42 с"
    assert isinstance(info.value, LoginError)


def test_non_rpc_errors_pass_through_and_disconnect():
    c = LoginClient(raises=ConnectionError("net"))
    with pytest.raises(ConnectionError):
        run(send_code(1, "h", "+995555", client=c))
    assert not c.connected


def test_describe_me():
    assert describe_me(NS(first_name="Ann", last_name="Lee", username="ann")) == "Ann Lee (@ann)"
    assert describe_me(NS(first_name="Ann", last_name=None, username=None)) == "Ann"
    assert describe_me(NS(first_name=None, last_name=None, username="x")) == "без имени (@x)"


class MeClient(FakeClient):
    async def get_me(self):
        self.calls.append(("get_me",))
        return NS(first_name="Ann", last_name=None, username="ann")


def test_whoami_goes_through_request_with_pause():
    client = MeClient([])
    col, sleeps = make(client, pause=2.0)
    assert run(col.whoami()) == "Ann (@ann)"
    assert run(col.whoami()) == "Ann (@ann)"
    assert sleeps == [2.0]  # pause only before the second request


def _write_file_session(path, key):
    s = SQLiteSession(str(path))
    s.set_dc(2, "149.154.167.51", 443)
    s.auth_key = AuthKey(data=key)
    s.save()
    s.close()


def test_session_from_file_converts_to_string_session(tmp_path):
    key = bytes(range(256))
    _write_file_session(tmp_path / "x.session", key)
    for given in (str(tmp_path / "x.session"), str(tmp_path / "x")):
        text = session_from_file(given, 1, "h")
        restored = StringSession(text)
        assert restored.auth_key.key == key
        assert (restored.dc_id, restored.server_address, restored.port) == (
            2,
            "149.154.167.51",
            443,
        )


def test_session_from_file_missing_file_is_not_created(tmp_path):
    with pytest.raises(FileNotFoundError):
        session_from_file(str(tmp_path / "none.session"), 1, "h")
    assert list(tmp_path.iterdir()) == []


def test_session_from_file_without_auth_key(tmp_path):
    s = SQLiteSession(str(tmp_path / "empty.session"))
    s.close()
    with pytest.raises(TelegramNotAuthorized):
        session_from_file(str(tmp_path / "empty.session"), 1, "h")


SECRET = NS(id=555, username=None, title="Secret", broadcast=True, access_hash=999)
PRIVATE = ChannelRef(None, 555, 999)


class PrivateClient(FakeClient):
    """A joined private channel: no get_entity, the channel object comes with the full info."""

    def __init__(self, messages, chat=SECRET, error=None):
        super().__init__(messages)
        self.chat = chat
        self.error = error  # raised by every channel read
        self.entities = []

    async def get_entity(self, name):
        if self.error:
            raise self.error
        return await super().get_entity(name)

    async def __call__(self, request):
        if self.error:
            raise self.error
        self.entities.append(request.channel)
        self.calls.append(("full", None))
        return NS(full_chat=NS(about="Hidden"), chats=[NS(id=1), self.chat])

    async def get_messages(self, entity, **kw):
        if self.error:
            raise self.error
        self.entities.append(entity)
        return await super().get_messages(entity, **kw)


def test_get_channel_info_private_ref_without_get_entity():
    client = PrivateClient([msg(i) for i in range(1, 4)])
    col, _ = make(client)
    info = asyncio.run(col.get_channel_info(PRIVATE))
    assert info == {
        "tg_id": 555,
        "access_hash": 999,
        "username": None,
        "title": "Secret",
        "description": "Hidden",
        "total_messages": 3,
    }
    assert not [c for c in client.calls if c[0] == "get_entity"]
    assert client.entities == [InputPeerChannel(555, 999)] * 2


def test_get_channel_info_public_has_access_hash():
    client = FakeClient(
        [], entity=NS(id=7, username="Chan", title="T", broadcast=True, access_hash=5)
    )
    col, _ = make(client)
    info = asyncio.run(col.get_channel_info(ChannelRef("@Chan", 7, None)))
    assert (info["tg_id"], info["access_hash"], info["username"]) == (7, 5, "Chan")
    assert ("get_entity", "Chan") in client.calls


def test_get_channel_info_private_ref_not_a_channel():
    group = NS(id=555, username=None, title="Group", broadcast=False, access_hash=999)
    col, _ = make(PrivateClient([], chat=group))
    with pytest.raises(NotAChannel):
        asyncio.run(col.get_channel_info(PRIVATE))


def test_private_ref_reads_use_input_peer_and_one_cache_entry():
    client = PrivateClient([msg(i) for i in range(1, 6)])
    col, _ = make(client, pause=0)
    assert [m["tg_msg_id"] for m in asyncio.run(collect(col.iter_history(PRIVATE, 0, 10)))] == [
        5,
        4,
        3,
        2,
        1,
    ]
    assert [m["tg_msg_id"] for m in asyncio.run(collect(col.iter_new(PRIVATE, min_id=3)))] == [4, 5]
    assert sorted(asyncio.run(col.fetch_by_ids(PRIVATE, [1, 2]))) == [1, 2]
    assert asyncio.run(col.count_since(PRIVATE, datetime(2020, 1, 1, tzinfo=UTC))) == 5
    assert len(asyncio.run(col.fetch_sample(PRIVATE, limit=2))) == 2
    assert not [c for c in client.calls if c[0] == "get_entity"]
    assert set(map(type, client.entities)) == {InputPeerChannel}
    assert len({id(e) for e in client.entities}) == 1  # cached by tg_id
    assert list(col._entities) == [555]


def test_ref_with_username_shares_cache_with_string():
    client = FakeClient([msg(1)])
    col, _ = make(client, pause=0)
    asyncio.run(collect(col.iter_history("@chan", 0, 10)))
    asyncio.run(collect(col.iter_new(ChannelRef("chan", None, None))))
    assert [c for c in client.calls if c[0] == "get_entity"] == [("get_entity", "chan")]


def test_private_ref_without_access_hash_is_rejected():
    col, _ = make(FakeClient([]))
    with pytest.raises(TypeError):
        asyncio.run(col.get_channel_info(ChannelRef(None, 555, None)))


@pytest.mark.parametrize("ref", [PRIVATE, "chan"])
@pytest.mark.parametrize(
    "read",
    [
        lambda col, ref: col.get_channel_info(ref),
        lambda col, ref: collect(col.iter_history(ref)),
        lambda col, ref: collect(col.iter_new(ref)),
        lambda col, ref: col.fetch_by_ids(ref, [1]),
        lambda col, ref: col.count_since(ref, datetime(2020, 1, 1, tzinfo=UTC)),
        lambda col, ref: col.fetch_sample(ref),
    ],
)
def test_channel_private_error_is_channel_access_lost(read, ref):
    col, _ = make(PrivateClient([], error=ChannelPrivateError(request=None)))
    with pytest.raises(ChannelAccessLost) as caught:
        asyncio.run(read(col, ref))
    assert str(caught.value) == "Channel is private for this account"
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    assert not isinstance(caught.value, ValueError)  # not a ChannelNotFound: no rejection


# The four write calls of the subscription.

INVITE = "SecretInviteHash42"
CHANNEL = NS(id=777, username="chan", title="Title", broadcast=True, access_hash=42)


class WriteClient(FakeClient):
    """Answers write requests: `answers` maps a request class name to a result or an error."""

    def __init__(self, answers=None, entity=CHANNEL, flood=None, entity_error=None):
        super().__init__([], entity=entity)
        self.answers = dict(answers or {})
        self.write_flood = list(flood or [])  # FloodWait seconds for the next write requests
        self.entity_error = entity_error
        self.requests = []

    async def get_entity(self, name):
        if self.entity_error:
            raise self.entity_error
        return await super().get_entity(name)

    async def __call__(self, request):
        self.requests.append(request)
        if self.write_flood:
            raise FloodWaitError(request=None, capture=self.write_flood.pop(0))
        answer = self.answers[type(request).__name__]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _names(client):
    return [type(r).__name__ for r in client.requests]


def _failed(coro):
    with pytest.raises(SubscriptionFailed) as caught:
        asyncio.run(coro)
    exc = caught.value
    assert INVITE not in str(exc) and INVITE not in exc.text
    assert exc.__cause__ is None and exc.__suppress_context__
    return exc


def test_join_public_joins_through_request_with_pause():
    updates = NS(chats=[NS(id=1, title="Other"), CHANNEL])
    client = WriteClient({"JoinChannelRequest": updates})
    col, sleeps = make(client, pause=lambda: 2.5)
    info = asyncio.run(col.join_public("@Chan"))
    assert info == {
        "tg_id": 777,
        "access_hash": 42,
        "title": "Title",
        "broadcast": True,
        "member": True,
    }
    assert ("get_entity", "Chan") in client.calls
    assert _names(client) == ["JoinChannelRequest"]
    assert client.requests[0].channel is CHANNEL
    assert sleeps == [2.5]  # get_entity, then the join after a pause


def test_join_public_join_request_sent_is_not_an_error():
    client = WriteClient({"JoinChannelRequest": InviteRequestSentError(request=None)})
    col, _ = make(client)
    info = asyncio.run(col.join_public("chan"))
    assert (info["tg_id"], info["access_hash"], info["member"]) == (777, 42, False)


@pytest.mark.parametrize(
    "exc, code, cls_name",
    [
        (ChannelsTooMuchError(request=None), "too_many", None),
        (ChannelPrivateError(request=None), "private", None),
        (ChannelInvalidError(request=None), "other", "ChannelInvalidError"),
    ],
)
def test_join_public_errors_are_subscription_failed(exc, code, cls_name):
    col, _ = make(WriteClient({"JoinChannelRequest": exc}))
    failed = _failed(col.join_public("chan"))
    assert (failed.code, failed.cls_name) == (code, cls_name)


@pytest.mark.parametrize(
    "exc, code",
    [
        (UsernameNotOccupiedError(request=None), "other"),
        (ValueError("No user has chan as username"), "other"),
        (ChannelPrivateError(request=None), "private"),
    ],
)
def test_join_public_failed_lookup_is_subscription_failed(exc, code):
    client = WriteClient(entity_error=exc)
    col, _ = make(client)
    assert _failed(col.join_public("chan")).code == code
    assert client.requests == []


def test_join_public_network_error_passes_through():
    col, _ = make(WriteClient({"JoinChannelRequest": ConnectionError("net down")}))
    with pytest.raises(ConnectionError):
        asyncio.run(col.join_public("chan"))


def test_check_invite_already_member():
    client = WriteClient({"CheckChatInviteRequest": ChatInviteAlready(chat=CHANNEL)})
    col, _ = make(client)
    info = asyncio.run(col.check_invite(INVITE))
    assert info == {
        "tg_id": 777,
        "access_hash": 42,
        "title": "Title",
        "broadcast": True,
        "member": True,
    }
    assert _names(client) == ["CheckChatInviteRequest"]
    assert client.requests[0].hash == INVITE


@pytest.mark.parametrize("broadcast", [True, False])
def test_check_invite_not_member_knows_title_and_kind(broadcast):
    invite = ChatInvite(
        title="Secret", photo=None, participants_count=10, color=0, broadcast=broadcast
    )
    col, _ = make(WriteClient({"CheckChatInviteRequest": invite}))
    assert asyncio.run(col.check_invite(INVITE)) == {
        "tg_id": None,
        "access_hash": None,
        "title": "Secret",
        "broadcast": broadcast,
        "member": False,
    }


def test_check_invite_peek_is_not_member():
    peek = ChatInvitePeek(chat=CHANNEL, expires=None)
    col, _ = make(WriteClient({"CheckChatInviteRequest": peek}))
    info = asyncio.run(col.check_invite(INVITE))
    assert (info["tg_id"], info["member"]) == (777, False)


@pytest.mark.parametrize(
    "exc, code, cls_name",
    [
        (InviteHashExpiredError(request=None), "invite", None),
        (InviteHashInvalidError(request=None), "invite", None),
        (InviteHashEmptyError(request=None), "invite", None),
        (ChannelPrivateError(request=None), "private", None),
        (ChannelInvalidError(request=None), "other", "ChannelInvalidError"),
    ],
)
def test_check_invite_errors_are_subscription_failed(exc, code, cls_name):
    col, _ = make(WriteClient({"CheckChatInviteRequest": exc}))
    failed = _failed(col.check_invite(INVITE))
    assert (failed.code, failed.cls_name) == (code, cls_name)


def test_join_invite_joins():
    client = WriteClient({"ImportChatInviteRequest": NS(chats=[CHANNEL])})
    col, _ = make(client)
    info = asyncio.run(col.join_invite(INVITE))
    assert (info["tg_id"], info["access_hash"], info["broadcast"], info["member"]) == (
        777,
        42,
        True,
        True,
    )
    assert _names(client) == ["ImportChatInviteRequest"]
    assert client.requests[0].hash == INVITE


def test_join_invite_request_sent_is_pending():
    client = WriteClient({"ImportChatInviteRequest": InviteRequestSentError(request=None)})
    col, _ = make(client)
    assert asyncio.run(col.join_invite(INVITE)) == {
        "tg_id": None,
        "access_hash": None,
        "title": None,
        "broadcast": None,
        "member": False,
    }


def test_join_invite_already_member_checks_the_invite():
    client = WriteClient(
        {
            "ImportChatInviteRequest": UserAlreadyParticipantError(request=None),
            "CheckChatInviteRequest": ChatInviteAlready(chat=CHANNEL),
        }
    )
    col, sleeps = make(client, pause=1.5)
    info = asyncio.run(col.join_invite(INVITE))
    assert (info["tg_id"], info["member"]) == (777, True)
    assert _names(client) == ["ImportChatInviteRequest", "CheckChatInviteRequest"]
    assert sleeps == [1.5]


@pytest.mark.parametrize(
    "exc, code, cls_name",
    [
        (InviteHashExpiredError(request=None), "invite", None),
        (InviteHashInvalidError(request=None), "invite", None),
        (InviteHashEmptyError(request=None), "invite", None),
        (ChannelsTooMuchError(request=None), "too_many", None),
        (ChannelPrivateError(request=None), "private", None),
        (ChannelInvalidError(request=None), "other", "ChannelInvalidError"),
    ],
)
def test_join_invite_errors_are_subscription_failed(exc, code, cls_name):
    col, _ = make(WriteClient({"ImportChatInviteRequest": exc}))
    failed = _failed(col.join_invite(INVITE))
    assert (failed.code, failed.cls_name) == (code, cls_name)


def test_leave_public_channel():
    client = WriteClient({"LeaveChannelRequest": NS(chats=[])})
    col, _ = make(client)
    info = asyncio.run(col.leave(ChannelRef("chan", 777, 42)))
    assert info == {
        "tg_id": 777,
        "access_hash": 42,
        "title": "Title",
        "broadcast": True,
        "member": False,
    }
    assert _names(client) == ["LeaveChannelRequest"]
    assert client.requests[0].channel is CHANNEL


def test_leave_private_channel_by_input_peer_without_lookup():
    client = WriteClient({"LeaveChannelRequest": NS(chats=[])})
    col, sleeps = make(client, pause=2.0)
    info = asyncio.run(col.leave(PRIVATE))
    assert (info["tg_id"], info["access_hash"], info["member"]) == (555, 999, False)
    assert client.requests[0].channel == InputPeerChannel(555, 999)
    assert not [c for c in client.calls if c[0] == "get_entity"]
    assert sleeps == []  # the only request: no pause before the first


@pytest.mark.parametrize(
    "exc", [UserNotParticipantError(request=None), ChannelPrivateError(request=None)]
)
def test_leave_without_membership_is_success(exc):
    col, _ = make(WriteClient({"LeaveChannelRequest": exc}))
    assert asyncio.run(col.leave(PRIVATE))["member"] is False


def test_leave_channel_private_on_lookup_is_success_without_write():
    client = WriteClient(entity_error=ChannelPrivateError(request=None))
    col, _ = make(client)
    assert asyncio.run(col.leave("chan"))["member"] is False
    assert client.requests == []


def test_leave_other_error_is_subscription_failed():
    col, _ = make(WriteClient({"LeaveChannelRequest": ChannelInvalidError(request=None)}))
    failed = _failed(col.leave(PRIVATE))
    assert (failed.code, failed.cls_name) == ("other", "ChannelInvalidError")


WRITES = [
    lambda col: col.join_public("chan"),
    lambda col: col.check_invite(INVITE),
    lambda col: col.join_invite(INVITE),
    lambda col: col.leave(PRIVATE),
]
ANSWERS = {
    "JoinChannelRequest": NS(chats=[CHANNEL]),
    "CheckChatInviteRequest": ChatInviteAlready(chat=CHANNEL),
    "ImportChatInviteRequest": NS(chats=[CHANNEL]),
    "LeaveChannelRequest": NS(chats=[]),
}


@pytest.mark.parametrize("write", WRITES)
def test_write_long_flood_wait_raises_without_sleeping(write):
    client = WriteClient(ANSWERS, flood=[3600])
    col, sleeps = make(client, pause=0)
    with pytest.raises(FloodWaitTooLong) as info:
        asyncio.run(write(col))
    assert info.value.seconds == 3600
    assert sleeps == []
    assert len(client.requests) == 1  # no retry


@pytest.mark.parametrize("write", WRITES)
def test_write_short_flood_wait_is_waited_out(write):
    client = WriteClient(ANSWERS, flood=[10])
    col, sleeps = make(client, pause=0)
    asyncio.run(write(col))
    assert sleeps == [15]
    assert len(client.requests) == 2


@pytest.mark.parametrize("write", WRITES)
def test_write_flood_wait_after_retries_is_not_subscription_failed(write):
    client = WriteClient(ANSWERS, flood=[1] * 10)
    col, _ = make(client, pause=0)
    with pytest.raises(FloodWaitError):
        asyncio.run(write(col))


def test_writes_share_the_pause_with_reads():
    client = WriteClient(ANSWERS)
    col, sleeps = make(client, pause=lambda: 3.0)
    asyncio.run(col.check_invite(INVITE))
    asyncio.run(col.join_invite(INVITE))
    asyncio.run(col.leave(PRIVATE))
    assert sleeps == [3.0, 3.0]
