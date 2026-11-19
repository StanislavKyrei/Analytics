from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker

from core.db.models import (
    Digest,
    Draft,
    Extraction,
    GoldItem,
    GoldRun,
    LlmUsage,
    Metric,
    MetricRun,
    MetricValue,
    Post,
    PostVersion,
    Prompt,
    PromptSnapshot,
    Story,
    StoryPost,
    Thesis,
    ThesisClaim,
)
from ops.db_inventory import (
    TABLE_HEADERS,
    cleanup_candidates,
    format_cleanup,
    format_moment,
    format_size,
    format_table,
    main,
    table_stats,
)
from tests.test_forecasts import add_forecast, make_channel, make_extraction

OLDEST = datetime(1999, 1, 2, 3, 4, tzinfo=UTC)
NEWEST = datetime(2099, 5, 6, 7, 8, tzinfo=UTC)
# `NEWEST` falls into this UTC month, `OLDEST` does not.
MONTH_NOW = datetime(2099, 5, 20, tzinfo=UTC)


def by_table(db) -> dict[str, dict]:
    return {item["table"]: item for item in table_stats(db)}


def delta(after, before):
    """Numbers of `after` minus `before` (missing: 0); dates and other values as in `after`."""
    if isinstance(after, dict):
        before = before or {}
        return {key: delta(value, before.get(key)) for key, value in after.items()}
    if isinstance(after, int | float) and not isinstance(after, bool):
        return after - (before or 0)
    return after


def candidates_delta(db, seed) -> dict[str, dict]:
    before = cleanup_candidates(db, now=MONTH_NOW)
    seed()
    db.flush()
    return delta(cleanup_candidates(db, now=MONTH_NOW), before)


def make_metric(db) -> Metric:
    metric = Metric(code="inv_metric", name="m", instruction="i", type="number")
    db.add(metric)
    db.flush()
    return metric


def make_prompt(db, version, **kw) -> Prompt:
    prompt = Prompt(kind="outcome_hint", version=version, text="промпт", **kw)
    db.add(prompt)
    db.flush()
    return prompt


def test_posts_rows_and_date_range(db):
    before = by_table(db)["posts"]["rows"]
    channel = make_channel(db, 1)
    for n, moment in enumerate((NEWEST, OLDEST, datetime(2026, 6, 15, tzinfo=UTC)), start=1):
        db.add(Post(channel_id=channel.id, tg_msg_id=n, date=moment, status="new"))
    db.flush()
    posts = by_table(db)["posts"]
    assert posts["rows"] == before + 3
    assert (posts["oldest"], posts["newest"]) == (OLDEST, NEWEST)
    assert posts["size_bytes"] > 0


def test_table_without_date_column_has_no_range(db):
    settings = by_table(db)["settings"]
    assert (settings["oldest"], settings["newest"]) == (None, None)
    assert settings["size_bytes"] > 0


def test_every_table_listed_largest_first(db):
    stats = table_stats(db)
    tables = {item["table"]: item for item in stats}
    assert {"llm_usage", "post_versions", "channels", "alembic_version"} <= tables.keys()
    sizes = [item["size_bytes"] for item in stats]
    assert sizes == sorted(sizes, reverse=True)
    assert set(stats[0]) == {"table", "rows", "size_bytes", "oldest", "newest"}


def test_format_size():
    assert format_size(0) == "0 Б"
    assert format_size(1023) == "1023 Б"
    assert format_size(1536) == "1.5 КБ"
    assert format_size(3 * 1024**2) == "3.0 МБ"
    assert format_size(2 * 1024**5) == "2048.0 ТБ"


def test_format_moment_uses_display_zone():
    tz = ZoneInfo("Asia/Tbilisi")
    assert format_moment(datetime(2026, 6, 15, 12, tzinfo=UTC), tz) == "2026-06-15 16:00"
    assert format_moment(None, tz) == "—"


def test_format_table_aligns_columns():
    table = format_table(("Таблица", "Строк"), [("posts", "12"), ("settings", "3")])
    assert table.splitlines() == [
        "Таблица   Строк",
        "--------  -----",
        "posts        12",
        "settings      3",
    ]


