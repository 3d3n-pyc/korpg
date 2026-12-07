"""Opening and closing a connection."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl as ssl_module
import struct
from collections.abc import AsyncIterable, Callable, Iterable, Sequence
from datetime import datetime
from typing import Any, TypeVar, overload

from . import _copy, _core
from ._dsn import ConnectParams, parse_dsn
from ._errors import (
    AuthenticationError,
    ConnectionClosedError,
    InterfaceError,
    ProtocolError,
    error_from_fields,
)
from ._listen import Callback, Listeners, quote_ident
from ._protocol import ROW_ERROR, Protocol, raise_error
from ._transaction import Transaction

T = TypeVar("T")


class _Unset:
    """Type of the sentinel meaning that `timeout=` was not given."""


_UNSET = _Unset()
_STATUS = {"I": "idle", "T": "transaction", "E": "error"}


class Connection:
    """A connection to a Postgres server.

    Open one with `korpg.connect()`. Use it as `async with` to close it
    automatically. The password is never stored on it.
    """

    def __init__(self, protocol: Protocol, statement_cache_size: int = 100) -> None:
        """Wrap an authenticated protocol; use `connect()` instead."""
        self._cache_size = max(0, statement_cache_size)
        self._cache: dict[tuple[Any, ...], str] = {}
        self._to_close: list[str] = []
        self._columns: dict[str, tuple[str, ...]] = {}
        self._statement_count = 0
        self._inflight: tuple[tuple[Any, ...], str] | None = None
        self._protocol = protocol
        self._closed = False
        self.server_params: dict[str, str] = {}
        self._backend_pid = 0
        self._backend_secret = b""
        self._busy = False
        self._listeners = Listeners()
        protocol.on_notification = self._notified
        self._status = "I"
        self._savepoint_count = 0
        self._target: tuple[str, int, ssl_module.SSLContext | None] | None = None

    def __repr__(self) -> str:
        """Show the state only: no secret, no password."""
        state = "closed" if self._closed else "open"
        return f"<korpg.Connection {state} pid={self._backend_pid}>"

    @property
    def backend_pid(self) -> int:
        """The process id of the server backend serving this connection."""
        return self._backend_pid

    @property
    def transaction_status(self) -> str:
        """`"idle"`, `"transaction"` or `"error"` (a failed transaction), as of the last answer."""
        return _STATUS.get(self._status, "idle")

    def transaction(
        self, *, isolation: str | None = None, readonly: bool = False, deferrable: bool = False
    ) -> Transaction:
        """Return an `async with` block that runs its body in a transaction.

        Inside an open transaction it uses a savepoint instead, and then no
        option is allowed. `isolation` is `"read_committed"`,
        `"repeatable_read"` or `"serializable"`. The block commits on success
        and rolls back if it raises.
        """
        return Transaction(self, isolation, readonly, deferrable)

    async def _roundtrip(self, buffer: bytes) -> list[tuple[int, Any]]:
        """Send `buffer` and return the messages up to and including READY."""
        transport = self._protocol.transport
        if self._closed or transport is None or transport.is_closing():
            raise ConnectionClosedError("the connection is closed")
        transport.write(buffer)
        messages: list[tuple[int, Any]] = []
        while True:
            message = await self._protocol.next_message()
            messages.append(message)
            if message[0] == _core.READY:
                self._status = message[1]
                return messages

    async def _run(
        self,
        sql: str,
        args: tuple[object, ...],
        row_type: Callable[..., Any] | None,
        names: list[str] | None = None,
    ) -> tuple[list[Any], str]:
        """Run one statement; return its rows and command tag.

        If the task is cancelled mid-query, the server is asked to cancel it
        and the answer is drained; if that fails the connection is closed.
        Errors from the caller's input (NUL in the SQL, too many parameters)
        raise `InterfaceError`; an unsupported parameter type raises `TypeError`.
        If `names` is given, the column names are appended to it.
        """
        if self._busy:
            raise InterfaceError("another operation is in progress")
        if self._closed:
            raise ConnectionClosedError("the connection is closed")
        self._busy = True
        try:
            if names is not None:
                self._forget_cached(sql, args)
            messages, retry = await self._attempt(sql, args, row_type)
            if retry:
                messages, _ = await self._attempt(sql, args, row_type)
            result = _collect(messages)
            if names is not None:
                names.extend(self._columns_of(sql, args, messages))
            return result
        except asyncio.CancelledError:
            self._forget_unfinished()
            await self._recover()
            raise
        finally:
            self._busy = False

    async def _attempt(
        self, sql: str, args: tuple[object, ...], row_type: Callable[..., Any] | None
    ) -> tuple[list[tuple[int, Any]], bool]:
        """Send the query once; return the messages and whether to retry it.

        A retry is asked for when a cached statement went stale on the server
        and we are not inside a transaction block.
        """
        buffer, key, name, parse = self._prepare(sql, args, row_type)
        self._inflight = (key, name) if parse and name else None
        messages = await self._roundtrip(buffer)
        self._inflight = None
        if name is None:
            return messages, False
        error = next((p for k, p in messages if k == _core.ERROR), None)
        if error is None and not any(k == ROW_ERROR for k, _ in messages):
            return messages, False
        self._evict(key, name)
        stale = not parse and _is_stale(error)
        return messages, stale and messages[-1][1] == "I"

    def _prepare(
        self, sql: str, args: tuple[object, ...], row_type: Callable[..., Any] | None
    ) -> tuple[bytes, tuple[Any, ...], str | None, bool]:
        """Build one attempt; return (bytes, cache key, statement name, parse)."""
        key = _cache_key(sql, args)
        name = self._cache.get(key) if self._cache_size else None
        parse = name is None
        old_keys: list[tuple[Any, ...]] = []
        if parse and self._cache_size:
            self._statement_count += 1
            name = f"k_{self._statement_count}"
            old_keys = list(self._cache)[: max(0, len(self._cache) + 1 - self._cache_size)]
        close = self._to_close + [self._cache[k] for k in old_keys]
        try:
            buffer = self._protocol.wire.query(sql, args, row_type, name, parse, close)
        except (ValueError, OverflowError) as exc:
            raise InterfaceError(f"invalid query: {exc}") from exc
        self._to_close = []
        for k in old_keys:
            self._columns.pop(self._cache[k], None)
            del self._cache[k]
        if name is not None:
            self._cache.pop(key, None)
            self._cache[key] = name
        return buffer, key, name, parse

    def _forget_cached(self, sql: str, args: tuple[object, ...]) -> None:
        """Drop a cached statement whose columns are unknown, so it is described again."""
        key = _cache_key(sql, args)
        name = self._cache.get(key)
        if name is not None and name not in self._columns:
            self._evict(key, name)

    def _columns_of(self, sql: str, args: tuple[object, ...], messages: list[tuple[int, Any]]) -> tuple[str, ...]:
        """Return the column names of a finished query, remembered per cached statement."""
        name = self._cache.get(_cache_key(sql, args))
        if any(k in (_core.ROWDESC, _core.NODATA) for k, _ in messages):
            found = tuple(c[0] for k, p in messages if k == _core.ROWDESC for c in p)
            if name is not None:
                self._columns[name] = found
            return found
        return self._columns.get(name, ()) if name is not None else ()

    def _evict(self, key: tuple[Any, ...], name: str) -> None:
        """Drop a statement from the cache and close it with the next query."""
        if self._cache.get(key) == name:
            del self._cache[key]
        self._columns.pop(name, None)
        self._to_close.append(name)

    def _forget_unfinished(self) -> None:
        """After a cancelled query: do not trust a statement that was being parsed."""
        if self._inflight is not None:
            self._evict(*self._inflight)
            self._inflight = None

    async def _recover(self) -> None:
        """After a cancelled query: cancel it on the server and drain the answer.

        No cancel is sent if the query already finished. Otherwise the cancel
        is confirmed (the server closed its socket) before the drain, so it can
        never hit the next query on this connection.
        """
        try:
            if not self._answered():
                await asyncio.wait_for(self._send_cancel(), 5.0)
            await asyncio.wait_for(self._drain(), 5.0)
        except BaseException:
            self._closed = True
            if self._protocol.transport is not None:
                self._protocol.transport.close()

    def _answered(self) -> bool:
        """Return `True` if ReadyForQuery is already queued (the query finished)."""
        return any(message[0] == _core.READY for message in self._protocol._queue)

    async def _drain(self) -> None:
        """Read messages up to and including the next ReadyForQuery."""
        while True:
            kind, payload = await self._protocol.next_message()
            if kind == _core.READY:
                self._status = payload
                return

    async def _send_cancel(self) -> None:
        """Send a CancelRequest on a new connection and wait for the server to close it."""
        if self._target is None:
            return
        host, port, ctx = self._target
        loop = asyncio.get_running_loop()
        protocol = Protocol(1024)
        await loop.create_connection(lambda: protocol, host, port)
        try:
            if ctx is not None:
                await _start_tls(loop, protocol, host, ctx)
            assert protocol.transport is not None
            protocol.transport.write(struct.pack("!iii", 16, 80877102, self._backend_pid) + self._backend_secret)
            if protocol.lost is not None:
                await protocol.lost
        finally:
            if protocol.transport is not None:
                protocol.transport.close()

    @overload
    async def fetch(self, sql: str, /, *args: object) -> list[tuple[Any, ...]]: ...
    @overload
    async def fetch(self, sql: str, /, *args: object, row_type: type[T]) -> list[T]: ...
    async def fetch(self, sql: str, /, *args: object, row_type: Any = None) -> Any:
        """Run `sql` with `$1`, `$2`... parameters and return all rows.

        Rows are tuples, or `row_type(*values)` when `row_type` is given.
        Types korpg cannot decode come back as `bytes`. One operation runs at
        a time per connection. If the task is cancelled during a query, the
        connection is closed.
        """
        rows, _ = await self._run(sql, args, row_type)
        return rows

    @overload
    async def fetchrow(self, sql: str, /, *args: object) -> tuple[Any, ...] | None: ...
    @overload
    async def fetchrow(self, sql: str, /, *args: object, row_type: type[T]) -> T | None: ...
    async def fetchrow(self, sql: str, /, *args: object, row_type: Any = None) -> Any:
        """Like `fetch`, but return only the first row, or `None` if there is none."""
        rows, _ = await self._run(sql, args, row_type)
        return rows[0] if rows else None

    async def fetch_columns(self, sql: str, /, *args: object) -> tuple[tuple[str, ...], list[tuple[Any, ...]]]:
        """Like `fetch`, but also return the result column names.

        Returns `(names, rows)`. Names come in column order, and duplicates are
        kept as the server sent them. A statement that returns no columns gives
        `((), [])`. A cached statement is described once, the first time this is used on it.
        """
        names: list[str] = []
        rows, _ = await self._run(sql, args, None, names)
        return tuple(names), rows

    async def execute(self, sql: str, /, *args: object) -> str:
        """Run `sql`, discard any rows and return the command tag, such as `INSERT 0 1`."""
        _, tag = await self._run(sql, args, None)
        return tag

    async def execute_script(self, sql: str, /) -> None:
        """Run several SQL statements at once, with no parameters, and return `None`.

        Meant for migrations and other DDL. The statements run in one implicit
        transaction unless the script has its own `BEGIN`. Rows the script
        returns are ignored. If a statement fails, the usual `PostgresError` is
        raised and the connection stays usable.
        """
        if "\0" in sql:
            raise InterfaceError("invalid query: the SQL contains a NUL character")
        if self._busy:
            raise InterfaceError("another operation is in progress")
        if self._closed:
            raise ConnectionClosedError("the connection is closed")
        body = sql.encode() + b"\0"
        self._busy = True
        self._protocol.wire.skip_rows()
        try:
            _collect(await self._roundtrip(b"Q" + struct.pack("!i", len(body) + 4) + body))
        except asyncio.CancelledError:
            await self._recover()
            raise
        finally:
            self._busy = False

    def _acquire(self) -> None:
        """Mark the connection busy for one operation; raise if it is busy or closed."""
        if self._busy:
            raise InterfaceError("another operation is in progress")
        if self._closed:
            raise ConnectionClosedError("the connection is closed")
        self._busy = True

    async def copy_from_records(
        self,
        table: str,
        records: Iterable[Sequence[Any]] | AsyncIterable[Sequence[Any]],
        *,
        columns: Sequence[str] | None = None,
        schema: str | None = None,
    ) -> int:
        """Load `records` into `table` with binary `COPY` and return the number of rows.

        `records` is any iterable or async iterable of tuples (or lists), one
        value per column. Names are quoted, so they are never read as SQL.
        Without `columns`, every column of the table is filled in order. Rows
        are sent in chunks of about 64 KiB, so memory stays bounded. If a row
        cannot be encoded, or `records` raises, the load is cancelled, nothing
        is inserted, the connection stays usable and the error is raised.
        A server error, such as a unique violation, raises `PostgresError`.
        """
        return await _copy.copy_from(self, table, records, columns, schema)

    async def copy_to(
        self, table: str, *, columns: Sequence[str] | None = None, schema: str | None = None
    ) -> list[tuple[Any, ...]]:
        """Read a table with binary `COPY` and return its rows as tuples.

        `table`, `schema` and `columns` are quoted, so they are never read as
        SQL. Without `columns`, every column is returned. To read the result
        of a query, use `copy_query`.
        """
        return await _copy.copy_to(self, table, columns, schema)

    async def copy_query(self, sql: str) -> list[tuple[Any, ...]]:
        """Read the result of a query with binary `COPY` and return its rows as tuples.

        `sql` is sent as written, on the simple query protocol, so it may
        hold several statements separated by `;`: only pass SQL you trust,
        never text from a user. It takes no parameters.
        """
        return await _copy.copy_query(self, sql)

    def _notified(self, pid: int, channel: str, payload: str) -> None:
        """Hand a received notification to the callbacks of its channel."""
        self._listeners.dispatch(self, pid, channel, payload)

    async def add_listener(self, channel: str, callback: Callback) -> None:
        """Call `callback(conn, pid, channel, payload)` for each notification on `channel`.

        The first callback of a channel sends `LISTEN`. The callback may be a
        function or a coroutine function; an exception it raises is reported to
        the loop's exception handler and does not affect the connection.
        """
        quoted = quote_ident(channel)
        if self._listeners.add(channel, callback):
            try:
                await self.execute(f"LISTEN {quoted}")
            except BaseException:
                self._listeners.remove(channel, callback)
                raise

    async def remove_listener(self, channel: str, callback: Callback) -> None:
        """Stop calling `callback` for `channel`; send `UNLISTEN` when no callback is left."""
        quoted = quote_ident(channel)
        if self._listeners.remove(channel, callback) and not self.is_closed():
            await self.execute(f"UNLISTEN {quoted}")

    async def notify(self, channel: str, payload: str = "") -> None:
        """Send a notification with `pg_notify`; listeners on `channel` receive `payload`."""
        await self.execute("SELECT pg_notify($1, $2)", channel, payload)

    def is_closed(self) -> bool:
        """Return `True` if the connection is closed or unusable, so a pool can drop it."""
        transport = self._protocol.transport
        return self._closed or transport is None or transport.is_closing()

    async def close(self) -> None:
        """Send Terminate, close the socket and wait (briefly) for it to close.

        Safe to call twice.
        """
        transport = self._protocol.transport
        self._listeners.close()
        self._listeners = Listeners()
        if not self._closed:
            self._closed = True
            if transport is not None and not transport.is_closing():
                transport.write(_core.terminate())
                transport.close()
        lost = self._protocol.lost
        if lost is not None:
            await asyncio.wait({lost}, timeout=5.0)

    async def __aenter__(self) -> Connection:
        """Return the connection itself."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the connection."""
        await self.close()


