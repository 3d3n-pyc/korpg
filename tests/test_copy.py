"""Tests of binary COPY in and out, against a server."""

from __future__ import annotations

import asyncio
import datetime
import decimal
import json
import os
import resource
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any, TypeVar

import pytest

import korpg
from korpg import InterfaceError, PostgresError

DSN = os.environ.get("KORPG_TEST_DSN")
needs_pg = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")


def run(fn: Callable[[korpg.Connection], Awaitable[R]]) -> R:
    """Run `fn` with a fresh connection."""

    async def main() -> R:
        assert DSN is not None
        async with await korpg.connect(DSN) as conn:
            return await fn(conn)

    return asyncio.run(main())


@needs_pg
def test_round_trip_types() -> None:
    """Many column types, arrays and NULLs survive a copy in and out."""
    ts = datetime.datetime(2024, 5, 6, 7, 8, 9, tzinfo=datetime.timezone.utc)
    rows = [
        (1, 2**40, "héllo", decimal.Decimal("12.50"), ts, True, uuid.uuid4(), '{"a": [1, 2]}', [1, 2, 3], ["x", None]),
        (None,) * 10,
    ]

    async def go(conn: korpg.Connection) -> tuple[int, list[tuple[Any, ...]]]:
        await conn.execute(
            "CREATE TEMP TABLE c1 (a int4, b int8, c text, d numeric, e timestamptz, f bool,"
            " g uuid, h jsonb, i int4[], j text[])"
        )
        n = await conn.copy_from_records("c1", rows)
        return n, await conn.copy_to("c1")

    n, got = run(go)
    assert n == 2
    assert got[1] == rows[1]
    assert got[0][:7] == rows[0][:7]
    assert got[0][8:] == rows[0][8:]
    assert json.loads(got[0][7]) == {"a": [1, 2]} if isinstance(got[0][7], str) else got[0][7] == {"a": [1, 2]}


@needs_pg
def test_100k_rows_bounded_memory() -> None:
    """A big generator is streamed, not buffered."""

    def gen() -> Iterator[tuple[int, str]]:
        for i in range(100_000):
            yield (i, "x" * 200)

    async def go(conn: korpg.Connection) -> tuple[int, list[tuple[int]], int]:
        await conn.execute("CREATE TEMP TABLE c2 (a int4, b text)")
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        n = await conn.copy_from_records("c2", gen())
        after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return n, await conn.fetch("SELECT count(*) FROM c2"), after - before

    n, count, growth_kb = run(go)
    assert n == 100_000
    assert count == [(100_000,)]
    assert growth_kb < 15_000  # the data is 20 MB


@needs_pg
def test_columns_schema_and_odd_name() -> None:
    """A column subset, a schema and a table name with quotes and spaces."""

    async def go(conn: korpg.Connection) -> list[tuple[Any, ...]]:
        await conn.execute_script('CREATE SCHEMA "my s"; CREATE TABLE "my s"."t""q" (a int, b text DEFAULT \'d\')')
        n = await conn.copy_from_records('t"q', [(1,), (2,)], columns=["a"], schema="my s")
        assert n == 2
        return await conn.copy_to('t"q', schema="my s", columns=["b", "a"])

    try:
        assert run(go) == [("d", 1), ("d", 2)]
    finally:
        run(lambda c: c.execute_script('DROP SCHEMA "my s" CASCADE'))


@needs_pg
def test_encode_error_leaves_connection_usable() -> None:
    """A bad value raises, inserts nothing, and the connection still works."""

    async def go(conn: korpg.Connection) -> tuple[list[tuple[int]], list[tuple[int]]]:
        await conn.execute("CREATE TEMP TABLE c3 (a int4)")
        with pytest.raises((ValueError, TypeError)):
            await conn.copy_from_records("c3", [(1,), (2**40,), (3,)])
        return await conn.fetch("SELECT count(*) FROM c3"), await conn.fetch("SELECT 1")

    assert run(go) == ([(0,)], [(1,)])


@needs_pg
def test_iterable_raises() -> None:
    """An exception from the records generator is re-raised; the connection works."""

    async def gen() -> AsyncIterator[tuple[int]]:
        yield (1,)
        raise KeyError("boom")

    async def go(conn: korpg.Connection) -> list[tuple[int]]:
        await conn.execute("CREATE TEMP TABLE c4 (a int4)")
        with pytest.raises(KeyError):
            await conn.copy_from_records("c4", gen())
        return await conn.fetch("SELECT count(*) FROM c4")

    assert run(go) == [(0,)]


@needs_pg
def test_cancel_mid_copy() -> None:
    """Cancelling a copy leaves the connection usable or closed, never stuck."""

    async def slow() -> AsyncIterator[tuple[int, str]]:
        for i in range(10**9):
            yield (i, "y" * 100)
            if i % 1000 == 0:
                await asyncio.sleep(0)

    async def go(conn: korpg.Connection) -> None:
        await conn.execute("CREATE TEMP TABLE c5 (a int4, b text)")
        task = asyncio.ensure_future(conn.copy_from_records("c5", slow()))
        await asyncio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if not conn.is_closed():
            assert await asyncio.wait_for(conn.fetch("SELECT count(*) FROM c5"), 5) == [(0,)]

    run(go)


