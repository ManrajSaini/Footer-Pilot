"""Database engine and session handling."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# Connections kept apart for `side_session`. Each is held for one short statement.
SIDE_POOL_SIZE = 2
_SIDE = "side_sessions"


class Database:
    def __init__(
        self,
        url: str,
        *,
        pool_size: int | None = None,
        max_overflow: int | None = None,
        pool_timeout: float | None = None,
    ) -> None:
        sizing = {
            name: value
            for name, value in (
                ("pool_size", pool_size),
                ("max_overflow", max_overflow),
                ("pool_timeout", pool_timeout),
            )
            if value is not None
        }
        common = {"pool_pre_ping": True, "connect_args": {"connect_timeout": 5}}
        self.engine = create_async_engine(url, **common, **sizing)
        # A small pool of its own (see `side_session`). It connects only when used.
        self._side_engine = create_async_engine(
            url, **common, pool_size=SIDE_POOL_SIZE, max_overflow=0
        )
        side_sessions = async_sessionmaker(self._side_engine, expire_on_commit=False)
        self._sessionmaker = async_sessionmaker(
            self.engine, expire_on_commit=False, info={_SIDE: side_sessions}
        )

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """Yield a session. Nothing is committed automatically.

        The code that performs a write calls `await session.commit()` itself, so the
        data is durable before the response (often a redirect) reaches the browser.
        Anything left uncommitted is rolled back when the session closes.
        """
        async with self._sessionmaker() as session:
            yield session

    async def ping(self) -> None:
        async with self.engine.connect() as connection:
            await connection.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        await self.engine.dispose()
        await self._side_engine.dispose()


def side_session(session: AsyncSession) -> AsyncSession:
    """A second session, for saving one thing at once while `session` keeps its
    transaction open (and with it, the locks it holds).

    It does not come from the pool `session` came from. A request that holds a
    connection and waits for a second one from the same pool can wait for ever
    when every connection is held by a request doing the same; so these come from
    a few connections set aside for the purpose. Whoever holds one of those waits
    for nothing else, so the next in line gets it within milliseconds.

    Use it for a single short statement, and never to touch a row `session` has
    changed and not committed: that would wait on `session` itself.
    """
    return session.info[_SIDE]()


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request."""
    async with request.app.state.db.session() as session:
        yield session
