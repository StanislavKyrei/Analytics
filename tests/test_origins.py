from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from core.collector.origins import ORIGIN_MIN_TEXT, link_origins
from core.collector.store import save_posts, text_hash
from core.db.models import Channel, Post

BASE = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
LONG = "Центральный банк сообщил о решении по ключевой ставке и прокомментировал ожидания. " * 4


def _channel(db: Session, tg_id: int, username: str) -> Channel:
    ch = Channel(tg_id=tg_id, username=username)
    db.add(ch)
    db.flush()
    return ch


def _post(
    db: Session, ch: Channel, msg_id: int, body: str | None = LONG, days: float = 0, **kw
) -> Post:
    post = Post(
        channel_id=ch.id,
        tg_msg_id=msg_id,
        date=BASE + timedelta(days=days),
        text=body,
        text_hash=text_hash(body),
        status="new",
        **kw,
    )
    db.add(post)
    db.flush()
    return post


def _origin(db: Session, post: Post) -> int | None:
    db.refresh(post)
    return post.origin_post_id


def test_long_text_is_over_threshold():
    assert len(LONG.strip()) >= ORIGIN_MIN_TEXT


def test_empty_ids_do_nothing(db: Session):
    assert link_origins(db, []) == 0


def test_forward_links_to_original(db: Session):
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    orig = _post(db, a, 5, "short", days=0)
    fwd = _post(db, b, 9, "other", days=1, fwd_from_chat_id=11, fwd_from_msg_id=5)
    assert link_origins(db, [fwd.id]) == 1
    assert _origin(db, fwd) == orig.id
    assert _origin(db, orig) is None
    assert link_origins(db, [fwd.id, orig.id]) == 0


def test_forward_from_unknown_channel_is_not_linked(db: Session):
    b = _channel(db, 12, "b")
    fwd = _post(db, b, 9, "x", fwd_from_chat_id=999, fwd_from_msg_id=5)
    assert link_origins(db, [fwd.id]) == 0
    assert _origin(db, fwd) is None


def test_hash_repeat_links_to_earliest(db: Session):
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    c = _channel(db, 13, "c")
    first = _post(db, a, 1, days=0)
    second = _post(db, b, 1, days=1)
    third = _post(db, c, 1, days=2)
    link_origins(db, [first.id, second.id, third.id])
    assert _origin(db, first) is None
    assert _origin(db, second) == first.id
    assert _origin(db, third) == first.id


def test_short_text_is_not_a_repeat(db: Session):
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    _post(db, a, 1, "same short text", days=0)
    later = _post(db, b, 1, "same short text", days=1)
    assert link_origins(db, [later.id]) == 0
    assert _origin(db, later) is None


def test_repeat_outside_window_is_not_linked(db: Session):
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    _post(db, a, 1, days=0)
    late = _post(db, b, 1, days=7.5)
    assert link_origins(db, [late.id]) == 0
    edge = _post(db, b, 2, days=0)  # same date is not "earlier"
    assert link_origins(db, [edge.id]) == 0


def test_own_channel_is_not_linked(db: Session):
    a = _channel(db, 11, "a")
    first = _post(db, a, 1, days=0)
    again = _post(db, a, 2, days=1)
    assert link_origins(db, [first.id, again.id]) == 0
    assert _origin(db, again) is None
    own_fwd = _post(db, a, 3, "x", days=2, fwd_from_chat_id=11, fwd_from_msg_id=1)
    assert link_origins(db, [own_fwd.id, first.id]) == 0
    assert _origin(db, own_fwd) is None


def test_earlier_repeat_is_linked_when_original_arrives(db: Session):
    # History is collected newest first: the repeat is saved before the original.
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    repeat = _post(db, b, 1, days=1)
    assert link_origins(db, [repeat.id]) == 0
    orig = _post(db, a, 1, days=0)
    assert link_origins(db, [orig.id]) == 1
    assert _origin(db, repeat) == orig.id
    assert _origin(db, orig) is None
    assert link_origins(db, [orig.id]) == 0


def test_earlier_forward_is_linked_when_original_arrives(db: Session):
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    fwd = _post(db, b, 9, "x", days=1, fwd_from_chat_id=11, fwd_from_msg_id=5)
    assert link_origins(db, [fwd.id]) == 0
    orig = _post(db, a, 5, "y", days=0)
    assert link_origins(db, [orig.id]) == 1
    assert _origin(db, fwd) == orig.id


