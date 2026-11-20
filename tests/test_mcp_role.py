import uuid
from datetime import UTC, datetime

import psycopg
import pytest
from alembic import command
from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from core.config import Settings
from core.questions.graph import add_edge
from core.questions.store import create_question
from mcp_server import db_role, queries
from tests.dbutil import _admin_url, alembic_config, temp_database
from tests.test_mcp_queries import (
    add_extraction,
    add_forecast,
    add_stance,
    add_story_post,
    add_thesis,
    add_value,
    make_channel,
    make_digest,
    make_metric,
    make_post,
    make_story,
    position,
)

# Quotes and a percent sign must survive quoting in CREATE/ALTER ROLE and in the URL.
NEW_PASSWORD = 'it\'s"new"%s_pass'


def _dsn(url: URL, **overrides: str) -> str:
    return url.set(drivername="postgresql", **overrides).render_as_string(hide_password=False)


@pytest.fixture
def reader_role():
    """A temporary role name; dropped after the test (roles are cluster-wide)."""
    role = f"mcp_test_{uuid.uuid4().hex[:12]}"
    try:
        yield role
    finally:
        with psycopg.connect(_dsn(_admin_url()), autocommit=True) as conn:
            conn.execute(f'DROP ROLE IF EXISTS "{role}"')


def _can_select(reader, table: str) -> bool:
    try:
        reader.execute(f'SELECT 1 FROM "{table}"')
        return True
    except psycopg.errors.InsufficientPrivilege:
        return False
    finally:
        reader.rollback()


def test_reader_can_select_but_not_write(reader_role):
    with temp_database() as url:
        with psycopg.connect(_dsn(url), autocommit=True) as admin:
            admin.execute("CREATE TABLE channels (id int, name text)")
            admin.execute("INSERT INTO channels VALUES (1, 'a')")
            db_role.ensure_reader_role(admin, reader_role, "pw-one")

        with psycopg.connect(_dsn(url, username=reader_role, password="pw-one")) as reader:
            assert reader.execute("SELECT id FROM channels").fetchall() == [(1,)]
            for statement in (
                "INSERT INTO channels VALUES (3, 'b')",
                "UPDATE channels SET name = 'x'",
                "DELETE FROM channels",
                "CREATE TABLE evil (id int)",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    reader.execute(statement)
                reader.rollback()


def test_ensure_reader_role_is_idempotent_and_changes_password(reader_role):
    with temp_database() as url:
        with psycopg.connect(_dsn(url), autocommit=True) as admin:
            admin.execute("CREATE TABLE channels (id int)")
            db_role.ensure_reader_role(admin, reader_role, "old-pass")
            db_role.ensure_reader_role(admin, reader_role, NEW_PASSWORD)

        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(_dsn(url, username=reader_role, password="old-pass"))
        with psycopg.connect(_dsn(url, username=reader_role, password=NEW_PASSWORD)) as reader:
            assert reader.execute("SELECT count(*) FROM channels").fetchone() == (0,)


def test_reader_tables_list():
    assert db_role.READER_TABLES == (
        "channels",
        "posts",
        "extractions",
        "forecasts",
        "metrics",
        "metric_values",
        "digests",
        "stories",
        "story_posts",
        "theses",
        "thesis_claims",
        "questions",
        "question_edges",
    )


def test_channel_invites_not_readable_by_mcp():
    assert "channel_invites" not in db_role.READER_TABLES


def test_only_listed_tables_are_readable(reader_role):
    closed = ("tg_accounts", "tg_bots", "settings", "llm_usage", "prompts", "tg_targets")
    with temp_database() as url:
        with psycopg.connect(_dsn(url), autocommit=True) as admin:
            # Left over from the old behaviour: default privileges granting SELECT.
            admin.execute(f"CREATE ROLE \"{reader_role}\" LOGIN PASSWORD 'pw-one'")
            admin.execute(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
                f'GRANT SELECT ON TABLES TO "{reader_role}"'
            )
            # "digests" is missing on purpose: an absent listed table must not break the call.
            listed = [t for t in db_role.READER_TABLES if t != "digests"]
            for table in (*listed, *closed):
                admin.execute(f"CREATE TABLE {table} (id int)")
            admin.execute("CREATE TABLE old_open (id int)")  # got SELECT from the old defaults
            db_role.ensure_reader_role(admin, reader_role, "pw-one")
            # Created by the owner after the role: must stay closed (no default privileges).
            admin.execute("CREATE TABLE late_table (id int)")
            admin.execute("CREATE TABLE digests (id int)")
            db_role.ensure_reader_role(admin, reader_role, "pw-one")
            db_role.ensure_reader_role(admin, reader_role, "pw-one")  # idempotent
            admin.execute("CREATE TABLE late_two (id int)")

        with psycopg.connect(_dsn(url, username=reader_role, password="pw-one")) as reader:
            for table in db_role.READER_TABLES:
                assert _can_select(reader, table), table
            for table in (*closed, "old_open", "late_table", "late_two"):
                assert not _can_select(reader, table), table


def test_real_schema_reader_sees_only_listed_tables(reader_role):
    with temp_database() as url:
        command.upgrade(alembic_config(url), "head")
        with psycopg.connect(_dsn(url), autocommit=True) as admin:
            db_role.ensure_reader_role(admin, reader_role, "pw-one")
            tables = [
                row[0]
                for row in admin.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                ).fetchall()
            ]
        closed = ("tg_accounts", "tg_bots", "settings", "llm_usage", "prompts", "channel_invites")
        for must_be_closed in closed:
            assert must_be_closed in tables

        with psycopg.connect(_dsn(url, username=reader_role, password="pw-one")) as reader:
            for table in tables:
                assert _can_select(reader, table) == (table in db_role.READER_TABLES), table


