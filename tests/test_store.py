from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.collector.store import apply_text_change, post_url, save_posts, text_hash
from core.db.models import Channel, Post, PostVersion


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
    assert post_url("news", 5, tg_id=1001) == "https://t.me/news/5"  # public wins
    assert post_url(None, 5, tg_id=1001) == "https://t.me/c/1001/5"
    assert post_url("", 5, 1001) == "https://t.me/c/1001/5"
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


def test_private_channel_gets_t_me_c_url(db: Session):
    ch = _channel(db, username=None)
    save_posts(db, ch, [_msg(1)], is_backfill=False)
    assert _get(db, ch, 1).url == "https://t.me/c/1001/1"


def test_no_username_and_no_tg_id_gives_null_url(db: Session):
    ch = Channel(tg_id=None, username=None)
    db.add(ch)
    db.flush()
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


LONG = (
    "Центральный банк сохранил ключевую ставку на уровне 16 процентов годовых и не исключил паузу"
)


def _versions(db: Session, post: Post) -> list[PostVersion]:
    return list(db.scalars(select(PostVersion).where(PostVersion.post_id == post.id)))


def _done(db: Session, ch: Channel, msg_id: int, body: str, **kw) -> None:
    save_posts(db, ch, [_msg(msg_id, text=body, **kw)], is_backfill=False)
    _get(db, ch, msg_id).status = "done"
    db.flush()


def test_done_status_is_kept_on_minor_edit(db: Session):
    ch = _channel(db)
    edited = datetime(2026, 1, 2, tzinfo=UTC)
    old_edit = datetime(2026, 1, 1, 13, tzinfo=UTC)
    _done(db, ch, 1, LONG, edit_date=old_edit)
    now = datetime(2026, 1, 3, tzinfo=UTC)
    save_posts(db, ch, [_msg(1, text=LONG + "!", edit_date=edited)], is_backfill=False, now=now)
    post = _get(db, ch, 1)
    assert post.status == "done"
    assert post.text == LONG + "!"
    assert post.text_changed_at == now
    assert post.text_hash == text_hash(LONG + "!")
    (version,) = _versions(db, post)
    assert (version.text, version.edit_date) == (LONG, old_edit)


def test_done_post_with_big_edit_returns_to_new(db: Session):
    ch = _channel(db)
    _done(db, ch, 1, LONG)
    save_posts(db, ch, [_msg(1, text="Совсем другой текст про погоду")], is_backfill=False)
    post = _get(db, ch, 1)
    assert post.status == "new"
    assert post.text == "Совсем другой текст про погоду"
    assert len(_versions(db, post)) == 1


def test_same_text_makes_no_version(db: Session):
    ch = _channel(db)
    _done(db, ch, 1, LONG)
    save_posts(db, ch, [_msg(1, text=LONG)], is_backfill=False)
    save_posts(db, ch, [_msg(1, text="  " + LONG.upper() + " ")], is_backfill=False)
    post = _get(db, ch, 1)
    assert post.status == "done"
    assert post.text_changed_at is None
    assert _versions(db, post) == []
    # a changed text repeated in the next pass adds no second version
    changed = _msg(1, text="Совсем другой текст про погоду")
    save_posts(db, ch, [changed], is_backfill=False)
    save_posts(db, ch, [changed], is_backfill=False)
    assert len(_versions(db, _get(db, ch, 1))) == 1


def test_error_status_is_kept_on_edit(db: Session):
    ch = _channel(db)
    save_posts(db, ch, [_msg(1, text=LONG)], is_backfill=False)
    _get(db, ch, 1).status = "error"
    db.flush()
    save_posts(db, ch, [_msg(1, text="Совсем другой текст про погоду")], is_backfill=False)
    post = _get(db, ch, 1)
    assert post.status == "error"
    assert len(_versions(db, post)) == 1


def test_done_post_edited_to_empty_returns_to_new_with_version(db: Session):
    ch = _channel(db)
    _done(db, ch, 1, LONG)
    save_posts(db, ch, [_msg(1, text=None)], is_backfill=False)
    post = _get(db, ch, 1)
    assert post.status == "new"
    assert post.text_hash is None
    assert [v.text for v in _versions(db, post)] == [LONG]


def test_skipped_without_text_gets_no_version(db: Session):
    ch = _channel(db)
    save_posts(db, ch, [_msg(1, text=None)], is_backfill=False)
    save_posts(db, ch, [_msg(1, text="now with text")], is_backfill=False)
    post = _get(db, ch, 1)
    assert post.status == "new"
    assert _versions(db, post) == []


def test_new_fields_are_saved_and_updated(db: Session):
    ch = _channel(db)
    extra = {"reply_to_msg_id": 5, "grouped_id": 77, "media_kind": "photo", "reactions": 3}
    save_posts(db, ch, [_msg(1, **extra)], is_backfill=False)
    post = _get(db, ch, 1)
    assert (post.reply_to_msg_id, post.grouped_id, post.media_kind, post.reactions) == (
        5,
        77,
        "photo",
        3,
    )
    assert post.text_hash == text_hash("hello")
    extra = {"reply_to_msg_id": None, "grouped_id": 78, "media_kind": "video", "reactions": 9}
    save_posts(db, ch, [_msg(1, **extra)], is_backfill=False)
    post = _get(db, ch, 1)
    assert (post.reply_to_msg_id, post.grouped_id, post.media_kind, post.reactions) == (
        None,
        78,
        "video",
        9,
    )
    assert _versions(db, post) == []


def test_apply_text_change_returns_flag(db: Session):
    ch = _channel(db)
    save_posts(db, ch, [_msg(1, text=LONG)], is_backfill=False)
    post = _get(db, ch, 1)
    now = datetime(2026, 2, 1, tzinfo=UTC)
    assert apply_text_change(db, post, LONG, None, now) is False
    assert apply_text_change(db, post, "другое", datetime(2026, 1, 5, tzinfo=UTC), now) is True
    assert (post.text, post.edit_date, post.text_changed_at) == (
        "другое",
        datetime(2026, 1, 5, tzinfo=UTC),
        now,
    )
    assert len(_versions(db, post)) == 1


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


def test_text_hash_is_normalized_sha256():
    import hashlib

    assert text_hash("Ёлка  «ДА»\n") == text_hash('елка "да"')
    assert text_hash("a") == hashlib.sha256(b"a").hexdigest()
    assert text_hash("a") != text_hash("b")
    assert len(text_hash("a")) == 64


def test_text_hash_empty_is_none():
    assert text_hash(None) is None
    assert text_hash("") is None
    assert text_hash(" \n\t ") is None
