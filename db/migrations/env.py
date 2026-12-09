"""Alembic environment: tells Alembic which database to migrate and what the tables look like.

Migrations run with a normal (synchronous) connection; only the running
services use async. The database URL comes from DATABASE_URL, unless a caller
(the test suite) sets `sqlalchemy.url` explicitly.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from core.settings import get_settings
from db.models import Base

config = context.config

if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def database_url() -> str:
    return config.get_main_option("sqlalchemy.url") or get_settings().database_url


def run_migrations_offline() -> None:
    """Print the SQL instead of running it (`alembic upgrade head --sql`)."""
    context.configure(url=database_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(database_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
