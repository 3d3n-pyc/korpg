# Types

**Use this when** you want to know which Python value you get for a Postgres column, and which Python value you can send as a parameter.

## What it is

Postgres has its own types: `int4`, `timestamptz`, `numeric`, and so on. Python has its own: `int`, `datetime`, `Decimal`. korpg converts between them for you. When you read a row, each column becomes a Python value. When you pass `$1`, `$2`, ... to a query, each Python value is converted to the right Postgres type.

Most of the time you do nothing. Integers, strings, dates and lists just work. This page lists the exact rules, and the few cases where you must do something yourself.

## The simplest case

```python
import datetime as dt
import decimal

import korpg

conn = await korpg.connect("postgresql://user:pw@localhost/db?sslmode=disable")

row = await conn.fetchrow(
    "SELECT $1::int8, $2::date, $3::numeric, $4::int4[]",
    42,
    dt.date(2024, 5, 17),
    decimal.Decimal("19.99"),
    [1, 2, 3],
)
print(row)  # (42, datetime.date(2024, 5, 17), Decimal('19.99'), [1, 2, 3])
```

A NULL in the database is `None` in Python. `None` sent as a parameter is NULL.

## Reading: Postgres to Python

| Postgres type | Python type |
|---|---|
| `bool` | `bool` |
| `int2`, `int4`, `int8` | `int` |
| `float4`, `float8` | `float` |
| `numeric` | `decimal.Decimal` (`NaN` and `Infinity` too) |
| `text`, `varchar`, `bpchar`, `name` | `str` |
| `json`, `jsonb` | `str` (the JSON text; parse it yourself) |
| `bytea` | `bytes` |
| `uuid` | `uuid.UUID` |
| `date` | `datetime.date` |
| `time` | `datetime.time` (no `tzinfo`) |
| `timetz` | `datetime.time` with a fixed-offset `tzinfo` |
| `timestamp` | `datetime.datetime` (no `tzinfo`) |
| `timestamptz` | `datetime.datetime` in UTC (aware) |
| `interval` | `datetime.timedelta` |
| `inet` | `ipaddress.ip_address` if the prefix is the full length, else `ip_interface` |
| `cidr` | `ipaddress.ip_network` |
| `macaddr`, `macaddr8` | `str`, like `08:00:2b:01:02:03` |
| an array of any of the types above | `list`, nested once per dimension |
| NULL | `None` |

Arrays come back as lists. A two-dimensional array is a list of lists. NULL elements are `None`.

### What comes back as bytes

Every type without a conversion above comes back as raw `bytes`, in Postgres's binary format. This covers:

- `bit` and `varbit`
- range and multirange types (`int4range`, `tstzrange`, ...)
- `money`
- composite (row) types
- enums
- `xml`, `oid`, geometric types, and any other type not in the table

Most of these are easier to read as text. Cast them in the query:

```python
row = await conn.fetchrow("SELECT status::text, price::numeric FROM orders WHERE id = $1", 1)
```

An enum with `::text` becomes a `str`. `money` with `::numeric` becomes a `Decimal`. A range with `::text` becomes a string like `[1,10)`.

!!! note
    Arrays of `time`, `interval`, `bytea` and `json` also come back as `bytes`. Cast them to `text[]` if you need to read them.

### Intervals with months

A `timedelta` has days and seconds, but no months. Postgres keeps months apart, because a month is not a fixed number of days. An `interval` with a months part, such as `'1 month'`, cannot be turned into a `timedelta`, so korpg refuses it. The error is a `ProtocolError` and the connection is closed (see [Errors](errors.md)). Convert the interval in SQL if you need it, for example with `EXTRACT(EPOCH FROM ...)`, or store it as days.

## Sending: Python to Postgres

| Python type | Sent as |
|---|---|
| `None` | NULL |
| `bool` | `bool` |
| `int` | `int8` (a value outside the `int8` range is an error) |
| `float` | `float8` |
| `str` | text, with no fixed type: the server picks the type from the context |
| `bytes`, `bytearray`, `memoryview` | `bytea` |
| `uuid.UUID` | `uuid` |
| `datetime.datetime`, naive | `timestamp` |
| `datetime.datetime`, with `tzinfo` | `timestamptz` |
| `datetime.date` | `date` |
| `datetime.time`, naive | `time` |
| `datetime.time`, with `tzinfo` | `timetz` |
| `datetime.timedelta` | `interval` (days and microseconds, never months) |
| `decimal.Decimal` | `numeric` (`NaN`, `Infinity` and `-Infinity` work; `sNaN` does not) |
| `ipaddress.IPv4Address`, `IPv6Address`, `IPv4Interface`, `IPv6Interface` | `inet` |
| `ipaddress.IPv4Network`, `IPv6Network` | `cidr` (use these for `cidr` columns, not an interface) |
| `list` or `tuple` | an array, see below |

### Strings and the types the server chooses