def _cache_key(sql: str, args: tuple[object, ...]) -> tuple[Any, ...]:
    """Key a prepared statement by its SQL and the types of its parameters.

    A datetime counts as two types: with and without a time zone.
    """
    kinds = tuple((type(a), a.utcoffset() is None) if isinstance(a, datetime) else type(a) for a in args)
    return (sql, kinds)


def _is_stale(error: Any) -> bool:
    """Tell whether an error means a cached statement can no longer be used."""
    if not isinstance(error, dict):
        return False
    code = error.get("C")
    if code == "26000":
        return True
    return code == "0A000" and "cached plan must not change result type" in error.get("M", "")


def _collect(messages: list[tuple[int, Any]]) -> tuple[list[Any], str]:
    """Gather rows and the command tag; raise the server's error, if any."""
    rows: list[Any] = []
    tag = ""
    error: Exception | None = None
    for kind, payload in messages:
        if kind == _core.ROWS:
            rows.extend(payload)
        elif kind == _core.DONE:
            tag = payload
        elif kind == _core.ERROR and error is None:
            error = error_from_fields(payload)
        elif kind == ROW_ERROR and error is None:
            error = payload
    if error is not None:
        raise error
    return rows, tag


def _context(params: ConnectParams, ssl: ssl_module.SSLContext | None) -> ssl_module.SSLContext | None:
    """Build the TLS context for the DSN's sslmode, or use `ssl`."""
    if ssl is not None:
        return ssl
    if params.sslmode == "disable":
        return None
    ctx = ssl_module.create_default_context(cafile=params.sslrootcert)
    if params.sslmode == "require":
        ctx.check_hostname = False
        ctx.verify_mode = ssl_module.CERT_NONE
    elif params.sslmode == "verify-ca":
        ctx.check_hostname = False
    return ctx


