# Glossary

Short meanings for the words the guide uses, in alphabetical order. Each one ends with where korpg covers it.

## asyncio

The part of Python that lets one program wait for many things at once. A function declared with `async def` can pause at an `await` while it waits, for example for the database, and other work runs in the meantime. A program starts it with `asyncio.run(main())`.

In korpg: every call that talks to the database is `async`, so you write `await conn.fetch(...)`. See the [tutorial](tutorial.md#3-connect).

## Binary format

Postgres can send a value as text (`'42'`) or in its own compact form (the four bytes of the number). The compact form is the binary format. It is faster, because nobody has to write or parse text.

In korpg: bulk `COPY` uses the binary format, and each value is converted to the exact type of its column. See [Copy](copy.md).

## Cancellation

Stopping a task that is waiting, for example with `asyncio.wait_for()` or `task.cancel()`. If it happens in the middle of a query, the connection is in an unclear state.

In korpg: cancelling a query asks the server to stop it. A [pool](#pool) closes a connection that was cancelled in the middle of a query instead of reusing it. A transaction block rolls back when it is cancelled. See [Queries](queries.md), [Transactions](transactions.md) and [Pool](pool.md).

## Connection

A live link between your program and the database server. It has its own session: its own settings, its own transactions, its own temporary tables. A connection runs one operation at a time. Opening one is slow, so programs that serve many requests use a [pool](#pool).

In korpg: `korpg.connect(dsn)` returns a `Connection`. `async with` closes it, or you call `await conn.close()`. See [Connecting](connect.md).

## COPY

The Postgres command for moving many rows in or out in one stream. It is much faster than one `INSERT` per row when you have thousands of rows or more.

In korpg: `copy_from_records()` loads rows, and `copy_to()` reads a table and `copy_query()` reads the result of a query. See [Copy](copy.md).

## DSN

Data Source Name: the address of a database, written as a URL, such as `postgresql://user:password@host:5432/dbname?sslmode=disable`. It holds the user, password, host, port, database and options.

In korpg: `connect()` and `create_pool()` take a DSN as their first argument. Keep it in an environment variable so the password is not in your code. See [Connecting](connect.md).

## Isolation level

How much one [transaction](#transaction) can see of the changes other transactions make at the same time. A stricter level protects you from more surprises, and can make the server refuse a transaction that you then have to retry. Postgres has `read committed` (the default), `repeatable read` and `serializable`.

In korpg: `conn.transaction(isolation="serializable")`. The values are `"read_committed"`, `"repeatable_read"` and `"serializable"`. See [Transactions](transactions.md).

## LISTEN and NOTIFY

Postgres can pass small text messages between connections. One connection sends a message on a named channel (`NOTIFY`), and every connection listening on that channel (`LISTEN`) receives it. It lets a program react to an event without asking the database again and again.

In korpg: `add_listener()`, `remove_listener()` and `notify()`. See [Listen and notify](listen.md).

## OID

Object identifier: the number Postgres uses to name its internal things, such as each data type. For example, the type `int4` has OID 23. A result comes with the OID of each column, which is how a driver knows how to decode it.

In korpg: you rarely see OIDs. The [types page](types.md) shows how the types map to Python, and a type korpg does not know comes back as `bytes`.

## Parameter

A placeholder in SQL for a value, written `$1`, `$2` and so on. The SQL text and the values travel separately, so a value is always data and never SQL. This is what protects you from SQL injection. Parameters stand for values only, not for table or column names.

In korpg: `await conn.fetch("SELECT * FROM users WHERE id = $1", 7)`. See [Queries](queries.md) and the [tutorial](tutorial.md#5-insert-rows-with-parameters).

## Pool

A set of connections that are opened once and lent out. A task borrows one, uses it and gives it back. It lets many tasks, such as the requests of a web server, share a limited number of connections.

In korpg: `korpg.create_pool(dsn, min_size=..., max_size=...)` and `async with pool.acquire() as conn`. See [Pool](pool.md).

## Prepared statement

A query that the server has already parsed and planned, so running it again costs less. You can run it many times with different parameters.

In korpg: prepared statements are cached per connection (`statement_cache_size=`, default 100), so you get this without extra code. See [Queries](queries.md).

## Row

One record in a table or in a query result: one value for each column.

In korpg: a row is a tuple, or an instance of your own dataclass or msgspec `Struct` when you pass `row_type=`. See [Queries](queries.md).

## Savepoint

A marker inside a [transaction](#transaction). You can undo the work done after it without undoing the work before it.

In korpg: a `conn.transaction()` block inside another one becomes a savepoint. If the inner block raises, only its own work is undone. See [Transactions](transactions.md).

## SCRAM

Salted Challenge Response Authentication Mechanism, the password check used by modern Postgres (`SCRAM-SHA-256`). The password itself never goes over the network, only a proof that you know it.

In korpg: it is supported, together with trust, cleartext and MD5. Cleartext and MD5 are only allowed over [TLS](#tls-and-sslmode), unless you pass `allow_insecure_auth=True`. See [Connecting](connect.md).

## SQLSTATE

A five-character code that says what kind of error the server found. For example `23505` means a unique rule was broken, and `42P01` means a table does not exist. It is the reliable way to tell errors apart, because the message text can change.

In korpg: `PostgresError.sqlstate`. `UniqueViolation` is the subclass for `23505`. See [Errors](errors.md).

## TLS and sslmode

TLS encrypts the link between your program and the server, and lets you check that the server is the one you meant to reach. The `sslmode` option says how strict to be: `disable`, `require`, `verify-ca` or `verify-full`. Only the last two check the server's certificate.

In korpg: the default is `verify-full`, the strictest. A local server without TLS needs `?sslmode=disable` in the [DSN](#dsn). `sslrootcert` names the CA file, and `ssl=` takes your own context. See [Connecting](connect.md).

## Transaction

A group of statements that all happen or none do. When it ends well, the changes are committed. When it fails, they are rolled back, as if they never ran. Other connections do not see the changes until the commit.

In korpg: `async with conn.transaction():` commits at the end of the block and rolls back if the block raises. See [Transactions](transactions.md).

## Transaction status

What state a connection is in: not in a transaction, in one, or in one that has failed and can only be rolled back.

In korpg: `conn.transaction_status` is `"idle"`, `"transaction"` or `"error"`. A pool does not reuse a connection that goes back in the `"transaction"` or `"error"` state. See [Transactions](transactions.md) and [Pool](pool.md).
