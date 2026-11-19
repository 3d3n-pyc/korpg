"""The asyncio protocol that feeds received bytes to the Rust wire."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import Any

from . import _core
from ._errors import ConnectionClosedError, ProtocolError, error_from_fields

_log = logging.getLogger("korpg")


class Protocol(asyncio.Protocol):
    """Queues the decoded messages of one connection and wakes the reader."""

    def __init__(self, max_message_size: int) -> None:
        """Create the protocol with a wire limited to `max_message_size`."""
        self.wire = _core.Wire(max_message_size)
        self.transport: asyncio.Transport | None = None
        self._queue: deque[tuple[int, Any]] = deque()
        self._waiter: asyncio.Future[None] | None = None
        self._error: Exception | None = None
        self._ssl_answer: bytes | None = None
        self._expect_ssl = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Remember the transport."""
        self.transport = transport  # type: ignore[assignment]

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
            messages = self.wire.feed(data)
        except _core.WireError as exc:
            self._fail(ProtocolError(str(exc)))
            return
        for kind, payload in messages:
            if kind == _core.NOTICE:
                _log.info("%s", payload)
            else:
                self._queue.append((kind, payload))
        self._wake()

    def connection_lost(self, exc: Exception | None) -> None:
        """Fail any waiter: the connection is gone."""
        if self._error is None:
            self._error = ConnectionClosedError("the connection is closed")
        self._wake()

    def _fail(self, exc: Exception) -> None:
        """Record `exc`, close the transport and wake the reader."""
        self._error = exc
        if self.transport is not None:
            self.transport.close()
        self._wake()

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