def _abort(transport: asyncio.Transport) -> None:
    """Drop a failed connection at once, with a reset so the peer sees it end."""
    sock = transport.get_extra_info("socket")
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    transport.abort()


async def _start_tls(
    loop: asyncio.AbstractEventLoop,
    protocol: Protocol,
    host: str,
    ctx: ssl_module.SSLContext,
) -> None:
    """Ask for TLS and upgrade the transport; refuse a plain-text answer."""
    transport = protocol.transport
    assert transport is not None
    protocol.expect_ssl_answer()
    transport.write(_core.ssl_request())
    try:
        if await protocol.read_ssl_answer() != b"S":
            raise InterfaceError("the server does not support TLS")
        new = await loop.start_tls(transport, protocol, ctx, server_hostname=host)
    except BaseException:
        _abort(transport)
        raise
    protocol.transport = new  # type: ignore[assignment]


async def _scram(protocol: Protocol, password: str, mechanisms: bytes) -> None:
    """Run the SCRAM-SHA-256 exchange and verify the server's signature."""
    transport = protocol.transport
    assert transport is not None
    try:
        mechanism = _core.pick_mechanism(mechanisms)
        scram = _core.Scram(password)
        transport.write(_core.sasl_initial(mechanism, scram.client_first()))
        transport.write(_core.sasl_response(scram.client_final(await _auth_data(protocol, 11))))
        scram.verify(await _auth_data(protocol, 12))
    except (ValueError, OverflowError) as exc:
        raise AuthenticationError(f"SCRAM login failed: {exc}") from None


