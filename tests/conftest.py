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
