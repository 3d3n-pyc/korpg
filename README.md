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

## What works in P1

- **TLS**: `sslmode` is `disable`, `require`, `verify-ca` or `verify-full`
  (the default). `sslrootcert` names the CA file. `ssl=` takes your own context.
- **Auth**: trust, cleartext, MD5, SCRAM-SHA-256. Cleartext and MD5 need TLS, or `allow_insecure_auth=True`.
- **Types**: bool, bytea, int2/4/8, float4/8, text, varchar, bpchar, name,
  uuid, timestamp, timestamptz, NULL. Other types come back as `bytes`.
- **Rows**: tuples, or `row_type=` a dataclass or msgspec Struct.
- **Errors**: `PostgresError` with `sqlstate`. `UniqueViolation` for 23505.

## Not yet

- Connection pool, transaction helper, prepared statement cache.
- Cancel: a cancelled query closes the connection. No server-side cancel.
- COPY, LISTEN/NOTIFY, and more types (numeric, date, json, arrays).

## Tests

Needs Docker and openssl. `tests/pg/start.sh` starts a throwaway Postgres 18.

```sh
uv sync && uv run maturin develop --release
eval "$(bash tests/pg/start.sh)"   # sets KORPG_TEST_DSN and KORPG_TEST_CA
uv run pytest
```
