"""Transaction tests against the local test server (see tests/pg/start.sh)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import TypeVar

import pytest

import korpg
from korpg import InterfaceError, PostgresError

DSN = os.environ.get("KORPG_TEST_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")


def run(fn: Callable[[korpg.Connection], Awaitable[R]]) -> R:
    """Run `fn` with a fresh connection and a temp table `t(v int)`."""

    async def main() -> R:
        async with await korpg.connect(DSN or "") as conn:
            await conn.execute("CREATE TEMP TABLE t (v int)")
            return await fn(conn)

    return asyncio.run(main())


async def count(conn: korpg.Connection) -> int:
    """Number of rows in `t`."""
    return (await conn.fetchrow("SELECT count(*) FROM t"))[0]  # type: ignore[index]


def test_commit_and_status() -> None:
    async def body(conn: korpg.Connection) -> None:
        assert conn.transaction_status == "idle"
        async with conn.transaction():
            assert conn.transaction_status == "transaction"
            await conn.execute("INSERT INTO t VALUES (1)")
        assert conn.transaction_status == "idle"
        assert await count(conn) == 1

    run(body)


def test_rollback_on_exception() -> None:
    async def body(conn: korpg.Connection) -> None:
        with pytest.raises(KeyError):
            async with conn.transaction():
                await conn.execute("INSERT INTO t VALUES (1)")
                raise KeyError("x")
        assert conn.transaction_status == "idle"
        assert await count(conn) == 0

    run(body)


def test_nested_rollback_keeps_outer_work() -> None:
    async def body(conn: korpg.Connection) -> None:
        async with conn.transaction():
            await conn.execute("INSERT INTO t VALUES (1)")
            with pytest.raises(KeyError):
                async with conn.transaction():
                    await conn.execute("INSERT INTO t VALUES (2)")
                    raise KeyError("x")
            assert conn.transaction_status == "transaction"
        assert await count(conn) == 1

    run(body)


def test_options_visible() -> None:
    async def body(conn: korpg.Connection) -> None:
        async with conn.transaction(isolation="serializable", readonly=True):
            assert (await conn.fetchrow("SHOW transaction_isolation"))[0] == "serializable"  # type: ignore[index]
            assert (await conn.fetchrow("SHOW transaction_read_only"))[0] == "on"  # type: ignore[index]

    run(body)


def test_bad_isolation_and_nested_options() -> None:
    async def body(conn: korpg.Connection) -> None:
        with pytest.raises(ValueError):
            conn.transaction(isolation="bogus")
        async with conn.transaction():
            with pytest.raises(InterfaceError):
                async with conn.transaction(readonly=True):
                    pass

    run(body)


def test_error_inside_then_exit_rolls_back() -> None:
    async def body(conn: korpg.Connection) -> None:
        with pytest.raises(InterfaceError):
            async with conn.transaction():
                await conn.execute("INSERT INTO t VALUES (1)")
                with pytest.raises(PostgresError):
                    await conn.execute("SELECT 1/0")
                assert conn.transaction_status == "error"
        assert conn.transaction_status == "idle"
        assert await count(conn) == 0

    run(body)


def test_manual_end_is_an_error() -> None:
    async def body(conn: korpg.Connection) -> None:
        with pytest.raises(InterfaceError):
            async with conn.transaction():
                await conn.execute("COMMIT")

    run(body)


def test_cancel_inside_block_rolls_back() -> None:
    async def body(conn: korpg.Connection) -> None:
        async def work() -> None:
            async with conn.transaction():
                await conn.execute("INSERT INTO t VALUES (1)")
                await conn.execute("SELECT pg_sleep(10)")

        task = asyncio.ensure_future(work())
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert conn.transaction_status == "idle"
        assert await count(conn) == 0

    run(body)


def test_manual_rollback_then_begin_in_nested_block() -> None:
    """Ending a nested block after a hand-made ROLLBACK + BEGIN raises InterfaceError."""

    async def body(conn: korpg.Connection) -> None:
        with pytest.raises(InterfaceError, match="ended inside"):
            async with conn.transaction():
                async with conn.transaction():
                    await conn.execute("ROLLBACK")
                    await conn.execute("BEGIN")

    run(body)
