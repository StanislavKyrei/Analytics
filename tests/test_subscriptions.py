import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from core import secrets_box
from core.collector.channels import queue_channel
from core.collector.subscriptions import (
    SUB_ERR_INVITE,
    SUB_ERR_NO_INVITE,
    SUB_ERR_PRIVATE,
    SUB_ERR_TOO_MANY,
    ChannelRef,
    SubscriptionFailed,
    due_subscription_ids,
    mark_join,
    mark_leave,
    parse_channel_ref,
    queue_invite_channel,
    read_invite,
    retry_subscription,
    save_invite,
    subscription_limits,
    subscription_step,
    wants_subscription,
)
from core.collector.telegram import FloodWaitTooLong
from core.config import Settings
from core.db.models import Channel, ChannelInvite, TgAccount
from core.db.settings import set_setting
from core.secrets_box import encrypt

HASH = "AbCdEf_12-xyZ"
NOW = datetime(2025, 6, 1, 12, 0, tzinfo=UTC)


def public_channel(db: Session, status: str = "active", name: str = "chan", **kw) -> Channel:
    ch = queue_channel(db, name, 1).channel
    ch.status = status
    for key, value in kw.items():
        setattr(ch, key, value)
    db.flush()
    return ch


def private_channel(db: Session, status: str = "new", **kw) -> Channel:
    ch = queue_invite_channel(db, HASH, 1)
    ch.status = status
    for key, value in kw.items():
        setattr(ch, key, value)
    db.flush()
    return ch


# --- parse_channel_ref -------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "@Chan_Name",
        "chan_name",
        " t.me/chan_name ",
        "https://t.me/chan_name",
        "http://www.t.me/chan_name/",
        "https://telegram.me/chan_name",
        "https://t.me/chan_name/123?single",
        "HTTPS://T.ME/Chan_Name",
    ],
)
def test_parse_username_forms(text):
    assert parse_channel_ref(text) == ("username", "chan_name")


@pytest.mark.parametrize(
    "text",
    [
        f"t.me/+{HASH}",
        f"https://t.me/+{HASH}",
        f"https://t.me/+{HASH}/",
        f"t.me/joinchat/{HASH}",
        f"https://t.me/joinchat/{HASH}?x=1",
        f"https://telegram.me/joinchat/{HASH}",
    ],
)
def test_parse_invite_forms(text):
    assert parse_channel_ref(text) == ("invite", HASH)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "@",
        "@abc",  # too short
        "1chan",
        "чат_канал",
        "https://t.me/",
        "https://t.me/+",
        "https://t.me/+79991234567",  # phone link
        "https://t.me/joinchat",
        "https://t.me/joinchat/",
        "https://t.me/joinchat/abc",  # hash too short
        "https://t.me/+bad hash value",
        "https://t.me/c/12345/67",
        "https://example.com/chan_name",
        "+AbCdEf_12-xyZ",  # invite without a link
    ],
)
def test_parse_bad_refs(text):
    with pytest.raises(ValueError, match="Не удалось разобрать канал") as info:
        parse_channel_ref(text)
    if len(text.strip()) > 8:  # the input is never echoed
        assert text.strip() not in str(info.value)


# --- SubscriptionFailed, ChannelRef --------------------------------------------------------


def test_subscription_failed_texts():
    assert SubscriptionFailed("invite").text == SUB_ERR_INVITE
    assert SubscriptionFailed("too_many").text == SUB_ERR_TOO_MANY
    assert str(SubscriptionFailed("private")) == SUB_ERR_PRIVATE
    other = SubscriptionFailed("other", "FloodError")
    assert (other.code, other.cls_name) == ("other", "FloodError")
    assert other.text == "Не удалось подписаться: FloodError"
    with pytest.raises(ValueError):
        SubscriptionFailed("nope")


def test_channel_ref():
    ref = ChannelRef(None, 100, 555)
    assert (ref.username, ref.tg_id, ref.access_hash) == (None, 100, 555)


# --- invites -----------------------------------------------------------------------------


def test_queue_invite_channel(db: Session):
    ch = queue_invite_channel(db, HASH, 3, role="news", purpose="why", analyze_only=True)
    assert ch.id is not None
    assert (ch.status, ch.username, ch.subscription) == ("new", None, "want_join")
    assert (ch.backfill_months, ch.role_main, ch.purpose, ch.analyze_only) == (
        3,
        "news",
        "why",
        True,
    )
    stored = db.scalar(select(ChannelInvite.invite_enc).where(ChannelInvite.channel_id == ch.id))
    assert stored is not None and stored != HASH and HASH not in stored
    assert read_invite(db, ch) == HASH