def test_main_prints_tables_in_read_only_session(migrated_db_url, capsys):
    engine = create_engine(migrated_db_url)
    try:
        assert main(sessionmaker(engine)) == 0
    finally:
        engine.dispose()
    out = capsys.readouterr().out
    assert out.startswith("db_inventory: таблиц ")
    assert all(header in out for header in TABLE_HEADERS)
    assert "\nposts " in out
    for group in ("извлечения", "каналы", "прогоны и вызовы LLM", "промпты", "история"):
        assert f"\ndb_inventory: кандидаты на чистку: {group}\n" in out


def test_main_prints_only_error_class(capsys):
    class Broken(Exception):
        pass

    def factory():
        raise Broken("postgresql://user:secret@db/geo")

    assert main(factory) == 1
    out = capsys.readouterr().out
    assert out == "db_inventory: ошибка чтения базы: Broken\n"
    assert "secret" not in out


def test_cleanup_extractions_and_channels(db):
    def seed():
        rejected = make_channel(db, 9101)
        rejected.status = "rejected"
        post, old = make_extraction(db, rejected, 1, is_current=False)
        current = Extraction(
            post_id=post.id, snapshot_hash="fc-snap", model="m", data={}, is_current=True
        )
        db.add(current)
        db.flush()
        add_forecast(db, post, old, "c1", outcome="yes")
        add_forecast(db, post, old, "c2")
        add_forecast(db, post, current, "c1", outcome="no")
        db.add(
            MetricValue(
                post_id=post.id,
                metric_id=make_metric(db).id,
                metric_version=1,
                value=1,
                extraction_id=old.id,
            )
        )
        paused = make_channel(db, 9102)
        paused.status = "paused"
        lonely_post, _ = make_extraction(db, paused, 1, is_current=False)
        active_post, _ = make_extraction(db, make_channel(db, 9103), 1)
        db.add_all([GoldItem(post_id=lonely_post.id), GoldItem(post_id=active_post.id)])

    result = candidates_delta(db, seed)
    assert result["extractions"] == {
        "total": 4,
        "not_current": 2,
        "not_current_with_forecasts": 1,
        "forecasts": 2,
        "forecasts_with_outcome": 1,
        "not_current_with_metric_values": 1,
        "metric_values": 1,
        "not_current_unreferenced": 1,
        "gold_items": 1,
    }
    assert result["channels"] == {
        "rejected": {
            "channels": 1,
            "posts": 1,
            "extractions": 2,
            "current_extractions": 1,
            "forecasts": 3,
            "forecasts_with_outcome": 2,
        },
        "paused": {
            "channels": 1,
            "posts": 1,
            "extractions": 1,
            "current_extractions": 0,
            "forecasts": 0,
            "forecasts_with_outcome": 0,
        },
    }


def test_cleanup_runs_and_llm_usage(db):
    def seed():
        metric = make_metric(db)
        prompt = make_prompt(db, 1001)
        db.add_all(
            [
                MetricRun(
                    metric_id=metric.id,
                    metric_version=1,
                    status="done",
                    cost_usd=0.5,
                    created_at=OLDEST,
                ),
                MetricRun(
                    metric_id=metric.id,
                    metric_version=1,
                    status="stopped",
                    cost_usd=0.25,
                    created_at=NEWEST,
                ),
                GoldRun(prompt_id=prompt.id, model="m", cost_usd=0.125, created_at=NEWEST),
                GoldRun(prompt_id=prompt.id, model="m", cost_usd=0.0625, created_at=OLDEST),
            ]
        )
        for purpose, cost, moment in (
            ("metric_run", 0.5, NEWEST),
            ("metric_run", 0.25, OLDEST),
            ("metric_trial", 0.125, NEWEST),
            ("extraction_trial", 0.0625, NEWEST),
            ("extraction", 1.0, NEWEST),
        ):
            db.add(LlmUsage(purpose=purpose, priority="daily", model="m", cost_usd=cost, ts=moment))

    runs = candidates_delta(db, seed)["runs"]
    assert runs["metric_runs"] == {
        "count": 2,
        "oldest": OLDEST,
        "newest": NEWEST,
        "cost_usd": pytest.approx(0.75),
        "by_status": {"pending": 0, "running": 0, "done": 1, "stopped": 1},
    }
    assert runs["gold_runs"] == {
        "count": 2,
        "oldest": OLDEST,
        "newest": NEWEST,
        "cost_usd": pytest.approx(0.1875),
    }
    assert runs["llm_usage_by_purpose"] == {
        "metric_run": {"calls": 2, "cost_usd": pytest.approx(0.75)},
        "metric_trial": {"calls": 1, "cost_usd": pytest.approx(0.125)},
        "extraction_trial": {"calls": 1, "cost_usd": pytest.approx(0.0625)},
    }
    assert runs["llm_usage"] == {
        "count": 5,
        "oldest": OLDEST,
        "newest": NEWEST,
        "month_cost_usd": pytest.approx(1.6875),
    }


