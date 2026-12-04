# Your first program

You will write a small program that talks to a Postgres database: it creates
a table, adds rows, reads them back and changes one of them. You need basic
Python and nothing else. You do not need to know SQL or have used Postgres
from code before. Words with a link, like [DSN](glossary.md#dsn), are
explained in the [glossary](glossary.md).

korpg is pre-1.0, so the API can still change. Check the
[changelog](https://github.com/3d3n-pyc/korpg/blob/main/CHANGELOG.md) before
you update.

## 1. Get a Postgres running

korpg talks to a Postgres server, so one must be running. The quickest way
is a throwaway container. It needs [Docker](https://www.docker.com/).

```sh
docker run -d --name korpg-tutorial -e POSTGRES_PASSWORD=secret -e POSTGRES_DB=tutorial -p 5432:5432 postgres:18
```

What it does: starts Postgres 18 in the background, sets the password of the
`postgres` user to `secret`, creates an empty database called `tutorial`, and
makes it reachable on port 5432 of your machine.

You can instead use any Postgres you can write to. Then you only need its
address, as described in the next step.

To remove the container when you are done:
`docker rm -f korpg-tutorial`.

## 2. Install korpg

A virtual environment keeps this project's packages apart from the others.

```sh
mkdir tutorial && cd tutorial
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install korpg
```

korpg needs Python 3.10 or newer. You should see `Successfully installed
korpg-...` at the end.

Now tell your program where the database is. The address is a
[DSN](glossary.md#dsn), a URL with the user, password, host, port and
database name. Put it in an environment variable, so the password is not in
your code:

```sh
export KORPG_DSN="postgresql://postgres:secret@localhost:5432/tutorial?sslmode=disable"
```

On Windows PowerShell, use `$env:KORPG_DSN = "..."`.

`?sslmode=disable` is there because the container has no
[TLS](glossary.md#tls-and-sslmode). korpg is strict by default: it expects an
encrypted connection and checks the server's certificate. For a throwaway
container on your own machine, turning that off is fine. For a real server,
leave it out. See [Connecting](connect.md).

## 3. Connect

Create a file `first.py`:

```python
import asyncio
import os

import korpg


async def main() -> None:
    async with await korpg.connect(os.environ["KORPG_DSN"]) as conn:
        row = await conn.fetchrow("SELECT version()")
        print(row)


asyncio.run(main())
```

Run it with `python first.py`. You should see one line, a tuple holding the
server version, like `('PostgreSQL 18.0 on x86_64-pc-linux-gnu, ...',)`.

What it does:

- korpg is built on [asyncio](glossary.md#asyncio). Every call that talks to
  the database is `async`, so you write `await` in front of it, and the
  code runs inside an `async def` function. `asyncio.run(main())` starts it.
- `korpg.connect()` opens a [connection](glossary.md#connection). It is
  itself `async`, so it is awaited. The `async with` around it closes the
  connection when the block ends, even if an error happens.
- `fetchrow()` runs a query and returns the first [row](glossary.md#row) as a
  tuple, or `None` if there is no row.

If it fails with a connection error, check that the container is running
(`docker ps`) and that `KORPG_DSN` is set in the same terminal. The
[errors page](errors.md) lists what korpg raises.

## 4. Create a table

A table holds rows of the same shape. Replace the body of `main()` with this,
and keep the imports:

```python
async def main() -> None:
    async with await korpg.connect(os.environ["KORPG_DSN"]) as conn:
        await conn.execute("DROP TABLE IF EXISTS users")
        tag = await conn.execute(
            "CREATE TABLE users (id serial PRIMARY KEY, name text NOT NULL, visits int NOT NULL DEFAULT 0)"
        )
        print(tag)
```

You should see `CREATE TABLE`.

What it does:

- `execute()` runs a statement and throws away any rows. It returns the
  command tag, a short text from the server that says what it did.
- The table `users` has three columns. `id` is a number the database fills in
  for you (`serial`) and that tells rows apart (`PRIMARY KEY`). `name` is
  text and cannot be empty. `visits` is an integer that starts at 0.
- `DROP TABLE IF EXISTS` first makes the program safe to run twice.

## 5. Insert rows with parameters

```python
async def main() -> None:
    async with await korpg.connect(os.environ["KORPG_DSN"]) as conn:
        await conn.execute("DROP TABLE IF EXISTS users")
        await conn.execute(
            "CREATE TABLE users (id serial PRIMARY KEY, name text NOT NULL, visits int NOT NULL DEFAULT 0)"
        )
        for name in ["Ada", "Bob", "Chloé"]:
            tag = await conn.execute("INSERT INTO users (name) VALUES ($1)", name)
            print(tag)
```

You should see `INSERT 0 1` three times. The `1` is the number of rows added.

What it does: `$1` is a [parameter](glossary.md#parameter). korpg sends the
SQL text and the value `name` separately, and the server puts them together.
Use `$1`, `$2` and so on, in order, and pass the values after the SQL.

Why not an f-string such as `f"... VALUES ('{name}')"`? Because the value
would become part of the SQL, and a user who types `x'); DROP TABLE users; --`
as a name could run commands on your database. This attack is called SQL
injection. With a parameter, the value is only ever data. The rule is simple:
**values go in parameters, never in the SQL text.**

Parameters stand for values only. They cannot be a table or column name.

## 6. Read rows

Add this after the inserts. These lines are shown without indentation. In `first.py`, indent them to sit inside the same `async with` block, like the lines above them:

```python
rows = await conn.fetch("SELECT id, name, visits FROM users WHERE id >= $1 ORDER BY id", 1)
print(rows)

one = await conn.fetchrow("SELECT id, name FROM users WHERE name = $1", "Bob")
print(one)

missing = await conn.fetchrow("SELECT id FROM users WHERE name = $1", "Nobody")
print(missing)
```

You should see:

```text
[(1, 'Ada', 0), (2, 'Bob', 0), (3, 'Chloé', 0)]
(2, 'Bob')
None
```

What it does:

- `fetch()` returns all rows as a list of tuples. Postgres types become
  Python values: `serial` and `int` become `int`, `text` becomes `str`. The
  full table is on the [types page](types.md).
- `fetchrow()` returns the first row, or `None` when nothing matches. Check
  for `None` before you use the result.

Tuples are easy to get wrong when a query has many columns. You can ask for
your own class instead. A dataclass works, and so does a msgspec `Struct`:

```python
from dataclasses import dataclass


@dataclass
class User:
    id: int
    name: str


users = await conn.fetch("SELECT id, name FROM users ORDER BY id", row_type=User)
print(users)  # [User(id=1, name='Ada'), User(id=2, name='Bob'), User(id=3, name='Chloé')]
```

The columns are matched to the class fields in order, so list them in the
same order as the fields.

## 7. Change data in a transaction

A [transaction](glossary.md#transaction) groups several statements so that
they all happen or none do. It is what keeps your data consistent when
something fails half way.

```python
async with conn.transaction():
    await conn.execute("UPDATE users SET visits = visits + 1 WHERE name = $1", "Ada")
    tag = await conn.execute("UPDATE users SET name = $1 WHERE id = $2", "Robert", 2)
    print(tag)

print(await conn.fetch("SELECT id, name, visits FROM users ORDER BY id"))
```

You should see `UPDATE 1`, then:

```text
[(1, 'Ada', 1), (2, 'Robert', 0), (3, 'Chloé', 0)]
```

What it does: the block starts a transaction. When it ends normally, korpg
commits, which makes both updates permanent. If anything inside raises an
exception, korpg rolls back, which undoes both, and the exception goes on
upward. Try it: add `raise RuntimeError("stop")` inside the block, and the
table keeps its old values.

Transactions can be nested (the inner one becomes a
[savepoint](glossary.md#savepoint)), and you can pick an
[isolation level](glossary.md#isolation-level). See
[Transactions](transactions.md).

## 8. Handle an error

Add a rule that names must be unique, then break it. Again, indent it inside the `async with` block:

```python
await conn.execute("CREATE UNIQUE INDEX users_name_key ON users (name)")
try:
    await conn.execute("INSERT INTO users (name) VALUES ($1)", "Ada")
except UniqueViolation as exc:
    print("already there:", exc.constraint_name)
```

You should see `already there: users_name_key`.

What it does: when the server refuses a statement, korpg raises
`PostgresError`, with the server's [SQLSTATE](glossary.md#sqlstate) code and
details. `UniqueViolation` is the subclass for one common case. The
connection stays usable afterwards. See [Errors](errors.md).

This uses `UniqueViolation`, so add `from korpg import UniqueViolation` at the top of the file.

## 9. The whole program

Here is the program in one piece, so you can run it:

```python
import asyncio
import os
from dataclasses import dataclass

import korpg
from korpg import UniqueViolation


@dataclass
class User:
    id: int
    name: str


async def main() -> None:
    async with await korpg.connect(os.environ["KORPG_DSN"]) as conn:
        await conn.execute("DROP TABLE IF EXISTS users")
        await conn.execute(
            "CREATE TABLE users (id serial PRIMARY KEY, name text NOT NULL, visits int NOT NULL DEFAULT 0)"
        )
        for name in ["Ada", "Bob", "Chloé"]:
            await conn.execute("INSERT INTO users (name) VALUES ($1)", name)

        print(await conn.fetch("SELECT id, name FROM users ORDER BY id", row_type=User))

        async with conn.transaction():
            await conn.execute("UPDATE users SET visits = visits + 1 WHERE name = $1", "Ada")
            await conn.execute("UPDATE users SET name = $1 WHERE id = $2", "Robert", 2)

        print(await conn.fetch("SELECT id, name, visits FROM users ORDER BY id"))

        await conn.execute("CREATE UNIQUE INDEX users_name_key ON users (name)")
        try:
            await conn.execute("INSERT INTO users (name) VALUES ($1)", "Ada")
        except UniqueViolation as exc:
            print("already there:", exc.constraint_name)


asyncio.run(main())
```

You should see:

```text
[User(id=1, name='Ada'), User(id=2, name='Bob'), User(id=3, name='Chloé')]
[(1, 'Ada', 1), (2, 'Robert', 0), (3, 'Chloé', 0)]
already there: users_name_key
```

The connection closes when the `async with` block ends. If you opened one
without `async with`, call `await conn.close()` yourself.

## 10. Use a pool in a web app

A single connection runs one thing at a time. A web server handles many
requests at once, so it needs several connections. A
[pool](glossary.md#pool) opens them on demand, lends one to each request and
takes it back.

Create the pool once when the app starts, and close it when the app stops.
Most frameworks have a startup and shutdown hook for this (often called
`lifespan`). The framework part below is left out so the code stays the same
whichever one you use:

```python
import os

import korpg

pool: korpg.Pool


async def on_startup() -> None:
    global pool
    pool = await korpg.create_pool(os.environ["KORPG_DSN"], min_size=1, max_size=10)


async def on_shutdown() -> None:
    await pool.close()


async def get_user(user_id: int) -> tuple[int, str] | None:
    async with pool.acquire() as conn:
        return await conn.fetchrow("SELECT id, name FROM users WHERE id = $1", user_id)
```

What it does:

- `create_pool()` takes the same options as `connect()`, plus `min_size` and
  `max_size`. At most `max_size` connections are open at once. When all are
  busy, the next `acquire()` waits for one to come back.
- `async with pool.acquire() as conn:` borrows a connection and returns it
  when the block ends, even after an error. Keep the block short: a borrowed
  connection is not available to anyone else.
- Never share one `Connection` between tasks that run at the same time.
  Borrow one per request from the pool.

Details, such as timeouts and what happens to a connection on return, are on
the [Pool page](pool.md).

## Where to go next

- [Connecting](connect.md): DSN options, TLS, passwords and other settings.
- [Queries](queries.md): `fetch`, `fetchrow`, `execute`, parameters and row types.
- [Types](types.md): how Postgres types map to Python values, and back.
- [Transactions](transactions.md): isolation levels, savepoints and read-only blocks.
- [Pool](pool.md): sizes, timeouts and what the pool does on release.
- [Listen and notify](listen.md): react to messages sent by other clients.
- [Copy](copy.md): load or export many rows fast.
- [Errors](errors.md): the exceptions korpg raises and what they mean.