@pytest.mark.parametrize("invite, months", [("short", 1), ("79991234567", 1), (HASH, 0)])
def test_queue_invite_channel_bad_input(db: Session, invite, months):
    before = db.scalar(select(Channel.id).order_by(Channel.id.desc()).limit(1))
    with pytest.raises(ValueError):
        queue_invite_channel(db, invite, months)
    assert db.scalar(select(Channel.id).order_by(Channel.id.desc()).limit(1)) == before


def test_save_invite_replaces(db: Session):
    ch = private_channel(db)
    save_invite(db, ch, "NewHash_9876543")
    rows = db.scalars(select(ChannelInvite).where(ChannelInvite.channel_id == ch.id)).all()
    assert len(rows) == 1
    assert read_invite(db, ch) == "NewHash_9876543"


def test_read_invite_missing_or_unreadable(db: Session, monkeypatch):
    assert read_invite(db, public_channel(db)) is None
    ch = private_channel(db)
    other = Settings(
        database_url="postgresql+psycopg://u:p@h:5432/d", postgres_password=None, secrets_key="x"
    )
    monkeypatch.setattr(secrets_box, "get_settings", lambda: other)
    assert read_invite(db, ch) is None


def test_read_invite_damaged(db: Session):
    ch = private_channel(db)
    row = db.scalar(select(ChannelInvite).where(ChannelInvite.channel_id == ch.id))
    row.invite_enc = "garbage"
    db.flush()
    assert read_invite(db, ch) is None


# --- wants_subscription ------------------------------------------------------------------


@pytest.mark.parametrize(
    "status, public, private",
    [
        ("new", False, True),
        ("review", False, True),
        ("backfill", True, True),
        ("active", True, True),
        ("paused", True, True),
        ("archived", False, False),
        ("rejected", False, False),
    ],
)
def test_wants_subscription(status, public, private):
    assert wants_subscription(Channel(username="chan", status=status)) is public
    assert wants_subscription(Channel(username=None, status=status)) is private


# --- mark_join / mark_leave --------------------------------------------------------------


@pytest.mark.parametrize(
    "before, after",
    [
        ("none", "want_join"),
        ("error", "want_join"),
        ("want_leave", "want_join"),
        ("want_join", "want_join"),
        ("joined", "joined"),
        ("pending", "pending"),
    ],
)
def test_mark_join(db: Session, before, after):
    ch = public_channel(db, subscription=before, subscription_error="x")
    mark_join(ch)
    assert ch.subscription == after
    if after != before:
        assert ch.subscription_error is None


@pytest.mark.parametrize(
    "before, after",
    [
        ("joined", "want_leave"),
        ("pending", "want_leave"),
        ("want_join", "none"),
        ("error", "none"),
        ("none", "none"),
        ("want_leave", "want_leave"),
    ],
)
def test_mark_leave(db: Session, before, after):
    ch = public_channel(db, subscription=before, tg_id=100)
    if before == "error":
        ch.subscription_error = SUB_ERR_PRIVATE
    mark_leave(db, ch)
    assert ch.subscription == after
    if after == "none":
        assert ch.subscription_error is None


def account(db: Session) -> TgAccount:
    acc = TgAccount(title="test", api_id=1, api_hash_enc=encrypt("hash"))
    db.add(acc)
    db.flush()
    return acc


@pytest.mark.parametrize("other_state, after", [("joined", "none"), ("none", "want_leave")])
def test_mark_leave_other_row_with_same_tg_id(db: Session, other_state, after):
    acc = account(db)
    ch = public_channel(db, subscription="joined", tg_id=100, subscribed_account_id=acc.id)
    dup = private_channel(db, status="rejected", tg_id=100, subscription=other_state)
    mark_leave(db, ch)
    assert ch.subscription == after
    if after == "none":
        assert ch.subscribed_account_id is None
    assert dup.subscription == other_state


# --- retry_subscription ------------------------------------------------------------------


def test_retry_public(db: Session):
    ch = public_channel(db, subscription="error", subscription_error=SUB_ERR_TOO_MANY)
    retry_subscription(db, ch)
    assert (ch.subscription, ch.subscription_error) == ("want_join", None)


def test_retry_private_with_new_invite(db: Session):
    ch = private_channel(db, subscription="error", subscription_error=SUB_ERR_INVITE)
    retry_subscription(db, ch, "https://t.me/joinchat/Fresh_Hash_123")
    assert (ch.subscription, ch.subscription_error) == ("want_join", None)
    assert read_invite(db, ch) == "Fresh_Hash_123"