A `str` is sent as untyped text. Postgres decides what it is from where you use it. This is why these work:

```python
await conn.execute("INSERT INTO events (payload) VALUES ($1)", '{"kind": "signup"}')  # a jsonb column
await conn.execute("INSERT INTO hosts (mac) VALUES ($1)", "08:00:2b:01:02:03")  # a macaddr column
```

When there is no column to give a hint, add a cast: `$1::macaddr`, `$1::jsonb`.

### Lists become arrays

```python
await conn.fetch("SELECT * FROM users WHERE id = ANY($1)", [1, 2, 3])
await conn.fetchrow("SELECT $1::int4[]", [[1, 2], [3, 4]])  # a 2-D array
```

- All items must have one type. `[1, "a"]` and `[1, 2.5]` raise `TypeError`.
- The array type follows the items: `int` gives `int8[]`, `str` gives `text[]`, `date` gives `date[]`, and so on.
- A nested list is an array with more dimensions, up to 6. The sub-lists must all have the same length. A ragged list such as `[[1, 2], [3]]` is an error.
- `None` items are NULL elements.
- An empty list, or a list that holds only `None`, has no item to give it a type. It is sent as text, and the server picks the type. `1 = ANY($1)` with `[]` works. Where nothing else gives a type, cast it: `$1::int4[]`.

### An unencodable parameter raises

korpg never turns a value it cannot convert into NULL. It raises, and nothing is sent:

| Problem | Error |
|---|---|
| A type that is not in the table (`dict`, `set`, a custom class) | `TypeError` |
| A list with mixed item types | `TypeError` |
| An `int` that does not fit in `int8`, or a datetime out of range | `InterfaceError` |
| A ragged nested list, a `time` whose `tzinfo` gives no offset, a `Decimal` that is `sNaN` or too large | `InterfaceError` |

To send a `dict` as JSON, encode it first: `json.dumps(value)`.

## In depth

### Wire format

korpg asks Postgres for results in binary format and sends parameters in binary format, except `str` and the untyped list cases above, which use text. Decoding is done in the Rust core with no extra copies.

### Type numbers (OIDs)

Postgres names each type with a number, its OID. What korpg decodes, by OID:

| OID | Type | OID | Type |
|---|---|---|---|
| 16 | `bool` | 1114 | `timestamp` |
| 17 | `bytea` | 1184 | `timestamptz` |
| 19 | `name` | 1186 | `interval` |
| 20 | `int8` | 1266 | `timetz` |
| 21 | `int2` | 1700 | `numeric` |
| 23 | `int4` | 2950 | `uuid` |
| 25 | `text` | 3802 | `jsonb` |
| 114 | `json` | 650 | `cidr` |
| 700 | `float4` | 869 | `inet` |
| 701 | `float8` | 829 | `macaddr` |
| 1042 | `bpchar` | 774 | `macaddr8` |
| 1043 | `varchar` | 1082 | `date` |
| 1083 | `time` | | |

Arrays are decoded for the element types `bool`, `int2`, `int4`, `int8`, `float4`, `float8`, `name`, `text`, `bpchar`, `varchar`, `uuid`, `timestamp`, `timestamptz`, `date`, `numeric`, `timetz`, `inet`, `cidr`, `macaddr` and `macaddr8`. Other arrays are `bytes`.

### Exact behavior

- `int2`, `int4`, `int8` all become `int`. `float4` is widened to a Python `float`, so `0.1::float4` reads as `0.10000000149011612`.
- `jsonb` is returned as the JSON text, without the version byte of the binary format.
- `date` and `timestamp` infinity: `infinity` is `date.max` or `datetime.max`, and `-infinity` is `date.min` or `datetime.min`. For `timestamptz` they are `datetime.max` and `datetime.min` with a UTC `tzinfo`. Sending those same values gives infinity back.
- Times and timestamps keep microseconds, which is what Postgres keeps.
- `timetz` is read as a `time` with a `datetime.timezone` offset. Sending an aware `time` uses `utcoffset()`, so a `tzinfo` that returns `None` is an error.
- A `timedelta` is sent with one sign for the whole value. `timedelta(days=-1, seconds=1)` is `-23:59:59` in Postgres, not `-1 day +00:00:01`.
- `inet` with a full-length prefix (`/32` for IPv4, `/128` for IPv6) reads as an address. Any other prefix reads as an interface.
- Send an `ip_network` to a `cidr` column. An `ip_interface` such as `10.1.2.3/8` sent to `cidr` is cut to `10.0.0.0/8` by Postgres's own `inet` to `cidr` cast. Through `COPY`, such a value is rejected.
- An array whose element type is itself an array type is refused with `ProtocolError`, and the connection is closed.
- Arrays are sent in binary with lower bound 1. An empty array in binary has no dimensions, which is why the empty list is sent as text instead and left to the server.
- Bad data from the server (invalid UTF-8, a wrong length) raises `ProtocolError` and closes the connection.
