# LISTEN and NOTIFY

## What it is and why you would use it

Postgres can pass small messages between connections. One connection sends a message on a named **channel** (`NOTIFY`). Every connection that is listening on that channel (`LISTEN`) receives it. The message carries a short text, the **payload**.

Use it when one part of your program must tell another part, or another process, that something happened. For example "a new order arrived" or "clear the cache". You do not need to ask the database again and again.

korpg sends `LISTEN` and `UNLISTEN` for you. You give it a function, and it calls that function for each message.

## The simplest example

```python
import asyncio
import os

import korpg

dsn = os.environ["KORPG_DSN"]
received = asyncio.Event()


def on_order(conn: korpg.Connection, pid: int, channel: str, payload: str) -> None:
    print(f"{channel}: {payload}")  # orders: order 42
    received.set()


async with await korpg.connect(dsn) as listener, await korpg.connect(dsn) as sender:
    await listener.add_listener("orders", on_order)
    await sender.notify("orders", "order 42")
    await asyncio.wait_for(received.wait(), 5)
    await listener.remove_listener("orders", on_order)
```

## Common options

- `await conn.add_listener(channel, callback)` starts listening. You can add several callbacks to one channel. Adding the same callback twice has no effect.
- `await conn.remove_listener(channel, callback)` stops one callback. An unknown channel or callback is ignored.
- `await conn.notify(channel, payload="")` sends a message. The connection that sends it receives it too, if it listens on that channel.

The callback is called as `callback(conn, pid, channel, payload)`:

- `conn` is the connection that listens.
- `pid` is the process id of the connection that sent the message.
- `channel` and `payload` are strings.

It can be a normal function or an `async def` function:

```python
import korpg


async def on_change(conn: korpg.Connection, pid: int, channel: str, payload: str) -> None:
    print(channel, payload)
```

If a callback raises an exception, it goes to the event loop's exception handler (see `loop.set_exception_handler`). The connection and the other callbacks are not affected.

If `async def` callbacks are slower than the messages arrive, up to 1000 can be pending on one connection. Beyond that, a notification is dropped, and a message is sent once to the loop's exception handler.

!!! warning "Use a dedicated connection"
    When a connection with a listener goes back to a [pool](pool.md), the pool closes it instead of reusing it. Open your listening connection with `korpg.connect()` and keep it. Use the pool for your normal queries.

Channel names are quoted for you, so a name with spaces or a double quote works and can never be read as SQL.

A message is not stored. If the listening connection is down when it is sent, it is lost. Payloads are limited by Postgres to less than 8000 bytes by default. For more data, send an id and read the row.

## In depth

### Delivery

- A message that arrives while the connection is idle is delivered at once.
- A message that arrives in the middle of a query does not change the query's result. The connection hands it to the callbacks and then goes on with the query.
- Callbacks never run inside the code that reads the network. Each one is scheduled on the event loop with `call_soon`. A slow callback does not block the connection.
- An `async def` callback is run as a task. korpg keeps a reference to the task until it ends, so it is not collected early. An exception in the task goes to the loop's exception handler too.
- At most 1000 `async def` callbacks can be pending per connection. When that many are pending, a new notification is dropped (its callback is not run). The first drop is reported once to the loop's exception handler, and later drops are silent.
- A connection runs one operation at a time. An `async def` callback that uses `conn` can get `InterfaceError` if another task is using it at that moment. Give such a callback its own connection.

### Registration

- The first callback on a channel sends `LISTEN "channel"`. The last one removed sends `UNLISTEN "channel"`. If `LISTEN` fails, the callback is removed again and the error is raised.
- `remove_listener` does not send `UNLISTEN` on a closed connection.
- `close()` drops all callbacks of the connection and cancels the ones still pending.
- Callbacks are kept in a list per channel and compared with `==`.

### Channel names

`quote_ident` wraps the name in double quotes and doubles any double quote inside it. A name that is empty, contains a NUL character, or is longer than 63 bytes in UTF-8 raises `ValueError`, because Postgres cannot use it.

### Limits

- The payload must be shorter than 8000 bytes with the default Postgres build.
- The server queue for notifications is limited. A connection that stays inside a long transaction can make the queue fill up.
- `notify` runs `SELECT pg_notify($1, $2)`. Inside a transaction, the message is sent when the transaction commits, and not at all if it rolls back.

### Files

`korpg/_listen.py` (callback registry and name quoting), `korpg/_connection.py` (`add_listener`, `remove_listener`, `notify`). Tests: `tests/test_listen.py`.