@needs_pg
def test_unique_violation() -> None:
    """A server error is mapped to PostgresError and the connection stays usable."""

    async def go(conn: korpg.Connection) -> list[tuple[int]]:
        await conn.execute("CREATE TEMP TABLE c6 (a int4 PRIMARY KEY)")
        with pytest.raises(PostgresError):
            await conn.copy_from_records("c6", [(1,), (1,)])
        return await conn.fetch("SELECT 1")

    assert run(go) == [(1,)]


@needs_pg
def test_copy_to_query_and_transaction() -> None:
    """A query as the source, and copying inside a transaction."""

    async def go(conn: korpg.Connection) -> tuple[list[tuple[Any, ...]], list[tuple[int]]]:
        await conn.execute("CREATE TEMP TABLE c7 (a int4)")
        async with conn.transaction():
            await conn.copy_from_records("c7", [(i,) for i in range(5)])
            got = await conn.copy_query("SELECT a, a * 2 FROM c7 WHERE a > 2 ORDER BY a")
        return got, await conn.fetch("SELECT count(*) FROM c7")

    assert run(go) == ([(3, 6), (4, 8)], [(5,)])


@needs_pg
def test_busy_and_unknown_table() -> None:
    """Concurrent use raises InterfaceError; a missing table raises PostgresError."""

    async def go(conn: korpg.Connection) -> None:
        with pytest.raises(PostgresError):
            await conn.copy_from_records("no_such_table_x", [])
        task = asyncio.ensure_future(conn.copy_query("SELECT pg_sleep(0.2)"))
        await asyncio.sleep(0.05)
        with pytest.raises(InterfaceError):
            await conn.fetch("SELECT 1")
        await task

    run(go)


@needs_pg
def test_cancel_in_final_round_trip() -> None:
    """A cancel while the server finishes the COPY never leaks its result to the next query."""

    async def go(conn: korpg.Connection) -> None:
        await conn.execute("CREATE TEMP TABLE c8 (a int)")
        await conn.execute(
            "CREATE FUNCTION pg_temp.slow() RETURNS trigger LANGUAGE plpgsql AS "
            "$$BEGIN PERFORM pg_sleep(1.5); RETURN NULL; END$$"
        )
        await conn.execute("CREATE TRIGGER s AFTER INSERT ON c8 FOR EACH STATEMENT EXECUTE FUNCTION pg_temp.slow()")
        task = asyncio.ensure_future(conn.copy_from_records("c8", [(i,) for i in range(10)]))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if not conn.is_closed():
            assert await conn.fetch("SELECT 42 AS x") == [(42,)]
            assert await conn.fetch("SELECT 43 AS x") == [(43,)]

    run(go)


@needs_pg
def test_cancel_final_round_trip_through_pool() -> None:
    """Same cancel on a pooled connection: the next user gets its own result."""

    async def copy(pool: korpg.Pool) -> None:
        async with pool.acquire() as conn:
            await conn.copy_from_records("c9", [(1,)])

    async def main() -> None:
        assert DSN is not None
        async with await korpg.create_pool(DSN, max_size=1) as pool:
            async with pool.acquire() as conn:
                await conn.execute("CREATE TABLE c9 (a int)")
                await conn.execute(
                    "CREATE FUNCTION c9_slow() RETURNS trigger LANGUAGE plpgsql AS "
                    "$$BEGIN PERFORM pg_sleep(1.5); RETURN NULL; END$$"
                )
                await conn.execute("CREATE TRIGGER s AFTER INSERT ON c9 FOR EACH STATEMENT EXECUTE FUNCTION c9_slow()")
            try:
                task = asyncio.ensure_future(copy(pool))
                await asyncio.sleep(0.5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                async with pool.acquire() as conn:
                    assert await conn.fetch("SELECT 42 AS x") == [(42,)]
            finally:
                async with pool.acquire() as conn:
                    await conn.execute("DROP TABLE c9")
                    await conn.execute("DROP FUNCTION c9_slow()")

    asyncio.run(main())


@needs_pg
def test_copy_to_table_is_always_an_identifier() -> None:
    """A spaced name is a table, and SQL text is never run as SQL."""

    async def go(conn: korpg.Connection) -> list[tuple[Any, ...]]:
        await conn.execute('CREATE TEMP TABLE "my table" (a int)')
        await conn.copy_from_records("my table", [(1,), (2,)])
        with pytest.raises(PostgresError):
            await conn.copy_to("SELECT 1")
        return await conn.copy_to("my table")

    assert run(go) == [(1,), (2,)]


@needs_pg
def test_copy_query_rejects_nul() -> None:
    """copy_query runs SQL and refuses a NUL character."""

    async def go(conn: korpg.Connection) -> list[tuple[Any, ...]]:
        with pytest.raises(InterfaceError):
            await conn.copy_query("SELECT 1\0")
        return await conn.copy_query("SELECT 1, 'x'")

    assert run(go) == [(1, "x")]