def test_chain_gives_root(db: Session):
    # A -> B -> C: C forwards B, B forwards A; the root is A whatever the order of saving.
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    c = _channel(db, 13, "c")
    post_c = _post(db, c, 3, "c", days=2, fwd_from_chat_id=12, fwd_from_msg_id=2)
    assert link_origins(db, [post_c.id]) == 0
    post_b = _post(db, b, 2, "b", days=1, fwd_from_chat_id=11, fwd_from_msg_id=1)
    assert link_origins(db, [post_b.id]) == 1  # B -> A not yet; C -> B
    post_a = _post(db, a, 1, "a", days=0)
    link_origins(db, [post_a.id])
    assert _origin(db, post_a) is None
    assert _origin(db, post_b) == post_a.id
    assert _origin(db, post_c) == post_a.id
    assert link_origins(db, [post_a.id, post_b.id, post_c.id]) == 0


def test_chain_is_compressed_when_middle_gets_origin(db: Session):
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    c = _channel(db, 13, "c")
    post_b = _post(db, b, 2, "b", days=1)
    post_c = _post(db, c, 3, "c", days=2, fwd_from_chat_id=12, fwd_from_msg_id=2)
    link_origins(db, [post_b.id, post_c.id])
    assert _origin(db, post_c) == post_b.id
    # B turns out to be a forward of A (edited later or collected later).
    post_a = _post(db, a, 1, "a", days=0)
    post_b.fwd_from_chat_id = 11
    post_b.fwd_from_msg_id = 1
    db.flush()
    link_origins(db, [post_b.id, post_a.id])
    assert _origin(db, post_b) == post_a.id
    assert _origin(db, post_c) == post_a.id


def test_existing_origin_is_kept(db: Session):
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    c = _channel(db, 13, "c")
    first = _post(db, a, 1, days=0)
    second = _post(db, b, 1, days=1)
    link_origins(db, [first.id, second.id])
    other = _post(db, c, 1, "changed", days=-1)
    second.text = "edited a lot"
    second.text_hash = text_hash("edited a lot")
    db.flush()
    assert link_origins(db, [second.id, other.id]) == 0
    assert _origin(db, second) == first.id


def test_forward_cycle_is_not_created(db: Session):
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    x = _post(db, a, 1, "x", fwd_from_chat_id=12, fwd_from_msg_id=2)
    y = _post(db, b, 2, "y", fwd_from_chat_id=11, fwd_from_msg_id=1)
    link_origins(db, [x.id, y.id])
    origins = {_origin(db, x), _origin(db, y)}
    assert origins != {x.id, y.id}  # not a two-cycle
    assert None in origins


def test_save_posts_links_new_posts_and_counts_as_before(db: Session):
    a = _channel(db, 11, "a")
    b = _channel(db, 12, "b")
    msg = {
        "tg_msg_id": 1,
        "date": BASE,
        "edit_date": None,
        "text": LONG,
        "views": 1,
        "forwards": 0,
        "fwd_from_chat_id": None,
        "fwd_from_msg_id": None,
    }
    # The repeat arrives first (history), then the original.
    assert save_posts(db, b, [msg | {"date": BASE + timedelta(days=1)}], is_backfill=True) == 1
    assert save_posts(db, a, [msg], is_backfill=True) == 1
    db.expire_all()
    repeat = db.query(Post).filter_by(channel_id=b.id).one()
    orig = db.query(Post).filter_by(channel_id=a.id).one()
    assert repeat.origin_post_id == orig.id
    assert orig.origin_post_id is None
    # A repeated save is idempotent and counts no new rows.
    assert save_posts(db, a, [msg], is_backfill=True) == 0
    assert save_posts(db, b, [msg | {"date": BASE + timedelta(days=1)}], is_backfill=True) == 0
    db.expire_all()
    assert db.query(Post).filter_by(channel_id=b.id).one().origin_post_id == orig.id


def test_save_posts_without_text_does_not_fail(db: Session):
    a = _channel(db, 11, "a")
    msg = {"tg_msg_id": 1, "date": BASE, "edit_date": None, "text": None}
    assert save_posts(db, a, [msg], is_backfill=False) == 1
    post = db.query(Post).one()
    assert post.origin_post_id is None
