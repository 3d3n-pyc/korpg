# Queries

**Use this when** you want to read, add, change or delete rows by sending SQL
to Postgres.

## The idea

You write the SQL. korpg sends it and gives you the answer. There are four
main calls:

| Call | Use it to | Returns |
|---|---|---|
| `fetch` | read many rows | a list of rows |
| `fetchrow` | read one row | one row, or `None` |
| `execute` | change data | a short status text |
| `fetch_columns` | read rows and their column names | `(names, rows)` |

Values go in as parameters, written `$1`, `$2` and so on. korpg sends the SQL
text and the values separately, so a value is never read as SQL. This stops
SQL injection. Never build SQL by pasting values into the string.

## The simplest example

The examples run inside an `async` function, with a `conn` from
[`connect()`](connect.md).

```python
users = await conn.fetch("SELECT id, name FROM users WHERE id > $1", 1)
print(users)  # [(2, 'Bob'), (3, 'Eve')]

user = await conn.fetchrow("SELECT id, name FROM users WHERE id = $1", 1)
print(user)  # (1, 'Ada'), or None if no row matches

tag = await conn.execute("UPDATE users SET name = $1 WHERE id = $2", "Ada", 1)
print(tag)  # UPDATE 1
```

## What you get back

`fetch` returns a list of tuples, in column order. `fetchrow` returns the
first row, or `None` when there is none. Postgres types become Python values:
see [Types](types.md).

`execute` runs the statement, drops any rows, and returns the command tag the
server sends. The tag says what happened and how many rows it touched:

| Statement | Tag |
|---|---|
| `INSERT` of one row | `INSERT 0 1` |
| `UPDATE` of three rows | `UPDATE 3` |
| `DELETE` of two rows | `DELETE 2` |
| `CREATE TABLE` | `CREATE TABLE` |

## Rows as your own type

Pass `row_type=` to get objects instead of tuples. korpg builds each row as
`row_type(*values)`, so the fields must be in the same order as the columns.
A dataclass or a msgspec `Struct` works:

```python
from dataclasses import dataclass

import msgspec


@dataclass
class User:
    id: int
    name: str


class Point(msgspec.Struct):
    x: int
    y: int


users = await conn.fetch("SELECT id, name FROM users", row_type=User)
point = await conn.fetchrow("SELECT 1, 2", row_type=Point)
```

Type checkers see `list[User]` and `Point | None`. msgspec is optional: korpg
imports it only if you use it.

## Column names

When you need the names of the columns, for example to print a table, use
`fetch_columns`:

```python
names, rows = await conn.fetch_columns("SELECT id, name FROM users")
print(names)  # ('id', 'name')
print(rows)   # [(1, 'Ada'), (2, 'Bob')]
```

Names come in column order. A statement that returns no columns gives
`((), [])`.

## Several statements at once

`fetch` and `execute` run one statement. To run several, for example a
migration, use `execute_script`. It takes no parameters and returns `None`:

```python
await conn.execute_script("""
    CREATE TABLE users (id int PRIMARY KEY, name text);
    CREATE INDEX users_name ON users (name);
""")
```

The statements run in one implicit transaction, unless the script has its
own `BEGIN`. Rows the script returns are ignored. If a statement fails, you
get a `PostgresError` and the connection stays usable. Because there are no
parameters, never build a script from user input.

## The statement cache

Each query is a prepared statement: the server parses and plans the SQL once,
then reuses the plan. korpg keeps the prepared statements of a connection in
a cache, so a query you repeat skips that work. This is on by default. You do
not need to do anything.

You can change the cache size when you connect:

```python
conn = await korpg.connect(dsn, statement_cache_size=200)  # default is 100
conn = await korpg.connect(dsn, statement_cache_size=0)    # no cache
```

Use `0` behind pgbouncer in transaction mode, where a prepared statement may
land on a different server connection.

## Cancelling

If your task is cancelled while a query runs, korpg asks the server to stop
that query. Then the connection can be used again. If the server does not
answer in time, korpg closes the connection, and the next call raises
`ConnectionClosedError`.

```python
task = asyncio.create_task(conn.fetch("SELECT pg_sleep(60)"))
await asyncio.sleep(0.1)
task.cancel()  # the server stops the query
```

One connection runs one operation at a time. Calling a second one while the
first is running raises `InterfaceError`. Use a [pool](pool.md) for concurrent
work.

## Errors

A failed statement raises `PostgresError`, with the SQLSTATE code and the
message from the server. `UniqueViolation` is raised for code 23505. See
[Errors](errors.md). A parameter korpg cannot encode raises `TypeError`, and
it is never sent as NULL. SQL with a NUL character, or more parameters than
Postgres allows, raises `InterfaceError`.

## In depth

- **Extended protocol.** `fetch`, `fetchrow`, `execute` and `fetch_columns`
  use the extended query protocol: one write to the socket, then a read of
  the answer up to ReadyForQuery. A cached statement skips the Parse and
  Describe steps. `execute_script` uses the simple query protocol, which
  allows several statements and no parameters.
- **Cache key.** A statement is keyed by its SQL text and the Python types
  of its arguments. A `datetime` counts as two types: with and without a
  time zone. The same SQL with different argument types makes two
  statements.
- **Cache eviction.** The cache is least-recently-used. The oldest statements
  are dropped when it is full, and are closed on the server with the next
  query, with no extra round trip. Statements are named `k_1`, `k_2` and so
  on.
- **Stale statements.** If the server drops a statement (SQLSTATE 26000), or
  rejects a plan because a table changed shape ("cached plan must not change
  result type"), korpg removes it from the cache and runs the query again,
  once. It does not retry inside a transaction, because the transaction is
  already broken at that point.
- **Column names and the cache.** The names are remembered per cached
  statement. The first `fetch_columns` on a cached statement describes it
  again, then the names are free. With the cache off, every call describes.
- **Cancellation.** The cancel request goes over a new connection, with a 2
  second limit, then korpg waits up to 5 seconds for the server to finish the
  query. A statement that was still being parsed when the task was cancelled
  is removed from the cache. If the draining fails, the connection is closed.
  The `execute_script` call also cancels and drains the same way.
- **Row errors.** If building a row fails, for example when `row_type`
  raises, the error is raised after the whole answer is read, so the
  connection stays in sync.
- **Hot path.** The Rust core builds the query message and decodes rows.
  Python keeps the cache and moves the bytes over the socket.
