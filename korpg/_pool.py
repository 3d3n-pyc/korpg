"""A pool of connections."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from ._connection import Connection, connect
from ._errors import InterfaceError


def _reusable(conn: Connection) -> bool:
    """Tell whether a released connection can go back in the pool."""
    if conn.is_closed() or conn._busy or conn._listeners:
        return False
    return conn.transaction_status == "idle"


async def _close_quietly(conn: Connection) -> None:
    """Close a connection and ignore any error."""
    with contextlib.suppress(Exception):
        await conn.close()


class Pool:
    """A pool of connections, opened when needed, at most `max_size` at once.

    Create one with `korpg.create_pool()`. Take a connection with
    `async with pool.acquire() as conn:`. When the block ends, the connection
    goes back to the pool, unless it is closed, still busy (for example the
    task was cancelled in the middle of a query) or inside a transaction.
    Those are closed and dropped.

    No reset query runs when a connection goes back: a `SET`, a temporary
    table or a prepared setting done on it carries over to the next user.
    """

    def __init__(self, dsn: str, min_size: int, max_size: int, connect_kwargs: dict[str, Any]) -> None:
        """Store the settings. Use `korpg.create_pool()` instead."""
        if max_size < 1:
            raise ValueError("max_size must be at least 1")
        if not 0 <= min_size <= max_size:
            raise ValueError("min_size must be between 0 and max_size")
        self._dsn = dsn
        self._min_size = min_size
        self._kwargs = connect_kwargs
        self._slots = asyncio.Semaphore(max_size)
        self._idle: list[Connection] = []
        self._in_use: set[Connection] = set()
        self._opening = 0
        self._drained = asyncio.Event()
        self._drained.set()
        self._closed = False

    def acquire(self, timeout: float | None = None) -> _Acquire:
        """Borrow a connection: `async with pool.acquire() as conn:`.

        Raises `asyncio.TimeoutError` if no connection is free after `timeout`
        seconds, and `InterfaceError` if the pool is closed.
        """
        return _Acquire(self, timeout)

    async def _take(self, timeout: float | None) -> Connection:
        """Wait for a free slot, then return an idle or a new connection."""
        self._check_open()
        await asyncio.wait_for(self._slots.acquire(), timeout)
        self._opening += 1
        self._drained.clear()
        try:
            self._check_open()
            conn = await self._idle_or_new()
            if self._closed:
                await _close_quietly(conn)
                self._check_open()
        except BaseException:
            self._slots.release()
            raise
        finally:
            self._opening -= 1
            self._update_drained()
        self._in_use.add(conn)
        self._drained.clear()
        return conn

    def _update_drained(self) -> None:
        """Mark the pool drained when no connection is borrowed or being opened."""
        if not self._in_use and not self._opening:
            self._drained.set()

    def _check_open(self) -> None:
        """Raise `InterfaceError` if the pool is closed."""
        if self._closed:
            raise InterfaceError("pool is closed")

    async def _idle_or_new(self) -> Connection:
        """Return the most recently used live idle connection, or open one."""
        while self._idle:
            conn = self._idle.pop()
            if not conn.is_closed():
                return conn
        return await connect(self._dsn, **self._kwargs)

    async def _give_back(self, conn: Connection) -> None:
        """Put a connection back in the pool, or close it if it cannot be reused."""
        self._in_use.discard(conn)
        self._update_drained()
        try:
            if self._closed or not _reusable(conn):
                await _close_quietly(conn)
            else:
                self._idle.append(conn)
        finally:
            self._slots.release()

    async def _fill(self) -> None:
        """Open `min_size` connections, or none if one fails."""
        try:
            for _ in range(self._min_size):
                self._idle.append(await connect(self._dsn, **self._kwargs))
        except BaseException:
            await self.close(0)
            raise

    async def close(self, timeout: float = 10.0) -> None:
        """Close the pool.

        New `acquire()` calls fail at once. Borrowed connections get up to
        `timeout` seconds to come back, then they are closed by force. Idle
        connections are closed.
        """
        self._closed = True
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._drained.wait(), timeout)
        idle, self._idle = self._idle, []
        for conn in idle + list(self._in_use):
            await _close_quietly(conn)

    async def __aenter__(self) -> Pool:
        """Return the pool."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the pool."""
        await self.close()


class _Acquire:
    """Async context manager that borrows a connection from a pool."""

    def __init__(self, pool: Pool, timeout: float | None) -> None:
        """Remember the pool and the wait limit."""
        self._pool = pool
        self._timeout = timeout
        self._conn: Connection | None = None

    async def __aenter__(self) -> Connection:
        """Borrow a connection."""
        self._conn = await self._pool._take(self._timeout)
        return self._conn

    async def __aexit__(self, *exc_info: object) -> None:
        """Give the connection back."""
        conn, self._conn = self._conn, None
        if conn is not None:
            await asyncio.shield(self._pool._give_back(conn))


async def create_pool(dsn: str, /, *, min_size: int = 0, max_size: int = 10, **connect_kwargs: Any) -> Pool:
    """Create a pool of connections.

    `min_size` connections are opened now, more are opened when needed, up to
    `max_size`. Other keyword arguments are passed to `korpg.connect()`.
    Use it as `async with await create_pool(dsn) as pool:` to close it at the end.
    """
    pool = Pool(dsn, min_size, max_size, connect_kwargs)
    await pool._fill()
    return pool
