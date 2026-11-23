import logging
from collections.abc import Iterator

import pytest
from alembic import command
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import Session, sessionmaker

from core.db.models import Setting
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


@pytest.fixture(scope="session")
def committed_engine() -> Iterator[Engine]:
    """A second migrated temporary database for code that really commits (one per xdist worker)."""
    with temp_database() as url:
        command.upgrade(alembic_config(url), "head")
        engine = create_engine(url)
        try:
            yield engine
        finally:
            engine.dispose()


@pytest.fixture
def committed_factory(committed_engine: Engine) -> Iterator[sessionmaker[Session]]:
    """Independent sessions with real commits; afterwards the collection tables are emptied
    (`TRUNCATE … RESTART IDENTITY CASCADE`) and `settings` is restored to its state before."""
    with Session(committed_engine) as session:
        saved = session.execute(select(Setting.key, Setting.value)).all()
    yield sessionmaker(committed_engine, expire_on_commit=False)
    with Session(committed_engine) as session:
        session.execute(text("TRUNCATE tg_accounts, channels RESTART IDENTITY CASCADE"))
        session.execute(delete(Setting))
        session.add_all(Setting(key=key, value=value) for key, value in saved)
        session.commit()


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