def test_retry_private_blank_invite_keeps_old(db: Session):
    ch = private_channel(db, subscription="error")
    retry_subscription(db, ch, "  ")
    assert ch.subscription == "want_join"
    assert read_invite(db, ch) == HASH


def test_retry_archived_goes_to_leave(db: Session):
    ch = public_channel(db, status="archived", subscription="error")
    retry_subscription(db, ch)
    assert ch.subscription == "want_leave"


@pytest.mark.parametrize("state", ["none", "want_join", "joined", "pending", "want_leave"])
def test_retry_only_from_error(db: Session, state):
    ch = public_channel(db, subscription=state)
    with pytest.raises(ValueError, match="только подписку с ошибкой"):
        retry_subscription(db, ch)
    assert ch.subscription == state


def test_retry_invite_for_public_rejected(db: Session):
    ch = public_channel(db, subscription="error", subscription_error=SUB_ERR_TOO_MANY)
    with pytest.raises(ValueError, match="только закрытому"):
        retry_subscription(db, ch, f"t.me/+{HASH}")
    assert (ch.subscription, ch.subscription_error) == ("error", SUB_ERR_TOO_MANY)
    assert read_invite(db, ch) is None


@pytest.mark.parametrize(
    "text, match", [("@other_chan", "Нужна инвайт-ссылка"), ("t.me/+", "разобрать")]
)
def test_retry_private_bad_link(db: Session, text, match):
    ch = private_channel(db, subscription="error", subscription_error=SUB_ERR_INVITE)
    with pytest.raises(ValueError, match=match):
        retry_subscription(db, ch, text)
    assert ch.subscription == "error"
    assert read_invite(db, ch) == HASH


# --- subscription_step -------------------------------------------------------------------


def member(tg_id=900, access_hash=55, broadcast=True, joined=True) -> dict:
    return {
        "tg_id": tg_id,
        "access_hash": access_hash,
        "title": "T",
        "broadcast": broadcast,
        "member": joined,
    }


INVITE_ONLY = member(tg_id=None, access_hash=None, joined=False)  # plain ChatInvite
REQUEST_SENT = {**INVITE_ONLY, "title": None, "broadcast": None}


class FakeCollector:
    """The four write calls; a result per method (an exception is raised), calls recorded."""

    def __init__(self, **results) -> None:
        self.results = results
        self.calls: list[tuple[str, object]] = []

    async def _call(self, name: str, arg: object) -> dict:
        self.calls.append((name, arg))
        result = self.results[name]
        if isinstance(result, BaseException):
            raise result
        return result

    async def join_public(self, username):
        return await self._call("join_public", username)

    async def check_invite(self, invite_hash):
        return await self._call("check_invite", invite_hash)

    async def join_invite(self, invite_hash):
        return await self._call("join_invite", invite_hash)

    async def leave(self, ref):
        return await self._call("leave", ref)


def step(db: Session, collector: FakeCollector, ch: Channel, account_id: int) -> str:
    return asyncio.run(subscription_step(db, collector, ch, account_id, NOW))


def test_step_public_joins(db: Session):
    acc = account(db)
    ch = public_channel(db, subscription="want_join", tg_id=900)
    collector = FakeCollector(join_public=member())
    assert step(db, collector, ch, acc.id) == "joined"
    assert collector.calls == [("join_public", "chan")]
    assert (ch.subscribed_account_id, ch.access_hash, ch.tg_id) == (acc.id, 55, 900)
    assert (ch.subscription_at, ch.subscription_error) == (NOW, None)


def test_step_public_join_request_is_pending(db: Session):
    acc = account(db)
    ch = public_channel(db, subscription="want_join", tg_id=900)
    collector = FakeCollector(join_public=member(joined=False))
    assert step(db, collector, ch, acc.id) == "pending"
    assert (ch.subscribed_account_id, ch.subscription_at) == (acc.id, NOW)


def test_step_private_checks_then_joins(db: Session):
    acc = account(db)
    ch = private_channel(db)
    collector = FakeCollector(check_invite=INVITE_ONLY, join_invite=member(tg_id=901))
    assert step(db, collector, ch, acc.id) == "joined"
    assert collector.calls == [("check_invite", HASH), ("join_invite", HASH)]
    assert (ch.tg_id, ch.access_hash, ch.subscribed_account_id) == (901, 55, acc.id)
    assert (ch.status, ch.username, ch.subscription_at) == ("new", None, NOW)


