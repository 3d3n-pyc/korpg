"""Robustness tests: row-building failures, cancellation, error types, close()."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import struct
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import pytest

import korpg
from korpg import InterfaceError, KorpgError, ProtocolError

DSN = os.environ.get("KORPG_TEST_DSN")
needs_pg = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")
R = TypeVar("R")


def run(fn: Callable[[korpg.Connection], Awaitable[R]]) -> R:
    """Run `fn` with a fresh connection in a fresh loop."""

    async def main() -> R:
        async with await korpg.connect(DSN or "") as conn:
            return await fn(conn)

    return asyncio.run(main())


def message(tag: bytes, body: bytes) -> bytes:
    """Frame a backend message."""
    return tag + struct.pack("!i", len(body) + 4) + body


def auth(code: int, data: bytes = b"") -> bytes:
    """Build an Authentication message."""
    return message(b"R", struct.pack("!i", code) + data)


def with_fake_server(reply: bytes, dsn_tail: str, **kw: Any) -> BaseException:
    """Connect to a fake server that answers the startup with `reply`; return the error."""

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        (length,) = struct.unpack("!i", await r.readexactly(4))
        await r.readexactly(length - 4)
        w.write(reply)
        await w.drain()
        await asyncio.sleep(2)
        w.close()

    async def main() -> BaseException:
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            await korpg.connect(f"postgresql://u:pw@127.0.0.1:{port}/d?sslmode=disable{dsn_tail}", timeout=3, **kw)
        except BaseException as exc:
            return exc
        finally:
            server.close()
        raise AssertionError("connect succeeded")

    return asyncio.run(main())


@needs_pg
def test_row_build_failure_fails_only_the_query() -> None:
    """An out-of-range timestamp fails the query, and the connection stays usable."""

    async def go(conn: korpg.Connection) -> None:
        sql = "select '10000-01-01 00:00:00+00'::timestamptz from generate_series(1, 3)"
        with pytest.raises(InterfaceError) as info:
            await conn.fetch(sql)
        assert info.value.__cause__ is not None
        assert await conn.fetch("select 1, 2") == [(1, 2)]

    run(go)


@needs_pg
def test_row_type_error_is_wrapped_and_connection_survives() -> None:
    """A `row_type` that raises fails the query with the error as the cause."""

    def boom(*_: object) -> None:
        raise RuntimeError("nope")

    async def go(conn: korpg.Connection) -> None:
        with pytest.raises(InterfaceError) as info:
            await conn.fetch("select g from generate_series(1, 50) g", row_type=boom)  # type: ignore[call-overload]
        assert isinstance(info.value.__cause__, RuntimeError)
        assert await conn.fetch("select 3") == [(3,)]

    run(go)


def test_protocol_corruption_is_a_protocol_error() -> None:
    """A real wire error closes the connection with `ProtocolError`."""
    assert isinstance(with_fake_server(message(b"?", b"xx"), ""), ProtocolError)


@needs_pg
def test_cancellation_cancels_the_query_on_the_server() -> None:
    """A cancelled task stops the query, and the connection is reusable."""

    async def go(conn: korpg.Connection) -> None:
        watcher = await korpg.connect(DSN or "")
        task = asyncio.create_task(conn.fetch("select pg_sleep(30)"))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        rows = await watcher.fetch(
            "select count(*) from pg_stat_activity where pid = $1 and state = 'active'", conn.backend_pid
        )
        await watcher.close()
        assert rows == [(0,)]
        assert await conn.fetch("select 7") == [(7,)]

    run(go)


@needs_pg
def test_caller_input_errors_are_interface_errors() -> None:
    """NUL in the SQL and too many parameters raise `InterfaceError`."""

    async def go(conn: korpg.Connection) -> None:
        with pytest.raises(InterfaceError):
            await conn.fetch("select 1\0")
        with pytest.raises(InterfaceError):
            await conn.fetch("select 1", *range(70000))
        with pytest.raises(TypeError):
            await conn.fetch("select $1", object())
        assert await conn.fetch("select 1") == [(1,)]

    run(go)


def test_nul_in_password_is_an_interface_error() -> None:
    """A NUL in the password raises `InterfaceError`, not a bare `ValueError`."""
    assert isinstance(_password_case("a%00b"), InterfaceError)


def _password_case(password: str) -> BaseException:
    """Log in with `password` to a fake server asking for a cleartext password."""

    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        (length,) = struct.unpack("!i", await r.readexactly(4))
        await r.readexactly(length - 4)
        w.write(auth(3))
        await w.drain()
        await asyncio.sleep(2)
        w.close()

    async def main() -> BaseException:
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            await korpg.connect(
                f"postgresql://u:{password}@127.0.0.1:{port}/d?sslmode=disable", timeout=3, allow_insecure_auth=True
            )
        except BaseException as exc:
            return exc
        finally:
            server.close()
        raise AssertionError("connect succeeded")

    return asyncio.run(main())


def test_bad_md5_salt_is_a_protocol_error() -> None:
    """A server MD5 salt that is not 4 bytes raises `ProtocolError`."""
    exc = with_fake_server(auth(5, b""), "", allow_insecure_auth=True)
    assert isinstance(exc, ProtocolError)
    assert isinstance(exc, KorpgError)


@needs_pg
def test_close_is_async_and_idempotent() -> None:
    """`close()` awaits the socket closing; a second call is a no-op."""

    async def main() -> None:
        conn = await korpg.connect(DSN or "")
        await conn.close()
        await conn.close()
        assert conn._protocol.lost is not None and conn._protocol.lost.done()
        with pytest.raises(korpg.ConnectionClosedError):
            await conn.fetch("select 1")

    asyncio.run(main())


def test_timeout_closes_socket() -> None:
    """A timed-out connect leaves no open socket: the server sees the end."""

    async def main() -> None:
        ended = asyncio.Event()

        async def hold(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            with contextlib.suppress(ConnectionError):
                await r.read()
            ended.set()

        server = await asyncio.start_server(hold, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(asyncio.TimeoutError):
            await korpg.connect(f"postgresql://u@127.0.0.1:{port}/x?sslmode=disable", timeout=0.3)
        await asyncio.wait_for(ended.wait(), 1)
        server.close()

    asyncio.run(main())


@needs_pg
def test_failed_auth_closes_socket() -> None:
    """A refused login leaves no backend connection behind."""
    bad = re.sub(r"(//[^:/@]+:)[^@]*@", r"\1wrong@", DSN or "")

    async def main() -> int:
        async with await korpg.connect(DSN or "") as conn:
            before = (await conn.fetch("select count(*) from pg_stat_activity"))[0][0]
            for _ in range(3):
                with pytest.raises(korpg.PostgresError):
                    await korpg.connect(bad)
            await asyncio.sleep(0.3)
            after = (await conn.fetch("select count(*) from pg_stat_activity"))[0][0]
            return int(after) - int(before)

    assert asyncio.run(main()) <= 0
