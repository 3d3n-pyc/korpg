# Transactions

**Use this when** several changes must succeed or fail together.

## What it is

A transaction groups statements into one unit. Either all of them take effect, or none do. Take a bank transfer: take 10 from account A, add 10 to account B. If the program crashes between the two steps, the money is gone. Put both steps in one transaction and a crash undoes the first step. The undo is called a rollback. When everything works, the transaction commits and the changes become permanent and visible to others.

In korpg you open a transaction with `async with conn.transaction():`. The block commits when it ends. If an exception leaves the block, it rolls back.

## The simplest case

```python
import korpg

conn = await korpg.connect("postgresql://user:pw@localhost/db?sslmode=disable")

async with conn.transaction():
    await conn.execute("UPDATE accounts SET balance = balance - 10 WHERE id = $1", 1)
    await conn.execute("UPDATE accounts SET balance = balance + 10 WHERE id = $1", 2)
```

If the second `UPDATE` raises, the first one is undone and the exception goes on to your code. korpg never hides it.

## Options

```python
async with conn.transaction(isolation="serializable", readonly=False, deferrable=False):
    ...
```

| Option | Values | Meaning |
|---|---|---|
| `isolation` | `None` (server default), `"read_committed"`, `"repeatable_read"`, `"serializable"` | How much the transaction sees of changes made by others at the same time. |
| `readonly` | `True` or `False` (default) | `True` refuses any write inside the block. |
| `deferrable` | `True` or `False` (default) | Lets a read-only serializable transaction wait for a safe moment, so it cannot be hit by a serialization failure. Postgres ignores it unless the transaction is both `serializable` and `readonly`. |

The isolation level controls what a transaction sees when others write at the same time:

- `read_committed` is the Postgres default. Each statement sees what was committed before it started.
- `repeatable_read` shows the same snapshot for the whole transaction.
- `serializable` behaves as if transactions ran one after another. Postgres may abort one with a serialization failure (SQLSTATE `40001`). Be ready to run it again.

An unknown `isolation` value raises `ValueError` as soon as you call `conn.transaction(...)`.

## Commit and rollback rules

| How the block ends | What happens |
|---|---|
| It reaches the end | `COMMIT`. |
| An exception leaves it | `ROLLBACK`, then the same exception continues. |
| Your task is cancelled | `ROLLBACK`, then `asyncio.CancelledError` continues. |
| A statement failed, you caught the error and the block ends normally | `ROLLBACK`, then `InterfaceError`. |
| You ran `COMMIT` or `ROLLBACK` yourself and the block ends normally | `InterfaceError`. |

## Nested transactions are savepoints

A savepoint is a bookmark inside a transaction. If a step fails, you go back to the bookmark and keep everything done before it. A `conn.transaction()` opened inside another one is a savepoint:

```python
async with conn.transaction():
    await conn.execute("INSERT INTO users (id, name) VALUES ($1, $2)", 10, "Ada")
    try:
        async with conn.transaction():
            await conn.execute("INSERT INTO users (id, name) VALUES ($1, $2)", 10, "Bob")
    except korpg.UniqueViolation:
        print("Bob was not added, Ada was")
```

The inner block fails, so only its work is undone. The outer transaction goes on and commits Ada.

Options (`isolation`, `readonly`, `deferrable`) belong to the outermost transaction. Passing one to a nested block raises `InterfaceError`.

## Errors inside a block

After a server error inside a transaction, Postgres refuses every further statement until you roll back. Check `conn.transaction_status`:

| Value | Meaning |
|---|---|
| `"idle"` | No transaction is open. |
| `"transaction"` | A transaction is open and healthy. |
| `"error"` | A transaction is open but failed. Only a rollback gets out of it. |

<!-- docs-test: raises InterfaceError -->
```python
async with conn.transaction():
    try:
        await conn.execute("SELECT 1/0")
    except korpg.PostgresError:
        pass
    print(conn.transaction_status)  # "error"
# the block rolls back and raises InterfaceError
```

To recover from an expected failure and keep going, wrap the risky statement in a nested block, as in the savepoint example. The savepoint is rolled back and the status goes back to `"transaction"`.

!!! warning
    Do not run `COMMIT` or `ROLLBACK` yourself inside a block. korpg sees that the transaction ended and raises `InterfaceError("the transaction was ended inside the block")` when the block finishes. Let the block end the transaction.

## Cancellation

If a task is cancelled inside a block, for example by `asyncio.wait_for` or `task.cancel()`, korpg asks the server to stop the running query, rolls back, and lets `CancelledError` continue. The connection is `"idle"` afterwards and can be used again. If the server does not answer in time, the connection is closed instead.

## In depth

- The outermost block sends one `BEGIN` with the options: `BEGIN ISOLATION LEVEL SERIALIZABLE READ ONLY DEFERRABLE`, with only the parts you asked for.
- A nested block sends `SAVEPOINT korpg_sp_N`, where `N` counts up per connection. It ends with `RELEASE SAVEPOINT`, or `ROLLBACK TO SAVEPOINT` then `RELEASE SAVEPOINT` on failure.
- Which kind of block you get depends on `conn.transaction_status` when you enter. If it is `"idle"` you get a real transaction, otherwise a savepoint. A transaction you opened with your own `BEGIN` counts as open, so `conn.transaction()` inside it is a savepoint.
- `transaction_status` is the status from the last answer the server sent (the `ReadyForQuery` message). It does not ask the server again.
- If the connection is closed when the block exits, nothing is sent. The server rolls back a transaction when its connection drops.
- On the way out with an exception, a rollback that itself fails is ignored, so the original exception is the one you see.
- A connection from a pool that is still in a transaction when it is released is closed, not reused.
- One connection runs one operation at a time, so a transaction block belongs to one task. Use `pool.acquire()` to give each task its own connection.
