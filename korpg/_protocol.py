"""The asyncio protocol that feeds received bytes to the Rust wire."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from typing import Any

from . import _core
from ._errors import ConnectionClosedError, InterfaceError, ProtocolError, error_from_fields

_log = logging.getLogger("korpg")

# Internal message kind: building a row failed; the payload is the InterfaceError.
ROW_ERROR = -1


class Protocol(asyncio.Protocol):
    """Queues the decoded messages of one connection and wakes the reader."""

    def __init__(self, max_message_size: int) -> None:
        """Create the protocol with a wire limited to `max_message_size`."""
        self.wire = _core.Wire(max_message_size)
        self.max_message_size = max_message_size
        self._paused = False
        self._drain_waiter: asyncio.Future[None] | None = None
        self.transport: asyncio.Transport | None = None
        self._queue: deque[tuple[int, Any]] = deque()
        self._waiter: asyncio.Future[None] | None = None
        self._error: Exception | None = None
        self._ssl_answer: bytes | None = None
        self._expect_ssl = False
        self.lost: asyncio.Future[None] | None = None
        self.on_notification: Callable[[int, str, str], None] | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Remember the transport."""
        self.transport = transport  # type: ignore[assignment]
        self.lost = asyncio.get_running_loop().create_future()

    def pause_writing(self) -> None:
        """Remember that the transport's write buffer is full."""
        self._paused = True

    def resume_writing(self) -> None:
        """The write buffer has emptied: wake a writer waiting in `drain`."""
        self._paused = False
        self._release_drain()

    def _release_drain(self) -> None:
        """Resolve the drain waiter, if any."""
        waiter = self._drain_waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    async def drain(self) -> None:
        """Wait while the transport is paused; raise if the connection failed."""
        while self._paused and self._error is None:
            self._drain_waiter = asyncio.get_running_loop().create_future()
            try:
                await self._drain_waiter
            finally:
                self._drain_waiter = None
        if self._error is not None:
            raise self._error

    def expect_ssl_answer(self) -> None:
        """Read the next bytes as the one-byte answer to an SSL request."""
        self._expect_ssl = True

    def data_received(self, data: bytes) -> None:
        """Handle received bytes: the SSL answer, or protocol messages."""
        if self._expect_ssl:
            self._expect_ssl = False
            if len(data) != 1:
                self._fail(ProtocolError("unexpected data after the SSL answer"))
                return
            self._ssl_answer = data
            self._wake()
            return
        try:
            messages = self._feed(data)
        except _core.WireError as exc:
            self._fail(ProtocolError(str(exc)))
            return
        for kind, payload in messages:
            if kind == _core.NOTICE:
                _log.info("%s", payload)
            elif kind == _core.NOTIFICATION:
                if self.on_notification is not None:
                    self.on_notification(*payload)
            else:
                self._queue.append((kind, payload))
        self._wake()

    def _feed(self, data: bytes) -> list[tuple[int, Any]]:
        """Feed the wire; turn a row-building failure into a `ROW_ERROR` message.

        A `WireError` (corrupt protocol data) propagates. Any other exception
        comes from building a row (a value out of range, or a `row_type` that
        raised): it fails only the current query, as an `InterfaceError` with
        the exception as its cause. The wire dropped the failed message but
        keeps the rest of the batch, so feeding empty bytes resumes it. The
        messages of the failed batch that came before the failure are lost,
        which is harmless: the query fails anyway.
        """
        messages: list[tuple[int, Any]] = []
        while True:
            try:
                return messages + self.wire.feed(data)
            except _core.WireError:
                raise
            except Exception as exc:
                error = InterfaceError(f"could not build a row: {exc}")
                error.__cause__ = exc
                messages.append((ROW_ERROR, error))
            data = b""

    def connection_lost(self, exc: Exception | None) -> None:
        """Fail any waiter: the connection is gone."""
        if self.lost is not None and not self.lost.done():
            self.lost.set_result(None)
        if self._error is None:
            self._error = ConnectionClosedError("the connection is closed")
        self._wake()
        self._release_drain()

    def _fail(self, exc: Exception) -> None:
        """Record `exc`, close the transport and wake the reader."""
        self._error = exc
        if self.transport is not None:
            self.transport.close()
        self._wake()
        self._release_drain()

    def _wake(self) -> None:
        """Resolve the waiter, if any."""
        waiter = self._waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    async def _wait(self) -> None:
        """Sleep until something arrives or the connection fails."""
        self._waiter = asyncio.get_running_loop().create_future()
        try:
            await self._waiter
        finally:
            self._waiter = None

    async def read_ssl_answer(self) -> bytes:
        """Return the server's one-byte answer to the SSL request."""
        while self._ssl_answer is None:
            if self._error is not None:
                raise self._error
            await self._wait()
        answer, self._ssl_answer = self._ssl_answer, None
        return answer

    async def next_message(self) -> tuple[int, Any]:
        """Return the next queued message, waiting if needed."""
        while not self._queue:
            if self._error is not None:
                raise self._error
            await self._wait()
        return self._queue.popleft()


def raise_error(fields: dict[str, str]) -> None:
    """Raise the PostgresError described by ErrorResponse `fields`."""
    raise error_from_fields(fields)
