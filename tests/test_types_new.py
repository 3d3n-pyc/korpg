"""timetz, inet, cidr, macaddr and N-dimensional arrays, as results and parameters."""

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress as ip
import os
from collections.abc import Awaitable, Callable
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


def one(sql: str, *args: object) -> Any:
    """Return the first column of the first row of `sql`."""

    async def go(conn: korpg.Connection) -> Any:
        row = await conn.fetchrow(sql, *args)
        assert row is not None
        return row[0]

    return run(go)


def tz(hours: float) -> dt.timezone:
    """A fixed offset of `hours` east of UTC."""
    return dt.timezone(dt.timedelta(hours=hours))


@pytest.mark.parametrize("hours", [-5, -3.5, 0, 2, 5.75])
def test_timetz_result(hours: float) -> None:
    """A timetz keeps its clock time and its offset, east positive."""
    sign = "+" if hours >= 0 else "-"
    minutes = round(abs(hours) * 60)
    zone = f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"
    got = one(f"SELECT '10:11:12.5{zone}'::timetz")
    assert got == dt.time(10, 11, 12, 500000, tzinfo=tz(hours))
    assert got.utcoffset() == dt.timedelta(hours=hours)


@pytest.mark.parametrize("hours", [-7, -0.5, 0, 3, 14])
def test_timetz_param(hours: float) -> None:
    """A time with a tzinfo goes out as timetz with the right sign."""
    value = dt.time(1, 2, 3, 4, tzinfo=tz(hours))
    assert one("SELECT $1", value) == value
    text = one("SELECT $1::text", value)
    assert text.startswith("01:02:03.000004")
    assert one("SELECT extract(timezone from $1)", value) == hours * 3600


def test_timetz_array() -> None:
    """An array of timetz round-trips, NULLs included."""
    values = [dt.time(1, tzinfo=tz(2)), None, dt.time(2, tzinfo=tz(-3))]
    assert one("SELECT $1", values) == values
    assert one("SELECT '{10:00+02,NULL}'::timetz[]") == [
        dt.time(10, tzinfo=tz(2)),
        None,
    ]


def test_inet_result() -> None:
    """inet is an address with a full prefix, an interface otherwise."""
    assert one("SELECT '192.168.1.5'::inet") == ip.ip_address("192.168.1.5")
    got = one("SELECT '192.168.1.5/24'::inet")
    assert got == ip.ip_interface("192.168.1.5/24")
    assert isinstance(got, ip.IPv4Interface)
    assert one("SELECT '::1'::inet") == ip.ip_address("::1")
    assert one("SELECT '2001:db8::1/64'::inet") == ip.ip_interface("2001:db8::1/64")


def test_cidr_result() -> None:
    """cidr is a network."""
    assert one("SELECT '10.0.0.0/8'::cidr") == ip.ip_network("10.0.0.0/8")
    assert one("SELECT '2001:db8::/32'::cidr") == ip.ip_network("2001:db8::/32")
    assert one("SELECT '10.1.2.3/32'::cidr") == ip.ip_network("10.1.2.3/32")


@pytest.mark.parametrize(
    "value",
    [
        ip.ip_address("10.1.2.3"),
        ip.ip_address("fe80::1"),
        ip.ip_interface("10.1.2.3/24"),
        ip.ip_interface("2001:db8::5/48"),
        ip.ip_network("10.0.0.0/8"),
        ip.ip_network("2001:db8::/32"),
    ],
)
def test_ip_param(value: Any) -> None:
    """Address, interface and network parameters round-trip with their type."""
    got = one("SELECT $1", value)
    assert got == value
    assert type(got) is type(value)


def test_ip_param_types() -> None:
    """Addresses and interfaces are inet, networks are cidr."""
    assert one("SELECT pg_typeof($1)::text", ip.ip_address("1.2.3.4")) == "inet"
    assert one("SELECT pg_typeof($1)::text", ip.ip_interface("1.2.3.4/8")) == "inet"
    assert one("SELECT pg_typeof($1)::text", ip.ip_network("1.0.0.0/8")) == "cidr"
    assert one("SELECT host($1)", ip.ip_interface("1.2.3.4/8")) == "1.2.3.4"
    assert one("SELECT masklen($1)", ip.ip_interface("1.2.3.4/8")) == 8


