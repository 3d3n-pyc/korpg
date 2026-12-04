"""Tests for `fetch_columns` against the local test server."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import TypeVar

import pytest

import korpg
from korpg import PostgresError

DSN = os.environ.get("KORPG_TEST_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")


def run(fn: Callable[[korpg.Connection], Awaitable[R]]) -> R:
    """Run `fn` with a fresh connection in a fresh loop."""

    async def main() -> R:
        async with await korpg.connect(DSN or "") as conn:
            return await fn(conn)

    return asyncio.run(main())


def test_names_and_rows() -> None:
    """Names come in order and rows decode as in fetch."""
    got = run(lambda c: c.fetch_columns("SELECT 1 AS a, 'x'::text AS b"))
    assert got == (("a", "b"), [(1, "x")])


def test_duplicate_names_kept() -> None:
    """Duplicate column names are not merged."""
    got = run(lambda c: c.fetch_columns("SELECT 1 AS a, 2 AS a"))
    assert got == (("a", "a"), [(1, 2)])


def test_params_and_cache() -> None:
    """Parameters work, also when the statement is already cached."""

    async def go(conn: korpg.Connection) -> list[object]:
        await conn.fetch("SELECT $1::int AS n", 1)
        first = await conn.fetch_columns("SELECT $1::int AS n", 2)
        second = await conn.fetch_columns("SELECT $1::int AS n", 3)
        return [first, second, await conn.fetch("SELECT $1::int AS n", 4)]

    assert run(go) == [(("n",), [(2,)]), (("n",), [(3,)]), [(4,)]]


def test_empty_result_keeps_names() -> None:
    """No rows still gives the names."""
    got = run(lambda c: c.fetch_columns("SELECT 1 AS a WHERE false"))
    assert got == (("a",), [])


def test_no_columns() -> None:
    """A statement without columns gives empty names and rows."""

    async def go(conn: korpg.Connection) -> object:
        await conn.execute("CREATE TEMP TABLE t_cols (a int)")
        return await conn.fetch_columns("UPDATE t_cols SET a = 1")

    assert run(go) == ((), [])


def test_error_raises() -> None:
    """A server error raises, and the connection stays usable."""

    async def go(conn: korpg.Connection) -> object:
        with pytest.raises(PostgresError):
            await conn.fetch_columns("SELECT 1/0")
        return await conn.fetch_columns("SELECT 1 AS a")

    assert run(go) == (("a",), [(1,)])


def test_second_call_does_not_reparse() -> None:
    """A cached statement keeps its names: no new statement is prepared."""

    async def go(conn: korpg.Connection) -> object:
        sql = "SELECT $1::int AS n"
        await conn.fetch(sql, 1)
        await conn.fetch_columns(sql, 2)
        count = conn._statement_count
        got = await conn.fetch_columns(sql, 3)
        assert conn._statement_count == count
        return got

    assert run(go) == (("n",), [(3,)])