def test_all_mcp_queries_work_under_reader_role(reader_role):
    with temp_database() as url:
        command.upgrade(alembic_config(url), "head")
        owner_engine = create_engine(url)
        with Session(owner_engine) as owner:
            channel = make_channel(owner, 9001, "roleq")
            post = make_post(owner, channel, 1, text="Нефть дорожает")
            extraction = add_extraction(owner, post)
            add_forecast(owner, post, extraction, "c1")
            metric = make_metric(owner, "roleq_m")
            add_value(owner, post, metric, 3)
            digest = make_digest(owner, datetime(2026, 3, 2, tzinfo=UTC), ["Сюжет"])
            story = make_story(owner, "role-story", "Сюжет роли", datetime.now(UTC))
            add_story_post(owner, story, post, digest)
            add_stance(owner, add_thesis(owner, story), post, "support", digest)
            question = create_question(owner, "Вопрос роли")
            other = create_question(owner, "Другой вопрос")
            position(owner, make_channel(owner, 9002, "roleq2"), 1, question, 0.4)
            add_edge(owner, question.id, other.id, "implies")
            owner.commit()
            channel_id, post_id, digest_id = channel.id, post.id, digest.id
            story_id, question_id = story.id, question.id
        owner_engine.dispose()

        with psycopg.connect(_dsn(url), autocommit=True) as admin:
            db_role.ensure_reader_role(admin, reader_role, "pw-one")

        reader_engine = create_engine(url.set(username=reader_role, password="pw-one"))
        try:
            with Session(reader_engine) as s:
                assert channel_id in [c["id"] for c in queries.list_channels(s)]
                assert len(queries.channel_posts(s, "roleq")) == 1
                assert queries.get_post(s, post_id)["id"] == post_id
                assert len(queries.search_posts(s, "нефть")) == 1
                assert "roleq_m" in [m["code"] for m in queries.list_metrics(s)]
                assert queries.metric_values(s, "roleq_m")["metric"]["code"] == "roleq_m"
                assert queries.metric_values(s, "roleq_m", by_month=True)
                assert len(queries.latest_digests(s)) == 1
                assert queries.get_digest(s, digest_id)["id"] == digest_id
                assert len(queries.forecasts(s)) == 2
                assert [r["id"] for r in queries.list_stories(s)] == [story_id]
                assert len(queries.get_story(s, story_id)["matrix"]) == 1
                assert {r["id"] for r in queries.list_questions(s)} == {question_id}
                assert len(queries.get_question(s, question_id)["edges"]) == 1
        finally:
            reader_engine.dispose()