async def _auth_data(protocol: Protocol, expected: int) -> bytes:
    """Read one Authentication message and return its data."""
    kind, payload = await protocol.next_message()
    if kind == _core.ERROR:
        raise_error(payload)
    if kind != _core.AUTH or payload[0] != expected:
        raise AuthenticationError("unexpected message during SCRAM login")
    return payload[1]


def _simple_password(code: int, params: ConnectParams, data: bytes) -> bytes:
    """Build the answer to a cleartext (3) or MD5 (5) request."""
    password = params.password or ""
    if code == 5 and len(data) != 4:
        raise ProtocolError("the MD5 salt is not 4 bytes long")
    try:
        if code == 3:
            return _core.password(password)
        return _core.md5(params.user, password, data)
    except (ValueError, OverflowError) as exc:
        raise InterfaceError(f"invalid credentials: {exc}") from exc


async def _authenticate(
    protocol: Protocol, params: ConnectParams, secure: bool, allow_insecure: bool, statement_cache_size: int
) -> Connection:
    """Answer authentication requests until ReadyForQuery."""
    conn = Connection(protocol, statement_cache_size)
    transport = protocol.transport
    assert transport is not None
    while True:
        kind, payload = await protocol.next_message()
        if kind == _core.ERROR:
            raise_error(payload)
        elif kind == _core.PARAM:
            conn.server_params[payload[0]] = payload[1]
        elif kind == _core.KEY:
            conn._backend_pid, conn._backend_secret = payload
        elif kind == _core.READY:
            conn._status = payload
            return conn
        elif kind == _core.AUTH:
            code, data = payload
            if code in (3, 5):
                if not (secure or allow_insecure):
                    name = "cleartext" if code == 3 else "MD5"
                    raise AuthenticationError(
                        f"the server asked for {name} password authentication "
                        "over an unencrypted connection; use TLS or pass "
                        "allow_insecure_auth=True"
                    )
                transport.write(_simple_password(code, params, data))
            elif code == 10:
                await _scram(protocol, params.password or "", data)
            elif code != 0:
                raise AuthenticationError(f"unsupported authentication method {code}")
        else:
            raise ProtocolError("unexpected message during startup")


