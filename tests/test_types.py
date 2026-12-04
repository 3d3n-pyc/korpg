"""Decoding of date, time, numeric, json, jsonb and interval results."""

from __future__ import annotations

import asyncio
import datetime as dt
import os
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, TypeVar

import pytest

import korpg

DSN = os.environ.get("KORPG_TEST_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")


def run(fn: Callable[[korpg.Connection], Awaitable[R]]) -> R:
    """Run `fn` with a fresh connection in a fresh loop."""

    async def main() -> R:
        async with await korpg.connect(DSN or "") as conn:
            return await fn(conn)

    return asyncio.run(main())


def one(sql: str) -> Any:
    """Return the first column of the first row of `sql`."""

    async def go(conn: korpg.Connection) -> Any:
        row = await conn.fetchrow(sql)
        assert row is not None
        return row[0]

    return run(go)


def test_date() -> None:
    """A date decodes to datetime.date, with infinity at the limits."""
    assert one("SELECT '2024-02-29'::date") == dt.date(2024, 2, 29)
    assert one("SELECT '1999-12-31'::date") == dt.date(1999, 12, 31)
    assert one("SELECT 'infinity'::date") == dt.date.max
    assert one("SELECT '-infinity'::date") == dt.date.min


def test_time() -> None:
    """A time decodes to datetime.time."""
    assert one("SELECT '13:14:15.000016'::time") == dt.time(13, 14, 15, 16)
    assert one("SELECT '00:00:00'::time") == dt.time(0, 0)


@pytest.mark.parametrize(
    "text",
    [
        "0",
        "1",
        "-1",
        "12345678901234567890.123456789012345678",
        "-0.0001",
        "0.5",
        "100000000",
        "1.50",
        "0.00000000000000000001",
        "-99999999999999999999999.9",
    ],
)
def test_numeric(text: str) -> None:
    """A numeric decodes to the exact Decimal, scale included."""
    value = one(f"SELECT '{text}'::numeric")
    assert isinstance(value, Decimal)
    assert str(value) == str(Decimal(text))


def test_numeric_special() -> None:
    """NaN and the infinities decode to the matching Decimal."""
    assert one("SELECT 'NaN'::numeric").is_nan()
    assert one("SELECT 'Infinity'::numeric") == Decimal("Infinity")
    assert one("SELECT '-Infinity'::numeric") == Decimal("-Infinity")


def test_json() -> None:
    """json and jsonb decode to str."""
    assert one("""SELECT '{"a": 1}'::json""") == '{"a": 1}'
    assert one("""SELECT '{"a":1}'::jsonb""") == '{"a": 1}'
    assert one("SELECT '[1, 2]'::jsonb") == "[1, 2]"


def test_interval() -> None:
    """An interval without months decodes to an exact timedelta."""
    value = one("SELECT '1 day 02:03:04.000005'::interval")
    assert value == dt.timedelta(days=1, hours=2, minutes=3, seconds=4, microseconds=5)
    assert one("SELECT '-3 days'::interval") == dt.timedelta(days=-3)


def test_interval_months() -> None:
    """An interval with months raises an error that says so."""
    with pytest.raises(Exception, match="months"):
        one("SELECT '1 month'::interval")


def test_nulls() -> None:
    """NULL of each new type is None."""
    for cast in ("date", "time", "numeric", "json", "jsonb", "interval"):
        assert one(f"SELECT NULL::{cast}") is None
