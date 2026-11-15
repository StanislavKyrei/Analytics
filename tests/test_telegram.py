import asyncio
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest
from telethon.crypto import AuthKey
from telethon.errors import (
    ApiIdInvalidError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberBannedError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.sessions import SQLiteSession, StringSession
from telethon.tl.types import (
    MessageMediaDocument,
    MessageMediaGeo,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaWebPage,
)

from core.collector.telegram import (
    FLOOD_WAIT_INLINE_MAX,
    RECHECK_CHUNK,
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