def test_cleanup_prompts(db):
    db.execute(update(Prompt).where(Prompt.kind == "outcome_hint").values(is_active=False))

    def seed():
        used = make_prompt(db, 1001, is_active=True)
        in_gold_run = make_prompt(db, 1002)
        in_snapshot = make_prompt(db, 1003)
        make_prompt(db, 1004)  # no references at all
        db.add_all(
            [
                PromptSnapshot(hash="inv-used", text="p", prompt_id=used.id),
                PromptSnapshot(hash="inv-orphan", text="p", prompt_id=in_snapshot.id),
                GoldRun(prompt_id=in_gold_run.id, model="m"),
            ]
        )
        post, _ = make_extraction(db, make_channel(db, 9104), 1)
        db.add(
            Extraction(
                post_id=post.id, snapshot_hash="inv-used", model="m", data={}, is_current=False
            )
        )

    prompts = candidates_delta(db, seed)["prompts"]
    assert prompts["by_kind"]["outcome_hint"] == {
        "versions": 4,
        "active": 1,
        "without_extractions": 3,
        "with_other_refs": 2,
    }
    assert prompts["snapshots_without_extractions"] == 1


def test_cleanup_history(db):
    def seed():
        channel = make_channel(db, 9105)
        post, _ = make_extraction(db, channel, 1)
        db.add_all(
            [
                PostVersion(post_id=post.id, text="старый", saved_at=OLDEST),
                PostVersion(post_id=post.id, text="новый", saved_at=NEWEST),
            ]
        )
        used, unused = (
            Digest(period_from=moment, period_to=moment, content={}, created_at=moment)
            for moment in (OLDEST, NEWEST)
        )
        story = Story(key="inv-story", title="s", first_seen_at=OLDEST, last_seen_at=OLDEST)
        db.add_all([used, unused, story])
        db.flush()
        thesis = Thesis(story_id=story.id, text="t")
        db.add(thesis)
        db.flush()
        post.digest_id = used.id
        db.add_all(
            [
                Draft(digest_id=used.id, story_key="k", text="t", status="approved"),
                Draft(digest_id=used.id, story_key="k", text="t", created_at=OLDEST),
                StoryPost(story_id=story.id, post_id=post.id, digest_id=used.id),
                ThesisClaim(
                    thesis_id=thesis.id,
                    post_id=post.id,
                    claim_local_id="c1",
                    channel_id=channel.id,
                    stance="support",
                    digest_id=used.id,
                ),
            ]
        )

    history = candidates_delta(db, seed)["history"]
    assert history["post_versions"] == {"count": 2, "oldest": OLDEST, "newest": NEWEST}
    assert history["digests"] == {
        "count": 2,
        "oldest": OLDEST,
        "newest": NEWEST,
        "by_drafts": 1,
        "by_story_posts": 1,
        "by_thesis_claims": 1,
        "by_posts": 1,
        "unreferenced": 1,
    }
    drafts = history["drafts"]
    assert (drafts["count"], drafts["oldest"]) == (2, OLDEST)
    assert drafts["by_status"] == {"draft": 1, "approved": 1, "publishing": 0, "published": 0}


def test_format_cleanup_prints_no_channel_names(db):
    channel = make_channel(db, 9106, username="secret_channel_name")
    channel.status = "rejected"
    make_extraction(db, channel, 1, is_current=False)
    db.flush()
    out = format_cleanup(cleanup_candidates(db), ZoneInfo("Asia/Tbilisi"))
    assert "secret_channel_name" not in out
    assert "\nНетекущих " in out
    assert "\nrejected " in out
