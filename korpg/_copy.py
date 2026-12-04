"""Binary COPY: load rows into a table and read rows out of a table or query."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterable, Iterable, Sequence
from typing import TYPE_CHECKING, Any

from . import _core
from ._errors import ConnectionClosedError, InterfaceError, error_from_fields
from ._listen import quote_ident

if TYPE_CHECKING:
    from ._connection import Connection

CHUNK = 64 << 10


def _table_sql(table: str, schema: str | None) -> str:
    """Return the quoted, optionally schema-qualified table name."""
    name = quote_ident(table)
    return f"{quote_ident(schema)}.{name}" if schema is not None else name


def _columns_sql(columns: Sequence[str] | None) -> str | None:
    """Return the quoted, comma-separated column list, or `None` for all columns."""
    if not columns:
        return None
    return ", ".join(quote_ident(c) for c in columns)


def _simple_query(sql: str) -> bytes:
    """Build a simple-protocol Query message."""
    body = sql.encode() + b"\0"
    return b"Q" + struct.pack("!i", len(body) + 4) + body


async def _describe(conn: Connection, sql: str) -> list[int]:
    """Run `sql` (a `SELECT ... LIMIT 0`) and return its column type oids."""
    buffer = conn._protocol.wire.query(sql, (), None, None, True, [])
    messages = await conn._roundtrip(buffer)
    for kind, payload in messages:
        if kind == _core.ERROR:
            raise error_from_fields(payload)
    return [oid for kind, payload in messages if kind == _core.ROWDESC for _, oid in payload]


async def _bounded_drain(conn: Connection) -> None:
    """Read up to ReadyForQuery; if that fails or takes too long, close the connection."""
    try:
        await asyncio.wait_for(conn._drain(), 5.0)
    except BaseException:
        conn._closed = True
        if conn._protocol.transport is not None:
            conn._protocol.transport.close()


async def _abort_upload(conn: Connection, exc: BaseException) -> None:
    """Tell the server the upload failed and drain, so the connection stays usable."""
    transport = conn._protocol.transport
    if transport is None or transport.is_closing():
        return
    transport.write(_core.copy_fail(f"client error: {type(exc).__name__}"))
    await _bounded_drain(conn)


async def _start(conn: Connection, sql: str, expected: int) -> None:
    """Send `sql` and wait for the COPY response of kind `expected`, in binary format."""
    transport = conn._protocol.transport
    if transport is None or transport.is_closing():
        raise ConnectionClosedError("the connection is closed")
    transport.write(_simple_query(sql))
    kind, payload = await conn._protocol.next_message()
    if kind == expected and payload[0] == 1:
        return
    if kind == _core.ERROR:
        await conn._drain()
        raise error_from_fields(payload)
    if kind in (_core.COPY_IN, _core.COPY_BOTH):
        transport.write(_core.copy_fail("unsupported COPY mode"))
    await _bounded_drain(conn)
    raise InterfaceError("the server answered with an unsupported COPY mode")


async def _flush(conn: Connection, enc: _core.CopyIn) -> None:
    """Send the buffered rows as one CopyData message and wait if the transport is full."""
    transport = conn._protocol.transport
    assert transport is not None
    transport.write(_core.copy_data(enc.take()))
    await asyncio.sleep(0)
    await conn._protocol.drain()


async def _send_rows(conn: Connection, enc: _core.CopyIn, records: Iterable[Any] | AsyncIterable[Any]) -> None:
    """Encode every record, flushing a chunk each time the buffer is big enough."""
    if isinstance(records, AsyncIterable):
        async for row in records:
            enc.row(row)
            if enc.size >= CHUNK:
                await _flush(conn, enc)
    else:
        for row in records:
            enc.row(row)
            if enc.size >= CHUNK:
                await _flush(conn, enc)


def _row_count(messages: list[tuple[int, Any]]) -> int:
    """Return the row count of a finished COPY, or raise the server's error."""
    tag = ""
    for kind, payload in messages:
        if kind == _core.ERROR:
            raise error_from_fields(payload)
        if kind == _core.DONE:
            tag = payload
    return int(tag.split()[-1])


