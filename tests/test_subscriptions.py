import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from core import secrets_box
from core.collector.channels import queue_channel
from core.collector.subscriptions import (
    SUB_ERR_INVITE,
    SUB_ERR_PRIVATE,
    SUB_ERR_TOO_MANY,
    ChannelRef,
    SubscriptionFailed,
    mark_join,
    mark_leave,
    parse_channel_ref,
    queue_invite_channel,
    read_invite,
    retry_subscription,
    save_invite,
    wants_subscription,
)
from core.config import Settings
from core.db.models import Channel, ChannelInvite, TgAccount
from core.secrets_box import encrypt

HASH = "AbCdEf_12-xyZ"


def public_channel(db: Session, status: str = "active", **kw) -> Channel:
    ch = queue_channel(db, "chan", 1).channel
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
