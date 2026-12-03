"""One-dimensional arrays, both directions."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, TypeVar

import pytest

import korpg

DSN = os.environ.get("KORPG_TEST_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")
UTC = dt.timezone.utc


def run(fn: Callable[[korpg.Connection], Awaitable[R]]) -> R:
    """Run `fn` with a fresh connection in a fresh loop."""

    async def main() -> R:
        async with await korpg.connect(DSN or "") as conn:
            return await fn(conn)

    return asyncio.run(main())


def one(sql: str, *args: object) -> Any:
    """Return the first column of the first row of `sql`."""

    async def go(conn: korpg.Connection) -> Any:
        row = await conn.fetchrow(sql, *args)
        assert row is not None
        return row[0]

    return run(go)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("ARRAY[1,2,3]::int2[]", [1, 2, 3]),
        ("ARRAY[1,2,3]::int4[]", [1, 2, 3]),
        ("ARRAY[1,2,3]::int8[]", [1, 2, 3]),
        ("ARRAY[1.5,2.5]::float4[]", [1.5, 2.5]),
        ("ARRAY[1.5,2.5]::float8[]", [1.5, 2.5]),
        ("ARRAY[true,false]", [True, False]),
        ("ARRAY['a','b']::text[]", ["a", "b"]),
        ("ARRAY['a','b']::varchar[]", ["a", "b"]),
        ("ARRAY['a','b']::name[]", ["a", "b"]),
        (
            "ARRAY['00000000-0000-0000-0000-000000000001']::uuid[]",
            [uuid.UUID(int=1)],
        ),
        (
            "ARRAY['2020-01-02 03:04:05']::timestamp[]",
            [dt.datetime(2020, 1, 2, 3, 4, 5)],
        ),
        (
            "ARRAY['2020-01-02 03:04:05+00']::timestamptz[]",
            [dt.datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)],
        ),
        ("ARRAY['2020-01-02']::date[]", [dt.date(2020, 1, 2)]),
        ("ARRAY[1.25, 3]::numeric[]", [Decimal("1.25"), Decimal("3.00")]),
        ("ARRAY[1,NULL,3]", [1, None, 3]),
        ("'{}'::int4[]", []),
        ("'[3:4]={7,8}'::int4[]", [7, 8]),
    ],
)
def test_decode(sql: str, expected: list[Any]) -> None:
    assert one(f"SELECT {sql}") == expected


def test_decode_two_dimensions() -> None:
    with pytest.raises((korpg.KorpgError, ValueError), match="one-dimensional"):
        one("SELECT ARRAY[[1,2],[3,4]]")


@pytest.mark.parametrize(
    ("cast", "value"),
    [
        ("int8[]", [1, None, 3]),
        ("float8[]", [1.5, 2.5]),
        ("bool[]", [True, None, False]),
        ("text[]", ["a", "b", None]),
        ("uuid[]", [uuid.UUID(int=1), uuid.UUID(int=2)]),
        ("timestamptz[]", [dt.datetime(2020, 1, 2, tzinfo=UTC)]),
        ("timestamp[]", [dt.datetime(2020, 1, 2)]),
    ],
)
def test_round_trip(cast: str, value: list[Any]) -> None:
    assert one(f"SELECT $1::{cast}", value) == value
    assert one(f"SELECT $1::{cast}", tuple(value)) == value


def test_any_with_each_type() -> None:
    assert one("SELECT $1 = ANY($2)", 2, [1, 2, 3]) is True
    assert one("SELECT $1 = ANY($2)", 9, [1, 2, 3]) is False
    assert one("SELECT $1 = ANY($2)", "b", ["a", "b"]) is True
    u = uuid.UUID(int=5)
    assert one("SELECT $1 = ANY($2)", u, [u, uuid.UUID(int=6)]) is True


def test_empty_list_in_any() -> None:
    assert one("SELECT 1 = ANY($1)", []) is False
    assert one("SELECT 'a' = ANY($1)", []) is False
    assert one("SELECT $1::int4[]", []) == []


def test_all_none_list() -> None:
    assert one("SELECT $1::int4[]", [None, None]) == [None, None]


def test_mixed_types_raise() -> None:
    with pytest.raises(TypeError):
        one("SELECT $1", [1, "a"])
    with pytest.raises(TypeError):
        one("SELECT $1", [1, 2.5])
    with pytest.raises(TypeError):
        one("SELECT $1", [[1], [2]])


def test_large_array() -> None:
    big = list(range(10_000))
    assert one("SELECT $1::int8[]", big) == big
    assert one("SELECT count(*) FROM unnest($1::int8[])", big) == 10_000
