import importlib.util
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError

from core.collector.store import text_hash
from core.db.models import (
    CHANNEL_IDLE_STATUSES,
    CHANNEL_STATUSES,
    CHANNEL_SUBSCRIPTIONS,
    DRAFT_STATUSES,
    LLM_PROVIDER_KINDS,
    PROMPT_KINDS,
    QUESTION_EDGE_KINDS,
    QUESTION_EDGE_STATUSES,
    Channel,
    ChannelInvite,
    ChannelView,
    Digest,
    Draft,
    Extraction,
    Forecast,
    GoldItem,
    GoldRun,
    LlmModel,
    LlmProvider,
    LlmUsage,
    Metric,
    MetricRun,
    MetricValue,
    Post,
    PostVersion,
    Prompt,
    PromptSnapshot,
    Question,
    QuestionEdge,
    Setting,
    Story,
    StoryPost,
    TgAccount,
    TgBot,
    TgTarget,
    Thesis,
    ThesisClaim,
)
from core.topics import DEFAULT_TOPICS, topic_codes
from tests.dbutil import alembic_config, temp_database


def _channel(db, tg_id=100, **kwargs) -> Channel:
    channel = Channel(tg_id=tg_id, username=f"chan{tg_id}", **kwargs)
    db.add(channel)
    db.flush()
    return channel


def _post(channel, msg_id, body, **kwargs) -> Post:
    return Post(
        channel_id=channel.id,
        tg_msg_id=msg_id,
        date=datetime(2026, 1, 1, tzinfo=UTC),
        text=body,
        **kwargs,
    )


def test_initial_settings(db):
    values = {s.key: s.value for s in db.scalars(select(Setting))}

    assert values["roles"][0] == "Аналитик"
    assert len(values["roles"]) == 6
    assert values["schools"] == []
    assert values["poll_interval_minutes"] == 20
    assert values["collect_concurrency"] == 3
    assert "poll_interval_hours" not in values
    assert values["request_pause_seconds"] == 1


def test_channel_defaults(db):
    channel = _channel(db)
    db.refresh(channel)

    assert channel.status == "new"
    assert channel.backfill_offset_id == 0
    assert channel.backfill_done == 0
    assert channel.created_at.tzinfo is not None


def test_channel_tg_id_unique_among_live(db):
    db.add_all(
        [
            Channel(tg_id=1, username="a", status="rejected"),
            Channel(tg_id=1, username="b", status="rejected"),
            Channel(tg_id=1, username="c", status="archived"),
        ]
    )
    db.flush()  # rejected rows never conflict; one live row next to them is fine

    db.add(Channel(tg_id=1, username="d", status="active"))
    with pytest.raises(IntegrityError, match="uq_channels_tg_id_live"):
        db.flush()


def test_channel_subscription_defaults(db):
    channel = _channel(db)
    db.refresh(channel)

    assert channel.subscription == "none"
    assert channel.subscription_error is None
    assert channel.subscription_at is None
    assert channel.subscribed_account_id is None
    assert channel.access_hash is None


def test_channel_subscription_check(db):
    for i, value in enumerate(CHANNEL_SUBSCRIPTIONS):
        assert _channel(db, tg_id=300 + i, subscription=value).subscription == value
    with pytest.raises(IntegrityError, match="ck_channels_subscription"):
        _channel(db, tg_id=399, subscription="weird")


def test_channel_subscribed_account_set_null_on_delete(db):
    account = TgAccount(title="acc", api_id=1, api_hash_enc="x")
    db.add(account)
    db.flush()
    channel = _channel(db, subscribed_account_id=account.id, access_hash=2**62)

    db.delete(account)
    db.flush()
    db.refresh(channel)
    assert channel.subscribed_account_id is None
    assert channel.access_hash == 2**62


def test_channel_invite_one_per_channel_and_cascade(db):
    channel = _channel(db)
    db.add(ChannelInvite(channel_id=channel.id, invite_enc="enc"))
    db.flush()

    db.add(ChannelInvite(channel_id=channel.id, invite_enc="other"))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    channel = _channel(db)
    invite = ChannelInvite(channel_id=channel.id, invite_enc="enc")
    db.add(invite)
    db.flush()
    db.refresh(invite)
    assert invite.updated_at.tzinfo is not None

    db.execute(text("DELETE FROM channels WHERE id = :id"), {"id": channel.id})
    assert db.scalar(select(func.count()).select_from(ChannelInvite)) == 0


def test_migration_0026_subscription_state_and_downgrade():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0025")
        engine = create_engine(url)
        statuses = ("new", "review", "backfill", "active", "paused", "archived", "rejected")
        with engine.begin() as conn:
            for i, status in enumerate(statuses):
                conn.execute(
                    text("INSERT INTO channels (tg_id, username, status) VALUES (:t, :s, :s)"),
                    {"t": 10 + i, "s": status},
                )

        command.upgrade(config, "0026")
        with engine.connect() as conn:
            rows = dict(conn.execute(text("SELECT username, subscription FROM channels")).all())
        assert rows == {
            "new": "none",
            "review": "none",
            "backfill": "want_join",
            "active": "want_join",
            "paused": "want_join",
            "archived": "none",
            "rejected": "none",
        }

        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO channel_invites (channel_id, invite_enc) "
                    "SELECT id, 'enc' FROM channels WHERE username = 'new'"
                )
            )
            # Two rejected duplicates of a live row and a pair of rejected-only duplicates.
            conn.execute(
                text(
                    "INSERT INTO channels (tg_id, username, status) VALUES "
                    "(12, 'dup1', 'rejected'), (12, 'dup2', 'rejected'), "
                    "(99, 'rej1', 'rejected'), (99, 'rej2', 'rejected')"
                )
            )

        command.downgrade(config, "0025")
        inspector = inspect(engine)
        assert "channel_invites" not in inspector.get_table_names()
        columns = {c["name"] for c in inspector.get_columns("channels")}
        assert not {"subscription", "subscription_error", "subscription_at"} & columns
        assert not {"subscribed_account_id", "access_hash"} & columns
        assert "uq_channels_tg_id_live" not in {
            i["name"] for i in inspector.get_indexes("channels")
        }
        with engine.connect() as conn:
            ids = dict(conn.execute(text("SELECT username, tg_id FROM channels")).all())
        assert ids["backfill"] == 12
        assert ids["dup1"] is None and ids["dup2"] is None
        assert ids["rej1"] == 99 and ids["rej2"] is None
        assert ids["rejected"] == 16
        with pytest.raises(IntegrityError, match="channels_tg_id_key"), engine.begin() as conn:
            conn.execute(
                text("INSERT INTO channels (tg_id, username, status) VALUES (12, 'x', 'rejected')")
            )

        command.upgrade(config, "head")
        engine.dispose()


def _setting(conn, key):
    return conn.execute(text("SELECT value FROM settings WHERE key = :k"), {"k": key}).scalar()


@pytest.mark.parametrize(
    ("hours", "minutes"),
    [(3, 20), (None, 20), (0.05, 5), ("x", 20)],
)
def test_migration_0027_moves_poll_interval_to_minutes(hours, minutes):
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0026")
        engine = create_engine(url)
        with engine.begin() as conn:
            if hours is None:
                conn.execute(text("DELETE FROM settings WHERE key = 'poll_interval_hours'"))
            else:
                conn.execute(
                    text(
                        "UPDATE settings SET value = CAST(:v AS jsonb) "
                        "WHERE key = 'poll_interval_hours'"
                    ),
                    {"v": json.dumps(hours)},
                )

        command.upgrade(config, "0027")
        with engine.connect() as conn:
            assert _setting(conn, "poll_interval_minutes") == minutes
            assert _setting(conn, "collect_concurrency") == 3
            assert _setting(conn, "poll_interval_hours") is None
        engine.dispose()


def test_migration_0027_keeps_concurrency_and_downgrades_to_0026():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0026")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO settings VALUES ('collect_concurrency', '5')"))
            conn.execute(text("UPDATE settings SET value = '2' WHERE key = 'poll_interval_hours'"))

        command.upgrade(config, "0027")
        with engine.connect() as conn:
            assert _setting(conn, "collect_concurrency") == 5  # ON CONFLICT DO NOTHING
            assert _setting(conn, "poll_interval_minutes") == 120

        command.downgrade(config, "0026")
        with engine.connect() as conn:
            assert _setting(conn, "poll_interval_hours") == 2
            assert _setting(conn, "poll_interval_minutes") is None
            assert _setting(conn, "collect_concurrency") is None
            assert _setting(conn, "request_pause_seconds") == 1

        command.upgrade(config, "head")
        with engine.connect() as conn:
            assert _setting(conn, "poll_interval_minutes") == 120
        engine.dispose()


def test_channels_without_tg_id_allowed(db):
    db.add_all([Channel(username="first"), Channel(username="second")])
    db.flush()  # NULL tg_id does not collide

    assert db.scalar(select(func.count()).select_from(Channel).where(Channel.tg_id.is_(None))) == 2


def test_channel_error_column(db):
    channel = _channel(db)
    assert channel.error is None

    channel.error = "not found"
    db.flush()
    db.refresh(channel)
    assert channel.error == "not found"