def test_empty_password_rejected(reader_role):
    with psycopg.connect(_dsn(_admin_url()), autocommit=True) as conn:
        with pytest.raises(ValueError):
            db_role.ensure_reader_role(conn, reader_role, "")


def _settings(**overrides) -> Settings:
    """Settings built only from explicit values (the environment must not leak in)."""
    values = {
        "database_url": "postgresql+psycopg://owner:owner-pw@dbhost:5433/geo_db",
        "postgres_password": None,
        "mcp_db_password": None,
    }
    values.update(overrides)
    return Settings(**values)


def test_reader_password_is_stable_and_depends_on_postgres_password():
    first = db_role.reader_password(_settings(postgres_password="pg-one"))
    again = db_role.reader_password(_settings(postgres_password="pg-one"))
    other = db_role.reader_password(_settings(postgres_password="pg-two"))
    assert first == again
    assert first != other
    assert first != "pg-one"
    assert len(first) == 64  # sha256 hex


def test_reader_password_prefers_explicit_mcp_password():
    settings = _settings(postgres_password="pg-one", mcp_db_password="explicit-pw")
    assert db_role.reader_password(settings) == "explicit-pw"
    assert db_role.reader_password(_settings(mcp_db_password="explicit-pw")) == "explicit-pw"


def test_reader_password_without_any_source_raises():
    with pytest.raises(ValueError) as info:
        db_role.reader_password(_settings())
    assert "POSTGRES_PASSWORD" in str(info.value)


def test_reader_url_keeps_host_port_db_and_swaps_credentials():
    settings = _settings(postgres_password="pg-one")
    url = db_role.reader_url(settings)
    assert url.username == "mcp_reader"
    assert (url.host, url.port, url.database) == ("dbhost", 5433, "geo_db")
    assert url.password == db_role.reader_password(settings)
    assert "owner" not in (url.username, url.password)


def test_role_with_derived_password_connects_and_cannot_write(reader_role):
    password = db_role.reader_password(_settings(postgres_password="pg-one"))
    with temp_database() as url:
        with psycopg.connect(_dsn(url), autocommit=True) as admin:
            admin.execute("CREATE TABLE posts (id int)")
            admin.execute("INSERT INTO posts VALUES (1)")
            db_role.ensure_reader_role(admin, reader_role, password)

        with psycopg.connect(_dsn(url, username=reader_role, password=password)) as reader:
            assert reader.execute("SELECT id FROM posts").fetchall() == [(1,)]
            for statement in ("INSERT INTO posts VALUES (2)", "CREATE TABLE evil (id int)"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    reader.execute(statement)
                reader.rollback()


def test_main_without_any_password_fails_with_message(monkeypatch, capsys):
    monkeypatch.setattr(db_role, "get_settings", lambda: _settings())
    assert db_role.main() == 1
    out = capsys.readouterr().out
    assert "POSTGRES_PASSWORD" in out


def test_main_works_with_derived_password_and_never_prints_it(monkeypatch, capsys):
    settings = _settings(postgres_password="pg-one")
    password = db_role.reader_password(settings)
    seen = {}

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(db_role, "get_settings", lambda: settings)
    monkeypatch.setattr(db_role.psycopg, "connect", lambda dsn: FakeConn())
    monkeypatch.setattr(
        db_role,
        "ensure_reader_role",
        lambda conn, role, pwd: seen.update(role=role, password=pwd),
    )

    assert db_role.main() == 0
    out = capsys.readouterr().out
    assert "Роль mcp_reader готова" in out
    assert seen == {"role": "mcp_reader", "password": password}
    assert password not in out and "pg-one" not in out and "owner-pw" not in out


def test_main_database_error_prints_only_class(monkeypatch, capsys):
    settings = _settings(postgres_password="pg-one")
    password = db_role.reader_password(settings)

    def boom(dsn):
        raise psycopg.OperationalError(f"failed with {dsn} {password}")

    monkeypatch.setattr(db_role, "get_settings", lambda: settings)
    monkeypatch.setattr(db_role.psycopg, "connect", boom)

    assert db_role.main() == 1
    out = capsys.readouterr().out
    assert "OperationalError" in out
    assert password not in out and "owner-pw" not in out
