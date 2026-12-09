"""Database connections for the app and the MCP servers.

Everything uses async SQLAlchemy with the psycopg 3 driver. One engine (a pool
of connections) is created per process and reused.
"""

import asyncio
import sys
from collections.abc import Coroutine
from functools import lru_cache
from typing import Any

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from core.settings import get_settings


def make_engine(url: str) -> AsyncEngine:
    # pool_pre_ping: quietly replace connections that died (e.g. after a database restart).
    return create_async_engine(url, pool_pre_ping=True)


@lru_cache
def get_engine() -> AsyncEngine:
    return make_engine(get_settings().database_url)


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay readable after commit without another query.
    return async_sessionmaker(get_engine(), expire_on_commit=False)


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run an async entry point (scripts such as db/seed.py).

    psycopg's async mode cannot use Windows' default event loop, so on Windows
    we ask for the "selector" loop instead. On Linux (Docker) this changes nothing.
    """
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    return asyncio.run(coro, loop_factory=loop_factory)
