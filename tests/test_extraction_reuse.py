"""Extraction copy for reposts without an LLM (P10, item 5.3)."""

from datetime import UTC, datetime

from sqlalchemy import func, select

from core.db.models import Channel, Extraction, Forecast, MetricValue, Post
from core.extraction.reuse import reuse_extraction
from core.metrics import store as metric_store
from core.prompts import save_snapshot

ORIGINAL_TEXT = "Министр сообщил, что поставки нефти в регионе вырастут на пять процентов."
QUOTE = "поставки нефти в регионе вырастут на пять процентов"
DATE = datetime(2026, 11, 1, tzinfo=UTC)


def _channel(db, n):
    channel = Channel(tg_id=7000 + n, username=f"reuse{n}", status="active")
    db.add(channel)
    db.flush()
    return channel


def _post(db, channel, n, text=ORIGINAL_TEXT, origin=None, status="done"):
    post = Post(
        channel_id=channel.id,
        tg_msg_id=n,
        date=DATE,
        text=text,
        status=status,
        origin_post_id=origin.id if origin else None,
    )
    db.add(post)
    db.flush()
    return post


def _extraction(db, post, data=None, is_current=True, model="deepseek-x"):
    digest = save_snapshot(db, "PREFIX-for-reuse", None)
    if data is None:
        data = {
            "post_id": post.id,
            "skip": False,
            "summary": "итог",
            "claims": [
                {
                    "id": "c1",
                    "text": "Поставки вырастут",
                    "kind": "forecast",
                    "quote": QUOTE,
                    "quote_ok": True,
                    "forecast": {"deadline": None},
                }
            ],
            "warnings": ["w"],
        }
    extraction = Extraction(
        post_id=post.id,
        snapshot_hash=digest,
        model=model,
        data=data,
        quote_ok_share=1.0,
        cost_usd=0.02,
        is_current=is_current,
    )
    db.add(extraction)
    db.flush()
    return extraction


def _metric(db, code="tone_r", **kw):
    kw.setdefault("name", "Тон")
    kw.setdefault("instruction", "Оцени тон поста")
    kw.setdefault("type", "scale")
    kw.setdefault("params", {"min": 1, "max": 5})
    return metric_store.create_metric(db, code=code, status="active", **kw)


def _value(db, post, metric, extraction, value=4):
    db.add(
        MetricValue(
            post_id=post.id,
            metric_id=metric.id,
            metric_version=metric.version,
            value=value,
            extraction_id=extraction.id,
        )
    )
    db.flush()


def _pair(db, n=1, repost_text=ORIGINAL_TEXT):
    root = _post(db, _channel(db, n), n)
    repost = _post(db, _channel(db, n + 100), n + 100, text=repost_text, origin=root, status="new")
    return root, repost


def test_copy_has_original_snapshot_model_zero_cost_and_reused_from(db):
    root, repost = _pair(db)
    original = _extraction(db, root)

    copy_ = reuse_extraction(db, repost)

    assert copy_ is not None and copy_.id != original.id
    assert copy_.post_id == repost.id and copy_.is_current
    assert copy_.snapshot_hash == original.snapshot_hash and copy_.model == "deepseek-x"
    assert copy_.cost_usd == 0
    assert copy_.quote_ok_share == 1.0
    assert copy_.data["reused_from"] == {"post_id": root.id, "extraction_id": original.id}
    assert copy_.data["post_id"] == repost.id
    assert copy_.data["claims"][0]["quote_ok"] is True
    assert copy_.data["warnings"] == ["w"]
    assert "reused_from" not in original.data and original.data["post_id"] == root.id
    assert repost.status == "done" and repost.error is None
    assert db.scalar(select(func.count()).select_from(Forecast)) == 0


def test_quote_missing_in_repost_text_gives_quote_ok_false(db):
    root, repost = _pair(db, repost_text="Совсем другой текст про погоду в горах сегодня вечером.")
    _extraction(db, root)

    copy_ = reuse_extraction(db, repost)

    assert copy_.data["claims"][0]["quote_ok"] is False
    assert copy_.quote_ok_share == 0.0


def test_previous_current_extraction_of_repost_is_reset(db):
    root, repost = _pair(db)
    _extraction(db, root)
    old = _extraction(db, repost, data={"post_id": repost.id, "skip": False, "claims": []})

    copy_ = reuse_extraction(db, repost)

    db.refresh(old)
    assert old.is_current is False and copy_.is_current
    currents = db.scalars(
        select(Extraction).where(Extraction.post_id == repost.id, Extraction.is_current)
    ).all()
    assert [e.id for e in currents] == [copy_.id]


def test_skip_original_gives_skipped_copy_without_metrics(db):
    root, repost = _pair(db)
    original = _extraction(db, root, data={"post_id": root.id, "skip": True, "claims": []})
    metric = _metric(db)
    _value(db, root, metric, original)

    copy_ = reuse_extraction(db, repost)

    assert copy_.data["skip"] is True and repost.status == "skipped"
    assert db.scalar(select(func.count()).select_from(MetricValue)) == 1


def test_no_extraction_or_not_a_repost_gives_none(db):
    root, repost = _pair(db)
    assert reuse_extraction(db, repost) is None  # original has no extraction
    _extraction(db, root, is_current=False)
    assert reuse_extraction(db, repost) is None  # only a former extraction
    _extraction(db, root)
    assert reuse_extraction(db, root) is None  # own post
    assert repost.status == "new"
    assert db.scalar(select(func.count()).select_from(Extraction)) == 2


def test_repeat_call_makes_no_duplicate(db):
    root, repost = _pair(db)
    original = _extraction(db, root)
    metric = _metric(db)
    _value(db, root, metric, original)

    first = reuse_extraction(db, repost)
    second = reuse_extraction(db, repost)

    assert second.id == first.id
    count = select(func.count()).select_from(Extraction).where(Extraction.post_id == repost.id)
    assert db.scalar(count) == 1
    values = select(func.count()).select_from(MetricValue).where(MetricValue.post_id == repost.id)
    assert db.scalar(values) == 1


def test_metric_values_copied_for_applicable_active_metrics_of_current_version(db):
    root, repost = _pair(db)
    original = _extraction(db, root)
    metric = _metric(db)
    _value(db, root, metric, original, value=4)

    copy_ = reuse_extraction(db, repost)

    row = db.scalar(select(MetricValue).where(MetricValue.post_id == repost.id))
    assert row.metric_id == metric.id and row.value == 4
    assert row.extraction_id == copy_.id and row.metric_version == metric.version


def test_metric_not_applicable_to_repost_channel_is_not_copied(db):
    root, repost = _pair(db)
    original = _extraction(db, root)
    metric = _metric(db, applies_to={"channel_ids": [root.channel_id]})
    _value(db, root, metric, original)

    reuse_extraction(db, repost)

    assert db.scalar(select(MetricValue).where(MetricValue.post_id == repost.id)) is None


def test_old_metric_version_is_not_copied(db):
    root, repost = _pair(db)
    original = _extraction(db, root)
    metric = _metric(db)
    _value(db, root, metric, original)
    metric_store.update_metric(db, metric, instruction="Новая формулировка инструкции")
    assert metric.version == 2

    reuse_extraction(db, repost)

    assert db.scalar(select(MetricValue).where(MetricValue.post_id == repost.id)) is None