def test_step_private_already_member(db: Session):
    acc = account(db)
    ch = private_channel(db)
    collector = FakeCollector(check_invite=member(tg_id=901))
    assert step(db, collector, ch, acc.id) == "joined"
    assert collector.calls == [("check_invite", HASH)]
    assert (ch.tg_id, ch.access_hash) == (901, 55)


def test_step_private_join_request_is_pending(db: Session):
    acc = account(db)
    ch = private_channel(db)
    collector = FakeCollector(check_invite=INVITE_ONLY, join_invite=REQUEST_SENT)
    assert step(db, collector, ch, acc.id) == "pending"
    assert (ch.tg_id, ch.subscribed_account_id, ch.subscription_at) == (None, acc.id, NOW)


def test_step_private_without_readable_invite(db: Session):
    acc = account(db)
    ch = private_channel(db)
    db.execute(delete(ChannelInvite).where(ChannelInvite.channel_id == ch.id))
    collector = FakeCollector()
    assert step(db, collector, ch, acc.id) == "error"
    assert ch.subscription_error == SUB_ERR_NO_INVITE
    assert collector.calls == [] and ch.subscription_at is None


def test_step_group_invite_is_rejected_without_joining(db: Session):
    acc = account(db)
    ch = private_channel(db)
    collector = FakeCollector(check_invite={**INVITE_ONLY, "broadcast": False})
    assert step(db, collector, ch, acc.id) == "none"
    assert collector.calls == [("check_invite", HASH)]
    assert (ch.status, ch.error) == ("rejected", "Это не канал (чат или группа)")
    assert (ch.subscribed_account_id, ch.subscription_at) == (None, NOW)


@pytest.mark.parametrize("other_state, after", [("joined", "none"), ("none", "want_leave")])
def test_step_private_duplicate_is_rejected(db: Session, other_state, after):
    acc = account(db)
    other = public_channel(db, tg_id=901, subscription=other_state)
    ch = private_channel(db)
    collector = FakeCollector(check_invite=INVITE_ONLY, join_invite=member(tg_id=901))
    assert step(db, collector, ch, acc.id) == after
    assert (ch.status, ch.error, ch.tg_id) == ("rejected", "Уже добавлен как @chan", 901)
    assert other.status == "active" and other.subscription == other_state


@pytest.mark.parametrize("result, after", [(member(tg_id=901), "joined"), (INVITE_ONLY, "pending")])
def test_step_private_pending_is_rechecked(db: Session, result, after):
    acc = account(db)
    ch = private_channel(db, subscription="pending", subscribed_account_id=acc.id)
    collector = FakeCollector(check_invite=result)
    assert step(db, collector, ch, acc.id) == after
    assert collector.calls == [("check_invite", HASH)]  # never a second join request
    assert ch.subscription_at == NOW


def test_step_public_pending_is_rechecked_by_join(db: Session):
    acc = account(db)
    ch = public_channel(db, subscription="pending", tg_id=900, subscribed_account_id=acc.id)
    collector = FakeCollector(join_public=member())
    assert step(db, collector, ch, acc.id) == "joined"
    assert collector.calls == [("join_public", "chan")]


@pytest.mark.parametrize("public", [True, False])
def test_step_leaves(db: Session, public):
    acc = account(db)
    make = public_channel if public else private_channel
    ch = make(db, status="archived", subscription="want_leave", tg_id=900, access_hash=55)
    ch.subscribed_account_id = acc.id
    collector = FakeCollector(leave=member(joined=False))
    assert step(db, collector, ch, acc.id) == "none"
    assert collector.calls == [("leave", ChannelRef("chan" if public else None, 900, 55))]
    assert (ch.subscribed_account_id, ch.subscription_at) == (None, NOW)


def test_step_leave_of_another_account_makes_no_call(db: Session):
    acc, old = account(db), account(db)
    ch = public_channel(db, status="archived", subscription="want_leave", tg_id=900)
    ch.subscribed_account_id = old.id
    collector = FakeCollector()
    assert step(db, collector, ch, acc.id) == "none"
    assert collector.calls == [] and ch.subscription_at is None
    assert ch.subscribed_account_id is None


def test_step_leave_of_private_join_request_makes_no_call(db: Session):
    acc = account(db)
    ch = private_channel(db, status="archived", subscription="want_leave")
    ch.subscribed_account_id = acc.id
    collector = FakeCollector()
    assert step(db, collector, ch, acc.id) == "none"
    assert collector.calls == []


