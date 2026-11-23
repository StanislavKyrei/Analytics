from datetime import UTC, datetime, timedelta

from core.db.models import Channel, Extraction, Post, PromptSnapshot
from core.profile.trust import TRUST_DAYS, TRUST_MIN_CLAIMS, TRUST_MIN_POSTS, channel_trust

NOW = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
_counter = {"n": 0}


def _channel(db) -> Channel:
    _counter["n"] += 1
    channel = Channel(username=f"ptr{_counter['n']}", status="active")
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, n, *, days_ago=1.0, **kw) -> Post:
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=NOW - timedelta(days=days_ago),
        text="Пост про нефть",
        **{"status": "done", **kw},
    )
    db.add(post)
    db.flush()
    return post


def _claim(quote_ok=True, origin=None) -> dict:
    return {"text": "утверждение", "kind": "fact", "quote_ok": quote_ok, "origin": origin}


def _extraction(db, post, claims, *, current=True, skip=False) -> Extraction:
    if db.get(PromptSnapshot, "profile-trust-test") is None:
        db.add(PromptSnapshot(hash="profile-trust-test", text="p"))
        db.flush()
    extraction = Extraction(
        post_id=post.id,
        snapshot_hash="profile-trust-test",
        model="fake",
        data={"post_id": post.id, "skip": skip, "claims": claims},
        is_current=current,
    )
    db.add(extraction)
    db.flush()
    return extraction


def test_shares_on_a_set_of_posts(db):
    channel = _channel(db)
    posts = [_post(db, channel, i + 1, fwd_from_chat_id=777 if i < 3 else None) for i in range(12)]
    # 24 claims: 4 with a failed quote (False, None), 20 confirmed
    claims = (
        [_claim(origin="own")] * 10
        + [_claim(origin="named_source")] * 5
        + [_claim(origin="anonymous_source")] * 2
        + [_claim(origin="rumor")]
        + [_claim(origin=None), _claim(origin="bogus")]
        + [_claim(quote_ok=False, origin="own")] * 3
        + [{"text": "без проверки", "origin": "own"}, "not a claim"]
    )
    for i, post in enumerate(posts[:6]):
        _extraction(db, post, claims[i * 4 : (i + 1) * 4])
    _extraction(db, posts[6], claims[24:])
    trust = channel_trust(db, channel.id, NOW)
    assert trust.posts == 12 and trust.reposts == 3 and trust.repost_share == 0.25
    assert trust.claims == 24 and trust.quote_failed == 4 and trust.confirmed == 20
    assert trust.quote_failed_share == round(4 / 24, 4)
    assert trust.origins == {
        "own": 0.5,
        "named_source": 0.25,
        "anonymous_source": 0.1,
        "rumor": 0.05,
        None: 0.1,  # no origin and an unknown one
    }
    assert trust.few_data is False


def test_out_of_window_foreign_skip_and_old_extraction_are_not_counted(db):
    channel = _channel(db)
    other = _channel(db)
    inside = _post(db, channel, 1)
    _extraction(db, inside, [_claim(origin="own")])
    _extraction(db, inside, [_claim(origin="rumor")] * 5, current=False)
    old = _post(db, channel, 2, days_ago=TRUST_DAYS + 1, fwd_from_chat_id=777)
    _extraction(db, old, [_claim()] * 5)
    future = _post(db, channel, 3, days_ago=-1)
    _extraction(db, future, [_claim()] * 5)
    skipped = _post(db, channel, 4, status="skipped")
    _extraction(db, skipped, [_claim(origin="rumor")] * 5, skip=True)
    foreign = _post(db, other, 1, fwd_from_chat_id=777)
    _extraction(db, foreign, [_claim(origin="rumor")] * 5)
    trust = channel_trust(db, channel.id, NOW)
    assert trust.posts == 2 and trust.reposts == 0
    assert trust.claims == 1 and trust.quote_failed == 0
    assert trust.origins["own"] == 1.0 and trust.origins["rumor"] == 0.0


def test_few_data_thresholds(db):
    channel = _channel(db)
    posts = [_post(db, channel, i + 1) for i in range(TRUST_MIN_POSTS)]
    _extraction(db, posts[0], [_claim()] * (TRUST_MIN_CLAIMS - 1))
    trust = channel_trust(db, channel.id, NOW)
    assert trust.posts == TRUST_MIN_POSTS and trust.claims == TRUST_MIN_CLAIMS - 1
    assert trust.few_data is True  # too few claims
    _extraction(db, posts[1], [_claim()])
    assert channel_trust(db, channel.id, NOW).few_data is False

    few_posts = _channel(db)
    post = _post(db, few_posts, 1)
    _extraction(db, post, [_claim()] * TRUST_MIN_CLAIMS)
    trust = channel_trust(db, few_posts.id, NOW)
    assert trust.posts == 1 and trust.claims == TRUST_MIN_CLAIMS
    assert trust.few_data is True  # too few posts, the counts are still there


def test_channel_without_posts_is_zero_and_few_data(db):
    trust = channel_trust(db, _channel(db).id, NOW)
    assert (trust.posts, trust.reposts, trust.claims, trust.quote_failed) == (0, 0, 0, 0)
    assert trust.repost_share == 0.0 and trust.quote_failed_share == 0.0
    assert trust.confirmed == 0
    assert trust.origins == {
        "own": 0.0,
        "named_source": 0.0,
        "anonymous_source": 0.0,
        "rumor": 0.0,
        None: 0.0,
    }
    assert trust.few_data is True
