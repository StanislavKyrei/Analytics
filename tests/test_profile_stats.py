import json
from datetime import UTC, datetime, timedelta

from core.db.models import Channel, Extraction, Forecast, MetricValue, Post, PromptSnapshot
from core.metrics.store import create_metric, set_status, update_metric
from core.profile.stats import channel_stats

T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
_counter = {"n": 0}


def _channel(db) -> Channel:
    _counter["n"] += 1
    channel = Channel(username=f"pst{_counter['n']}", status="active")
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, n, *, days=0, status="done", text="Обычный пост про нефть", **kw) -> Post:
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=T0 + timedelta(days=days),
        text=text,
        status=status,
        **kw,
    )
    db.add(post)
    db.flush()
    return post


def _extraction(db, post, *, current=True, quote=None, **data) -> Extraction:
    if db.get(PromptSnapshot, "profile-stats-test") is None:
        db.add(PromptSnapshot(hash="profile-stats-test", text="p"))
        db.flush()
    extraction = Extraction(
        post_id=post.id,
        snapshot_hash="profile-stats-test",
        model="fake",
        data={"post_id": post.id, **data},
        quote_ok_share=quote,
        is_current=current,
    )
    db.add(extraction)
    db.flush()
    return extraction


def _forecast(db, extraction, local_id="c1") -> None:
    db.add(
        Forecast(
            post_id=extraction.post_id,
            extraction_id=extraction.id,
            claim_local_id=local_id,
            text="прогноз",
        )
    )
    db.flush()


def _metric(db, code, type_, params=None, status="active"):
    metric = create_metric(
        db,
        code=f"pst_{code}",
        name=code,
        instruction="Инструкция",
        type=type_,
        params=params or {},
        status=status,
    )
    return metric


def _value(db, post, metric, value, version=None) -> None:
    db.add(
        MetricValue(
            post_id=post.id,
            metric_id=metric.id,
            metric_version=version or metric.version,
            value=value,
        )
    )
    db.flush()


def test_empty_channel(db):
    stats = channel_stats(db, _channel(db))
    assert stats["posts"] == 0
    assert stats["first_post"] is None and stats["last_post"] is None
    assert stats["posts_per_day"] == 0.0
    assert stats["repost_share"] == 0.0 and stats["ad_share"] == 0.0
    assert stats["topics"] == [] and stats["countries"] == []
    assert stats["forecasts"] == 0
    assert stats["quote_ok_share"] is None
    assert stats["metrics"] == []


def test_posts_per_day_and_shares(db):
    channel = _channel(db)
    # 10 posts over 5 days -> 2 per day; 2 reposts; 1 skipped as short text
    for i in range(10):
        _post(
            db,
            channel,
            i + 1,
            days=i * 5 / 9,
            fwd_from_chat_id=777 if i < 2 else None,
            status="skipped" if i == 9 else "done",
        )
    stats = channel_stats(db, channel)
    assert stats["posts"] == 10
    assert stats["posts_per_day"] == 2.0
    assert stats["reposts"] == 2 and stats["repost_share"] == 0.2
    assert stats["skipped_posts"] == 1 and stats["skipped_share"] == 0.1
    assert stats["first_post"] == T0.isoformat()


def test_span_shorter_than_a_day_counts_as_one_day(db):
    channel = _channel(db)
    for i in range(3):
        _post(db, channel, i + 1, days=i / 100)
    assert channel_stats(db, channel)["posts_per_day"] == 3.0


def test_ads_by_prefilter_and_by_model_reason(db):
    channel = _channel(db)
    _post(db, channel, 1, status="skipped", text="Купите курс! #реклама erid:abc")
    model_skipped = _post(db, channel, 2, status="skipped", text="Партнёрский материал без метки")
    _extraction(db, model_skipped, skip=True, skip_reason="Реклама канала")
    other = _post(db, channel, 3, status="skipped", text="Короткий")
    _extraction(db, other, skip=True, skip_reason="нет содержания")
    _post(db, channel, 4, text="реклама упомянута в обычном посте, но он обработан")
    stats = channel_stats(db, channel)
    assert stats["posts"] == 4
    assert stats["skipped_posts"] == 3
    assert stats["ad_posts"] == 2  # a non-skipped post is not counted as an ad
    assert stats["ad_share"] == 0.5


def test_topics_countries_only_current_and_not_skipped(db):
    channel = _channel(db)
    p1, p2, p3, p4 = (_post(db, channel, i) for i in range(1, 5))
    _extraction(db, p1, topics=["economy", "politics"], countries=["US", "RU"])
    _extraction(db, p2, topics=["economy"], countries=["US"])
    _extraction(db, p3, topics=["economy"], countries=["DE"], current=False)  # old version
    _extraction(db, p3, topics=["politics"], countries=["US"])  # current version
    skipped = _post(db, channel, 5, status="skipped")
    _extraction(db, skipped, skip=True, topics=["energy"])
    _extraction(db, p4, topics="not a list", countries=None)  # malformed data is ignored
    stats = channel_stats(db, channel)
    assert stats["topics"] == [
        {"name": "economy", "posts": 2},
        {"name": "politics", "posts": 2},
    ]
    assert stats["countries"] == [{"name": "US", "posts": 3}, {"name": "RU", "posts": 1}]
    assert stats["extracted_posts"] == 4


