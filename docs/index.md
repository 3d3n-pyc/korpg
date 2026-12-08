# korpg

korpg is an async driver for [PostgreSQL](https://www.postgresql.org/). It
lets a Python program that uses `asyncio` talk to a Postgres database: send
SQL, get rows back as Python values.

!!! warning "Alpha"
    korpg is pre-1.0. The API can still change. Check the
    [changelog](https://github.com/3d3n-pyc/korpg/blob/main/CHANGELOG.md)
    before you update.

## Why use it

- It is built for `asyncio`: a slow query does not block your other tasks.
- The protocol work (framing messages, decoding rows) is done by a Rust
  core. The Rust code does no network I/O. Python and `asyncio` own the
  socket.
- Rows come back as tuples, or as your own dataclass or msgspec `Struct`.
- TLS is on by default and checks the server's certificate.

## Install

```sh
pip install korpg
```

korpg needs Python 3.10 or newer. CI tests 3.10 to 3.15, and the free-threaded
build 3.14t and 3.15t.

## A first query

```python
import asyncio

import korpg


async def main() -> None:
    async with await korpg.connect("postgresql://user:pw@localhost/db?sslmode=disable") as conn:
        rows = await conn.fetch("SELECT id, name FROM users WHERE id > $1", 1)
        print(rows)  # [(2, 'Bob'), ...]


asyncio.run(main())
```

`connect()` opens the connection. `async with` closes it when the block
ends. `$1` is a parameter: korpg sends the value apart from the SQL text, so
a value can never be read as SQL.

`?sslmode=disable` is there because a local Postgres usually has no TLS. See
[Connecting](connect.md).

## What it does

- Connects with a URL, over TLS, with trust, cleartext, MD5 and
  SCRAM-SHA-256 login: [Connecting](connect.md).
- Runs queries with `$1` parameters, returns tuples or your own row type, and
  caches prepared statements: [Queries](queries.md).
- Converts Postgres types to Python values and back: [Types](types.md).
- Runs transactions and savepoints: [Transactions](transactions.md).
- Shares connections between tasks with a pool: [Pool](pool.md).
- Listens for notifications with LISTEN and NOTIFY: [LISTEN and NOTIFY](listen.md).
- Loads and dumps many rows with binary COPY: [COPY](copy.md).
- Raises clear exceptions, with the server's SQLSTATE code: [Errors](errors.md).

## What it does not do

- It is not an ORM and does not build SQL for you. You write the SQL.
- It does not decode enums, ranges, composite types, money, bit and varbit
  yet. See [Types](types.md) for the workaround.
- It connects over TCP only, with a `postgresql://` URL. There are no Unix
  sockets and no libpq environment variables such as `PGHOST`.
- A connection runs one operation at a time. For concurrent work, use a
  [pool](pool.md).

## Used by

[korbase](https://3d3n-pyc.github.io/korbase/), a Python query builder with migrations, uses korpg to talk to Postgres.

## In depth

- The Rust core builds and parses protocol messages and decodes rows. It
  never opens a socket and never waits. `asyncio` moves the bytes.
- korpg supports Postgres wire protocol 3 with the extended query protocol.
  Each query is a prepared statement, kept in a per-connection cache.
- Wheels are built for the free-threaded interpreter. CI runs the tests on
  3.14t and 3.15t with `-W error::RuntimeWarning`.
- The test suite needs a real server. `tests/pg/start.sh` starts a throwaway
  Postgres 18 in Docker. See the repository README.
