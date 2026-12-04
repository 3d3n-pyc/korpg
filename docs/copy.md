# Bulk load and export with COPY

## What it is and why you would use it

`COPY` is the way Postgres moves many rows at once. One `INSERT` per row costs one round trip to the server each time. One `COPY` sends all rows in a stream, so it is much faster when you have thousands of rows or more.

korpg uses the **binary** format of `COPY`. Values travel in their native form, with no text to write or parse.

Use `copy_from_records` to load rows into a table, `copy_to` to read a table, and `copy_query` to read the result of a query.

## The simplest example

```python
import os

import korpg

async with await korpg.connect(os.environ["KORPG_DSN"]) as conn:
    await conn.execute("CREATE TEMP TABLE people (id int4, name text)")

    count = await conn.copy_from_records("people", [(1, "Ada"), (2, "Linus")])
    print(count)  # 2, the number of rows copied

    rows = await conn.copy_to("people")
    print(rows)  # [(1, 'Ada'), (2, 'Linus')]
```

## Common options

### Load rows

`await conn.copy_from_records(table, records, *, columns=None, schema=None)` returns the number of rows copied.

- `records` is any iterable or async iterable of tuples or lists, one value per column. A generator works, and so does an `async for` source.
- Without `columns`, every column of the table is filled in order. With `columns=["id", "name"]`, only those are filled and the others take their default.
- `schema` is the schema of the table.
- Table, column and schema names are quoted for you, so they are never read as SQL.
- Each value is converted to the exact type of its column. An `int` going into an `int4` column is range-checked, so `2**40` raises an error. Nothing is inserted.

```python
import os

import korpg


async def new_rows():
    for i in range(1_000_000):
        yield (i, f"user {i}")


async with await korpg.connect(os.environ["KORPG_DSN"]) as conn:
    await conn.execute("CREATE TEMP TABLE users (id int4, name text)")
    count = await conn.copy_from_records("users", new_rows(), columns=["id", "name"])
    print(count)  # 1000000
```

Memory stays flat, even for a very large source: rows are sent in chunks as they are made.

If a value cannot be encoded, or your iterable raises, nothing is inserted, your error is raised, and the connection stays usable. If the server refuses a row, for example a duplicate key, you get a `PostgresError` (a `UniqueViolation` for a duplicate) and nothing is inserted.

A copy works inside a transaction. If the block raises, the copied rows are rolled back with the rest.

```python
import os

import korpg

async with await korpg.connect(os.environ["KORPG_DSN"]) as conn:
    await conn.execute("CREATE TEMP TABLE numbers (n int4)")
    async with conn.transaction():
        await conn.copy_from_records("numbers", [(i,) for i in range(5)])
        await conn.execute("DELETE FROM numbers WHERE n = 0")
    print(await conn.fetch("SELECT count(*) FROM numbers"))  # [(4,)]
```

### Read rows

Two methods read rows. Both return a list of tuples. All rows are held in memory, so add `WHERE` or `LIMIT` for a very large table or query.

- `await conn.copy_to(table, *, columns=None, schema=None)` reads a table.
- `await conn.copy_query(sql)` reads the result of a query.

`copy_to` takes a table name only. The name is always quoted for you, so a name with spaces works and is never read as SQL. `columns` and `schema` apply to it, and columns come back in the order you list them.

`copy_query` sends your SQL as written. It takes no parameters.

```python
import os

import korpg

async with await korpg.connect(os.environ["KORPG_DSN"]) as conn:
    await conn.execute("CREATE TEMP TABLE scores (id int4, points int4)")
    await conn.copy_from_records("scores", [(1, 10), (2, 30), (3, 20)])

    print(await conn.copy_to("scores", columns=["points"]))
    # [(10,), (30,), (20,)]

    print(await conn.copy_query("SELECT id, points * 2 FROM scores WHERE points > 10 ORDER BY id"))
    # [(2, 60), (3, 40)]
```

!!! warning "Only pass SQL you trust to copy_query"
    `copy_query` runs its text as SQL, with no escaping and no parameters. Never build it from user input. `copy_to` is safe with any table name, because it always quotes it.

!!! note "Updating from an older version"
    Before 0.3.0, `copy_to(source)` guessed whether `source` was a table or SQL. It now takes a table name only. Change `copy_to("SELECT ...")` to `copy_query("SELECT ...")`. A table name with a space, which used to be read as SQL, now works as a name.

### COPY or INSERT?

- Use COPY for thousands of rows or more, or for a stream you do not want to hold in memory.
- Use `execute` or `fetch` with parameters for a few rows, for `RETURNING`, or for `ON CONFLICT`. COPY has neither: one duplicate fails the whole load.
- To load with conflict handling, copy into a temporary table, then run one `INSERT ... SELECT ... ON CONFLICT` from it.

## In depth

### Protocol flow of `copy_from_records`

1. The connection is marked busy. A second operation at the same time raises `InterfaceError`.
2. korpg runs `SELECT <columns> FROM <table> LIMIT 0` to read the type of each column. This is how values are converted to the exact column types.
3. It sends `COPY <table> (<columns>) FROM STDIN (FORMAT binary)` and waits for the server to accept it.
4. It sends the binary header, then the rows, then the trailer, then `CopyDone`. It reads the command tag and returns the row count.

### Chunks and flow control

- Rows are encoded into a buffer. When the buffer reaches 64 KiB, it is sent as one `CopyData` message.
- After each chunk, korpg gives control back to the event loop and waits for the transport to drain. If the network or the server is slow, the source is not read faster than the data can leave. This is why memory stays flat.
- An async iterable is read with `async for`, a plain iterable with `for`.

### Errors and cancellation

- If encoding fails, or your iterable raises, korpg sends `CopyFail` and reads until the server is ready again. The wait is limited to 5 seconds. If it takes longer, the connection is closed.
- A server error at the end, such as a unique violation, is raised after the server's answer is read. The connection is ready for the next query.
- If the task is cancelled while the copy starts, the connection is recovered. Cancelled in the middle of the upload, the connection is either made usable again or closed. Check `conn.is_closed()` if you keep using it.
- A cancel that arrives during the end of a copy also recovers the connection. Before 0.3.0, a pool could hand out such a connection with a result still pending, and the next user got the previous result.
- `copy_to` and `copy_query` raise `InterfaceError` if the server's data is invalid. `copy_query` also raises it if the SQL contains a NUL character.

### Table or query

- `copy_to` describes `SELECT <columns> FROM <table> LIMIT 0` and runs `COPY <table> (<columns>) TO STDOUT (FORMAT binary)`. The table, schema and column names are quoted.
- `copy_query` describes `SELECT * FROM (<sql>) AS _korpg LIMIT 0` and runs `COPY (<sql>) TO STDOUT (FORMAT binary)`.
- Incoming messages are limited by the connection's `max_message_size` (64 MiB by default).

### Performance

- `COPY` removes the per-row round trip and the per-row parse and plan work. The gain grows with the number of rows.
- For a few rows, the extra `LIMIT 0` query makes COPY slower than one `INSERT`.
- `copy_to` and `copy_query` return a full list. For a huge result, read it in slices with several `copy_query` calls using `LIMIT` and `OFFSET`, or with a key range.

### Files

`korpg/_copy.py` (the COPY protocol), `korpg/_connection.py` (`copy_from_records`, `copy_to`, `copy_query`). Tests: `tests/test_copy.py`.
