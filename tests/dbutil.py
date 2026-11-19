import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url

from core.config import get_settings


def _admin_url() -> URL:
    return make_url(get_settings().database_url.get_secret_value())


@contextmanager
def temp_database() -> Iterator[URL]:
    """Create an empty throw-away database next to the real one and drop it afterwards.

    Tests need real PostgreSQL (JSONB, tsvector), and a separate database keeps them
    away from the data of the running app. Safe under pytest-xdist (`-n auto`): every worker
    process creates its own database, and the random suffix keeps the names unique.
    """
    admin_url = _admin_url()
    name = f"geo_test_{uuid.uuid4().hex[:12]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield admin_url.set(database=name)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def alembic_config(url: URL) -> Config:
    config = Config("alembic.ini")
    # '%' must be doubled: Alembic's config goes through ConfigParser interpolation.
    rendered = url.render_as_string(hide_password=False).replace("%", "%%")
    config.set_main_option("sqlalchemy.url", rendered)
    return config
