"""Pool tests against the local test server (see tests/pg/start.sh)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import TypeVar

import pytest

import korpg
from korpg import InterfaceError

DSN = os.environ.get("KORPG_TEST_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")


def run(fn: Callable[[], Awaitable[R]]) -> R:
    """Run a coroutine function to the end."""
    return asyncio.run(fn())  # type: ignore[arg-type]


def test_max_size_is_respected() -> None:
    """30 concurrent queries never use more than 3 connections."""

    async def main() -> None:
        async with await korpg.create_pool(DSN or "", max_size=3) as pool:
            live = 0
            peak = 0

            async def one() -> None:
                nonlocal live, peak
                async with pool.acquire() as conn:
                    live += 1
                    peak = max(peak, live)
                    await conn.fetch("SELECT pg_sleep(0.01)")
                    live -= 1

            await asyncio.gather(*(one() for _ in range(30)))
            assert peak == 3
            assert len(pool._idle) <= 3

    run(main)


def test_connection_is_reused() -> None:
    """Two acquires in a row give the same backend."""

    async def main() -> None:
        async with await korpg.create_pool(DSN or "") as pool:
            async with pool.acquire() as conn:
                pid = conn.backend_pid
            async with pool.acquire() as conn:
                assert conn.backend_pid == pid

    run(main)


def test_dropped_after_cancel_mid_query() -> None:
    """A task cancelled in the middle of a query does not return a busy connection."""

    async def main() -> None:
        async with await korpg.create_pool(DSN or "", max_size=1) as pool:

            async def slow() -> None:
                async with pool.acquire() as conn:
                    await conn.fetch("SELECT pg_sleep(5)")

            task = asyncio.ensure_future(slow())
            await asyncio.sleep(0.3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with pool.acquire() as conn:
                assert (await conn.fetchrow("SELECT 1"))[0] == 1  # type: ignore[index]

    run(main)


def test_dropped_after_open_failed_transaction() -> None:
    """A connection left in a failed transaction is not reused."""

    async def main() -> None:
        async with await korpg.create_pool(DSN or "", max_size=1) as pool:
            async with pool.acquire() as conn:
                pid = conn.backend_pid
                await conn.execute_script("BEGIN")
                with pytest.raises(korpg.PostgresError):
                    await conn.fetch("SELECT 1/0")
            assert pool._idle == []
            async with pool.acquire() as conn:
                assert conn.backend_pid != pid
                assert conn.transaction_status == "idle"

    run(main)


def test_dropped_after_server_terminate() -> None:
    """A connection killed by the server is not handed out again."""

    async def main() -> None:
        async with await korpg.create_pool(DSN or "", max_size=1) as pool:
            async with pool.acquire() as conn:
                pid = conn.backend_pid
            async with await korpg.connect(DSN or "") as other:
                await other.fetch("SELECT pg_terminate_backend($1::int)", pid)
            await asyncio.sleep(0.3)
            async with pool.acquire() as conn:
                assert conn.backend_pid != pid
                await conn.fetch("SELECT 1")

    run(main)


def test_acquire_timeout() -> None:
    """A full pool makes `acquire(timeout=)` raise, and the slot stays usable."""

    async def main() -> None:
        async with await korpg.create_pool(DSN or "", max_size=1) as pool:
            async with pool.acquire():
                with pytest.raises(asyncio.TimeoutError):
                    async with pool.acquire(timeout=0.1):
                        pass
            async with pool.acquire():
                pass

    run(main)


def test_close_waits_then_forces() -> None:
    """`close()` waits for borrowed connections, then closes them."""

    async def main() -> None:
        pool = await korpg.create_pool(DSN or "", max_size=1)
        ctx = pool.acquire()
        conn = await ctx.__aenter__()
        loop = asyncio.get_running_loop()
        start = loop.time()
        await pool.close(timeout=0.3)
        assert loop.time() - start >= 0.25
        assert conn.is_closed()
        await ctx.__aexit__(None, None, None)

        pool = await korpg.create_pool(DSN or "", max_size=1)
        async with pool.acquire():
            closing = asyncio.ensure_future(pool.close(timeout=5))
            await asyncio.sleep(0.1)
            assert not closing.done()
        await asyncio.wait_for(closing, 2)

    run(main)


def test_acquire_after_close() -> None:
    """A closed pool refuses acquires."""

    async def main() -> None:
        pool = await korpg.create_pool(DSN or "")
        await pool.close()
        with pytest.raises(InterfaceError, match="pool is closed"):
            async with pool.acquire():
                pass

    run(main)


def test_min_size_is_preopened() -> None:
    """`min_size` connections exist right after creation."""

    async def main() -> None:
        async with await korpg.create_pool(DSN or "", min_size=2, max_size=3) as pool:
            assert len(pool._idle) == 2

    run(main)


def test_failed_connect_keeps_slot() -> None:
    """A failed connect gives the slot back."""

    async def main() -> None:
        pool = await korpg.create_pool("postgresql://u@127.0.0.1:1/d?sslmode=disable", max_size=1)
        for _ in range(2):
            with pytest.raises(OSError):
                async with pool.acquire(timeout=1):
                    pass
        await pool.close()

    run(main)


def test_bad_sizes() -> None:
    """Bad sizes raise ValueError."""
    for kwargs in ({"max_size": 0}, {"min_size": -1}, {"min_size": 3, "max_size": 2}):
        with pytest.raises(ValueError):
            run(lambda kwargs=kwargs: korpg.create_pool(DSN or "", **kwargs))  # type: ignore[misc]


def test_close_waits_for_a_connection_being_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    """A connect finishing after close() is closed, not handed out."""
    from korpg import _pool

    real_connect = _pool.connect
    opened: list[korpg.Connection] = []

    async def slow_connect(dsn: str, **kwargs: object) -> korpg.Connection:
        await asyncio.sleep(0.3)
        conn = await real_connect(dsn, **kwargs)  # type: ignore[arg-type]
        opened.append(conn)
        return conn

    monkeypatch.setattr(_pool, "connect", slow_connect)

    async def main() -> None:
        pool = await korpg.create_pool(DSN or "", max_size=2)

        async def acquire() -> None:
            async with pool.acquire():
                pytest.fail("a closed pool handed out a connection")

        task = asyncio.ensure_future(acquire())
        await asyncio.sleep(0.05)
        await pool.close()
        assert all(c.is_closed() for c in opened)
        with pytest.raises(InterfaceError):
            await task

    run(main)