async def _open(
    params: ConnectParams,
    ssl: ssl_module.SSLContext | None,
    allow_insecure: bool,
    max_message_size: int,
    statement_cache_size: int,
) -> Connection:
    """Connect, negotiate TLS, log in; close the socket on any failure."""
    loop = asyncio.get_running_loop()
    protocol = Protocol(max_message_size)
    try:
        await loop.create_connection(lambda: protocol, params.host, params.port)
        ctx = _context(params, ssl)
        if ctx is not None:
            await _start_tls(loop, protocol, params.host, ctx)
        assert protocol.transport is not None
        try:
            hello = _core.startup(params.user, params.database)
        except (ValueError, OverflowError) as exc:
            raise InterfaceError(f"invalid user or database: {exc}") from exc
        protocol.transport.write(hello)
        conn = await _authenticate(protocol, params, ctx is not None, allow_insecure, statement_cache_size)
        conn._target = (params.host, params.port, ctx)
        return conn
    except BaseException:
        if protocol.transport is not None:
            _abort(protocol.transport)
        raise


async def connect(
    dsn: str,
    /,
    *,
    ssl: ssl_module.SSLContext | None = None,
    allow_insecure_auth: bool = False,
    max_message_size: int = 64 << 20,
    statement_cache_size: int = 100,
    timeout: float | None | _Unset = _UNSET,
) -> Connection:
    """Open a connection to the Postgres server described by `dsn`.

    `sslmode` in the DSN picks the TLS policy: `disable`, `require` (encrypted,
    not verified), `verify-ca`, or `verify-full` (the default). `sslrootcert`
    names the CA file. Pass `ssl=` to use your own `ssl.SSLContext` instead.
    Cleartext and MD5 passwords are only sent over TLS, unless
    `allow_insecure_auth` is true. A refused login raises `PostgresError`
    carrying the server's SQLSTATE (`28P01` for a wrong password). The whole
    connection must complete within `timeout` seconds; if it is not given, the
    DSN's `connect_timeout` is used, else 30 seconds. `None` or 0 means no limit.

    Queries run as named prepared statements, kept in a least-recently-used
    cache of `statement_cache_size` entries, so a repeated query skips Parse
    and Describe. Use 0 to turn the cache off (needed behind pgbouncer in
    transaction mode). A cached statement that the server invalidates is
    replaced and the query retried once, unless a transaction is open.
    """
    params = parse_dsn(dsn)
    if isinstance(timeout, _Unset):
        timeout = 30.0 if params.connect_timeout is None else params.connect_timeout
    limit = timeout or None
    return await asyncio.wait_for(
        _open(params, ssl, allow_insecure_auth, max_message_size, statement_cache_size), limit
    )