def test_other_channels_are_not_counted(db):
    channel, other = _channel(db), _channel(db)
    _extraction(db, _post(db, other, 1), topics=["economy"])
    _post(db, other, 2, fwd_from_chat_id=5)
    stats = channel_stats(db, channel)
    assert stats["posts"] == 0 and stats["topics"] == []


def test_forecasts_and_quote_share_only_current(db):
    channel = _channel(db)
    p1, p2 = _post(db, channel, 1), _post(db, channel, 2)
    old = _extraction(db, p1, current=False, quote=0.0)
    _forecast(db, old)
    cur1 = _extraction(db, p1, quote=1.0)
    _forecast(db, cur1)
    _forecast(db, cur1, "c2")
    _extraction(db, p2, quote=0.5)
    _extraction(db, _post(db, channel, 3), quote=None)  # no quotes: not in the mean
    stats = channel_stats(db, channel)
    assert stats["forecasts"] == 2
    assert stats["quote_ok_share"] == 0.75


def test_metric_averages_active_current_version_only(db):
    channel = _channel(db)
    posts = [_post(db, channel, i) for i in range(1, 4)]
    scale = _metric(db, "tone", "scale", {"min": 1, "max": 5})
    flag = _metric(db, "flag", "boolean")
    choice = _metric(db, "kind", "choice", {"options": ["a", "b"]})
    draft = _metric(db, "draft", "number", status="draft")
    text_metric = _metric(db, "free", "text")
    _value(db, posts[0], scale, 2)
    _value(db, posts[1], scale, 4)
    _value(db, posts[0], flag, True)
    _value(db, posts[1], flag, False)
    _value(db, posts[0], choice, "a")
    _value(db, posts[0], draft, 10)
    _value(db, posts[0], text_metric, "текст")
    stats = channel_stats(db, channel)
    by_code = {m["code"]: m for m in stats["metrics"]}
    assert list(by_code) == ["pst_flag", "pst_kind", "pst_tone"]  # draft and text are left out
    assert by_code["pst_tone"]["avg"] == 3.0 and by_code["pst_tone"]["n"] == 2
    assert by_code["pst_flag"]["share"] == 0.5
    assert by_code["pst_kind"]["shares"] == {"a": 1.0, "b": 0.0}

    # a new version: the old values no longer count
    update_metric(db, scale, instruction="Новая инструкция")
    assert "pst_tone" not in {m["code"] for m in channel_stats(db, channel)["metrics"]}
    _value(db, posts[2], scale, 5, version=scale.version)
    tone = {m["code"]: m for m in channel_stats(db, channel)["metrics"]}["pst_tone"]
    assert tone["avg"] == 5.0 and tone["n"] == 1

    # switched off: not included
    set_status(db, scale, "off")
    assert "pst_tone" not in {m["code"] for m in channel_stats(db, channel)["metrics"]}


def test_result_is_json_serializable(db):
    channel = _channel(db)
    post = _post(db, channel, 1, fwd_from_chat_id=1)
    extraction = _extraction(db, post, topics=["economy"], countries=["US"], quote=2 / 3)
    _forecast(db, extraction)
    metric = _metric(db, "num", "number")
    _value(db, post, metric, 1.5)
    stats = channel_stats(db, channel)
    assert json.loads(json.dumps(stats)) == stats


def test_media_edited_deleted_counts_and_shares(db):
    channel = _channel(db)
    _post(db, channel, 1, text="", media_kind="photo")  # media only
    _post(db, channel, 2, text="  ", media_kind="video")  # blank text counts as empty
    _post(db, channel, 3, text="Подпись", media_kind="photo")  # media with text: not media only
    _post(db, channel, 4, text="", media_kind=None)  # empty text, no media: not media only
    _post(db, channel, 5, deleted_at=T0)
    edited = _post(db, channel, 6, text_changed_at=T0 + timedelta(hours=2))
    _extraction(db, edited).created_at = T0 + timedelta(hours=1)
    before = _post(db, channel, 7, text_changed_at=T0 + timedelta(hours=1))  # changed before
    _extraction(db, before).created_at = T0 + timedelta(hours=2)
    _post(db, channel, 8, text_changed_at=T0 + timedelta(hours=2))  # no extraction
    old_only = _post(db, channel, 9, text_changed_at=T0 + timedelta(hours=3))
    _extraction(db, old_only, current=False).created_at = T0 + timedelta(hours=1)
    _extraction(db, old_only).created_at = T0 + timedelta(hours=4)
    db.flush()
    stats = channel_stats(db, channel)
    assert stats["posts"] == 9
    assert stats["media_only_posts"] == 2 and stats["media_only_share"] == round(2 / 9, 4)
    assert stats["deleted_posts"] == 1 and stats["deleted_share"] == round(1 / 9, 4)
    # an old extraction earlier than the change counts too ("at least one")
    assert stats["edited_after_extraction_posts"] == 2
    assert stats["edited_after_extraction_share"] == round(2 / 9, 4)


def test_new_shares_of_empty_channel_are_zero(db):
    stats = channel_stats(db, _channel(db))
    assert stats["media_only_share"] == 0.0
    assert stats["edited_after_extraction_share"] == 0.0
    assert stats["deleted_share"] == 0.0
