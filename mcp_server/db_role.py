"""Read-only PostgreSQL role for the MCP server.

The role is created (or its password updated) automatically when the web container starts,
right after the migrations: `python -m mcp_server.db_role`. It is idempotent and can be run
by hand too. The password is MCP_DB_PASSWORD if set, otherwise it is derived from
POSTGRES_PASSWORD (see `reader_password`). It is never printed.
"""

import hashlib
import hmac
import sys

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL, make_url

from core.config import Settings, get_settings

READER_ROLE = "mcp_reader"
_DERIVE_LABEL = b"geo-analytics/mcp_reader"
# The only tables the role may read: those queried by mcp_server/queries.py (directly or via
# core.forecasts / core.metrics.aggregate). Everything else (secrets, settings, llm_usage,
# prompts, alembic_version, ...) stays closed. A new table for MCP must be added here.
READER_TABLES = (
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


def reader_password(settings: Settings) -> str:
    """Password of the read-only role: MCP_DB_PASSWORD, else derived from POSTGRES_PASSWORD."""
    if settings.mcp_db_password is not None:
        explicit = settings.mcp_db_password.get_secret_value()
        if explicit:
            return explicit
    if settings.postgres_password is not None:
        base = settings.postgres_password.get_secret_value()
        if base:
            return hmac.new(base.encode(), _DERIVE_LABEL, hashlib.sha256).hexdigest()
    raise ValueError(
        "Не задан пароль для роли mcp_reader: укажите POSTGRES_PASSWORD "
        "(или MCP_DB_PASSWORD) в .env."
    )


def reader_url(settings: Settings) -> URL:
    """DATABASE_URL with the credentials replaced by the read-only role's; keeps host/port/db."""
    url = make_url(settings.database_url.get_secret_value())
    return url.set(username=READER_ROLE, password=reader_password(settings))


def ensure_reader_role(conn: psycopg.Connection, role: str, password: str) -> None:
    """Create the read-only role or update its password; grant SELECT on `READER_TABLES` only.

    Idempotent. First all table privileges of the role are revoked (existing tables and the
    default privileges for future ones, which older versions granted), then SELECT is granted
    on each existing table of `READER_TABLES`. Tables created later stay closed until the next
    call. Commits on success.
    """
    if not password:
        raise ValueError("password must not be empty")
    role_id = sql.Identifier(role)
    pwd = sql.Literal(password)
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    verb = "ALTER" if exists else "CREATE"
    conn.execute(sql.SQL("{} ROLE {} LOGIN PASSWORD {}").format(sql.SQL(verb), role_id, pwd))
    db_name = conn.execute("SELECT current_database()").fetchone()[0]
    for statement in (
        "GRANT CONNECT ON DATABASE {db} TO {role}",
        "GRANT USAGE ON SCHEMA public TO {role}",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM {role}",
        "REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {role}",
    ):
        conn.execute(
            sql.SQL(statement).format(db=sql.Identifier(db_name), role=role_id),
        )
    for table in READER_TABLES:
        if conn.execute("SELECT to_regclass(%s)", (f"public.{table}",)).fetchone()[0] is not None:
            conn.execute(
                sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier("public", table), role_id)
            )
    conn.commit()


def main() -> int:
    settings = get_settings()
    try:
        password = reader_password(settings)
    except ValueError as exc:
        print(f"Ошибка: {exc}")
        return 1
    url = make_url(settings.database_url.get_secret_value()).set(drivername="postgresql")
    try:
        with psycopg.connect(url.render_as_string(hide_password=False)) as conn:
            ensure_reader_role(conn, READER_ROLE, password)
    except psycopg.Error as exc:
        # Only the exception class: the message could echo the statement with the password.
        print(f"Ошибка базы данных ({type(exc).__name__}): роль не создана.")
        return 1
    print(f"Роль {READER_ROLE} готова: только чтение.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
