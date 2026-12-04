"""LISTEN/NOTIFY tests against the local test server (see tests/pg/start.sh)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import pytest

import korpg

DSN = os.environ.get("KORPG_TEST_DSN") or ""
pytestmark = pytest.mark.skipif(not DSN, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")


def run(fn: Callable[[], Awaitable[R]]) -> R:
    """Run a coroutine function to the end."""
    return asyncio.run(fn())  # type: ignore[arg-type]


def collector() -> tuple[list[tuple[int, str, str]], asyncio.Event, Callable[..., None]]:
    """Return a list, an event set on each delivery, and a callback that fills them."""
    got: list[tuple[int, str, str]] = []
    event = asyncio.Event()

    def callback(conn: Any, pid: int, channel: str, payload: str) -> None:
        got.append((pid, channel, payload))
        event.set()

    return got, event, callback


def test_idle_delivery() -> None:
    """A notification from another connection reaches an idle listener."""

    async def main() -> None:
        async with await korpg.connect(DSN) as a, await korpg.connect(DSN) as b:
            got, event, cb = collector()
            await a.add_listener("chan", cb)
            await b.notify("chan", "hello")
            await asyncio.wait_for(event.wait(), 5)
            assert got == [(b.backend_pid, "chan", "hello")]

    run(main)


def test_delivery_during_query() -> None:
    """A notification that arrives mid-query does not disturb its result."""

    async def main() -> None:
        async with await korpg.connect(DSN) as a, await korpg.connect(DSN) as b:
            got, event, cb = collector()
            await a.add_listener("chan", cb)
            query = asyncio.create_task(a.fetch("SELECT pg_sleep(1), 42"))
            await asyncio.sleep(0.3)
            await b.notify("chan", "mid")
            rows = await query
            assert rows[0][1] == 42
            await asyncio.wait_for(event.wait(), 5)
            assert got[0][2] == "mid"

    run(main)


def test_async_callback() -> None:
    """A coroutine function works as a callback."""

    async def main() -> None:
        async with await korpg.connect(DSN) as a, await korpg.connect(DSN) as b:
            event = asyncio.Event()
            seen: list[str] = []

            async def cb(conn: Any, pid: int, channel: str, payload: str) -> None:
                await asyncio.sleep(0)
                seen.append(payload)
                event.set()

            await a.add_listener("chan", cb)
            await b.notify("chan", "async")
            await asyncio.wait_for(event.wait(), 5)
            assert seen == ["async"]

    run(main)


def test_quoted_channel() -> None:
    """A channel with a quote and spaces is quoted correctly."""

    async def main() -> None:
        name = 'we"ird chan'
        async with await korpg.connect(DSN) as a, await korpg.connect(DSN) as b:
            got, event, cb = collector()
            await a.add_listener(name, cb)
            await b.notify(name, "x")
            await asyncio.wait_for(event.wait(), 5)
            assert got[0][1:] == (name, "x")

    run(main)


def test_remove_listener() -> None:
    """After remove_listener nothing is delivered."""

    async def main() -> None:
        async with await korpg.connect(DSN) as a, await korpg.connect(DSN) as b:
            got, event, cb = collector()
            await a.add_listener("chan", cb)
            await a.remove_listener("chan", cb)
            await b.notify("chan", "no")
            await a.fetch("SELECT 1")
            await asyncio.sleep(0.2)
            assert got == []

    run(main)


def test_raising_callback() -> None:
    """A callback that raises is reported but the connection keeps working."""

    async def main() -> None:
        asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: None)
        async with await korpg.connect(DSN) as a, await korpg.connect(DSN) as b:
            event = asyncio.Event()

            def bad(conn: Any, pid: int, channel: str, payload: str) -> None:
                event.set()
                raise RuntimeError("boom")

            await a.add_listener("chan", bad)
            await b.notify("chan", "x")
            await asyncio.wait_for(event.wait(), 5)
            assert await a.fetch("SELECT 1") == [(1,)]

    run(main)


def test_pool_drops_listening_connection() -> None:
    """A connection with a listener is closed, not put back in the pool."""

    async def main() -> None:
        async with await korpg.create_pool(DSN, max_size=1) as pool:
            async with pool.acquire() as conn:
                await conn.add_listener("chan", lambda *args: None)
            assert conn.is_closed()
            async with pool.acquire() as other:
                assert other is not conn
                assert await other.fetch("SELECT 1") == [(1,)]

    run(main)
