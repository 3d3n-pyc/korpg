# Errors

**Use this when** a query fails and you want to know what went wrong, or you want to handle one kind of failure in your code.

## What it is

When something goes wrong, korpg raises an exception. All of them come from one base class, `KorpgError`, so you can catch them all with one `except`. The most common one is `PostgresError`: the database itself said no, for example because a row already exists or a table is missing.

Every `PostgresError` carries a five-character code called the SQLSTATE. It names the kind of failure in a standard way. `23505` means a unique constraint was violated. `42P01` means a table does not exist. You can compare it to decide what to do.

## The simplest case

```python
import korpg

conn = await korpg.connect("postgresql://user:pw@localhost/db?sslmode=disable")

try:
    await conn.execute("INSERT INTO users (id, name) VALUES ($1, $2)", 1, "Ada")
except korpg.UniqueViolation:
    print("this user already exists")
```

`UniqueViolation` is a `PostgresError` that korpg raises for SQLSTATE `23505`. For every other server error you get a plain `PostgresError`.

## The classes

```
KorpgError
├── PostgresError
│   └── UniqueViolation
├── InterfaceError
├── ProtocolError
├── AuthenticationError
└── ConnectionClosedError
```

All of them are importable from `korpg`.

| Class | When it is raised |
|---|---|
| `PostgresError` | The server reported an error. Wrong SQL, a failed constraint, a missing table, a refused login (`28P01`). |
| `UniqueViolation` | A unique constraint failed (SQLSTATE `23505`). It is a `PostgresError`, so `except PostgresError` catches it too. |
| `InterfaceError` | korpg was used wrongly, or the input cannot be sent. Examples: two operations at once on one connection, a NUL character in the SQL, a parameter that cannot be encoded, a manual `COMMIT` inside a transaction block, a closed pool. |
| `ConnectionClosedError` | You used a connection that is closed or was lost. |
| `AuthenticationError` | The login could not be completed on the client side. Examples: the server asks for a cleartext or MD5 password over a connection without TLS and `allow_insecure_auth` is not set, a SCRAM exchange fails, or the server asks for a method korpg does not support. |
| `ProtocolError` | The server sent data that breaks the Postgres protocol, or a value korpg cannot decode. |

Some errors are not `KorpgError`s and are left as they are:

- `TypeError` for a parameter of an unsupported type, or a list with mixed item types (see [Types](types.md)).
- `ValueError` for a bad DSN, or an `isolation` value that does not exist.
- `OSError`, `ssl.SSLError` and `asyncio.TimeoutError` from the network and TLS layers when connecting.
- `asyncio.CancelledError` when your task is cancelled. korpg lets it pass.

## What a PostgresError holds

```python
try:
    await conn.execute("INSERT INTO users (id, name) VALUES ($1, $2)", 1, "Ada")
except korpg.PostgresError as err:
    print(err.sqlstate)          # "23505"
    print(err.message)           # the server's message
    print(err.constraint_name)   # "users_pkey"
    print(err)                   # "ERROR: duplicate key value ... (SQLSTATE 23505)"
```

| Field | Content |
|---|---|
| `sqlstate` | The five-character SQLSTATE code. |
| `message` | The server's main message. |
| `severity` | `"ERROR"` in most cases. |
| `detail` | More information, or `None`. |
| `hint` | A suggestion from the server, or `None`. |
| `schema_name` | The schema involved, or `None`. |
| `table_name` | The table involved, or `None`. |
| `column_name` | The column involved, or `None`. |
| `constraint_name` | The constraint involved, or `None`. |
| `data_type` | The data type involved, or `None`. |

The fields after `severity` are filled in only when the server sends them. A syntax error has none of the names, for example.

!!! warning
    `detail` can contain the values of the row that failed, such as `Key (email)=(ada@example.com) already exists.` Do not show it to end users, and think before you write it to shared logs. Show your own message and keep `detail` for your logs.

## After an error

- After a `PostgresError`, the connection is still usable. You can run the next query.
- Inside a transaction block, a `PostgresError` puts the transaction in a failed state. Every statement fails until you roll back. See [Transactions](transactions.md).
- After an `InterfaceError` that comes from your input (a bad parameter, a NUL in the SQL), nothing was sent and the connection is still usable.
- After a `ConnectionClosedError` or a `ProtocolError`, the connection is closed. Open a new one.
- If you cancel a task in the middle of a query, korpg asks the server to stop the query and keeps the connection if it can. If the server does not answer in time, the connection is closed.

## Handling errors by SQLSTATE

Use `sqlstate` for failures that have no class of their own:

```python
try:
    await conn.execute("INSERT INTO orders (user_id) VALUES ($1)", 999)
except korpg.PostgresError as err:
    if err.sqlstate == "23503":      # foreign key violation
        print("unknown user")
    elif err.sqlstate == "23502":    # not null violation
        print("missing", err.column_name)
    else:
        raise
```

Postgres documents the full list in its manual, in the appendix "PostgreSQL Error Codes". The first two characters give the class: `23` is an integrity violation, `42` is a syntax or access error, `40` is a transaction rollback (such as a serialization failure, `40001`).

## In depth

- `PostgresError.__init__` takes `sqlstate`, `message`, then `severity` and the optional fields. `str(err)` is `"{severity}: {message} (SQLSTATE {sqlstate})"`.
- korpg picks the class from the SQLSTATE in `error_from_fields`. Only `23505` has its own class today. Adding more would not change `PostgresError`, since they would be subclasses.
- `severity` uses the non-localized `V` field when the server sends it, and the `S` field otherwise.
- A failure while building a row (a value out of range, or a `row_type` that raises) fails only that query, as an `InterfaceError` with the original error as `__cause__`. The connection stays usable.
- A failure while decoding the wire (an `interval` with a months part, invalid UTF-8, a wrong length) is a `ProtocolError`. korpg records it, closes the transport, and later calls raise `ConnectionClosedError`.
- One connection runs one operation at a time. A second call while one is running raises `InterfaceError("another operation is in progress")`. Use a pool for concurrency.
- When a cached prepared statement goes stale on the server (for instance after a table changes) and you are not inside a transaction, korpg retries once. Inside a transaction the `PostgresError` is raised, and the next call recovers.
