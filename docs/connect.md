# Connecting

**Use this when** you want your program to open a session with a Postgres
server, and close it again.

## The idea

To talk to Postgres, you first open a connection: a live link between your
program and the server. You describe where the server is, and who you are,
with one string called a DSN (data source name). It looks like a web address:

```text
postgresql://user:password@host:5432/database
```

`korpg.connect()` reads the DSN, opens the link, secures it with TLS (the
encryption used by HTTPS), logs in, and gives you a `Connection`.

## The simplest example

```python
import asyncio

import korpg


async def main() -> None:
    async with await korpg.connect("postgresql://user:pw@localhost/db?sslmode=disable") as conn:
        print(await conn.fetch("SELECT 1"))  # [(1,)]


asyncio.run(main())
```

`async with` closes the connection when the block ends, even if an error
happens. Without it, call `await conn.close()` yourself.

!!! note "Why `sslmode=disable`?"
    korpg checks the server's certificate by default. A local Postgres
    without TLS fails that check. `?sslmode=disable` turns TLS off. Do this
    for local development only.

## The DSN

The scheme is `postgresql://` or `postgres://`. Every part is optional.

| Part | Default | Example |
|---|---|---|
| user | empty | `bob` |
| password | none | `pw` |
| host | `localhost` | `db.example.com`, or `[::1]` for IPv6 |
| port | `5432` | `6543` |
| database | the user name | `shop` |

Special characters in the user, password or database name must be
percent-encoded. `p/w:` becomes `p%2Fw%3A`, and `a@b` becomes `a%40b`.

These keywords go after `?`:

| Keyword | Meaning |
|---|---|
| `sslmode` | The TLS policy. See below. Default `verify-full`. |
| `sslrootcert` | Path to a file with the CA certificate to trust. |
| `connect_timeout` | Seconds to wait for the whole connection. |

A keyword korpg does not know, such as `application_name`, raises
`ValueError`. A bad DSN raises `ValueError` before anything touches the
network.

## TLS

TLS encrypts the link and, in the strong modes, proves you reached the right
server. Pick a mode with `sslmode`:

| `sslmode` | Encrypted | Checks the certificate | Checks the host name |
|---|---|---|---|
| `disable` | no | no | no |
| `require` | yes | no | no |
| `verify-ca` | yes | yes | no |
| `verify-full` (default) | yes | yes | yes |

Use `verify-full` for anything real. `require` protects against someone
reading the traffic, not against someone pretending to be your server.

If your server uses a private CA, name its certificate:

<!-- docs-test: skip -->
```python
conn = await korpg.connect("postgresql://u:pw@db.internal/app?sslrootcert=/etc/ssl/my-ca.pem")
```

To control TLS yourself, pass an `ssl.SSLContext`. It replaces `sslmode` and
`sslrootcert`:

<!-- docs-test: skip -->
```python
import ssl

ctx = ssl.create_default_context(cafile="/etc/ssl/my-ca.pem")
conn = await korpg.connect("postgresql://u:pw@db.internal/app", ssl=ctx)
```

If the server has no TLS and the mode asks for it, `connect()` raises
`InterfaceError`. If the certificate is wrong, it raises `ssl.SSLError`.

## Logging in

korpg supports these ways of logging in: no password (trust), cleartext
password, MD5 and SCRAM-SHA-256. Any other method raises
`AuthenticationError`. A wrong password raises `PostgresError` with the
SQLSTATE `28P01`.

!!! warning "Cleartext and MD5 need TLS"
    A cleartext password is sent as is. An MD5 password is easy to attack.
    korpg refuses to send either over a link without TLS, and raises
    `AuthenticationError`. If you accept the risk, for example on a trusted
    local network, pass `allow_insecure_auth=True`.

SCRAM-SHA-256 is safe without TLS, so it is never blocked.

## Timeout

The whole connection (TCP, TLS and login) must finish in `timeout` seconds:

```python
conn = await korpg.connect(dsn, timeout=5)
```

If you do not pass `timeout=`, korpg uses `connect_timeout` from the DSN,
and if that is missing, 30 seconds. `None` or `0` means no limit. When time
runs out, `connect()` raises `asyncio.TimeoutError`. A server that cannot be
reached raises `OSError`.

## Closing

```python
await conn.close()
conn.is_closed()  # True
```

`close()` tells the server goodbye, closes the socket and waits a short time
for it to finish. Calling it twice is safe. `is_closed()` is `True` when the
connection is closed or broken. Using a closed connection raises
`ConnectionClosedError`.

## One operation at a time

A connection runs one query at a time. If two tasks use the same
connection at the same moment, the second one raises `InterfaceError`
("another operation is in progress"). It does not wait.

For concurrent work, give each task its own connection, or use a
[pool](pool.md).

## In depth

- **Order of events.** TCP connect, then the TLS request, then the startup
  message with user and database, then the login exchange, then parameter
  and key messages, then ready. If any step fails, the socket is aborted
  with a reset and the error is raised. If the task is cancelled during
  `connect()`, the socket is also aborted.
- **TLS policy.** korpg builds the context with
  `ssl.create_default_context(cafile=sslrootcert)`. `require` turns off
  both the host name check and the certificate check. `verify-ca` turns off
  only the host name check. An `ssl=` context is used as is.
- **Secure means TLS is on.** The cleartext and MD5 rule looks at whether a
  TLS context is in use, not at the mode name. With `ssl=` set, the link
  counts as secure.
- **The password.** It is read from the DSN, used during login and not kept
  on the `Connection`. `repr(conn)` shows only the state and the backend
  process id.
- **`max_message_size`.** `connect(..., max_message_size=...)` limits the
  size of one message from the server. The default is 64 MiB.
- **`statement_cache_size`.** Sets the size of the prepared statement cache.
  See [Queries](queries.md#the-statement-cache).
- **Cancel requests.** When a task is cancelled during a query, korpg opens
  a second short-lived connection to send a cancel request, with the same
  TLS settings. That is why `connect()` keeps the host, port and context.
- **Useful attributes.** `conn.backend_pid` is the server process id.
  `conn.server_params` is a dict of the settings the server reported at
  login. `conn.transaction_status` is `"idle"`, `"transaction"` or
  `"error"`.
- **Not supported.** Unix sockets, multiple hosts, `sslmode=prefer` and
  `allow`, client certificates in the DSN, and libpq environment variables.
  For a client certificate, build an `ssl.SSLContext` and pass it with
  `ssl=`.
