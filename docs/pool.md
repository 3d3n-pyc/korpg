# Connection pool

## What it is and why you would use it

A connection is one open line to the database. It does one thing at a time. If two tasks use the same connection together, the second one gets an `InterfaceError`.

A **connection pool** is a small set of connections that your program shares. A task borrows one, uses it, and gives it back. Use a pool when many tasks need the database at the same time, for example a web server handling several requests at once.

## The simplest example

```python
import os

import korpg

pool = await korpg.create_pool(os.environ["KORPG_DSN"])

async with pool.acquire() as conn:
    print(await conn.fetch("SELECT 1"))  # [(1,)]

await pool.close()
```

The connection goes back to the pool when the `async with` block ends, even if the block raised an error.

The pool can also close itself at the end of a block:

```python
import os

import korpg

async with await korpg.create_pool(os.environ["KORPG_DSN"]) as pool:
    async with pool.acquire() as conn:
        await conn.execute("SELECT 1")
```

## Common options

`create_pool(dsn, *, min_size=0, max_size=10, **connect_kwargs)`

- `max_size` is the most connections open at once. When all are borrowed, the next `acquire()` waits.
- `min_size` connections are opened right away. The others are opened when needed. Use it so the first requests do not wait for a connection to open.
- Other keyword arguments go to `korpg.connect()`, for example `ssl` or `statement_cache_size`.
- A bad size raises `ValueError`: `max_size` must be at least 1, and `min_size` must be between 0 and `max_size`.

`pool.acquire(timeout=None)` takes a limit in seconds. If no connection is free by then, it raises `asyncio.TimeoutError`. The pool stays usable. On a closed pool it raises `InterfaceError`.

```python
import os

import korpg

async with await korpg.create_pool(os.environ["KORPG_DSN"], min_size=1, max_size=5) as pool:
    async with pool.acquire(timeout=2.0) as conn:
        print(await conn.fetch("SELECT 1"))
```

`await pool.close(timeout=10.0)` stops new borrows at once and waits up to `timeout` seconds for borrowed connections to come back. Then it closes everything, borrowed connections included.

!!! warning "The pool does not reset a connection"
    When a connection goes back, the pool does not clean it. A `SET`, a temporary table or any other setting you left on it is still there for the next task that borrows it.

To avoid this, pick one:

- Use `SET LOCAL` inside a transaction. The setting ends with the transaction.
- Undo your change yourself before the block ends, for example `RESET search_path` or `DROP TABLE` for a temporary table.

```python
import os

import korpg

async with await korpg.create_pool(os.environ["KORPG_DSN"]) as pool:
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL statement_timeout = '2s'")
            await conn.fetch("SELECT pg_sleep(0.1)")
        # The timeout is gone here.
```

## In depth

### Release rules

When a connection goes back, the pool keeps it only if all of these are true:

- it is not closed (a connection the server ended is closed);
- it is not busy (a task cancelled in the middle of a query leaves it busy);
- it has no listener (see [LISTEN and NOTIFY](listen.md));
- its transaction status is `idle`. A connection inside an open or failed transaction is dropped.

Otherwise the pool closes it. The next `acquire()` opens a new connection in its place. Nothing else is checked, and no reset query runs.

### Slots and order

- The pool counts slots with a semaphore of `max_size`. A slot is taken by `acquire()` and freed when the connection is given back, closed or not.
- If opening a new connection fails, the slot is freed again and the error is raised to the caller.
- Idle connections are reused last-in, first-out: the most recently used one goes first. Closed idle connections are skipped.
- The give-back runs shielded from cancellation, so a cancelled task does not leak a slot.

### Closing

1. `close()` sets the closed flag. New `acquire()` calls raise `InterfaceError`. Tasks already waiting for a slot get the same error when they wake up.
2. It waits until no connection is borrowed, up to `timeout`. Running out of time is not an error.
3. It closes the idle connections and every connection still borrowed. A task that holds one of them gets `ConnectionClosedError` on its next operation.
4. Connections given back after the close are closed, not reused.

If one of the `min_size` first connections fails to open, `create_pool` closes the pool and raises.

### Sizing

- Postgres limits connections for the whole server (`max_connections`, 100 by default). Every app and pool shares it. Keep the total of all `max_size` values below it.
- One connection runs one query at a time. More connections than the server has CPU cores rarely makes queries faster.
- Each connection has its own prepared statement cache (`statement_cache_size`), so a larger pool uses more memory on both sides.
- If you use a connection pooler such as pgbouncer in transaction mode, set `statement_cache_size=0` in `create_pool`.

### Files

`korpg/_pool.py`. Tests: `tests/test_pool.py`.
