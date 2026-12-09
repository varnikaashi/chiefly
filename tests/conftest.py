"""Shared pytest fixtures.

Tests run against a real Postgres database (TEST_DATABASE_URL), never SQLite,
because the rules rely on Postgres features (constraints, triggers, full-text
search, pgvector). The database container must be running first:

    docker compose up -d --wait db

At the start of a test run the test database is wiped and rebuilt from the
migrations. Each test then runs inside a transaction that is rolled back at
the end, so tests never see each other's data.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from core.settings import get_settings
from db.session import make_engine


def pytest_asyncio_loop_factories(config: Any, item: Any) -> Mapping[str, Callable[[], Any]]:
    """psycopg's async mode needs the selector event loop (Windows defaults to another one)."""
    return {"selector": asyncio.SelectorEventLoop}


@pytest.fixture(scope="session")
def test_database_url() -> str:
    settings = get_settings()
    url = settings.test_database_url
    if not url:
        pytest.exit("TEST_DATABASE_URL is not set. Copy .env.example to .env first.", returncode=2)
    # Safety: the tests wipe this database, so refuse anything that looks like real data.
    test_name = make_url(url).database or ""
    if not test_name.endswith("_test") or test_name == make_url(settings.database_url).database:
        pytest.exit(f"Refusing to run tests on database {test_name!r}: name must end in _test.", 2)
    return url


@pytest.fixture(scope="session")
def migrated_db(test_database_url: str) -> str:
    """Rebuild the test database from the migrations (down to nothing, then up again)."""
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", test_database_url.replace("%", "%%"))
    config.attributes["configure_logger"] = False
    try:
        command.downgrade(config, "base")
        command.upgrade(config, "head")
    except OperationalError as error:
        pytest.exit(
            "Cannot connect to the test database. Is Docker running? "
            f"Start it with: docker compose up -d --wait db\n({error.orig})",
            returncode=2,
        )
    return test_database_url


@pytest.fixture(scope="session")
async def engine(migrated_db: str) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(migrated_db)
    yield engine
    await engine.dispose()


@pytest.fixture
async def db(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session whose changes are all rolled back after the test.

    Code under test may call commit(); with join_transaction_mode="create_savepoint"
    that only releases a savepoint inside our outer transaction.
    """
    async with engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()
