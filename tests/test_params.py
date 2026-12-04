"""Date, time, Decimal and timedelta as query parameters."""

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
    """Run `fn` on a fresh connection."""

    async def main() -> R:
        assert DSN is not None
        conn = await korpg.connect(DSN)
        try:
            return await fn(conn)
        finally:
            await conn.close()

    return asyncio.run(main())


def one(sql: str, *args: object) -> Any:
    """Return the first column of the first row of `sql`."""

    async def go(conn: korpg.Connection) -> Any:
        row = await conn.fetchrow(sql, *args)
        assert row is not None
        return row[0]

    return run(go)


DECIMALS = [
    Decimal("0"),
    Decimal("0.00"),
    Decimal("1"),
    Decimal("-1.5"),
    Decimal("0.0001"),
    Decimal("0.00001"),
    Decimal("123456789.123456789"),
    Decimal("10000"),
    Decimal("1E+3"),
    Decimal("1.5E-7"),
    Decimal("1E+20"),
    Decimal("-1E-10"),
    Decimal("99999999999999999999.99999999999999999999"),
    Decimal("0." + "0" * 100 + "1"),
    Decimal("NaN"),
    Decimal("Infinity"),
    Decimal("-Infinity"),
]

DATES = [
    dt.date(2000, 1, 1),
    dt.date(2024, 2, 29),
    dt.date(1999, 12, 31),
    dt.date(1, 1, 2),
    dt.date(9999, 12, 30),
]


@pytest.mark.parametrize("value", DECIMALS)
def test_decimal_round_trip(value: Decimal) -> None:
    """A Decimal comes back equal and prints as Postgres prints it."""
    back = one("SELECT $1::numeric", value)
    if value.is_nan():
        assert back.is_nan()
    else:
        assert back == value
    text = one("SELECT $1::text", value)
    assert Decimal(text).is_nan() if value.is_nan() else Decimal(text) == value


def test_decimal_scale_kept() -> None:
    """The display scale survives."""
    assert one("SELECT $1::text", Decimal("1.50")) == "1.50"
    assert one("SELECT $1::text", Decimal("1E+3")) == "1000"
    assert one("SELECT $1::text", Decimal("-0.00")) == "0.00"


def test_decimal_signaling_nan_rejected() -> None:
    """sNaN has no Postgres form."""
    with pytest.raises(korpg.InterfaceError):
        one("SELECT $1", Decimal("sNaN"))


def test_decimal_too_large_rejected() -> None:
    """An absurd exponent is refused, not allocated."""
    with pytest.raises(korpg.InterfaceError):
        one("SELECT $1", Decimal("1E+999999"))


@pytest.mark.parametrize("value", DATES)
def test_date_round_trip(value: dt.date) -> None:
    """A date comes back equal and prints in ISO form."""
    assert one("SELECT $1::date", value) == value
    assert one("SELECT $1::text", value) == value.isoformat()


def test_date_limits_are_infinity() -> None:
    """date.max and date.min are infinity, as when decoding."""
    assert one("SELECT $1::text", dt.date.max) == "infinity"
    assert one("SELECT $1::text", dt.date.min) == "-infinity"
    assert one("SELECT $1::date", dt.date.max) == dt.date.max


def test_date_comparison() -> None:
    """The server sees a real date."""
    assert one("SELECT $1 = '2024-02-29'::date", dt.date(2024, 2, 29)) is True
    assert one("SELECT $1 = '2024-02-29'::date", dt.date(2024, 3, 1)) is False


@pytest.mark.parametrize(
    "value",
    [
        dt.time(0, 0),
        dt.time(12, 34, 56),
        dt.time(23, 59, 59, 999999),
        dt.time(0, 0, 0, 1),
    ],
)
def test_time_round_trip(value: dt.time) -> None:
    """A naive time comes back equal and prints in ISO form."""
    assert one("SELECT $1::time", value) == value
    assert one("SELECT $1::text", value) == value.isoformat()


def test_time_comparison() -> None:
    """The server sees a real time."""
    assert one("SELECT $1 = '10:30:00'::time", dt.time(10, 30)) is True


def test_time_with_tzinfo_is_timetz() -> None:
    """A time with a tzinfo round-trips as timetz."""
    value = dt.time(1, 2, tzinfo=dt.timezone.utc)
    assert one("SELECT $1", value) == value
    assert one("SELECT pg_typeof($1)::text", value) == "time with time zone"


@pytest.mark.parametrize(
    "value",
    [
        dt.timedelta(0),
        dt.timedelta(days=3, hours=4, minutes=5, seconds=6, microseconds=7),
        dt.timedelta(days=-3),
        dt.timedelta(seconds=-1),
        dt.timedelta(microseconds=-1),
        dt.timedelta(days=-1, seconds=1, microseconds=1),
        dt.timedelta(days=100000, microseconds=999999),
    ],
)
def test_timedelta_round_trip(value: dt.timedelta) -> None:
    """A timedelta comes back equal."""
    assert one("SELECT $1::interval", value) == value
    assert one("SELECT $1", value) == value


def test_timedelta_text_and_comparison() -> None:
    """Days and time stay separate; the server compares them."""
    assert one("SELECT $1::text", dt.timedelta(days=1, seconds=3661)) == "1 day 01:01:01"
    assert one("SELECT $1::text", dt.timedelta(seconds=-1)) == "-00:00:01"
    assert one("SELECT $1::text", dt.timedelta(days=-1, seconds=1)) == "-23:59:59"
    assert one("SELECT $1 = interval '2 days 1 microsecond'", dt.timedelta(2, 0, 1)) is True


def test_arrays_of_new_types() -> None:
    """Lists of the new types are typed arrays."""
    dates = [dt.date(2024, 1, 1), None, dt.date(2024, 2, 29)]
    assert one("SELECT $1::date[]", dates) == dates
    decimals = [Decimal("1.5"), Decimal("-2"), None]
    assert one("SELECT $1::numeric[]", decimals) == decimals
    times = [dt.time(1, 2, 3)]
    assert one("SELECT $1::time[]::text", times) == "{01:02:03}"
    deltas = [dt.timedelta(days=1, seconds=2)]
    assert one("SELECT $1::interval[]::text", deltas) == '{"1 day 00:00:02"}'
