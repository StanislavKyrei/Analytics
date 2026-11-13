import logging
from collections.abc import Iterator

import pytest
from alembic import command
from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session

from tests.dbutil import alembic_config, temp_database


@pytest.fixture(scope="session")
def migrated_db_url() -> Iterator[URL]:
    """A temporary database with all migrations applied (this also tests the migrations)."""
    with temp_database() as url:
        command.upgrade(alembic_config(url), "head")
        yield url


@pytest.fixture
def db(migrated_db_url: URL) -> Iterator[Session]:
    """A session whose changes are rolled back after the test (commit() is a savepoint)."""
    engine = create_engine(migrated_db_url)
    connection = engine.connect()
    transaction = connection.begin()
    session = Session(connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()
        engine.dispose()


@pytest.fixture
def restore_logging() -> Iterator[None]:
    """Undo changes made by `configure_logging`/`setup_logging` (root handlers and levels)."""
    root = logging.getLogger()
    names = ("httpx", "httpcore")
    saved_levels = {n: logging.getLogger(n).level for n in names}
    saved_handlers, saved_level = list(root.handlers), root.level
    yield
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)
    for n, level in saved_levels.items():
        logging.getLogger(n).setLevel(level)