def test_ip_arrays() -> None:
    """Arrays of inet and cidr round-trip, and mixing them is a TypeError."""
    nets = [ip.ip_network("10.0.0.0/8"), None, ip.ip_network("::/0")]
    assert one("SELECT $1", nets) == nets
    addrs = [ip.ip_address("1.2.3.4"), ip.ip_interface("5.6.7.8/9")]
    assert one("SELECT $1", addrs) == addrs
    with pytest.raises(TypeError):
        one("SELECT $1", [ip.ip_address("1.2.3.4"), ip.ip_network("1.0.0.0/8")])


def test_macaddr() -> None:
    """macaddr and macaddr8 decode to lower-case text; text params cast to them."""
    assert one("SELECT '08:00:2B:01:02:03'::macaddr") == "08:00:2b:01:02:03"
    assert one("SELECT '08002b0102030405'::macaddr8") == "08:00:2b:01:02:03:04:05"
    assert one("SELECT $1::macaddr", "08:00:2b:01:02:03") == "08:00:2b:01:02:03"
    assert one("SELECT '{08:00:2b:01:02:03,NULL}'::macaddr[]") == [
        "08:00:2b:01:02:03",
        None,
    ]


def test_int_arrays_nd() -> None:
    """2-D and 3-D int arrays round-trip, 1-D stays flat."""
    assert one("SELECT $1", [1, 2, 3]) == [1, 2, 3]
    two = [[1, 2], [3, 4], [5, 6]]
    assert one("SELECT $1", two) == two
    three = [[[1, 2], [3, 4]], [[5, 6], [7, 8]]]
    assert one("SELECT $1", three) == three
    assert one("SELECT '{{1,2},{3,4}}'::int[]") == [[1, 2], [3, 4]]


def test_text_arrays_nd() -> None:
    """Text arrays nest too, with NULLs."""
    value = [["a", None], ["b", "c"]]
    assert one("SELECT $1", value) == value
    deep = [[["x"], ["y"]], [[None], ["z"]]]
    assert one("SELECT $1", deep) == deep
    assert one("SELECT $1::text[]", [["a", "b"]]) == [["a", "b"]]


def test_null_and_empty_arrays() -> None:
    """All-NULL and empty nested lists are accepted."""
    assert one("SELECT $1::int[]", []) == []
    assert one("SELECT $1::int[]", [[], []]) == []
    assert one("SELECT $1::int[]", [[[]]]) == []
    assert one("SELECT $1::int[]", [[None, None], [None, None]]) == [
        [None, None],
        [None, None],
    ]
    assert one("SELECT $1::int[]", [[1, None], [None, 4]]) == [[1, None], [None, 4]]


def test_ragged_array_is_an_error() -> None:
    """Sub-lists of different lengths raise an error naming the parameter."""
    with pytest.raises(korpg.InterfaceError, match=r"parameter \$1"):
        one("SELECT $1", [[1, 2], [3]])
    with pytest.raises(korpg.InterfaceError, match=r"parameter \$2"):
        one("SELECT $1, $2", 1, [[1], 2, [3]])
    with pytest.raises(korpg.InterfaceError):
        one("SELECT $1", [[1], []])


def test_mixed_leaf_types_are_a_type_error() -> None:
    """Leaves of two types are rejected, nested or not."""
    with pytest.raises(TypeError):
        one("SELECT $1", [[1, 2], ["a", "b"]])


def test_bad_time_zone_param() -> None:
    """A tzinfo with no offset is rejected."""

    class NoOffset(dt.tzinfo):
        def utcoffset(self, _: dt.datetime | None) -> None:
            return None

        def dst(self, _: dt.datetime | None) -> None:
            return None

    with pytest.raises(korpg.InterfaceError):
        one("SELECT $1", dt.time(1, tzinfo=NoOffset()))
