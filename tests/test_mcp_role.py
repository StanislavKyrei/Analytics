import uuid

import psycopg
import pytest
from sqlalchemy.engine import URL

from core.config import Settings
from mcp_server import db_role
from tests.dbutil import _admin_url, temp_database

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


def test_reader_can_select_but_not_write(reader_role):
    with temp_database() as url:
        with psycopg.connect(_dsn(url), autocommit=True) as admin:
            admin.execute("CREATE TABLE before_grant (id int, name text)")
            admin.execute("INSERT INTO before_grant VALUES (1, 'a')")
            db_role.ensure_reader_role(admin, reader_role, "pw-one")
            # Created after the role: covered by default privileges.
            admin.execute("CREATE TABLE after_grant (id int)")
            admin.execute("INSERT INTO after_grant VALUES (2)")

        with psycopg.connect(_dsn(url, username=reader_role, password="pw-one")) as reader:
            assert reader.execute("SELECT id FROM before_grant").fetchall() == [(1,)]
            assert reader.execute("SELECT id FROM after_grant").fetchall() == [(2,)]
            for statement in (
                "INSERT INTO before_grant VALUES (3, 'b')",
                "UPDATE before_grant SET name = 'x'",
                "DELETE FROM before_grant",
                "CREATE TABLE evil (id int)",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    reader.execute(statement)
                reader.rollback()


def test_ensure_reader_role_is_idempotent_and_changes_password(reader_role):
    with temp_database() as url:
        with psycopg.connect(_dsn(url), autocommit=True) as admin:
            admin.execute("CREATE TABLE t (id int)")
            db_role.ensure_reader_role(admin, reader_role, "old-pass")
            db_role.ensure_reader_role(admin, reader_role, NEW_PASSWORD)

        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(_dsn(url, username=reader_role, password="old-pass"))
        with psycopg.connect(_dsn(url, username=reader_role, password=NEW_PASSWORD)) as reader:
            assert reader.execute("SELECT count(*) FROM t").fetchone() == (0,)


def test_secret_tables_are_closed_to_reader(reader_role):
    assert db_role.SECRET_TABLES == ("tg_accounts", "tg_bots")
    with temp_database() as url:
        with psycopg.connect(_dsn(url), autocommit=True) as admin:
            # tg_bots is missing on purpose: absent secret tables must not break the call.
            for table in ("posts", "tg_targets", "tg_accounts"):
                admin.execute(f"CREATE TABLE {table} (id int)")
                admin.execute(f"INSERT INTO {table} VALUES (1)")
            db_role.ensure_reader_role(admin, reader_role, "pw-one")
            # Created later: default privileges grant SELECT, the next call must revoke it.
            admin.execute("CREATE TABLE tg_bots (id int)")
            admin.execute("INSERT INTO tg_bots VALUES (1)")
            db_role.ensure_reader_role(admin, reader_role, "pw-one")
            db_role.ensure_reader_role(admin, reader_role, "pw-one")  # idempotent

        with psycopg.connect(_dsn(url, username=reader_role, password="pw-one")) as reader:
            assert reader.execute("SELECT id FROM posts").fetchall() == [(1,)]
            assert reader.execute("SELECT id FROM tg_targets").fetchall() == [(1,)]
            for table in db_role.SECRET_TABLES:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    reader.execute(f"SELECT id FROM {table}")
                reader.rollback()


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
            admin.execute("CREATE TABLE t (id int)")
            admin.execute("INSERT INTO t VALUES (1)")
            db_role.ensure_reader_role(admin, reader_role, password)

        with psycopg.connect(_dsn(url, username=reader_role, password=password)) as reader:
            assert reader.execute("SELECT id FROM t").fetchall() == [(1,)]
            for statement in ("INSERT INTO t VALUES (2)", "CREATE TABLE evil (id int)"):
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