def test_step_leave_while_another_row_holds_it_makes_no_call(db: Session):
    acc = account(db)
    ch = public_channel(db, status="archived", subscription="want_leave", tg_id=900)
    ch.subscribed_account_id = acc.id
    private_channel(db, status="rejected", tg_id=900, subscription="joined")
    collector = FakeCollector()
    assert step(db, collector, ch, acc.id) == "none"
    assert collector.calls == []


@pytest.mark.parametrize(
    "public, state, failing",
    [
        (True, "want_join", "join_public"),
        (False, "want_join", "check_invite"),
        (False, "want_join", "join_invite"),
        (False, "pending", "check_invite"),
        (True, "want_leave", "leave"),
    ],
)
def test_step_failure_is_error(db: Session, public, state, failing):
    acc = account(db)
    make = public_channel if public else private_channel
    ch = make(db, subscription=state, tg_id=900, access_hash=55)
    ch.subscribed_account_id = acc.id
    results = {"check_invite": INVITE_ONLY, failing: SubscriptionFailed("invite")}
    collector = FakeCollector(**results)
    assert step(db, collector, ch, acc.id) == "error"
    assert (ch.subscription_error, ch.subscription_at) == (SUB_ERR_INVITE, NOW)
    assert HASH not in ch.subscription_error


@pytest.mark.parametrize("exc", [ConnectionError("down"), FloodWaitTooLong(600)])
@pytest.mark.parametrize("state", ["want_join", "want_leave"])
def test_step_other_exceptions_propagate_and_keep_state(db: Session, exc, state):
    acc = account(db)
    ch = public_channel(db, subscription=state, tg_id=900)
    ch.subscribed_account_id = acc.id
    collector = FakeCollector(join_public=exc, leave=exc)
    with pytest.raises(type(exc)):
        step(db, collector, ch, acc.id)
    assert (ch.subscription, ch.subscription_at, ch.subscribed_account_id) == (state, None, acc.id)


@pytest.mark.parametrize("state", ["none", "joined", "error"])
def test_step_settled_states_make_no_call(db: Session, state):
    acc = account(db)
    ch = public_channel(db, subscription=state)
    collector = FakeCollector()
    assert step(db, collector, ch, acc.id) == state
    assert collector.calls == []


# --- limits and the due list -------------------------------------------------------------


def test_subscription_limits(db: Session):
    assert subscription_limits(db) == (1, 20)
    set_setting(db, "subscribe_per_tick", 3)
    set_setting(db, "subscribe_per_hour", 0)
    assert subscription_limits(db) == (3, 0)


@pytest.mark.parametrize("junk", [-1, 1.5, "2", True, None, [1]])
def test_subscription_limits_junk_is_default(db: Session, junk):
    set_setting(db, "subscribe_per_tick", junk)
    set_setting(db, "subscribe_per_hour", junk)
    assert subscription_limits(db) == (1, 20)


def test_due_order(db: Session):
    set_setting(db, "subscribe_per_tick", 10)
    old = NOW - timedelta(hours=2)
    join = public_channel(db, name="join_me", subscription="want_join")
    pending = private_channel(db, subscription="pending", subscription_at=old)
    leave = public_channel(db, name="leave_me", status="archived", subscription="want_leave")
    public_channel(db, name="fresh_pending", subscription="pending", subscription_at=NOW)
    public_channel(db, name="settled", subscription="joined", subscription_at=old)
    public_channel(db, name="failed", subscription="error")
    assert due_subscription_ids(db, NOW) == [leave.id, join.id, pending.id]


def test_due_per_tick_limit(db: Session):
    first = public_channel(db, name="first_one", subscription="want_join")
    public_channel(db, name="second_one", subscription="want_join")
    assert due_subscription_ids(db, NOW) == [first.id]


def test_due_per_hour_limit(db: Session):
    set_setting(db, "subscribe_per_tick", 5)
    set_setting(db, "subscribe_per_hour", 3)
    recent = NOW - timedelta(minutes=30)
    public_channel(db, name="done_one", subscription="joined", subscription_at=recent)
    public_channel(
        db, name="old_one", subscription="joined", subscription_at=NOW - timedelta(hours=2)
    )
    first = public_channel(db, name="first_one", subscription="want_join")
    second = public_channel(db, name="second_one", subscription="want_join")
    public_channel(db, name="third_one", subscription="want_join")
    # 3 per hour, 1 used in the last hour
    assert due_subscription_ids(db, NOW) == [first.id, second.id]
    public_channel(db, name="done_two", subscription="error", subscription_at=recent)
    public_channel(db, name="done_three", subscription="none", subscription_at=recent)
    assert due_subscription_ids(db, NOW) == []
