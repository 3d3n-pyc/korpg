"""Query tests against the local test server (see tests/pg/start.sh)."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import math
import os
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import msgspec
import pytest

import korpg
from korpg import ConnectionClosedError, InterfaceError, PostgresError, UniqueViolation

DSN = os.environ.get("KORPG_TEST_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")


def run(fn: Callable[[korpg.Connection], Awaitable[R]]) -> R:
    """Run `fn` with a fresh connection in a fresh loop."""

    async def main() -> R:
        async with await korpg.connect(DSN or "") as conn:
            return await fn(conn)

    return asyncio.run(main())


def roundtrip(cast: str, value: object) -> object:
    """Send `value` as a parameter and read it back as a column."""

    async def go(conn: korpg.Connection) -> object:
        row = await conn.fetchrow(f"SELECT $1::{cast}", value)
        assert row is not None
        return row[0]

    return run(go)


@pytest.mark.parametrize(
    ("cast", "value"),
    [
        ("int2", -32768),
        ("int2", 32767),
        ("int4", -(2**31)),
        ("int4", 2**31 - 1),
        ("int8", -(2**63)),
        ("int8", 2**63 - 1),
        ("float8", 1.5),
        ("float8", math.inf),
        ("float8", -math.inf),
        ("float4", 0.5),
        ("text", "héllo wörld ✓ 日本"),
        ("bool", True),
        ("bool", False),
        ("bytea", b"\x00\x01\xff"),
        ("uuid", uuid.uuid4()),
        ("timestamptz", dt.datetime(2024, 5, 6, 7, 8, 9, 123456, tzinfo=dt.timezone.utc)),
        ("int4", None),
        ("text", None),
    ],
)
def test_roundtrip(cast: str, value: object) -> None:
    """Each type survives a trip as parameter and column."""
    assert roundtrip(cast, value) == value


def test_nan() -> None:
    """NaN comes back as NaN for both float types."""
    for cast in ("float4", "float8"):
        out = roundtrip(cast, math.nan)
        assert isinstance(out, float) and math.isnan(out)


def test_timestamptz_infinity() -> None:
    """Infinite timestamps are decoded without error."""

    async def go(conn: korpg.Connection) -> list[tuple[Any, ...]]:
        return await conn.fetch("SELECT 'infinity'::timestamptz, '-infinity'::timestamptz")

    (row,) = run(go)
    assert row[0] != row[1]


def test_int_param_and_text_param() -> None:
    """A Python int is an int4 parameter; a str is sent as text and parsed by the server."""

    async def go(conn: korpg.Connection) -> tuple[Any, Any]:
        a = await conn.fetchrow("SELECT $1::int4", 7)
        b = await conn.fetchrow("SELECT $1::int4", "42")
        assert a is not None and b is not None
        return a[0], b[0]

    assert run(go) == (7, 42)


def test_many_rows() -> None:
    """10k rows arrive in order, across several batches."""

    async def go(conn: korpg.Connection) -> list[tuple[Any, ...]]:
        return await conn.fetch("SELECT g, g::text FROM generate_series(1, 10000) g")

    rows = run(go)
    assert len(rows) == 10000
    assert rows[0] == (1, "1") and rows[-1] == (10000, "10000")


class Point(msgspec.Struct):
    """A msgspec row type."""

    x: int
    y: str


@dataclasses.dataclass
class Pair:
    """A dataclass row type."""

    x: int
    y: str


def test_row_type() -> None:
    """Rows are built with the given class."""

    async def go(conn: korpg.Connection) -> tuple[Any, Any]:
        a = await conn.fetch("SELECT 1, 'a'", row_type=Point)
        b = await conn.fetchrow("SELECT 2, 'b'", row_type=Pair)
        return a, b

    a, b = run(go)
    assert a == [Point(1, "a")] and b == Pair(2, "b")


def test_fetchrow_none() -> None:
    """fetchrow returns None when there is no row."""

    async def go(conn: korpg.Connection) -> object:
        return await conn.fetchrow("SELECT 1 WHERE false")

    assert run(go) is None


def test_execute_tags() -> None:
    """execute returns the command tag; an empty query gives an empty string."""

    async def go(conn: korpg.Connection) -> list[str]:
        return [
            await conn.execute("CREATE TEMP TABLE t (a int PRIMARY KEY)"),
            await conn.execute("INSERT INTO t VALUES ($1)", 1),
            await conn.execute("UPDATE t SET a = a + 1"),
            await conn.execute(""),
        ]

    assert run(go) == ["CREATE TABLE", "INSERT 0 1", "UPDATE 1", ""]


def test_errors_keep_connection() -> None:
    """A server error raises, and the connection still works afterwards."""

    async def go(conn: korpg.Connection) -> tuple[str, str, Any]:
        await conn.execute("CREATE TEMP TABLE u (a int PRIMARY KEY)")
        await conn.execute("INSERT INTO u VALUES (1)")
        with pytest.raises(UniqueViolation) as dup:
            await conn.execute("INSERT INTO u VALUES (1)")
        with pytest.raises(PostgresError) as syn:
            await conn.fetch("SELEC 1")
        row = await conn.fetchrow("SELECT 5")
        assert row is not None
        return dup.value.sqlstate, syn.value.sqlstate, row[0]

    assert run(go) == ("23505", "42601", 5)


def test_concurrent_use() -> None:
    """A second concurrent call fails at once; the first one completes."""

    async def go(conn: korpg.Connection) -> list[object]:
        return await asyncio.gather(
            conn.fetch("SELECT pg_sleep(0.2), 1"),
            conn.fetch("SELECT 2"),
            return_exceptions=True,
        )

    first, second = run(go)
    assert isinstance(second, InterfaceError)
    assert first == [(first[0][0], 1)]  # type: ignore[index]


def test_closed() -> None:
    """A closed connection raises ConnectionClosedError."""

    async def main() -> None:
        conn = await korpg.connect(DSN or "")
        conn.close()
        with pytest.raises(ConnectionClosedError):
            await conn.fetch("SELECT 1")

    asyncio.run(main())


def test_cancel_closes() -> None:
    """Cancelling a running query closes the connection."""

    async def main() -> None:
        conn = await korpg.connect(DSN or "")
        task = asyncio.ensure_future(conn.fetch("SELECT pg_sleep(5)"))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ConnectionClosedError):
            await conn.fetch("SELECT 1")

    asyncio.run(main())


def test_unsupported_type_is_bytes() -> None:
    """A column type korpg does not decode comes back as bytes."""

    async def go(conn: korpg.Connection) -> object:
        row = await conn.fetchrow("SELECT '1 day'::interval")
        assert row is not None
        return row[0]

    assert isinstance(run(go), bytes)
