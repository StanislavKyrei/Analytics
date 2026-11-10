import uuid
from types import SimpleNamespace

import psycopg
import pytest
from sqlalchemy.engine import URL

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


def test_empty_password_rejected(reader_role):
    with psycopg.connect(_dsn(_admin_url()), autocommit=True) as conn:
        with pytest.raises(ValueError):
            db_role.ensure_reader_role(conn, reader_role, "")


def test_main_without_password_fails_with_message(monkeypatch, capsys):
    monkeypatch.setattr(db_role, "get_settings", lambda: SimpleNamespace(mcp_db_password=None))
    assert db_role.main() == 1
    assert "MCP_DB_PASSWORD" in capsys.readouterr().out
