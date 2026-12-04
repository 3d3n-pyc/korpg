# korpg

An async Postgres driver for Python, with a Rust core that does no I/O.

**Status: pre-alpha prototype (P1).** The API will change. Do not use it in production.

## Quick look

```python
import asyncio
from dataclasses import dataclass

import korpg


@dataclass
class User:
    id: int
    name: str


async def main() -> None:
    async with await korpg.connect("postgresql://user:pw@localhost/db") as conn:
        users = await conn.fetch("SELECT id, name FROM users WHERE id > $1", 1, row_type=User)
        tag = await conn.execute("UPDATE users SET name = $1 WHERE id = $2", "Ada", 1)
        print(users, tag)


asyncio.run(main())
```

`connect()` returns a `Connection` that closes on `async with` exit. The default
TLS mode is `verify-full`: a local server without TLS needs `?sslmode=disable`.

## What works

- **TLS**: `sslmode` is `disable`, `require`, `verify-ca` or `verify-full`
  (the default). `sslrootcert` names the CA file. `ssl=` takes your own context.
- **Auth**: trust, cleartext, MD5, SCRAM-SHA-256. Cleartext and MD5 need TLS, or `allow_insecure_auth=True`.
- **Types**: bool, bytea, int2/4/8, float4/8, text, varchar, bpchar, name,
  uuid, timestamp, timestamptz, date, time, numeric (as `Decimal`),
  json and jsonb (as `str`), interval (as `timedelta`), NULL, and these:
  - `timetz` comes back as a `time` with a `tzinfo`.
  - `inet` comes back as `ipaddress.ip_address` (full prefix) or `ip_interface`.
  - `cidr` comes back as `ip_network`.
  - `macaddr` and `macaddr8` come back as `str`.
  - Arrays of any number of dimensions come back as nested lists.
  - Other types come back as `bytes`.
- **Parameters**: `date`, `time`, `Decimal`, `timedelta`, lists, and the types above can be passed as `$1`, `$2`, and so on.
  A list is sent as an array, and an empty list works too.
  A `time` with a `tzinfo` is sent as `timetz`. Send a `macaddr` as a `str` with `$1::macaddr`.
  A parameter that cannot be encoded raises an error. It is not sent as NULL.
- **Column names**: `fetch_columns(sql, *args)` returns `(names, rows)`.
- **Rows**: tuples, or `row_type=` a dataclass or msgspec Struct.
- **Errors**: `PostgresError` with `sqlstate`, `message` and, when the server sends them, `detail`,
  `hint`, `schema_name`, `table_name`, `column_name`, `constraint_name` and `data_type`.
  `UniqueViolation` for 23505.
- **Scripts and state**: `execute_script(sql)` runs several statements in one call, with no parameters.
  `is_closed()` tells you whether the connection is closed.
- **Cache and cancel**: prepared statements are cached per connection (`statement_cache_size=`, default 100).
  Cancelling a query asks the server to stop it.

## Transactions

```python
async with conn.transaction(isolation="serializable"):
    await conn.execute("UPDATE accounts SET balance = balance - 10 WHERE id = $1", 1)
```

The block commits when it ends and rolls back if it raises. Options are
`isolation=` (`None`, `"read_committed"`, `"repeatable_read"` or `"serializable"`),
`readonly=False` and `deferrable=False`. A transaction inside another one is a savepoint.
`conn.transaction_status` is `"idle"`, `"transaction"` or `"error"`.

## Pool

```python
pool = await korpg.create_pool(dsn, min_size=0, max_size=10)
async with pool.acquire() as conn:
    await conn.fetch("SELECT 1")
await pool.close()
```

`create_pool()` takes the same options as `connect()`. `acquire(timeout=None)` waits for a free connection.
`close(timeout=10.0)` closes the pool, and `async with pool:` does it for you.

On release, a connection is closed instead of reused if it is closed, was cancelled
in the middle of a query, is still in a transaction, or has listeners.
Release sends no reset: `SET` values and temporary tables carry over to the next borrower.

## LISTEN/NOTIFY

```python
def on_message(conn, pid, channel, payload):
    print(channel, payload)


await conn.add_listener("events", on_message)
await conn.notify("events", "hello")
await conn.remove_listener("events", on_message)
```

The callback gets `(conn, pid, channel, payload)` and can be sync or async.
Notifications arrive while the connection is idle and during queries.
If a callback raises, the error goes to the event loop's exception handler.

## COPY

```python
count = await conn.copy_from_records("users", [(1, "Ada"), (2, "Bob")], columns=["id", "name"])
rows = await conn.copy_to("users")
rows = await conn.copy_to("SELECT id FROM users WHERE id > 1")
```

`copy_from_records(table, records, columns=None, schema=None)` uses binary COPY and returns the row count.
`records` can be an iterable or an async iterable. Each value is converted to the exact type of its column.
If an error happens in the middle, the COPY is cancelled and the connection stays usable.

`copy_to(source, columns=None, schema=None)` returns a list of tuples.
A `source` without spaces or parentheses is a table name. Anything else runs as `COPY (source)`,
so it must be trusted SQL. Never build it from user input.

## Not yet

- Enum decoding (cast with `::text`).
- Ranges, composite types and money.
- bit and varbit (they come back as `bytes`).

## Tests

Needs Docker and openssl. `tests/pg/start.sh` starts a throwaway Postgres 18.

```sh
uv sync && uv run maturin develop --release
eval "$(bash tests/pg/start.sh)"   # sets KORPG_TEST_DSN and KORPG_TEST_CA
uv run pytest
```