async def _upload(conn: Connection, enc: _core.CopyIn, records: Iterable[Any] | AsyncIterable[Any]) -> int:
    """Stream `records` to the server and return the number of rows copied."""
    try:
        transport = conn._protocol.transport
        assert transport is not None
        transport.write(_core.copy_data(enc.header()))
        await _send_rows(conn, enc, records)
        last = _core.copy_data(enc.take() + enc.trailer())
    except BaseException as exc:
        await _abort_upload(conn, exc)
        raise
    try:
        return _row_count(await conn._roundtrip(last + _core.copy_done()))
    except asyncio.CancelledError:
        await conn._recover()
        raise


async def copy_from(
    conn: Connection,
    table: str,
    records: Iterable[Any] | AsyncIterable[Any],
    columns: Sequence[str] | None,
    schema: str | None,
) -> int:
    """Implement `Connection.copy_from_records`."""
    target, cols = _table_sql(table, schema), _columns_sql(columns)
    conn._acquire()
    try:
        try:
            oids = await _describe(conn, f"SELECT {cols or '*'} FROM {target} LIMIT 0")
            await _start(conn, f"COPY {target}{f' ({cols})' if cols else ''} FROM STDIN (FORMAT binary)", _core.COPY_IN)
        except asyncio.CancelledError:
            await conn._recover()
            raise
        return await _upload(conn, _core.CopyIn(oids), records)
    finally:
        conn._busy = False


async def _receive(conn: Connection, out: _core.CopyOut) -> list[tuple[Any, ...]]:
    """Decode CopyData until ReadyForQuery; raise the first error found."""
    rows: list[tuple[Any, ...]] = []
    error: Exception | None = None
    while True:
        kind, payload = await conn._protocol.next_message()
        try:
            if kind == _core.COPY_DATA and error is None:
                rows.extend(out.feed(payload))
            elif kind == _core.COPY_DONE and error is None:
                out.finish()
        except _core.WireError as exc:
            error = InterfaceError(f"invalid COPY data: {exc}")
        if kind == _core.ERROR and error is None:
            error = error_from_fields(payload)
        elif kind == _core.READY:
            conn._status = payload
            if error is not None:
                raise error
            return rows


async def _run_out(conn: Connection, describe_sql: str, copy_sql: str) -> list[tuple[Any, ...]]:
    """Describe, start and read one `COPY ... TO STDOUT`; recover if cancelled."""
    conn._acquire()
    try:
        oids = await _describe(conn, describe_sql)
        await _start(conn, copy_sql, _core.COPY_OUT)
        return await _receive(conn, _core.CopyOut(oids, conn._protocol.max_message_size))
    except asyncio.CancelledError:
        await conn._recover()
        raise
    finally:
        conn._busy = False


async def copy_to(
    conn: Connection, table: str, columns: Sequence[str] | None, schema: str | None
) -> list[tuple[Any, ...]]:
    """Implement `Connection.copy_to`: `table` is always a quoted identifier."""
    target, cols = _table_sql(table, schema), _columns_sql(columns)
    return await _run_out(
        conn,
        f"SELECT {cols or '*'} FROM {target} LIMIT 0",
        f"COPY {target}{f' ({cols})' if cols else ''} TO STDOUT (FORMAT binary)",
    )


async def copy_query(conn: Connection, sql: str) -> list[tuple[Any, ...]]:
    """Implement `Connection.copy_query`: `sql` is trusted and sent as written."""
    if "\0" in sql:
        raise InterfaceError("invalid query: the SQL contains a NUL character")
    return await _run_out(conn, f"SELECT * FROM ({sql}) AS _korpg LIMIT 0", f"COPY ({sql}) TO STDOUT (FORMAT binary)")