def test_channel_username_unique_case_insensitive(db):
    db.add(Channel(username="Durov"))
    db.flush()

    db.add(Channel(username="dUROV"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_channel_username_reusable_after_reject(db):
    db.add(Channel(username="durov", status="rejected"))
    db.flush()

    db.add_all([Channel(username="Durov"), Channel(username="DUROV", status="rejected")])
    db.flush()  # one live channel next to rejected ones is fine

    db.add(Channel(username="durov", status="paused"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_channel_status_check(db):
    with pytest.raises(IntegrityError):
        _channel(db, status="weird")


def test_channel_status_check_accepts_every_status(db):
    for i, status in enumerate(CHANNEL_STATUSES):
        assert _channel(db, tg_id=200 + i, status=status).status == status
    assert set(CHANNEL_IDLE_STATUSES) <= set(CHANNEL_STATUSES)


def test_archived_channel_keeps_username_taken(db):
    db.add(Channel(username="durov", status="archived"))
    db.flush()

    db.add(Channel(username="Durov"))
    with pytest.raises(IntegrityError, match="uq_channels_username_live"):
        db.flush()


def test_migration_0025_downgrades_archived_to_paused():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0025")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO channels (username, status) "
                    "VALUES ('arch', 'archived'), ('live', 'active')"
                )
            )

        command.downgrade(config, "0024")
        with engine.connect() as conn:
            rows = dict(conn.execute(text("SELECT username, status FROM channels")).all())
        assert rows == {"arch": "paused", "live": "active"}
        with pytest.raises(IntegrityError, match="ck_channels_status"), engine.begin() as conn:
            conn.execute(text("INSERT INTO channels (username, status) VALUES ('x', 'archived')"))

        command.upgrade(config, "head")
        with engine.begin() as conn:
            conn.execute(text("UPDATE channels SET status = 'archived' WHERE username = 'arch'"))
        engine.dispose()


def test_post_defaults_and_status_check(db):
    channel = _channel(db)
    post = _post(channel, 1, "hello")
    db.add(post)
    db.flush()
    db.refresh(post)

    assert post.status == "new"
    assert post.is_backfill is False

    db.add(_post(channel, 2, "x", status="weird"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_post_error_column(db):
    channel = _channel(db)
    post = _post(channel, 1, "hello")
    db.add(post)
    db.flush()
    db.refresh(post)
    assert post.error is None

    post.status = "error"
    post.error = "Модель не вернула результат по посту"
    db.flush()
    db.expire(post)
    assert post.status == "error"
    assert post.error == "Модель не вернула результат по посту"


def test_migration_0011_downgrades_to_0010():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0011")
        engine = create_engine(url)
        assert "error" in {c["name"] for c in inspect(engine).get_columns("posts")}

        command.downgrade(config, "0010")
        assert "error" not in {c["name"] for c in inspect(engine).get_columns("posts")}

        command.upgrade(config, "head")
        assert "error" in {c["name"] for c in inspect(engine).get_columns("posts")}
        engine.dispose()


def test_post_digest_id_saved_and_fk(db):
    channel = _channel(db)
    digest = _digest(db)
    post = _post(channel, 1, "hello")
    db.add(post)
    db.flush()
    db.refresh(post)
    assert post.digest_id is None

    post.digest_id = digest.id
    db.flush()
    db.expire(post)
    assert post.digest_id == digest.id
    assert "ix_posts_digest_id" in {i["name"] for i in inspect(db.get_bind()).get_indexes("posts")}

    db.add(_post(channel, 2, "x", digest_id=999999))
    with pytest.raises(IntegrityError):
        db.flush()


def test_migration_0012_fills_digest_id_and_downgrades_to_0011():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0011")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO channels (username) VALUES ('a')"))
            conn.execute(
                text(
                    "INSERT INTO digests (period_from, period_to, content) VALUES "
                    "('2026-01-02+00', '2026-01-03+00', '{\"stories\": []}')"
                )
            )
            rows = [
                # (msg id, status, is_backfill, date)
                (1, "done", False, "2026-01-02 10:00+00"),  # inside the period
                (2, "done", False, "2026-01-02 00:00+00"),  # period_from is inclusive
                (3, "done", False, "2026-01-03 00:00+00"),  # period_to is exclusive
                (4, "done", True, "2026-01-02 10:00+00"),  # backfill
                (5, "new", False, "2026-01-02 10:00+00"),  # not done
                (6, "done", False, "2026-01-01 10:00+00"),  # before the period
            ]
            for msg_id, status, backfill, when in rows:
                conn.execute(
                    text(
                        "INSERT INTO posts (channel_id, tg_msg_id, date, status, is_backfill) "
                        "SELECT id, :m, :d, :s, :b FROM channels WHERE username = 'a'"
                    ),
                    {"m": msg_id, "d": when, "s": status, "b": backfill},
                )

        command.upgrade(config, "0012")
        with engine.connect() as conn:
            digest_id = conn.execute(text("SELECT id FROM digests")).scalar_one()
            marked = dict(conn.execute(text("SELECT tg_msg_id, digest_id FROM posts")).all())
        assert marked == {1: digest_id, 2: digest_id, 3: None, 4: None, 5: None, 6: None}
        assert "ix_posts_digest_id" in {i["name"] for i in inspect(engine).get_indexes("posts")}

        command.downgrade(config, "0011")
        assert "digest_id" not in {c["name"] for c in inspect(engine).get_columns("posts")}
        assert "ix_posts_digest_id" not in {i["name"] for i in inspect(engine).get_indexes("posts")}

        command.upgrade(config, "head")
        assert "digest_id" in {c["name"] for c in inspect(engine).get_columns("posts")}
        engine.dispose()


def test_post_unique_per_channel(db):
    first, second = _channel(db, tg_id=1), _channel(db, tg_id=2)
    db.add_all([_post(first, 5, "a"), _post(second, 5, "b")])  # same msg id, other channel
    db.flush()

    db.add(_post(first, 5, "dup"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_search_column_russian_and_english(db):
    channel = _channel(db)
    db.add_all(
        [
            _post(channel, 1, "Центральный банк повысил ставки"),
            _post(channel, 2, "The central bank raised rates"),
            _post(channel, 3, None),
        ]
    )
    db.flush()

    def find(config: str, query: str) -> list[int]:
        stmt = (
            select(Post.tg_msg_id)
            .where(Post.search.op("@@")(text(f"plainto_tsquery('{config}', '{query}')")))
            .order_by(Post.tg_msg_id)
        )
        return list(db.scalars(stmt))

    # Stemming: a different word form still matches.
    assert find("russian", "ставка") == [1]
    assert find("english", "raise") == [2]


def test_search_updates_with_text(db):
    channel = _channel(db)
    post = _post(channel, 1, "старый текст")
    db.add(post)
    db.flush()

    post.text = "новая нефть"
    db.flush()
    hits = db.scalars(
        select(Post.id).where(Post.search.op("@@")(text("plainto_tsquery('russian', 'нефть')")))
    ).all()

    assert hits == [post.id]


def test_post_search_has_gin_index(migrated_db_url):
    engine = create_engine(migrated_db_url)
    indexes = {i["name"]: i for i in inspect(engine).get_indexes("posts")}
    with engine.connect() as conn:
        method = conn.execute(
            text(
                "SELECT am.amname FROM pg_class c JOIN pg_am am ON am.oid = c.relam "
                "WHERE c.relname = 'ix_posts_search'"
            )
        ).scalar_one()
    engine.dispose()

    assert "ix_posts_search" in indexes
    assert method == "gin"


def test_migration_downgrade_and_upgrade():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "head")
        command.downgrade(config, "0001")

        engine = create_engine(url)
        assert set(inspect(engine).get_table_names()) == {"alembic_version"}
        engine.dispose()

        command.upgrade(config, "head")
        engine = create_engine(url)
        assert {"settings", "channels", "posts"} <= set(inspect(engine).get_table_names())
        engine.dispose()


def test_llm_usage_defaults(db):
    row = LlmUsage(purpose="ping", priority="daily", model="deepseek-flash")
    db.add(row)
    db.flush()
    db.refresh(row)

    assert row.ts.tzinfo is not None
    assert (row.input_tokens, row.cached_tokens, row.output_tokens) == (0, 0, 0)
    assert row.cost_usd == 0
    assert row.is_peak is False
    assert row.ok is True
    assert row.error is None
    assert row.items is None


def test_llm_usage_priority_check(db):
    db.add(LlmUsage(purpose="ping", priority="urgent", model="deepseek-flash"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_llm_usage_ts_index(migrated_db_url):
    engine = create_engine(migrated_db_url)
    indexes = {i["name"]: i["column_names"] for i in inspect(engine).get_indexes("llm_usage")}
    engine.dispose()

    assert indexes["ix_llm_usage_ts"] == ["ts"]


def test_llm_settings_after_migration(db):
    values = {s.key: s.value for s in db.scalars(select(Setting))}

    assert values["llm_prices"] == {
        "input": 0.15,
        "input_cached": 0.003,
        "output": 0.60,
        "peak_multiplier": 2,
    }
    assert values["peak_hours_utc"] == [[1, 4], [6, 10]]
    assert values["monthly_limit_usd"] == 20
    assert values["reserve_usd"] == 8
    assert values["digest_times"] == ["08:30", "19:00"]
    scale = values["confidence_scale"]
    assert [row["level"] for row in scale] == [6, 5, 4, 3, 2, 1, 0]
    assert [row["probability"] for row in scale] == [0.95, 0.85, 0.70, 0.50, 0.30, 0.15, 0.05]
    assert all(row["hedges"] for row in scale)


def test_migration_0004_keeps_existing_settings_and_downgrades():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0003")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(text("""INSERT INTO settings VALUES ('monthly_limit_usd', '99')"""))

        command.upgrade(config, "0004")
        with engine.connect() as conn:
            kept = conn.execute(
                text("SELECT value FROM settings WHERE key = 'monthly_limit_usd'")
            ).scalar_one()
            reserve = conn.execute(
                text("SELECT value FROM settings WHERE key = 'reserve_usd'")
            ).scalar_one()
        assert kept == 99  # ON CONFLICT DO NOTHING: user values are not overwritten
        assert reserve == 8

        command.downgrade(config, "0003")
        with engine.connect() as conn:
            keys = set(conn.execute(text("SELECT key FROM settings")).scalars())
        assert "llm_usage" not in inspect(engine).get_table_names()
        assert keys == {"roles", "schools", "poll_interval_hours", "request_pause_seconds"}
        engine.dispose()


def _prompt(db, kind="extraction", version=1, **kwargs) -> Prompt:
    prompt = Prompt(kind=kind, version=version, text="text", **kwargs)
    db.add(prompt)
    db.flush()
    return prompt


def _snapshot(db, digest="a" * 64, prompt=None) -> PromptSnapshot:
    snapshot = PromptSnapshot(hash=digest, text="prefix", prompt_id=prompt.id if prompt else None)
    db.add(snapshot)
    db.flush()
    return snapshot


def _extraction(db, post, snapshot, **kwargs) -> Extraction:
    row = Extraction(post_id=post.id, snapshot_hash=snapshot.hash, model="m", data={}, **kwargs)
    db.add(row)
    db.flush()
    return row


def _post_in_db(db, msg_id=1) -> Post:
    post = _post(_channel(db, tg_id=msg_id), msg_id, "text")
    db.add(post)
    db.flush()
    return post


def test_prompt_defaults(db):
    prompt = _prompt(db)
    db.refresh(prompt)

    assert prompt.is_active is False
    assert prompt.note is None
    assert prompt.created_at.tzinfo is not None


def test_prompt_kind_check(db):
    with pytest.raises(IntegrityError):
        _prompt(db, kind="weird")


def test_prompt_kind_version_unique(db):
    _prompt(db, version=1)
    _prompt(db, kind="digest", version=1)  # same version, other kind
    with pytest.raises(IntegrityError):
        _prompt(db, version=1)


def test_prompt_single_active_version_per_kind(db):
    _prompt(db, version=1, is_active=True)
    _prompt(db, version=2)  # inactive ones are unlimited
    _prompt(db, version=3)
    _prompt(db, kind="digest", version=1, is_active=True)  # other kind is independent

    with pytest.raises(IntegrityError):
        _prompt(db, version=4, is_active=True)


def test_prompt_active_can_be_switched(db):
    first = _prompt(db, version=1, is_active=True)
    second = _prompt(db, version=2)

    first.is_active = False
    db.flush()
    second.is_active = True
    db.flush()  # no conflict once the old one is off


def test_snapshot_prompt_id_optional_and_fk(db):
    prompt = _prompt(db)
    assert _snapshot(db, "1" * 64, prompt).prompt_id == prompt.id
    assert _snapshot(db, "2" * 64).prompt_id is None

    db.add(PromptSnapshot(hash="3" * 64, text="x", prompt_id=999999))
    with pytest.raises(IntegrityError):
        db.flush()


def test_extraction_defaults(db):
    row = _extraction(db, _post_in_db(db), _snapshot(db))
    db.refresh(row)

    assert row.is_current is True
    assert row.cost_usd == 0
    assert row.review is None
    assert row.quote_ok_share is None
    assert row.created_at.tzinfo is not None


def test_extraction_requires_post(db):
    snapshot = _snapshot(db)

    db.add(Extraction(post_id=999999, snapshot_hash=snapshot.hash, model="m", data={}))
    with pytest.raises(IntegrityError):
        db.flush()


def test_extraction_requires_snapshot(db):
    post = _post_in_db(db)

    db.add(Extraction(post_id=post.id, snapshot_hash="missing", model="m", data={}))
    with pytest.raises(IntegrityError):
        db.flush()


def test_extraction_review_check(db):
    post, snapshot = _post_in_db(db), _snapshot(db)
    _extraction(db, post, snapshot, is_current=False, review="ok")
    _extraction(db, post, snapshot, is_current=False, review="wrong", review_note="bad")

    with pytest.raises(IntegrityError):
        _extraction(db, post, snapshot, is_current=False, review="maybe")


def test_extraction_single_current_per_post(db):
    post, snapshot = _post_in_db(db), _snapshot(db)
    old = _extraction(db, post, snapshot, is_current=False)
    _extraction(db, post, snapshot, is_current=False)  # many old ones are fine
    current = _extraction(db, post, snapshot)
    other = _extraction(db, _post_in_db(db, msg_id=2), snapshot)  # other post is independent
    assert current.is_current and other.is_current and not old.is_current

    with pytest.raises(IntegrityError):
        _extraction(db, post, snapshot)  # second current for the same post


def test_extraction_current_can_be_replaced(db):
    post, snapshot = _post_in_db(db), _snapshot(db)
    first = _extraction(db, post, snapshot)

    first.is_current = False
    db.flush()
    second = _extraction(db, post, snapshot)

    assert second.is_current


def _forecast(db, extraction, claim="c1", **kwargs) -> Forecast:
    row = Forecast(
        post_id=extraction.post_id,
        extraction_id=extraction.id,
        claim_local_id=claim,
        text="prediction",
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def test_forecast_defaults_and_deadline(db):
    extraction = _extraction(db, _post_in_db(db), _snapshot(db))
    row = _forecast(db, extraction, deadline=date(2027, 5, 31), deadline_text="by spring")
    db.refresh(row)

    assert row.outcome is None
    assert row.resolved_at is None
    assert row.deadline == date(2027, 5, 31)
    assert row.created_at.tzinfo is not None


def test_forecast_outcome_check(db):
    extraction = _extraction(db, _post_in_db(db), _snapshot(db))
    for index, outcome in enumerate(("yes", "no", "void", None)):
        _forecast(db, extraction, claim=f"c{index}", outcome=outcome)

    with pytest.raises(IntegrityError):
        _forecast(db, extraction, claim="c9", outcome="maybe")


def test_forecast_unique_per_extraction_claim(db):
    post, snapshot = _post_in_db(db), _snapshot(db)
    first = _extraction(db, post, snapshot, is_current=False)
    second = _extraction(db, post, snapshot)
    _forecast(db, first)
    _forecast(db, second)  # same claim id in a re-extraction is fine

    with pytest.raises(IntegrityError):
        _forecast(db, first)


def test_forecast_requires_extraction(db):
    post = _post_in_db(db)
    db.add(Forecast(post_id=post.id, extraction_id=999999, claim_local_id="c1", text="x"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_extraction_tables_indexes(migrated_db_url):
    engine = create_engine(migrated_db_url)
    inspector = inspect(engine)
    extraction_idx = {i["name"]: i for i in inspector.get_indexes("extractions")}
    prompt_idx = {i["name"]: i for i in inspector.get_indexes("prompts")}
    forecast_idx = {i["name"]: i for i in inspector.get_indexes("forecasts")}
    engine.dispose()

    assert extraction_idx["uq_extractions_current"]["unique"]
    assert prompt_idx["uq_prompts_active_kind"]["unique"]
    assert forecast_idx["ix_forecasts_deadline"]["column_names"] == ["deadline"]


def test_migration_0005_downgrades_to_0004():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0005")
        engine = create_engine(url)
        tables = set(inspect(engine).get_table_names())
        assert {"prompts", "prompt_snapshots", "extractions", "forecasts"} <= tables

        command.downgrade(config, "0004")
        tables = set(inspect(engine).get_table_names())
        assert tables.isdisjoint({"prompts", "prompt_snapshots", "extractions", "forecasts"})
        assert "llm_usage" in tables

        command.upgrade(config, "head")
        assert "forecasts" in set(inspect(engine).get_table_names())
        engine.dispose()


def _metric(db, code="m1", **kwargs) -> Metric:
    kwargs.setdefault("type", "boolean")
    row = Metric(code=code, name="Metric", instruction="do it", **kwargs)
    db.add(row)
    db.flush()
    return row


def _value(db, post, metric, version=1, value=True, **kwargs) -> MetricValue:
    row = MetricValue(
        post_id=post.id, metric_id=metric.id, metric_version=version, value=value, **kwargs
    )
    db.add(row)
    db.flush()
    return row


def test_starting_metrics_are_drafts(db):
    rows = {m.code: m for m in db.scalars(select(Metric))}

    assert set(rows) == {
        "tone",
        "argument_type",
        "has_primary_source",
        "country_needs",
        "sanctions_vs_russia_effective",
    }
    assert all(m.status == "draft" and m.version == 1 and m.history == [] for m in rows.values())
    assert all(m.applies_to == {"all": True} and m.instruction for m in rows.values())
    assert (rows["tone"].type, rows["tone"].params) == ("scale", {"min": -2, "max": 2})
    assert rows["argument_type"].type == "choice"
    assert rows["argument_type"].params["options"] == [
        "факты",
        "мнение",
        "ссылка на авторитет",
        "эмоции",
    ]
    assert rows["has_primary_source"].type == "boolean"
    assert rows["country_needs"].type == "list"
    sanctions = rows["sanctions_vs_russia_effective"]
    assert (sanctions.type, sanctions.params) == ("scale", {"min": -2, "max": 2})
    assert sanctions.group_name == "Позиции"
    assert rows["tone"].group_name is None


def test_metric_defaults(db):
    row = _metric(db)
    db.refresh(row)

    assert row.status == "draft"
    assert row.version == 1
    assert row.params == {}
    assert row.applies_to == {"all": True}
    assert row.history == []
    assert row.group_name is None
    assert row.updated_at.tzinfo is not None


def test_metric_code_unique(db):
    _metric(db, "dup")
    with pytest.raises(IntegrityError):
        _metric(db, "dup")


def test_metric_type_and_status_checks(db):
    for kind in ("number", "scale", "boolean", "choice", "text", "list"):
        _metric(db, f"t_{kind}", type=kind)
    for status in ("draft", "active", "off"):
        _metric(db, f"s_{status}", status=status)

    with pytest.raises(IntegrityError):
        _metric(db, "bad_type", type="weird")


def test_metric_status_check(db):
    with pytest.raises(IntegrityError):
        _metric(db, "bad_status", status="weird")


def test_metric_value_unique_per_post_metric_version(db):
    post, metric = _post_in_db(db), _metric(db)
    _value(db, post, metric, version=1)
    _value(db, post, metric, version=2)  # other version is fine
    _value(db, _post_in_db(db, msg_id=2), metric, version=1)  # other post is fine
    _value(db, post, _metric(db, "m2"), version=1)  # other metric is fine

    with pytest.raises(IntegrityError):
        _value(db, post, metric, version=1)


def test_metric_value_extraction_optional_and_fk(db):
    post, metric = _post_in_db(db), _metric(db)
    extraction = _extraction(db, post, _snapshot(db))

    assert _value(db, post, metric, version=1, extraction_id=extraction.id).value is True
    assert _value(db, post, metric, version=2, value={"a": [1]}).extraction_id is None

    with pytest.raises(IntegrityError):
        _value(db, post, metric, version=3, extraction_id=999999)


def test_metric_value_requires_post_and_metric(db):
    post, metric = _post_in_db(db), _metric(db)
    db.add(MetricValue(post_id=999999, metric_id=metric.id, metric_version=1, value=1))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    post, metric = _post_in_db(db), _metric(db)
    db.add(MetricValue(post_id=post.id, metric_id=999999, metric_version=1, value=1))
    with pytest.raises(IntegrityError):
        db.flush()


def test_migration_0006_downgrades_to_0005():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0006")
        engine = create_engine(url)
        assert {"metrics", "metric_values"} <= set(inspect(engine).get_table_names())

        command.downgrade(config, "0005")
        tables = set(inspect(engine).get_table_names())
        assert tables.isdisjoint({"metrics", "metric_values"})
        assert "extractions" in tables

        command.upgrade(config, "head")
        with engine.connect() as conn:
            count = conn.execute(text("SELECT count(*) FROM metrics")).scalar_one()
        assert count == 5
        engine.dispose()


def _run(db, metric, **kwargs) -> MetricRun:
    row = MetricRun(metric_id=metric.id, metric_version=1, **kwargs)
    db.add(row)
    db.flush()
    return row


def test_metric_run_defaults(db):
    row = _run(db, _metric(db))
    db.refresh(row)

    assert row.status == "pending"
    assert (row.done, row.total, row.cost_usd) == (0, 0, 0)
    assert row.values_saved == 0
    assert (row.cursor_date, row.cursor_post_id) == (None, None)
    assert row.channel_ids == []
    assert row.since is None
    assert row.created_at.tzinfo is not None


def test_metric_run_stores_channels_and_since(db):
    row = _run(db, _metric(db), channel_ids=[1, 2], since=date(2026, 1, 1), total=40)
    db.refresh(row)

    assert row.channel_ids == [1, 2]
    assert row.since == date(2026, 1, 1)
    assert row.total == 40


def test_metric_run_cursor_saved_and_read(db):
    when = datetime(2026, 3, 5, 12, 30, tzinfo=UTC)
    row = _run(db, _metric(db), cursor_date=when, cursor_post_id=77, values_saved=12, done=20)
    db.expire(row)

    assert row.cursor_date == when
    assert row.cursor_post_id == 77
    assert (row.done, row.values_saved) == (20, 12)


def test_migration_0013_adds_cursor_columns_and_downgrades_to_0012():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0012")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO metrics (code, name, instruction, type) "
                    "VALUES ('m', 'm', 'i', 'number')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO metric_runs (metric_id, metric_version, done) "
                    "SELECT id, 1, 5 FROM metrics WHERE code = 'm'"
                )
            )
        command.upgrade(config, "0013")
        with engine.connect() as conn:
            old = conn.execute(
                text("SELECT done, values_saved, cursor_date, cursor_post_id FROM metric_runs")
            ).one()
        assert tuple(old) == (5, 0, None, None)  # old rows get values_saved = 0
        columns = {c["name"]: c for c in inspect(engine).get_columns("metric_runs")}
        assert {"cursor_date", "cursor_post_id", "values_saved"} <= set(columns)
        assert columns["cursor_date"]["nullable"] and columns["cursor_post_id"]["nullable"]
        assert not columns["values_saved"]["nullable"]

        command.downgrade(config, "0012")
        names = {c["name"] for c in inspect(engine).get_columns("metric_runs")}
        assert not {"cursor_date", "cursor_post_id", "values_saved"} & names

        command.upgrade(config, "head")
        assert "values_saved" in {c["name"] for c in inspect(engine).get_columns("metric_runs")}
        engine.dispose()


def test_migration_0015_adds_publishing_status_and_downgrades_to_0014():
    insert = text(
        "INSERT INTO drafts (digest_id, story_key, text, status) "
        "SELECT id, :key, 't', :status FROM digests LIMIT 1"
    )
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0014")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO digests (period_from, period_to, content) "
                    "VALUES (now(), now(), '{}'::jsonb)"
                )
            )
        # old check: no `publishing`
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(insert, {"key": "a", "status": "publishing"})

        command.upgrade(config, "0015")
        with engine.begin() as conn:
            conn.execute(insert, {"key": "a", "status": "publishing"})
            conn.execute(insert, {"key": "b", "status": "approved"})
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(insert, {"key": "c", "status": "weird"})

        # downgrade keeps the data: `publishing` becomes `approved`, the old check returns
        command.downgrade(config, "0014")
        with engine.connect() as conn:
            rows = dict(conn.execute(text("SELECT story_key, status FROM drafts")).all())
        assert rows == {"a": "approved", "b": "approved"}
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(insert, {"key": "d", "status": "publishing"})

        command.upgrade(config, "head")
        with engine.begin() as conn:
            conn.execute(insert, {"key": "e", "status": "publishing"})
        engine.dispose()


def test_draft_statuses_include_publishing():
    assert DRAFT_STATUSES == ("draft", "approved", "publishing", "published")


def test_metric_run_status_check(db):
    metric = _metric(db)
    for status in ("pending", "running", "done", "stopped"):
        _run(db, metric, status=status)

    with pytest.raises(IntegrityError):
        _run(db, metric, status="weird")


def test_metric_run_requires_metric(db):
    db.add(MetricRun(metric_id=999999, metric_version=1))
    with pytest.raises(IntegrityError):
        db.flush()


def test_migration_0007_downgrades_to_0006():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0007")
        engine = create_engine(url)
        assert "metric_runs" in set(inspect(engine).get_table_names())

        command.downgrade(config, "0006")
        tables = set(inspect(engine).get_table_names())
        assert "metric_runs" not in tables
        assert "metrics" in tables

        command.upgrade(config, "head")
        assert "metric_runs" in set(inspect(engine).get_table_names())
        engine.dispose()


def test_digest_defaults_and_content(db):
    row = Digest(
        period_from=datetime(2026, 1, 1, tzinfo=UTC),
        period_to=datetime(2026, 1, 2, tzinfo=UTC),
        content={"stories": [{"key": "a", "title": "Сюжет"}]},
    )
    db.add(row)
    db.flush()
    db.refresh(row)

    assert row.content["stories"][0]["title"] == "Сюжет"
    assert row.sent_at is None
    assert row.cost_usd == 0
    assert row.created_at.tzinfo is not None


def test_digest_requires_period_and_content(db):
    db.add(Digest(content={"stories": []}))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    db.add(
        Digest(
            period_from=datetime(2026, 1, 1, tzinfo=UTC), period_to=datetime(2026, 1, 2, tzinfo=UTC)
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()


def test_digest_created_at_index_exists(db):
    indexes = {i["name"] for i in inspect(db.get_bind()).get_indexes("digests")}

    assert "ix_digests_created_at" in indexes


def test_migration_0008_downgrades_to_0007():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0008")
        engine = create_engine(url)
        assert "digests" in set(inspect(engine).get_table_names())

        command.downgrade(config, "0007")
        tables = set(inspect(engine).get_table_names())
        assert "digests" not in tables
        assert "metric_runs" in tables

        command.upgrade(config, "head")
        assert "digests" in set(inspect(engine).get_table_names())
        engine.dispose()


def test_channel_review_columns_defaults(db):
    channel = _channel(db)
    db.refresh(channel)

    assert channel.analyze_only is False
    assert channel.quick is None
    assert channel.profile is None
    assert channel.profile_text is None
    assert channel.profile_updated_at is None
    assert channel.profile_verdict is None


def test_channel_review_status_and_quick_result(db):
    channel = _channel(db, status="review", analyze_only=True)
    channel.quick = {"role": "Аналитик", "counts": {"1": 120, "3": 400}}
    db.flush()
    db.refresh(channel)

    assert channel.status == "review"
    assert channel.analyze_only is True
    assert channel.quick["counts"]["3"] == 400


def test_channel_profile_columns(db):
    channel = _channel(db)
    channel.profile = {"posts_per_day": 2.5}
    channel.profile_text = "Профиль"
    channel.profile_updated_at = datetime(2026, 1, 1, tzinfo=UTC)
    channel.profile_verdict = "partial"
    db.flush()
    db.refresh(channel)

    assert channel.profile["posts_per_day"] == 2.5
    assert channel.profile_text == "Профиль"
    assert channel.profile_updated_at.tzinfo is not None
    assert channel.profile_verdict == "partial"


@pytest.mark.parametrize("verdict", ["confirmed", "partial", "not_confirmed", None])
def test_channel_profile_verdict_allowed(db, verdict):
    channel = _channel(db, profile_verdict=verdict)
    db.refresh(channel)

    assert channel.profile_verdict == verdict


def test_channel_profile_verdict_check(db):
    with pytest.raises(IntegrityError):
        _channel(db, profile_verdict="maybe")


def test_migration_0009_downgrades_to_0008():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0009")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO channels (username, status) VALUES ('a', 'review')"))
            conn.execute(text("INSERT INTO channels (username, status) VALUES ('b', 'active')"))
        columns = {c["name"] for c in inspect(engine).get_columns("channels")}
        assert {"analyze_only", "quick", "profile", "profile_verdict"} <= columns

        command.downgrade(config, "0008")
        columns = {c["name"] for c in inspect(engine).get_columns("channels")}
        assert not {"analyze_only", "quick", "profile", "profile_text"} & columns
        with engine.connect() as conn:
            statuses = dict(conn.execute(text("SELECT username, status FROM channels")).all())
        assert statuses == {"a": "rejected", "b": "active"}
        with engine.begin() as conn, pytest.raises(IntegrityError):
            conn.execute(text("INSERT INTO channels (username, status) VALUES ('c', 'review')"))

        command.upgrade(config, "head")
        columns = {c["name"] for c in inspect(engine).get_columns("channels")}
        assert "profile_updated_at" in columns
        engine.dispose()


def _digest(db) -> Digest:
    row = Digest(
        period_from=datetime(2026, 1, 1, tzinfo=UTC),
        period_to=datetime(2026, 1, 2, tzinfo=UTC),
        content={"stories": [{"key": "a"}]},
    )
    db.add(row)
    db.flush()
    return row


def test_draft_defaults(db):
    digest = _digest(db)
    row = Draft(digest_id=digest.id, story_key="a", text="Черновик")
    db.add(row)
    db.flush()
    db.refresh(row)

    assert row.status == "draft"
    assert row.published_msg_id is None
    assert row.created_at.tzinfo is not None
    assert row.updated_at.tzinfo is not None


def test_draft_several_per_story_allowed(db):
    digest = _digest(db)
    db.add_all([Draft(digest_id=digest.id, story_key="a", text=t) for t in ("one", "two")])
    db.flush()

    assert db.scalar(select(func.count()).select_from(Draft)) == 2


@pytest.mark.parametrize("status", ["draft", "approved", "published"])
def test_draft_status_allowed(db, status):
    digest = _digest(db)
    row = Draft(digest_id=digest.id, story_key="a", text="x", status=status, published_msg_id=7)
    db.add(row)
    db.flush()
    db.refresh(row)

    assert row.status == status
    assert row.published_msg_id == 7


def test_draft_status_check(db):
    digest = _digest(db)
    db.add(Draft(digest_id=digest.id, story_key="a", text="x", status="sent"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_draft_requires_digest(db):
    db.add(Draft(digest_id=999999, story_key="a", text="x"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_draft_requires_story_key_and_text(db):
    digest = _digest(db)
    db.add(Draft(digest_id=digest.id, text="x"))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    digest = _digest(db)
    db.add(Draft(digest_id=digest.id, story_key="a"))
    with pytest.raises(IntegrityError):
        db.flush()


def test_draft_updated_at_changes_on_edit(db):
    digest = _digest(db)
    row = Draft(digest_id=digest.id, story_key="a", text="x")
    db.add(row)
    db.flush()
    db.execute(
        text("UPDATE drafts SET updated_at = '2026-01-01+00' WHERE id = :id"), {"id": row.id}
    )
    db.refresh(row)
    assert row.updated_at == datetime(2026, 1, 1, tzinfo=UTC)

    row.text = "edited"
    db.flush()
    db.refresh(row)

    assert row.updated_at > datetime(2026, 6, 1, tzinfo=UTC)


def test_draft_indexes_exist(db):
    indexes = {i["name"] for i in inspect(db.get_bind()).get_indexes("drafts")}

    assert {"ix_drafts_digest", "ix_drafts_status"} <= indexes


def test_migration_0010_downgrades_to_0009():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0010")
        engine = create_engine(url)
        assert "drafts" in set(inspect(engine).get_table_names())

        command.downgrade(config, "0009")
        tables = set(inspect(engine).get_table_names())
        assert "drafts" not in tables
        assert "digests" in tables

        command.upgrade(config, "head")
        assert "drafts" in set(inspect(engine).get_table_names())
        engine.dispose()


def _account(db, title="acc", phone=None, **kwargs) -> TgAccount:
    row = TgAccount(title=title, api_id=1, api_hash_enc="x", phone=phone, **kwargs)
    db.add(row)
    db.flush()
    return row


def _bot(db, title="bot") -> TgBot:
    row = TgBot(title=title, token_enc="t")
    db.add(row)
    db.flush()
    return row


def _target(db, bot, kind="publish", chat_id="-100", **kwargs) -> TgTarget:
    row = TgTarget(kind=kind, chat_id=chat_id, title="t", bot_id=bot.id, **kwargs)
    db.add(row)
    db.flush()
    return row


def test_tg_account_defaults(db):
    row = _account(db)
    db.refresh(row)

    assert (row.status, row.is_active) == ("new", False)
    assert row.phone is None and row.session_enc is None and row.login_state_enc is None
    assert row.me is None and row.last_check_at is None and row.last_error is None
    assert row.created_at.tzinfo is not None


@pytest.mark.parametrize(
    "status", ["new", "code_sent", "password_needed", "authorized", "error", "disabled"]
)
def test_tg_account_status_allowed(db, status):
    assert _account(db, status=status).status == status


def test_tg_account_status_check(db):
    with pytest.raises(IntegrityError):
        _account(db, status="bogus")


def test_tg_account_single_active(db):
    _account(db, title="a", phone="+1", is_active=True)
    _account(db, title="b", phone="+2")  # inactive ones are unlimited
    _account(db, title="c", phone="+3")

    with pytest.raises(IntegrityError):
        _account(db, title="d", phone="+4", is_active=True)


def test_tg_account_phone_unique_but_null_allowed(db):
    _account(db, title="a")
    _account(db, title="b")  # NULL phones do not conflict
    _account(db, title="c", phone="+995")

    with pytest.raises(IntegrityError):
        _account(db, title="d", phone="+995")


def test_tg_bot_defaults(db):
    row = _bot(db)
    db.refresh(row)

    assert row.username is None
    assert row.created_at.tzinfo is not None


def test_tg_target_defaults(db):
    row = _target(db, _bot(db))
    db.refresh(row)

    assert row.is_default is False
    assert row.checked_at is None and row.check_result is None
    assert row.created_at.tzinfo is not None


@pytest.mark.parametrize("kind", ["publish", "notify"])
def test_tg_target_kind_allowed(db, kind):
    assert _target(db, _bot(db), kind=kind).kind == kind


def test_tg_target_kind_check(db):
    with pytest.raises(IntegrityError):
        _target(db, _bot(db), kind="other")


def test_tg_target_kind_chat_unique(db):
    bot = _bot(db)
    _target(db, bot, kind="publish", chat_id="-1")
    _target(db, bot, kind="notify", chat_id="-1")  # other kind is independent
    _target(db, bot, kind="publish", chat_id="-2")

    with pytest.raises(IntegrityError):
        _target(db, bot, kind="publish", chat_id="-1")


def test_tg_target_single_default_publish(db):
    bot = _bot(db)
    _target(db, bot, chat_id="-1", is_default=True)
    _target(db, bot, chat_id="-2")  # non-default ones are unlimited
    _target(db, bot, chat_id="-3")

    with pytest.raises(IntegrityError):
        _target(db, bot, chat_id="-4", is_default=True)


def test_tg_target_default_only_for_publish(db):
    with pytest.raises(IntegrityError):
        _target(db, _bot(db), kind="notify", is_default=True)


def test_tg_target_requires_existing_bot(db):
    with pytest.raises(IntegrityError):
        db.add(TgTarget(kind="publish", chat_id="-1", title="t", bot_id=999999))
        db.flush()


def test_tg_bot_delete_restricted_while_used(db):
    bot = _bot(db)
    _target(db, bot)

    with pytest.raises(IntegrityError):
        db.execute(text("DELETE FROM tg_bots WHERE id = :id"), {"id": bot.id})


def test_tg_bot_delete_allowed_without_targets(db):
    bot = _bot(db)
    db.execute(text("DELETE FROM tg_bots WHERE id = :id"), {"id": bot.id})

    assert db.scalar(select(func.count()).select_from(TgBot)) == 0


def test_draft_target_id_defaults_to_null_and_set_null_on_delete(db):
    digest = _digest(db)
    target = _target(db, _bot(db))
    plain = Draft(digest_id=digest.id, story_key="a", text="x")
    linked = Draft(digest_id=digest.id, story_key="a", text="y", target_id=target.id)
    db.add_all([plain, linked])
    db.flush()
    assert plain.target_id is None and linked.target_id == target.id

    db.execute(text("DELETE FROM tg_targets WHERE id = :id"), {"id": target.id})
    db.refresh(linked)

    assert linked.target_id is None  # history stays, the link is cleared


def test_draft_target_id_requires_existing_target(db):
    digest = _digest(db)
    with pytest.raises(IntegrityError):
        db.add(Draft(digest_id=digest.id, story_key="a", text="x", target_id=999999))
        db.flush()


def test_tg_indexes_exist(db):
    inspector = inspect(db.get_bind())

    accounts = {i["name"] for i in inspector.get_indexes("tg_accounts")}
    targets = {i["name"] for i in inspector.get_indexes("tg_targets")}
    assert {"uq_tg_accounts_active", "uq_tg_accounts_phone"} <= accounts
    assert {"uq_tg_targets_kind_chat", "uq_tg_targets_default_publish"} <= targets


def test_migration_0014_adds_telegram_tables_and_downgrades_to_0013():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0013")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO digests (period_from, period_to, content) "
                    "VALUES (now(), now(), '{\"stories\": []}')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO drafts (digest_id, story_key, text) "
                    "SELECT id, 'a', 'old draft' FROM digests"
                )
            )
        command.upgrade(config, "0014")
        tables = set(inspect(engine).get_table_names())
        assert {"tg_accounts", "tg_bots", "tg_targets"} <= tables
        with engine.connect() as conn:
            old = conn.execute(text("SELECT text, target_id FROM drafts")).one()
        assert tuple(old) == ("old draft", None)  # old drafts have no target

        command.downgrade(config, "0013")
        tables = set(inspect(engine).get_table_names())
        assert not {"tg_accounts", "tg_bots", "tg_targets"} & tables
        columns = {c["name"] for c in inspect(engine).get_columns("drafts")}
        assert "target_id" not in columns
        assert "old draft" in {
            r[0] for r in engine.connect().execute(text("SELECT text FROM drafts"))
        }

        command.upgrade(config, "head")
        assert "target_id" in {c["name"] for c in inspect(engine).get_columns("drafts")}
        engine.dispose()


_PRICES = {"input": 1, "input_cached": 0.1, "output": 2, "peak_multiplier": 3}


def _provider(db, name="Other", kind="openai_compat") -> LlmProvider:
    provider = LlmProvider(name=name, kind=kind, base_url="https://api.example.com/v1")
    db.add(provider)
    db.flush()
    return provider


def _llm_model(db, provider, model_name="m1") -> LlmModel:
    model = LlmModel(
        provider_id=provider.id, model_name=model_name, label=model_name, prices=_PRICES
    )
    db.add(model)
    db.flush()
    return model


def _usage(db, **kwargs) -> LlmUsage:
    row = LlmUsage(purpose="extraction", priority="daily", model="x", **kwargs)
    db.add(row)
    db.flush()
    return row


def test_llm_seed_on_clean_database(db):
    provider = db.scalars(select(LlmProvider)).one()
    model = db.scalars(select(LlmModel)).one()

    assert (provider.name, provider.kind, provider.base_url) == (
        "DeepSeek",
        "deepseek",
        "https://api.deepseek.com",
    )
    assert provider.api_key_enc is None and provider.is_enabled
    assert provider.last_check_at is None and provider.updated_at is not None
    assert (model.provider_id, model.model_name, model.label) == (
        provider.id,
        "deepseek-flash",
        "DeepSeek Flash",
    )
    assert model.json_mode and model.is_enabled and model.max_output_tokens is None
    assert model.prices == {
        "input": 0.15,
        "input_cached": 0.003,
        "output": 0.60,
        "peak_multiplier": 2,
    }
    assert model.peak_hours_utc == [[1, 4], [6, 10]]
    routes = db.get(Setting, "llm_routes").value
    assert routes == {
        "default": model.id,
        "extraction": None,
        "metric_run": None,
        "digest": None,
        "draft": None,
        "channel_quick": None,
        "profile": None,
    }


def test_llm_provider_kind_check(db):
    assert LLM_PROVIDER_KINDS == ("deepseek", "openai_compat")
    _provider(db, "A", "deepseek")
    _provider(db, "B", "openai_compat")

    with pytest.raises(IntegrityError):
        _provider(db, "C", "weird")


def test_llm_provider_name_unique(db):
    _provider(db, "Same")

    with pytest.raises(IntegrityError):
        _provider(db, "Same")


def test_llm_model_unique_per_provider(db):
    first = _provider(db, "A")
    second = _provider(db, "B")
    _llm_model(db, first, "m")
    _llm_model(db, second, "m")  # same name under another provider is fine

    with pytest.raises(IntegrityError):
        _llm_model(db, first, "m")


def test_llm_model_defaults(db):
    provider = _provider(db)
    model = LlmModel(provider_id=provider.id, model_name="m", label="M", prices=_PRICES)
    db.add(model)
    db.flush()
    db.refresh(model)

    assert model.peak_hours_utc == []
    assert model.json_mode and model.is_enabled
    assert model.note is None and model.max_output_tokens is None


def test_llm_provider_with_models_is_not_deleted(db):
    provider = _provider(db)
    _llm_model(db, provider)

    with pytest.raises(IntegrityError):
        db.execute(text("DELETE FROM llm_providers WHERE id = :id"), {"id": provider.id})


def test_llm_usage_model_id_set_null_on_model_delete(db):
    model = _llm_model(db, _provider(db))
    row = _usage(db, model_id=model.id)
    plain = _usage(db)
    assert plain.model_id is None

    db.execute(text("DELETE FROM llm_models WHERE id = :id"), {"id": model.id})
    db.expire(row)

    assert row.model_id is None


def test_llm_usage_model_id_requires_model(db):
    with pytest.raises(IntegrityError):
        _usage(db, model_id=999999)


def _llm_state(url):
    engine = create_engine(url)
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT model, model_id FROM llm_usage ORDER BY id")).all()
        model = conn.execute(
            text(
                "SELECT id, prices, peak_hours_utc FROM llm_models "
                "WHERE model_name = 'deepseek-flash'"
            )
        ).one()
    engine.dispose()
    return rows, model


def _seed_usage_0015(engine, prices, peaks):
    with engine.begin() as conn:
        for key, value in (("llm_prices", prices), ("peak_hours_utc", peaks)):
            conn.execute(
                text("UPDATE settings SET value = CAST(:v AS jsonb) WHERE key = :k"),
                {"k": key, "v": json.dumps(value)},
            )
        for model in ("deepseek-flash", "other-model"):
            conn.execute(
                text(
                    "INSERT INTO llm_usage (purpose, priority, model) "
                    "VALUES ('extraction', 'daily', :m)"
                ),
                {"m": model},
            )


def test_migration_0016_backfills_usage_and_takes_prices_from_settings():
    prices = {"input": 0.5, "input_cached": 0.05, "output": 1.5, "peak_multiplier": 4}
    peaks = [[2, 3]]
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0015")
        engine = create_engine(url)
        _seed_usage_0015(engine, prices, peaks)
        command.upgrade(config, "0016")

        rows, model = _llm_state(url)
        assert rows[0][0] == "deepseek-flash" and rows[0][1] == model[0]
        assert rows[1][0] == "other-model" and rows[1][1] is None
        assert model[1] == prices and model[2] == peaks
        engine.dispose()


def test_migration_0016_uses_fallback_prices_when_settings_are_broken():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0015")
        engine = create_engine(url)
        _seed_usage_0015(engine, "broken", "broken")
        command.upgrade(config, "0016")

        _rows, model = _llm_state(url)
        assert model[1] == {
            "input": 0.15,
            "input_cached": 0.003,
            "output": 0.60,
            "peak_multiplier": 2,
        }
        assert model[2] == [[1, 4], [6, 10]]
        engine.dispose()


def test_migration_0016_keeps_existing_llm_routes():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0015")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO settings (key, value) VALUES ('llm_routes', '{\"default\": 7}')")
            )
        command.upgrade(config, "0016")
        with engine.connect() as conn:
            value = conn.execute(
                text("SELECT value FROM settings WHERE key = 'llm_routes'")
            ).scalar()
        assert value == {"default": 7}
        engine.dispose()


def test_migration_0016_downgrades_to_0015_and_returns():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "head")
        engine = create_engine(url)
        assert {"llm_providers", "llm_models"} <= set(inspect(engine).get_table_names())

        command.downgrade(config, "0015")
        assert not {"llm_providers", "llm_models"} & set(inspect(engine).get_table_names())
        assert "model_id" not in {c["name"] for c in inspect(engine).get_columns("llm_usage")}
        with engine.connect() as conn:
            keys = {r[0] for r in conn.execute(text("SELECT key FROM settings"))}
        assert "llm_routes" not in keys
        assert {"llm_prices", "peak_hours_utc"} <= keys  # the old settings stay

        command.upgrade(config, "head")
        assert "model_id" in {c["name"] for c in inspect(engine).get_columns("llm_usage")}
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM llm_models")).scalar() == 1
        engine.dispose()


def test_gold_item_defaults_and_post_unique(db):
    post = _post(_channel(db), 1, "text")
    db.add(post)
    db.flush()
    item = GoldItem(post_id=post.id)
    db.add(item)
    db.flush()
    db.refresh(item)

    assert item.data == {} and item.note is None
    assert item.created_at is not None and item.updated_at is not None

    db.add(GoldItem(post_id=post.id, data={"summary": "x"}))
    with pytest.raises(IntegrityError):
        db.flush()


def test_gold_item_requires_post(db):
    db.add(GoldItem(post_id=999999))

    with pytest.raises(IntegrityError):
        db.flush()


def test_gold_run_defaults_and_model_set_null_on_delete(db):
    prompt = _prompt(db)
    model = _llm_model(db, _provider(db))
    run = GoldRun(prompt_id=prompt.id, model_id=model.id, model="m1")
    db.add(run)
    db.flush()
    db.refresh(run)

    assert (run.items, run.scores, run.cost_usd) == (0, {}, 0)
    assert run.created_at is not None

    db.execute(text("DELETE FROM llm_models WHERE id = :id"), {"id": model.id})
    db.expire(run)

    assert run.model_id is None and run.model == "m1"


def test_gold_run_requires_prompt(db):
    db.add(GoldRun(prompt_id=999999, model="m1"))

    with pytest.raises(IntegrityError):
        db.flush()


def test_migration_0017_downgrades_to_0016_and_returns():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "head")
        engine = create_engine(url)
        assert {"gold_items", "gold_runs"} <= set(inspect(engine).get_table_names())
        unique = {u["name"] for u in inspect(engine).get_unique_constraints("gold_items")}
        assert "uq_gold_items_post" in unique

        command.downgrade(config, "0016")
        assert not {"gold_items", "gold_runs"} & set(inspect(engine).get_table_names())
        assert {"llm_models", "prompts"} <= set(inspect(engine).get_table_names())

        command.upgrade(config, "head")
        assert {"gold_items", "gold_runs"} <= set(inspect(engine).get_table_names())
        engine.dispose()


def _topics_value(engine):
    with engine.connect() as conn:
        return conn.execute(text("SELECT value FROM settings WHERE key = 'topics'")).scalar()


def test_migration_0018_seeds_topics_and_adds_forecast_columns(db):
    columns = {c["name"]: c for c in inspect(db.get_bind()).get_columns("forecasts")}
    assert columns["condition"]["nullable"] and columns["hedge"]["nullable"]

    value = db.execute(text("SELECT value FROM settings WHERE key = 'topics'")).scalar()
    assert [t["code"] for t in value] == list(topic_codes(DEFAULT_TOPICS))
    assert all(set(t) == {"code", "title", "hint"} for t in value)
    assert all(t["title"] and t["hint"] for t in value)
    assert not any(t["hint"].endswith((";", ".")) for t in value)


def test_migration_0018_keeps_existing_topics_and_downgrades_to_0017():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0017")
        engine = create_engine(url)
        custom = json.dumps([{"code": "x", "title": "X", "hint": "h"}])
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO settings (key, value) VALUES ('topics', CAST(:v AS jsonb))"),
                {"v": custom},
            )
        command.upgrade(config, "head")
        assert _topics_value(engine) == [{"code": "x", "title": "X", "hint": "h"}]

        command.downgrade(config, "0017")
        names = {c["name"] for c in inspect(engine).get_columns("forecasts")}
        assert not {"condition", "hedge"} & names
        assert _topics_value(engine) is None

        command.upgrade(config, "head")
        names = {c["name"] for c in inspect(engine).get_columns("forecasts")}
        assert {"condition", "hedge"} <= names
        assert [t["code"] for t in _topics_value(engine)] == list(topic_codes(DEFAULT_TOPICS))
        engine.dispose()


def _load_migration_0019():
    path = (
        Path(__file__).resolve().parent.parent / "core/db/migrations/versions/0019_post_recheck.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0019", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HASH_SAMPLES = [
    "Ёлка «Привет» — мир",
    "  Он сказал: „да“ – и ушёл\n\n\tдалеко  ",
    'It\'s a "test" ‒ with−dashes and `ticks`',
    "ОДИН Два  три",
    "",
    "   \n\t ",
    None,
]


def test_migration_0019_text_hash_matches_store():
    module = _load_migration_0019()

    for sample in HASH_SAMPLES:
        assert module.migration_text_hash(sample) == text_hash(sample), repr(sample)
    assert module.migration_text_hash("Ёж") == module.migration_text_hash("  еж ")
    assert module.migration_text_hash("   ") is None


def test_migration_0019_columns_defaults_and_post_versions(db):
    posts = {c["name"]: c for c in inspect(db.get_bind()).get_columns("posts")}
    for name in (
        "reply_to_msg_id",
        "grouped_id",
        "media_kind",
        "reactions",
        "deleted_at",
        "text_changed_at",
        "text_hash",
    ):
        assert posts[name]["nullable"] and posts[name]["default"] is None
    assert "ix_posts_text_hash" in {i["name"] for i in inspect(db.get_bind()).get_indexes("posts")}
    channels = {c["name"]: c for c in inspect(db.get_bind()).get_columns("channels")}
    assert channels["last_recheck_at"]["nullable"]

    post = _post(_channel(db), 1, "text")
    db.add(post)
    db.flush()
    db.refresh(post)
    assert post.reply_to_msg_id is None and post.text_hash is None and post.deleted_at is None

    version = PostVersion(post_id=post.id, text="old")
    db.add(version)
    db.flush()
    db.refresh(version)
    assert version.edit_date is None and version.saved_at is not None
    indexes = {i["name"] for i in inspect(db.get_bind()).get_indexes("post_versions")}
    assert "ix_post_versions_post_id" in indexes


def test_post_version_requires_post(db):
    db.add(PostVersion(post_id=999999, text="old"))

    with pytest.raises(IntegrityError):
        db.flush()


def test_migration_0019_backfills_text_hash_and_downgrades_to_0018():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0018")
        engine = create_engine(url)
        with engine.begin() as conn:
            channel_id = conn.execute(
                text("INSERT INTO channels (tg_id, username) VALUES (1, 'c') RETURNING id")
            ).scalar()
            for msg_id, body in enumerate(["Ёлка «Привет» — мир", "   ", None, "Plain"], start=1):
                conn.execute(
                    text(
                        "INSERT INTO posts (channel_id, tg_msg_id, date, text) "
                        "VALUES (:c, :m, now(), :t)"
                    ),
                    {"c": channel_id, "m": msg_id, "t": body},
                )

        command.upgrade(config, "head")
        with engine.connect() as conn:
            hashes = dict(conn.execute(text("SELECT tg_msg_id, text_hash FROM posts")).all())
        assert hashes[1] == text_hash("Ёлка «Привет» — мир")
        assert hashes[2] is None and hashes[3] is None
        assert hashes[4] == text_hash("Plain")

        command.downgrade(config, "0018")
        names = {c["name"] for c in inspect(engine).get_columns("posts")}
        assert (
            not {
                "reply_to_msg_id",
                "grouped_id",
                "media_kind",
                "reactions",
                "deleted_at",
                "text_changed_at",
                "text_hash",
            }
            & names
        )
        assert "post_versions" not in inspect(engine).get_table_names()
        assert "ix_posts_text_hash" not in {i["name"] for i in inspect(engine).get_indexes("posts")}
        assert "last_recheck_at" not in {c["name"] for c in inspect(engine).get_columns("channels")}
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM posts")).scalar() == 4

        command.upgrade(config, "head")
        assert "post_versions" in inspect(engine).get_table_names()
        engine.dispose()


def test_migration_0020_links_origins_and_downgrades_to_0019():
    long_a = "Длинный текст оригинала. " * 10  # well over 200 chars
    short = "Короткий повтор"
    day = 24 * 3600

    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0019")
        engine = create_engine(url)
        ids: dict[str, int] = {}

        def add_channel(conn, tg_id):
            return conn.execute(
                text("INSERT INTO channels (tg_id, username) VALUES (:t, :u) RETURNING id"),
                {"t": tg_id, "u": f"c{tg_id}"},
            ).scalar()

        def add_post(conn, key, channel_id, msg_id, age_days, body, fwd=None):
            ids[key] = conn.execute(
                text(
                    "INSERT INTO posts (channel_id, tg_msg_id, date, text, text_hash, "
                    "fwd_from_chat_id, fwd_from_msg_id) VALUES (:c, :m, "
                    "now() - make_interval(secs => :age), :t, :h, :fc, :fm) RETURNING id"
                ),
                {
                    "c": channel_id,
                    "m": msg_id,
                    "age": age_days * day,
                    "t": body,
                    "h": text_hash(body),
                    "fc": fwd[0] if fwd else None,
                    "fm": fwd[1] if fwd else None,
                },
            ).scalar()

        with engine.begin() as conn:
            ch_a, ch_b, ch_c = (add_channel(conn, n) for n in (1001, 1002, 1003))
            # (a) forward from a channel in the database, chain C -> B -> A
            add_post(conn, "orig", ch_a, 10, 20, "Оригинал для пересылки")
            add_post(conn, "fwd_b", ch_b, 20, 19, "Оригинал для пересылки", fwd=(1001, 10))
            add_post(conn, "fwd_c", ch_c, 30, 18, "Оригинал для пересылки", fwd=(1002, 20))
            # (b) long repost three days later
            add_post(conn, "long_a", ch_a, 11, 10, long_a)
            add_post(conn, "long_b", ch_b, 21, 7, long_a)
            # a long repost of the same hash: root is the earliest one, not the nearest
            add_post(conn, "long_c", ch_c, 31, 6, long_a)
            # short repeat: no link
            add_post(conn, "short_a", ch_a, 12, 10, short)
            add_post(conn, "short_b", ch_b, 22, 9, short)
            # long repeat older than 7 days: no link
            add_post(conn, "old_a", ch_a, 13, 30, long_a + " old")
            add_post(conn, "old_b", ch_b, 23, 20, long_a + " old")
            # long repeat in the same channel: no link
            add_post(conn, "same_a", ch_a, 14, 5, long_a + " same")
            add_post(conn, "same_a2", ch_a, 15, 4, long_a + " same")

        command.upgrade(config, "0020")
        indexes = {i["name"] for i in inspect(engine).get_indexes("posts")}
        assert "ix_posts_origin_post_id" in indexes
        with engine.connect() as conn:
            origin = dict(conn.execute(text("SELECT id, origin_post_id FROM posts")).all())
        by_key = {key: origin[post_id] for key, post_id in ids.items()}

        assert by_key["orig"] is None
        assert by_key["fwd_b"] == ids["orig"]
        assert by_key["fwd_c"] == ids["orig"]  # chain compressed to the root
        assert by_key["long_a"] is None
        assert by_key["long_b"] == ids["long_a"]
        assert by_key["long_c"] == ids["long_a"]
        assert by_key["short_a"] is None and by_key["short_b"] is None
        assert by_key["old_a"] is None and by_key["old_b"] is None
        assert by_key["same_a"] is None and by_key["same_a2"] is None

        command.downgrade(config, "0019")
        assert "origin_post_id" not in {c["name"] for c in inspect(engine).get_columns("posts")}
        assert "ix_posts_origin_post_id" not in {
            i["name"] for i in inspect(engine).get_indexes("posts")
        }
        command.upgrade(config, "head")
        assert "origin_post_id" in {c["name"] for c in inspect(engine).get_columns("posts")}
        engine.dispose()


def test_migrations_0017_to_head_keep_p9_data_and_roundtrip():
    """P9 data (revision 0016) survives upgrade to head, downgrade to 0016 and upgrade again."""
    long_body = "Длинный текст, который переслали в другой канал. " * 6  # over 200 chars
    short_body = "Короткий повтор"
    old_data = {
        "summary": "Итог поста",
        "claims": [
            {"id": "c1", "text": "Нефть вырастет", "type": "forecast", "quote": "вырастет"},
        ],
        "numbers": [],
        "events": [],
    }
    old_content = {"stories": [{"key": "s1", "title": "Сюжет", "post_ids": [1]}]}

    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0016")
        engine = create_engine(url)
        ids: dict[str, int] = {}

        def add_post(conn, key, channel_id, msg_id, age_days, body, fwd=None):
            ids[key] = conn.execute(
                text(
                    "INSERT INTO posts (channel_id, tg_msg_id, date, text, "
                    "fwd_from_chat_id, fwd_from_msg_id) VALUES (:c, :m, "
                    "now() - make_interval(days => :age), :t, :fc, :fm) RETURNING id"
                ),
                {
                    "c": channel_id,
                    "m": msg_id,
                    "age": age_days,
                    "t": body,
                    "fc": fwd[0] if fwd else None,
                    "fm": fwd[1] if fwd else None,
                },
            ).scalar()

        with engine.begin() as conn:
            ch_a, ch_b = (
                conn.execute(
                    text("INSERT INTO channels (tg_id, username) VALUES (:t, :u) RETURNING id"),
                    {"t": n, "u": f"c{n}"},
                ).scalar()
                for n in (2001, 2002)
            )
            add_post(conn, "orig", ch_a, 1, 10, "Оригинал для пересылки")
            add_post(conn, "fwd", ch_b, 2, 9, "Оригинал для пересылки", fwd=(2001, 1))
            add_post(conn, "long_a", ch_a, 3, 5, long_body)
            add_post(conn, "long_b", ch_b, 4, 3, long_body)
            add_post(conn, "short_a", ch_a, 5, 5, short_body)
            add_post(conn, "short_b", ch_b, 6, 4, short_body)

            conn.execute(text("INSERT INTO prompt_snapshots (hash, text) VALUES ('h' , 'prefix')"))
            extraction_id = conn.execute(
                text(
                    "INSERT INTO extractions (post_id, snapshot_hash, model, data) "
                    "VALUES (:p, 'h', 'm', CAST(:d AS jsonb)) RETURNING id"
                ),
                {"p": ids["orig"], "d": json.dumps(old_data)},
            ).scalar()
            conn.execute(
                text(
                    "INSERT INTO forecasts (post_id, extraction_id, claim_local_id, text, "
                    "deadline, criterion) VALUES (:p, :e, 'c1', 'Нефть вырастет', "
                    "'2030-01-01', 'цена выше')"
                ),
                {"p": ids["orig"], "e": extraction_id},
            )
            digest_id = conn.execute(
                text(
                    "INSERT INTO digests (period_from, period_to, content) VALUES "
                    "(now() - interval '1 day', now(), CAST(:c AS jsonb)) RETURNING id"
                ),
                {"c": json.dumps(old_content)},
            ).scalar()

        def check_state():
            with engine.connect() as conn:
                posts = {
                    r.id: r
                    for r in conn.execute(
                        text("SELECT id, text, text_hash, origin_post_id FROM posts")
                    )
                }
                assert len(posts) == 6
                for key, post_id in ids.items():
                    body = posts[post_id].text
                    assert posts[post_id].text_hash == text_hash(body), key
                origin = {key: posts[post_id].origin_post_id for key, post_id in ids.items()}
                assert origin["orig"] is None and origin["long_a"] is None
                assert origin["fwd"] == ids["orig"]
                assert origin["long_b"] == ids["long_a"]
                assert origin["short_a"] is None and origin["short_b"] is None

                topics = conn.execute(
                    text("SELECT value FROM settings WHERE key = 'topics'")
                ).scalar()
                assert [t["code"] for t in topics] == list(topic_codes(DEFAULT_TOPICS))
                assert len(topics) == 6

                data = conn.execute(
                    text("SELECT data FROM extractions WHERE id = :i"), {"i": extraction_id}
                ).scalar()
                assert data == old_data
                forecast = conn.execute(
                    text("SELECT text, criterion, condition, hedge FROM forecasts")
                ).one()
                assert forecast.text == "Нефть вырастет" and forecast.criterion == "цена выше"
                assert forecast.condition is None and forecast.hedge is None
                content = conn.execute(
                    text("SELECT content FROM digests WHERE id = :i"), {"i": digest_id}
                ).scalar()
                assert content == old_content

        command.upgrade(config, "head")
        check_state()

        command.downgrade(config, "0016")
        names = {c["name"] for c in inspect(engine).get_columns("posts")}
        assert not {"text_hash", "origin_post_id"} & names
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM posts")).scalar() == 6
            assert conn.execute(text("SELECT count(*) FROM extractions")).scalar() == 1
            assert conn.execute(text("SELECT count(*) FROM forecasts")).scalar() == 1

        command.upgrade(config, "head")
        check_state()
        engine.dispose()


def test_migrations_0021_to_head_keep_p10_data_and_roundtrip():
    """P10 data (revision 0020) survives upgrade to head, downgrade to 0020 and upgrade again."""
    data = {"summary": "Итог", "claims": [{"id": "c1", "text": "Нефть вырастет"}]}

    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0020")
        engine = create_engine(url)
        with engine.begin() as conn:
            ch_a, ch_b = (
                conn.execute(
                    text("INSERT INTO channels (tg_id, username) VALUES (:t, :u) RETURNING id"),
                    {"t": n, "u": f"c{n}"},
                ).scalar()
                for n in (3001, 3002)
            )
            root = conn.execute(
                text(
                    "INSERT INTO posts (channel_id, tg_msg_id, date, text) "
                    "VALUES (:c, 1, now(), 'Оригинал') RETURNING id"
                ),
                {"c": ch_a},
            ).scalar()
            repost = conn.execute(
                text(
                    "INSERT INTO posts (channel_id, tg_msg_id, date, text, origin_post_id) "
                    "VALUES (:c, 2, now(), 'Оригинал', :o) RETURNING id"
                ),
                {"c": ch_b, "o": root},
            ).scalar()
            conn.execute(text("INSERT INTO prompt_snapshots (hash, text) VALUES ('h', 'prefix')"))
            extraction_id = conn.execute(
                text(
                    "INSERT INTO extractions (post_id, snapshot_hash, model, data) "
                    "VALUES (:p, 'h', 'm', CAST(:d AS jsonb)) RETURNING id"
                ),
                {"p": root, "d": json.dumps(data)},
            ).scalar()
            conn.execute(
                text(
                    "INSERT INTO forecasts (post_id, extraction_id, claim_local_id, text, "
                    "condition, hedge) VALUES (:p, :e, 'c1', 'Нефть вырастет', "
                    "'если ОПЕК сократит добычу', 'возможно')"
                ),
                {"p": root, "e": extraction_id},
            )
            content = {
                "stories": [
                    {
                        "key": "oil",
                        "title": "Нефть",
                        "positions": [{"channel_id": ch_a, "post_ids": [root]}],
                        "echo": [{"channel_id": ch_b, "post_id": repost}],
                    }
                ]
            }
            digest_id = conn.execute(
                text(
                    "INSERT INTO digests (period_from, period_to, content) VALUES "
                    "(now() - interval '1 day', now(), CAST(:c AS jsonb)) RETURNING id"
                ),
                {"c": json.dumps(content)},
            ).scalar()

        def check_state():
            with engine.connect() as conn:
                origin = dict(conn.execute(text("SELECT id, origin_post_id FROM posts")).all())
                assert origin == {root: None, repost: root}
                saved = conn.execute(
                    text("SELECT data FROM extractions WHERE id = :i"), {"i": extraction_id}
                ).scalar()
                assert saved == data
                forecast = conn.execute(text("SELECT condition, hedge FROM forecasts")).one()
                assert tuple(forecast) == ("если ОПЕК сократит добычу", "возможно")
                saved_content = conn.execute(
                    text("SELECT content FROM digests WHERE id = :i"), {"i": digest_id}
                ).scalar()
                assert saved_content == content
                assert conn.execute(text("SELECT count(*) FROM channels")).scalar() == 2

        command.upgrade(config, "head")
        check_state()
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT question_id, polarity, link_attempts, condition_void FROM forecasts")
            ).one()
            assert tuple(row) == (None, None, 0, False)
            no_side = conn.execute(text("SELECT count(*) FROM channels WHERE side_code IS NULL"))
            assert no_side.scalar() == 2
            digest = conn.execute(
                text("SELECT theses_at, theses_attempts, theses_error FROM digests")
            ).one()
            assert tuple(digest) == (None, 0, None)
            # the recent story of the digest is carried over into the new tables
            assert conn.execute(text("SELECT count(*) FROM stories")).scalar() == 1
            assert conn.execute(text("SELECT count(*) FROM questions")).scalar() == 0

        command.downgrade(config, "0020")
        tables = set(inspect(engine).get_table_names())
        assert not {"stories", "theses", "questions", "question_edges"} & tables
        assert "condition_void" not in {c["name"] for c in inspect(engine).get_columns("forecasts")}
        check_state()

        command.upgrade(config, "head")
        check_state()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM stories")).scalar() == 1
        engine.dispose()


def test_post_origin_set_null_on_delete(db):
    channel = _channel(db)
    other = _channel(db, tg_id=200)
    root = _post(channel, 1, "root")
    db.add(root)
    db.flush()
    repost = _post(other, 1, "root", origin_post_id=root.id)
    db.add(repost)
    db.flush()

    db.delete(root)
    db.flush()
    db.refresh(repost)

    assert repost.origin_post_id is None


def _story(db, key="s1", **kwargs) -> Story:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    row = Story(key=key, title="Сюжет", first_seen_at=now, last_seen_at=now, **kwargs)
    db.add(row)
    db.flush()
    return row


def _thesis(db, story=None) -> Thesis:
    row = Thesis(story_id=(story or _story(db)).id, text="Тезис")
    db.add(row)
    db.flush()
    return row


def test_story_defaults_and_unique_key(db):
    story = _story(db)
    db.refresh(story)
    assert story.created_at.tzinfo is not None

    with pytest.raises(IntegrityError, match="uq_stories_key"):
        _story(db)


def test_story_last_seen_index_exists(db):
    indexes = {i["name"] for i in inspect(db.get_bind()).get_indexes("stories")}
    assert "ix_stories_last_seen_at" in indexes


def test_story_post_unique_per_story_and_post(db):
    story = _story(db)
    digest = _digest(db)
    post = _post(_channel(db), 1, "text")
    db.add(post)
    db.flush()
    db.add(StoryPost(story_id=story.id, post_id=post.id, digest_id=digest.id))
    db.flush()
    other = _story(db, key="s2")
    db.add(StoryPost(story_id=other.id, post_id=post.id, digest_id=digest.id))  # other story: ok
    db.flush()

    db.add(StoryPost(story_id=story.id, post_id=post.id, digest_id=digest.id))
    with pytest.raises(IntegrityError, match="uq_story_posts_story_post"):
        db.flush()
    indexes = {i["name"] for i in inspect(db.get_bind()).get_indexes("story_posts")}
    assert "ix_story_posts_post_id" in indexes


def test_thesis_defaults_and_requires_story(db):
    thesis = _thesis(db)
    db.refresh(thesis)
    assert thesis.created_at.tzinfo is not None and thesis.updated_at.tzinfo is not None
    assert "ix_theses_story_id" in {i["name"] for i in inspect(db.get_bind()).get_indexes("theses")}

    db.add(Thesis(story_id=999999, text="x"))
    with pytest.raises(IntegrityError):
        db.flush()


def _thesis_claim(db, thesis, post, channel, claim="c1", stance="support", digest=None):
    row = ThesisClaim(
        thesis_id=thesis.id,
        post_id=post.id,
        claim_local_id=claim,
        channel_id=channel.id,
        stance=stance,
        digest_id=(digest or _digest(db)).id,
    )
    db.add(row)
    db.flush()
    return row


def test_thesis_claim_defaults_and_stance_check(db):
    channel = _channel(db)
    post = _post(channel, 1, "text")
    db.add(post)
    db.flush()
    thesis = _thesis(db)
    digest = _digest(db)

    row = _thesis_claim(db, thesis, post, channel, digest=digest)
    db.refresh(row)
    assert row.created_at.tzinfo is not None
    _thesis_claim(db, thesis, post, channel, claim="c2", stance="oppose", digest=digest)

    with pytest.raises(IntegrityError, match="ck_thesis_claims_stance"):
        _thesis_claim(db, thesis, post, channel, claim="c3", stance="neutral", digest=digest)


def test_thesis_claim_unique_per_thesis_and_claim(db):
    channel = _channel(db)
    post = _post(channel, 1, "text")
    db.add(post)
    db.flush()
    thesis = _thesis(db)
    digest = _digest(db)
    _thesis_claim(db, thesis, post, channel, digest=digest)

    with pytest.raises(IntegrityError, match="uq_thesis_claims_thesis_claim"):
        _thesis_claim(db, thesis, post, channel, stance="oppose", digest=digest)


def test_channel_side_code_and_digest_theses_defaults(db):
    channel = _channel(db)
    db.refresh(channel)
    assert channel.side_code is None
    digest = _digest(db)
    db.refresh(digest)
    assert digest.theses_at is None
    assert digest.theses_attempts == 0
    assert digest.theses_error is None


def test_prompt_kind_accepts_theses(db):
    prompt = _prompt(db, kind="theses")
    assert prompt.kind == "theses"
    assert "theses" in PROMPT_KINDS


def _migration_0021_digest(conn, age_days, stories):
    return conn.execute(
        text(
            "INSERT INTO digests (created_at, period_from, period_to, content) VALUES "
            "(now() - make_interval(days => :age), now(), now(), CAST(:content AS jsonb)) "
            "RETURNING id"
        ),
        {"age": age_days, "content": json.dumps({"stories": stories})},
    ).scalar()


def test_migration_0021_carries_over_recent_stories_and_downgrades_to_0020():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "0020")
        engine = create_engine(url)
        with engine.begin() as conn:
            channel_id = conn.execute(
                text("INSERT INTO channels (tg_id, username) VALUES (1, 'c') RETURNING id")
            ).scalar()
            posts = [
                conn.execute(
                    text(
                        "INSERT INTO posts (channel_id, tg_msg_id, date, text) "
                        "VALUES (:c, :m, now(), 't') RETURNING id"
                    ),
                    {"c": channel_id, "m": m},
                ).scalar()
                for m in (1, 2, 3)
            ]
            ghost = max(posts) + 1000  # no such post: skipped
            _migration_0021_digest(
                conn,
                20,
                [{"key": "too-old", "title": "Старый", "positions": [{"post_ids": [posts[0]]}]}],
            )
            first = _migration_0021_digest(
                conn,
                3,
                [{"key": "oil", "title": "Нефть", "positions": [{"post_ids": [posts[0], ghost]}]}],
            )
            second = _migration_0021_digest(
                conn,
                1,
                [
                    {
                        "key": "oil",
                        "title": "Нефть: новости",
                        "positions": [{"post_ids": [posts[0], posts[1]]}, {"post_ids": [posts[2]]}],
                    },
                    {"key": "", "title": "Без ключа", "positions": []},
                    {"key": "no-positions", "title": "Пустой"},
                ],
            )
            # content of another shape is tolerated
            conn.execute(
                text(
                    "INSERT INTO digests (period_from, period_to, content) "
                    "VALUES (now(), now(), CAST('[]' AS jsonb))"
                )
            )

        command.upgrade(config, "0021")
        with engine.connect() as conn:
            stories = conn.execute(
                text("SELECT id, key, title, first_seen_at, last_seen_at FROM stories")
            ).all()
            links = conn.execute(
                text("SELECT post_id, digest_id FROM story_posts ORDER BY post_id")
            ).all()
            created = dict(conn.execute(text("SELECT id, created_at FROM digests")).all())
        keys = {s.key: s for s in stories}
        assert set(keys) == {"oil", "no-positions"}  # the 20-day-old digest is not carried over
        assert keys["oil"].title == "Нефть: новости"
        assert keys["oil"].first_seen_at == created[first]
        assert keys["oil"].last_seen_at == created[second]
        # existing posts only; each goes with the first digest it appeared in
        assert links == [(posts[0], first), (posts[1], second), (posts[2], second)]

        command.downgrade(config, "0020")
        names = set(inspect(engine).get_table_names())
        assert not {"stories", "story_posts", "theses", "thesis_claims"} & names
        assert "side_code" not in {c["name"] for c in inspect(engine).get_columns("channels")}
        assert not {"theses_at", "theses_attempts", "theses_error"} & {
            c["name"] for c in inspect(engine).get_columns("digests")
        }
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM digests")).scalar() == 4

        command.upgrade(config, "head")
        assert "stories" in inspect(engine).get_table_names()
        engine.dispose()


def test_migration_0021_downgrade_drops_theses_prompts():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "head")
        engine = create_engine(url)
        with engine.begin() as conn:
            prompt_id = conn.execute(
                text(
                    "INSERT INTO prompts (kind, version, text) VALUES ('theses', 1, 'p') "
                    "RETURNING id"
                )
            ).scalar()
            conn.execute(
                text("INSERT INTO prompt_snapshots (hash, text, prompt_id) VALUES ('h', 'p', :p)"),
                {"p": prompt_id},
            )
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('digest', 99, 'd')")
            )

        command.downgrade(config, "0020")
        with engine.connect() as conn:
            theses = conn.execute(text("SELECT count(*) FROM prompts WHERE kind = 'theses'"))
            assert theses.scalar() == 0
            digest = conn.execute(text("SELECT count(*) FROM prompts WHERE kind = 'digest'"))
            assert digest.scalar() == 1
            assert conn.execute(text("SELECT prompt_id FROM prompt_snapshots")).scalar() is None
        with pytest.raises(IntegrityError, match="ck_prompts_kind"), engine.begin() as conn:
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('theses', 2, 'p')")
            )
        engine.dispose()


def _question(db, text="Будет ли X?", **kwargs) -> Question:
    row = Question(text=text, **kwargs)
    db.add(row)
    db.flush()
    return row


def test_question_defaults(db):
    question = _question(db)
    db.refresh(question)
    assert question.created_at.tzinfo is not None
    assert question.criterion is None and question.deadline is None
    assert question.outcome is None and question.resolved_at is None
    assert question.hint is None and question.hint_at is None
    assert question.merged_into_id is None


def test_question_outcome_check(db):
    for index, outcome in enumerate(("yes", "no", "void", None)):
        _question(db, text=f"q{index}", outcome=outcome)

    with pytest.raises(IntegrityError, match="ck_questions_outcome"):
        _question(db, text="q9", outcome="maybe")


def test_question_hint_is_jsonb_and_merge_target_set_null_on_delete(db):
    target = _question(db, text="target")
    source = _question(db, text="source", merged_into_id=target.id, hint={"outcome": "yes"})
    db.refresh(source)
    assert source.hint == {"outcome": "yes"}

    db.delete(target)
    db.flush()
    db.refresh(source)
    assert source.merged_into_id is None


def test_question_indexes_exist(db):
    indexes = {i["name"]: i for i in inspect(db.get_bind()).get_indexes("questions")}
    assert indexes["ix_questions_deadline"]["column_names"] == ["deadline"]
    assert "ix_questions_text_trgm" in indexes
    definition = db.execute(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_questions_text_trgm'")
    ).scalar()
    assert "gin" in definition and "gin_trgm_ops" in definition
    forecast_indexes = {i["name"] for i in inspect(db.get_bind()).get_indexes("forecasts")}
    assert "ix_forecasts_question_id" in forecast_indexes


def test_similarity_function_works(db):
    _question(db, text="Подпишут ли соглашение о нефти до конца года")
    _question(db, text="Совсем другая тема про футбол")

    rows = (
        db.execute(
            text(
                "SELECT text FROM questions WHERE similarity(text, :q) >= 0.15 "
                "ORDER BY similarity(text, :q) DESC"
            ),
            {"q": "Соглашение о нефти будет подписано до конца года?"},
        )
        .scalars()
        .all()
    )

    assert rows == ["Подпишут ли соглашение о нефти до конца года"]


def test_forecast_link_defaults(db):
    forecast = _forecast(db, _extraction(db, _post_in_db(db), _snapshot(db)))
    db.refresh(forecast)
    assert forecast.question_id is None
    assert forecast.polarity is None
    assert forecast.link_attempts == 0


def test_forecast_polarity_check(db):
    extraction = _extraction(db, _post_in_db(db), _snapshot(db))
    question = _question(db)
    _forecast(db, extraction, claim="c1", question_id=question.id, polarity="same")
    _forecast(db, extraction, claim="c2", question_id=question.id, polarity="opposite")
    _forecast(db, extraction, claim="c3", polarity="same")  # polarity without a question is fine

    with pytest.raises(IntegrityError, match="ck_forecasts_polarity"):
        _forecast(db, extraction, claim="c4", question_id=question.id, polarity="maybe")


def test_forecast_question_requires_polarity(db):
    extraction = _extraction(db, _post_in_db(db), _snapshot(db))
    question = _question(db)

    with pytest.raises(IntegrityError, match="ck_forecasts_question_polarity"):
        _forecast(db, extraction, question_id=question.id)


def test_forecast_question_must_exist(db):
    extraction = _extraction(db, _post_in_db(db), _snapshot(db))
    with pytest.raises(IntegrityError):
        _forecast(db, extraction, question_id=999999, polarity="same")


def test_prompt_kind_accepts_forecast_link(db):
    prompt = _prompt(db, kind="forecast_link")
    assert prompt.kind == "forecast_link"
    assert "forecast_link" in PROMPT_KINDS


def test_migration_0022_downgrades_to_0021_with_forecasts_and_prompts():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "head")
        engine = create_engine(url)
        with engine.begin() as conn:
            channel_id = conn.execute(
                text("INSERT INTO channels (tg_id, username) VALUES (1, 'c') RETURNING id")
            ).scalar()
            post_id = conn.execute(
                text(
                    "INSERT INTO posts (channel_id, tg_msg_id, date, text) "
                    "VALUES (:c, 1, now(), 't') RETURNING id"
                ),
                {"c": channel_id},
            ).scalar()
            conn.execute(text("INSERT INTO prompt_snapshots (hash, text) VALUES ('h', 'p')"))
            extraction_id = conn.execute(
                text(
                    "INSERT INTO extractions (post_id, snapshot_hash, model, data) "
                    "VALUES (:p, 'h', 'm', CAST('{}' AS jsonb)) RETURNING id"
                ),
                {"p": post_id},
            ).scalar()
            question_id = conn.execute(
                text("INSERT INTO questions (text) VALUES ('q') RETURNING id")
            ).scalar()
            conn.execute(
                text(
                    "INSERT INTO forecasts (post_id, extraction_id, claim_local_id, text, "
                    "question_id, polarity) VALUES (:p, :e, 'c1', 'f', :q, 'opposite')"
                ),
                {"p": post_id, "e": extraction_id, "q": question_id},
            )
            prompt_id = conn.execute(
                text(
                    "INSERT INTO prompts (kind, version, text) VALUES ('forecast_link', 1, 'p') "
                    "RETURNING id"
                )
            ).scalar()
            conn.execute(text("UPDATE prompt_snapshots SET prompt_id = :p"), {"p": prompt_id})
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('digest', 99, 'd')")
            )

        command.downgrade(config, "0021")
        inspector = inspect(engine)
        assert "questions" not in inspector.get_table_names()
        columns = {c["name"] for c in inspector.get_columns("forecasts")}
        assert not {"question_id", "polarity", "link_attempts"} & columns
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM forecasts")).scalar() == 1
            link = conn.execute(text("SELECT count(*) FROM prompts WHERE kind = 'forecast_link'"))
            assert link.scalar() == 0
            digest = conn.execute(text("SELECT count(*) FROM prompts WHERE kind = 'digest'"))
            assert digest.scalar() == 1
            assert conn.execute(text("SELECT prompt_id FROM prompt_snapshots")).scalar() is None
            # the extension stays after downgrade
            ext = conn.execute(text("SELECT count(*) FROM pg_extension WHERE extname = 'pg_trgm'"))
            assert ext.scalar() == 1
        with pytest.raises(IntegrityError, match="ck_prompts_kind"), engine.begin() as conn:
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('forecast_link', 2, 'p')")
            )

        command.upgrade(config, "head")
        assert "questions" in inspect(engine).get_table_names()
        engine.dispose()


def _edge(db, from_id, to_id, kind="implies", **kwargs) -> QuestionEdge:
    row = QuestionEdge(from_id=from_id, to_id=to_id, kind=kind, **kwargs)
    db.add(row)
    db.flush()
    return row


def test_question_edge_defaults(db):
    a, b = _question(db, "a"), _question(db, "b")
    edge = _edge(db, a.id, b.id)
    db.refresh(edge)
    assert edge.status == "suggested"
    assert edge.created_at.tzinfo is not None
    assert edge.decided_at is None and edge.channel_id is None and edge.post_id is None


def test_question_edge_kind_check(db):
    a, b = _question(db, "a"), _question(db, "b")
    assert QUESTION_EDGE_KINDS == ("condition", "cause", "implies", "excludes", "refines")
    assert QUESTION_EDGE_STATUSES == ("suggested", "confirmed", "rejected")
    for kind in QUESTION_EDGE_KINDS:
        _edge(db, a.id, b.id, kind=kind)
    with pytest.raises(IntegrityError, match="ck_question_edges_kind"):
        _edge(db, a.id, b.id, kind="because")


def test_question_edge_status_check(db):
    a, b = _question(db, "a"), _question(db, "b")
    for index, status in enumerate(QUESTION_EDGE_STATUSES):
        _edge(db, a.id, b.id, kind=QUESTION_EDGE_KINDS[index], status=status)
    with pytest.raises(IntegrityError, match="ck_question_edges_status"):
        _edge(db, a.id, b.id, kind="refines", status="maybe")


def test_question_edge_not_self(db):
    a = _question(db, "a")
    with pytest.raises(IntegrityError, match="ck_question_edges_not_self"):
        _edge(db, a.id, a.id)


def test_question_edge_logic_unique_without_post(db):
    a, b = _question(db, "a"), _question(db, "b")
    _edge(db, a.id, b.id, kind="implies")
    _edge(db, b.id, a.id, kind="implies")  # other direction is another edge
    _edge(db, a.id, b.id, kind="excludes")  # other kind is another edge
    with pytest.raises(IntegrityError, match="uq_question_edges_logic"):
        _edge(db, a.id, b.id, kind="implies")


def test_question_edge_author_unique_per_post(db):
    a, b = _question(db, "a"), _question(db, "b")
    post = _post_in_db(db)
    other = _post(db.get(Channel, post.channel_id), 2, "other")
    db.add(other)
    db.flush()
    _edge(db, a.id, b.id, kind="condition", channel_id=post.channel_id, post_id=post.id)
    # the same pair and kind from another post, and a logical edge of the pair, are allowed
    _edge(db, a.id, b.id, kind="condition", channel_id=post.channel_id, post_id=other.id)
    _edge(db, a.id, b.id, kind="condition")
    with pytest.raises(IntegrityError, match="uq_question_edges_author"):
        _edge(db, a.id, b.id, kind="condition", channel_id=post.channel_id, post_id=post.id)


def test_question_edge_question_must_exist(db):
    a = _question(db, "a")
    with pytest.raises(IntegrityError):
        _edge(db, a.id, 999999)


def test_question_edge_indexes(db):
    indexes = {i["name"]: i for i in inspect(db.get_bind()).get_indexes("question_edges")}
    assert indexes["ix_question_edges_to_id"]["column_names"] == ["to_id"]
    for name in ("uq_question_edges_author", "uq_question_edges_logic"):
        assert indexes[name]["unique"]
    definition = db.execute(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_question_edges_logic'")
    ).scalar()
    assert "post_id IS NULL" in definition


def test_forecast_condition_void_defaults_to_false(db):
    extraction = _extraction(db, _post_in_db(db), _snapshot(db))
    forecast = _forecast(db, extraction)
    db.refresh(forecast)
    assert forecast.condition_void is False


def test_migration_0023_downgrades_to_0022_and_back():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "head")
        engine = create_engine(url)
        with engine.begin() as conn:
            channel_id = conn.execute(
                text("INSERT INTO channels (tg_id, username) VALUES (1, 'c') RETURNING id")
            ).scalar()
            post_id = conn.execute(
                text(
                    "INSERT INTO posts (channel_id, tg_msg_id, date, text) "
                    "VALUES (:c, 1, now(), 't') RETURNING id"
                ),
                {"c": channel_id},
            ).scalar()
            conn.execute(text("INSERT INTO prompt_snapshots (hash, text) VALUES ('h', 'p')"))
            extraction_id = conn.execute(
                text(
                    "INSERT INTO extractions (post_id, snapshot_hash, model, data) "
                    "VALUES (:p, 'h', 'm', CAST('{}' AS jsonb)) RETURNING id"
                ),
                {"p": post_id},
            ).scalar()
            conn.execute(
                text(
                    "INSERT INTO forecasts (post_id, extraction_id, claim_local_id, text, "
                    "condition_void) VALUES (:p, :e, 'c1', 'f', true)"
                ),
                {"p": post_id, "e": extraction_id},
            )
            ids = [
                conn.execute(
                    text("INSERT INTO questions (text) VALUES (:t) RETURNING id"), {"t": t}
                ).scalar()
                for t in ("a", "b")
            ]
            conn.execute(
                text(
                    "INSERT INTO question_edges (from_id, to_id, kind) VALUES (:a, :b, 'implies')"
                ),
                {"a": ids[0], "b": ids[1]},
            )

        command.downgrade(config, "0022")
        inspector = inspect(engine)
        assert "question_edges" not in inspector.get_table_names()
        assert "condition_void" not in {c["name"] for c in inspector.get_columns("forecasts")}
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM forecasts")).scalar() == 1
            assert conn.execute(text("SELECT count(*) FROM questions")).scalar() == 2

        command.upgrade(config, "head")
        inspector = inspect(engine)
        assert "question_edges" in inspector.get_table_names()
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM question_edges")).scalar() == 0
            void = conn.execute(text("SELECT condition_void FROM forecasts")).scalar()
            assert void is False
        engine.dispose()


def test_prompt_kind_accepts_outcome_hint(db):
    prompt = _prompt(db, kind="outcome_hint")
    assert prompt.kind == "outcome_hint"
    assert "outcome_hint" in PROMPT_KINDS


def test_prompt_kind_rejects_unknown_kind(db):
    with pytest.raises(IntegrityError, match="ck_prompts_kind"):
        _prompt(db, kind="no_such_kind")


def test_migration_0024_downgrades_to_0023_and_back():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "head")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO prompt_snapshots (hash, text) VALUES ('h', 'p')"))
            prompt_id = conn.execute(
                text(
                    "INSERT INTO prompts (kind, version, text) VALUES ('outcome_hint', 1, 'p') "
                    "RETURNING id"
                )
            ).scalar()
            conn.execute(text("UPDATE prompt_snapshots SET prompt_id = :p"), {"p": prompt_id})
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('forecast_link', 1, 'f')")
            )

        command.downgrade(config, "0023")
        with engine.connect() as conn:
            hint = conn.execute(text("SELECT count(*) FROM prompts WHERE kind = 'outcome_hint'"))
            assert hint.scalar() == 0
            link = conn.execute(text("SELECT count(*) FROM prompts WHERE kind = 'forecast_link'"))
            assert link.scalar() == 1
            # the snapshot keeps its text and loses the link
            assert conn.execute(text("SELECT prompt_id FROM prompt_snapshots")).scalar() is None
            assert conn.execute(text("SELECT text FROM prompt_snapshots")).scalar() == "p"
        with pytest.raises(IntegrityError, match="ck_prompts_kind"), engine.begin() as conn:
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('outcome_hint', 2, 'p')")
            )

        command.upgrade(config, "head")
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('outcome_hint', 2, 'p')")
            )
        engine.dispose()


def _channel_view(db, channel, snapshot, **kwargs) -> ChannelView:
    row = ChannelView(
        channel_id=channel.id,
        period_from=datetime(2026, 1, 1, tzinfo=UTC),
        period_to=datetime(2026, 1, 8, tzinfo=UTC),
        content={"summary": "s", "theses": []},
        model="m",
        snapshot_hash=snapshot.hash,
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def test_channel_view_defaults_and_index(db):
    view = _channel_view(db, _channel(db), _snapshot(db))
    db.refresh(view)
    assert view.cost_usd == 0
    assert view.created_at.tzinfo is not None
    assert view.content == {"summary": "s", "theses": []}
    indexes = {i["name"]: i for i in inspect(db.get_bind()).get_indexes("channel_views")}
    assert indexes["ix_channel_views_channel_created"]["column_names"] == [
        "channel_id",
        "created_at",
    ]


def test_channel_view_requires_channel(db):
    snapshot = _snapshot(db)
    db.add(
        ChannelView(
            channel_id=999999,
            period_from=datetime(2026, 1, 1, tzinfo=UTC),
            period_to=datetime(2026, 1, 8, tzinfo=UTC),
            content={},
            model="m",
            snapshot_hash=snapshot.hash,
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()


def test_channel_view_requires_snapshot(db):
    channel = _channel(db)
    with pytest.raises(IntegrityError):
        _channel_view(db, channel, PromptSnapshot(hash="missing", text="x"))


def test_channel_view_keeps_channel_from_deletion(db):
    channel = _channel(db)
    _channel_view(db, channel, _snapshot(db))
    db.delete(channel)
    with pytest.raises(IntegrityError):
        db.flush()


def test_prompt_kind_accepts_channel_view(db):
    prompt = _prompt(db, kind="channel_view")
    assert prompt.kind == "channel_view"
    assert "channel_view" in PROMPT_KINDS


def test_migration_0028_downgrades_to_0027_and_back():
    with temp_database() as url:
        config = alembic_config(url)
        command.upgrade(config, "head")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO prompt_snapshots (hash, text) VALUES ('h', 'p')"))
            prompt_id = conn.execute(
                text(
                    "INSERT INTO prompts (kind, version, text) VALUES ('channel_view', 1, 'p') "
                    "RETURNING id"
                )
            ).scalar()
            conn.execute(text("UPDATE prompt_snapshots SET prompt_id = :p"), {"p": prompt_id})
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('outcome_hint', 1, 'o')")
            )
            channel_id = conn.execute(
                text("INSERT INTO channels (username) VALUES ('c') RETURNING id")
            ).scalar()
            conn.execute(
                text(
                    "INSERT INTO channel_views "
                    "(channel_id, period_from, period_to, content, model, snapshot_hash) "
                    "VALUES (:c, now(), now(), '{}'::jsonb, 'm', 'h')"
                ),
                {"c": channel_id},
            )

        command.downgrade(config, "0027")
        assert "channel_views" not in inspect(engine).get_table_names()
        with engine.connect() as conn:
            view = conn.execute(text("SELECT count(*) FROM prompts WHERE kind = 'channel_view'"))
            assert view.scalar() == 0
            hint = conn.execute(text("SELECT count(*) FROM prompts WHERE kind = 'outcome_hint'"))
            assert hint.scalar() == 1
            # the snapshot keeps its text and loses the link
            assert conn.execute(text("SELECT prompt_id FROM prompt_snapshots")).scalar() is None
            assert conn.execute(text("SELECT text FROM prompt_snapshots")).scalar() == "p"
        with pytest.raises(IntegrityError, match="ck_prompts_kind"), engine.begin() as conn:
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('channel_view', 2, 'p')")
            )

        command.upgrade(config, "head")
        assert "channel_views" in inspect(engine).get_table_names()
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO prompts (kind, version, text) VALUES ('channel_view', 2, 'p')")
            )
        engine.dispose()
