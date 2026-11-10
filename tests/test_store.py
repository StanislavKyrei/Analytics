from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.collector.store import post_url, save_posts
from core.db.models import Channel, Post


def _channel(db: Session, username: str | None = "news") -> Channel:
    ch = Channel(tg_id=1001, username=username)
    db.add(ch)
    db.flush()
    return ch


def _msg(msg_id: int, text: str | None = "hello", **kw) -> dict:
    return {
        "tg_msg_id": msg_id,
        "date": datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        "edit_date": None,
        "text": text,
        "views": 10,
        "forwards": 1,
        "fwd_from_chat_id": None,
        "fwd_from_msg_id": None,
    } | kw


def _count(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(Post))


def _get(db: Session, ch: Channel, msg_id: int) -> Post:
    db.expire_all()
    return db.scalars(select(Post).where(Post.channel_id == ch.id, Post.tg_msg_id == msg_id)).one()


def test_post_url():
    assert post_url("news", 5) == "https://t.me/news/5"
    assert post_url(None, 5) is None
    assert post_url("", 5) is None


def test_insert_and_url(db: Session):
    ch = _channel(db)
    assert save_posts(db, ch, [_msg(1), _msg(2)], is_backfill=True) == 2
    post = _get(db, ch, 1)
    assert post.url == "https://t.me/news/1"
    assert post.status == "new"
    assert post.is_backfill is True


def test_repeat_creates_no_rows(db: Session):
    ch = _channel(db)
    msgs = [_msg(1), _msg(2), _msg(3, text=None)]
    assert save_posts(db, ch, msgs, is_backfill=False) == 3
    assert save_posts(db, ch, msgs, is_backfill=False) == 0
    assert _count(db) == 3


def test_empty_batch(db: Session):
    ch = _channel(db)
    assert save_posts(db, ch, [], is_backfill=False) == 0


def test_no_text_is_skipped(db: Session):
    ch = _channel(db)
    save_posts(db, ch, [_msg(1, text=None), _msg(2, text="   \n"), _msg(3)], is_backfill=False)
    assert _get(db, ch, 1).status == "skipped"
    assert _get(db, ch, 2).status == "skipped"
    assert _get(db, ch, 3).status == "new"


def test_no_username_gives_null_url(db: Session):
    ch = _channel(db, username=None)
    save_posts(db, ch, [_msg(1)], is_backfill=False)
    assert _get(db, ch, 1).url is None


def test_update_changes_fields_only(db: Session):
    ch = _channel(db)
    save_posts(db, ch, [_msg(1)], is_backfill=True)
    created = _get(db, ch, 1).created_at
    edited = datetime(2026, 1, 2, tzinfo=UTC)
    changed = _msg(1, text="edited", views=99, forwards=7, edit_date=edited)
    assert save_posts(db, ch, [changed], is_backfill=False) == 0
    post = _get(db, ch, 1)
    assert (post.text, post.views, post.forwards, post.edit_date) == ("edited", 99, 7, edited)
    assert post.is_backfill is True
    assert post.created_at == created


def test_done_status_is_kept(db: Session):
    ch = _channel(db)
    save_posts(db, ch, [_msg(1)], is_backfill=False)
    _get(db, ch, 1).status = "done"
    db.flush()
    save_posts(db, ch, [_msg(1, text="edited")], is_backfill=False)
    post = _get(db, ch, 1)
    assert post.status == "done"
    assert post.text == "edited"


def test_skipped_post_with_new_text_becomes_new(db: Session):
    ch = _channel(db)
    save_posts(db, ch, [_msg(1, text=None)], is_backfill=False)
    save_posts(db, ch, [_msg(1, text="now with text")], is_backfill=False)
    assert _get(db, ch, 1).status == "new"


def test_duplicates_in_one_batch(db: Session):
    ch = _channel(db)
    assert save_posts(db, ch, [_msg(1, views=1), _msg(1, views=2)], is_backfill=False) == 1
    assert _count(db) == 1
    assert _get(db, ch, 1).views == 2


def test_same_msg_id_in_other_channel(db: Session):
    ch1 = _channel(db)
    ch2 = Channel(tg_id=1002, username="other")
    db.add(ch2)
    db.flush()
    save_posts(db, ch1, [_msg(1)], is_backfill=False)
    assert save_posts(db, ch2, [_msg(1)], is_backfill=False) == 1
    assert _count(db) == 2
