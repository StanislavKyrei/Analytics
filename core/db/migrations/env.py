from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from core.config import get_settings
from core.db import models  # noqa: F401  (registers tables in Base.metadata)
from core.db.base import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata
# An explicit sqlalchemy.url (set by tests for a temporary database) wins over the environment.
database_url = config.get_main_option("sqlalchemy.url") or (
    get_settings().database_url.get_secret_value()
)


def run_migrations_offline() -> None:
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(database_url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
