"""Tests for `execute_script` and `is_closed`."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from typing import TypeVar

import pytest

import korpg
from korpg import PostgresError

DSN = os.environ.get("KORPG_TEST_DSN")
needs_pg = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")


def run(fn: Callable[[korpg.Connection], Awaitable[R]]) -> R:
    """Run `fn` with a fresh connection."""
    import asyncio

    async def main() -> R:
        assert DSN is not None
        async with await korpg.connect(DSN) as conn:
            return await fn(conn)

    return asyncio.run(main())


@needs_pg
def test_script_ddl_and_insert() -> None:
    """A multi-statement script runs and returns None."""

    async def go(conn: korpg.Connection) -> tuple[object, list[tuple[int]]]:
        script = (
            "CREATE TEMP TABLE s1 (id int, name text);"
            "INSERT INTO s1 VALUES (1, 'a'), (2, 'b');"
            "CREATE INDEX s1_id ON s1 (id)"
        )
        result = await conn.execute_script(script)
        rows = await conn.fetch("SELECT id FROM s1 ORDER BY id")
        return result, rows

    result, rows = run(go)
    assert result is None
    assert rows == [(1,), (2,)]


@needs_pg
def test_script_error_keeps_connection_usable() -> None:
    """An error in the second statement raises, then queries still work."""

    async def go(conn: korpg.Connection) -> list[tuple[int]]:
        with pytest.raises(PostgresError):
            await conn.execute_script(
                "CREATE TEMP TABLE s3 (id int); SELECT * FROM no_such_table_xyz; CREATE TEMP TABLE s4 (id int)"
            )
        assert not conn.is_closed()
        return await conn.fetch("SELECT $1::int", 7)

    assert run(go) == [(7,)]


@needs_pg
def test_execute_returns_tag() -> None:
    """`execute` returns the command tag."""

    async def go(conn: korpg.Connection) -> str:
        await conn.execute("CREATE TEMP TABLE s2 (id int)")
        return await conn.execute("INSERT INTO s2 VALUES (1)")

    assert run(go) == "INSERT 0 1"


@needs_pg
def test_is_closed_after_close_and_break() -> None:
    """`is_closed` is true after close() and after the transport dies."""

    async def go(conn: korpg.Connection) -> tuple[bool, bool, bool]:
        before = conn.is_closed()
        conn._closed = True  # the state _recover leaves after a failed drain
        broken = conn.is_closed()
        conn._closed = False
        await conn.close()
        return before, broken, conn.is_closed()

    assert run(go) == (False, True, True)


@needs_pg
def test_script_with_selects_and_ddl() -> None:
    """A script that returns rows runs, and the next fetch works."""

    async def go(conn: korpg.Connection) -> list[tuple[int]]:
        await conn.execute_script("SELECT pg_advisory_lock(1); CREATE TEMP TABLE s5 (x int); SELECT 1")
        return await conn.fetch("SELECT $1::int", 3)

    assert run(go) == [(3,)]


@needs_pg
def test_script_select_then_error() -> None:
    """A script with a SELECT then an error raises and leaves the connection usable."""

    async def go(conn: korpg.Connection) -> list[tuple[int]]:
        with pytest.raises(PostgresError):
            await conn.execute_script("SELECT 1; SELECT * FROM no_such_table_xyz")
        return await conn.fetch("SELECT $1::int", 4)

    assert run(go) == [(4,)]


@needs_pg
def test_fetch_after_script_decodes_binary() -> None:
    """The skip flag is reset: a later fetch decodes binary rows."""

    async def go(conn: korpg.Connection) -> list[tuple[int, str]]:
        await conn.execute_script("SELECT 1")
        return await conn.fetch("SELECT 5, 'x'::text")

    assert run(go) == [(5, "x")]
