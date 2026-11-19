"""Opening and closing a connection."""

from __future__ import annotations

import asyncio
import ssl as ssl_module
from collections.abc import Callable
from typing import Any, TypeVar, overload

from . import _core
from ._dsn import ConnectParams, parse_dsn
from ._errors import (
    AuthenticationError,
    ConnectionClosedError,
    InterfaceError,
    ProtocolError,
    error_from_fields,
)
from ._protocol import Protocol, raise_error

T = TypeVar("T")


class _Unset:
    """Type of the sentinel meaning that `timeout=` was not given."""


_UNSET = _Unset()


class Connection:
    """A connection to a Postgres server.

    Open one with `korpg.connect()`. Use it as `async with` to close it
    automatically. The password is never stored on it.
    """

    def __init__(self, protocol: Protocol) -> None:
        """Wrap an authenticated protocol; use `connect()` instead."""
        self._protocol = protocol
        self._closed = False
        self.server_params: dict[str, str] = {}
        self._backend_pid = 0
        self._backend_secret = b""
        self._busy = False

    def __repr__(self) -> str:
        """Show the state only: no secret, no password."""
        state = "closed" if self._closed else "open"
        return f"<korpg.Connection {state} pid={self._backend_pid}>"

    @property
    def backend_pid(self) -> int:
        """The process id of the server backend serving this connection."""
        return self._backend_pid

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
                return messages

    async def _run(
        self, sql: str, args: tuple[object, ...], row_type: Callable[..., Any] | None
    ) -> tuple[list[Any], str]:
        """Run one statement; return its rows and command tag.

        If the task is cancelled mid-query the connection is closed, because
        the answer would otherwise be left half-read.
        """
        if self._busy:
            raise InterfaceError("another operation is in progress")
        if self._closed:
            raise ConnectionClosedError("the connection is closed")
        self._busy = True
        try:
            buffer = self._protocol.wire.query(sql, args, row_type)
            return _collect(await self._roundtrip(buffer))
        except asyncio.CancelledError:
            self.close()
            raise
        finally:
            self._busy = False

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

    async def execute(self, sql: str, /, *args: object) -> str:
        """Run `sql`, discard any rows and return the command tag, such as `INSERT 0 1`."""
        _, tag = await self._run(sql, args, None)
        return tag

    def close(self) -> None:
        """Send Terminate and close the socket. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        transport = self._protocol.transport
        if transport is not None and not transport.is_closing():
            transport.write(_core.terminate())
            transport.close()

    async def __aenter__(self) -> Connection:
        """Return the connection itself."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Close the connection."""
        self.close()


def _collect(messages: list[tuple[int, Any]]) -> tuple[list[Any], str]:
    """Gather rows and the command tag; raise the server's error, if any."""
    rows: list[Any] = []
    tag = ""
    error: dict[str, str] | None = None
    for kind, payload in messages:
        if kind == _core.ROWS:
            rows.extend(payload)
        elif kind == _core.DONE:
            tag = payload
        elif kind == _core.ERROR and error is None:
            error = payload
    if error is not None:
        raise error_from_fields(error)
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


async def _start_tls(
    loop: asyncio.AbstractEventLoop,
    protocol: Protocol,
    params: ConnectParams,
    ctx: ssl_module.SSLContext,
) -> None:
    """Ask for TLS and upgrade the transport; refuse a plain-text answer."""
    transport = protocol.transport
    assert transport is not None
    protocol.expect_ssl_answer()
    transport.write(_core.ssl_request())
    if await protocol.read_ssl_answer() != b"S":
        raise InterfaceError("the server does not support TLS")
    new = await loop.start_tls(transport, protocol, ctx, server_hostname=params.host)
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
    except _core.WireError as exc:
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
    if code == 3:
        return _core.password(password)
    return _core.md5(params.user, password, data)


async def _authenticate(protocol: Protocol, params: ConnectParams, secure: bool, allow_insecure: bool) -> Connection:
    """Answer authentication requests until ReadyForQuery."""
    conn = Connection(protocol)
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
) -> Connection:
    """Connect, negotiate TLS, log in; close the socket on any failure."""
    loop = asyncio.get_running_loop()
    protocol = Protocol(max_message_size)
    await loop.create_connection(lambda: protocol, params.host, params.port)
    try:
        ctx = _context(params, ssl)
        if ctx is not None:
            await _start_tls(loop, protocol, params, ctx)
        assert protocol.transport is not None
        protocol.transport.write(_core.startup(params.user, params.database))
        return await _authenticate(protocol, params, ctx is not None, allow_insecure)
    except BaseException:
        if protocol.transport is not None:
            protocol.transport.close()
        raise


async def connect(
    dsn: str,
    /,
    *,
    ssl: ssl_module.SSLContext | None = None,
    allow_insecure_auth: bool = False,
    max_message_size: int = 64 << 20,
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
    """
    params = parse_dsn(dsn)
    if isinstance(timeout, _Unset):
        timeout = 30.0 if params.connect_timeout is None else params.connect_timeout
    limit = timeout or None
    return await asyncio.wait_for(_open(params, ssl, allow_insecure_auth, max_message_size), limit)
