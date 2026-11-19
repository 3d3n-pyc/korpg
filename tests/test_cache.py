"""Prepared-statement cache tests."""

from __future__ import annotations

import asyncio
import datetime
import os
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import pytest

import korpg

DSN = os.environ.get("KORPG_TEST_DSN")
needs_pg = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")
LIST = "SELECT statement FROM pg_prepared_statements WHERE statement NOT LIKE '%pg_prepared_statements%' ORDER BY 1"


def run(fn: Callable[[korpg.Connection], Awaitable[R]], **options: Any) -> R:
    """Run `fn` with a fresh connection in a fresh loop."""

    async def main() -> R:
        async with await korpg.connect(DSN or "", **options) as conn:
            return await fn(conn)

    return asyncio.run(main())


async def prepared(conn: korpg.Connection) -> list[str]:
    """The SQL of the statements prepared on this session."""
    return [r[0] for r in await conn.fetch(LIST)]


@needs_pg
def test_second_query_reuses_the_statement() -> None:
    """The same query twice parses once."""

    async def go(conn: korpg.Connection) -> tuple[int, int, list[str]]:
        await conn.fetch("SELECT $1::int8", 1)
        first = conn._statement_count
        rows = await conn.fetch("SELECT $1::int8", 2)
        assert rows == [(2,)]
        return first, conn._statement_count, await prepared(conn)

    first, second, names = run(go)
    assert first == second == 1
    assert names == ["SELECT $1::int8"]


@needs_pg
def test_different_param_types_use_different_statements() -> None:
    """The same SQL with other parameter types is prepared again."""

    async def go(conn: korpg.Connection) -> Any:
        a = await conn.fetchrow("SELECT $1", 5)
        b = await conn.fetchrow("SELECT $1", "x")
        c = await conn.fetchrow("SELECT $1", 6)
        return a, b, c, conn._statement_count

    assert run(go) == ((5,), ("x",), (6,), 2)


@needs_pg
def test_small_cache_evicts_and_closes() -> None:
    """With room for two statements, the oldest is closed on the server."""

    async def go(conn: korpg.Connection) -> list[str]:
        for n in (1, 2, 3):
            await conn.fetch(f"SELECT {n}")
        # The listing query is cached too, so it evicts "SELECT 2" first.
        return await prepared(conn)

    assert run(go, statement_cache_size=2) == ["SELECT 3"]


@needs_pg
def test_changed_column_type_is_retried() -> None:
    """A stale cached plan is replaced and the query runs again."""

    async def go(conn: korpg.Connection) -> Any:
        await conn.execute("CREATE TEMP TABLE t (a int4)")
        await conn.execute("INSERT INTO t VALUES (1)")
        assert await conn.fetch("SELECT a FROM t") == [(1,)]
        await conn.execute("ALTER TABLE t ALTER COLUMN a TYPE text USING a::text")
        return await conn.fetch("SELECT a FROM t")

    assert run(go) == [("1",)]


@needs_pg
def test_stale_statement_in_transaction_raises_then_recovers() -> None:
    """Inside a transaction block the error is raised, and the next try works."""

    async def go(conn: korpg.Connection) -> Any:
        await conn.execute("CREATE TEMP TABLE t (a int4)")
        await conn.execute("INSERT INTO t VALUES (1)")
        await conn.fetch("SELECT a FROM t")
        await conn.execute("BEGIN")
        await conn.execute("ALTER TABLE t ALTER COLUMN a TYPE text USING a::text")
        with pytest.raises(korpg.PostgresError):
            await conn.fetch("SELECT a FROM t")
        await conn.execute("ROLLBACK")
        return await conn.fetch("SELECT a FROM t")

    assert run(go) == [(1,)]


@needs_pg
def test_cache_disabled_uses_no_named_statement() -> None:
    """`statement_cache_size=0` keeps the unnamed statement only."""

    async def go(conn: korpg.Connection) -> Any:
        await conn.fetch("SELECT $1::int8", 1)
        return await conn.fetch("SELECT $1::int8", 2), await prepared(conn)

    assert run(go, statement_cache_size=0) == ([(2,)], [])


@needs_pg
def test_rows_decode_from_cache() -> None:
    """Every P1 type decodes the same on the first and the cached run."""
    sql = (
        "SELECT 1::int2, 2::int4, 3::int8, 1.5::float4, 2.5::float8, true, 'x'::text, "
        "'\\x01'::bytea, '2024-01-02 03:04:05'::timestamp, now()::timestamptz, $1::uuid, NULL::int4"
    )
    u = uuid.uuid4()

    async def go(conn: korpg.Connection) -> Any:
        first = await conn.fetchrow(sql, u)
        again = await conn.fetchrow(sql, u)
        return first, again

    first, again = run(go)
    assert first[:9] == (1, 2, 3, 1.5, 2.5, True, "x", b"\x01", datetime.datetime(2024, 1, 2, 3, 4, 5))
    assert first[10:] == (u, None)
    assert first[:9] == again[:9] and again[10:] == (u, None)


@needs_pg
def test_failed_first_use_is_not_cached() -> None:
    """A query that fails at run time leaves nothing in the cache."""

    async def go(conn: korpg.Connection) -> Any:
        with pytest.raises(korpg.PostgresError):
            await conn.fetch("SELECT 1 / $1::int4", 0)
        assert not conn._cache
        assert await conn.fetch("SELECT 1 / $1::int4", 1) == [(1,)]
        return await prepared(conn)

    assert run(go) == ["SELECT 1 / $1::int4"]
