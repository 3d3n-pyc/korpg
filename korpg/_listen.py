"""LISTEN/NOTIFY helpers: identifier quoting and the callback registry. No I/O here."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from typing import Any

_MAX_IDENT_BYTES = 63
_MAX_PENDING_TASKS = 1000

Callback = Callable[[Any, int, str, str], object]


def quote_ident(name: str) -> str:
    """Quote a Postgres identifier, such as a channel name, for use in SQL.

    The name is wrapped in double quotes and any double quote inside it is
    doubled. A name that is empty, contains a NUL character, or is longer
    than 63 bytes in UTF-8 raises `ValueError`, because Postgres cannot use it.
    """
    if not name:
        raise ValueError("an identifier must not be empty")
    if "\x00" in name:
        raise ValueError("an identifier must not contain a NUL character")
    if len(name.encode("utf-8")) > _MAX_IDENT_BYTES:
        raise ValueError(f"an identifier must be at most {_MAX_IDENT_BYTES} bytes in UTF-8")
    return '"' + name.replace('"', '""') + '"'


async def _finish(channel: str, awaitable: Awaitable[object]) -> None:
    """Wait for an async callback, and report its exception instead of raising it."""
    try:
        await awaitable
    except Exception as exc:
        _report(channel, exc)


def _report(channel: str, exc: BaseException) -> None:
    """Pass a callback exception to the running loop's exception handler."""
    asyncio.get_running_loop().call_exception_handler(
        {"message": f"LISTEN callback for channel {channel!r} raised an exception", "exception": exc}
    )


class Listeners:
    """The callbacks registered for each LISTEN channel of a connection.

    Each callback is called as `callback(conn, pid, channel, payload)`. It may
    be a plain function or a coroutine function. Callbacks never run inside
    `dispatch()`: they are scheduled on the loop, and an exception from one
    goes to the loop's exception handler.
    """

    def __init__(self) -> None:
        """Start with no channels and no running callbacks."""
        self._callbacks: dict[str, list[Callback]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self._overflow_reported = False

    def __bool__(self) -> bool:
        """Return True when at least one channel has a callback."""
        return bool(self._callbacks)

    def channels(self) -> list[str]:
        """Return the channels that have at least one callback."""
        return list(self._callbacks)

    def add(self, channel: str, callback: Callback) -> bool:
        """Register a callback for a channel.

        Return True when the channel had no callback before, which means the
        caller must send `LISTEN` for it.
        """
        callbacks = self._callbacks.get(channel)
        if callbacks is None:
            self._callbacks[channel] = [callback]
            return True
        if callback not in callbacks:
            callbacks.append(callback)
        return False

    def remove(self, channel: str, callback: Callback) -> bool:
        """Unregister a callback; an unknown channel or callback is ignored.

        Return True when the channel has no callback left, which means the
        caller must send `UNLISTEN` for it.
        """
        callbacks = self._callbacks.get(channel)
        if callbacks is None:
            return False
        if callback in callbacks:
            callbacks.remove(callback)
        if callbacks:
            return False
        del self._callbacks[channel]
        return True

    def dispatch(self, conn: Any, pid: int, channel: str, payload: str) -> None:
        """Schedule every callback of a channel with a notification's details."""
        callbacks = self._callbacks.get(channel)
        if not callbacks or self._closed:
            return
        loop = asyncio.get_running_loop()
        for callback in tuple(callbacks):
            loop.call_soon(self._run, callback, conn, pid, channel, payload)

    def _run(self, callback: Callback, conn: Any, pid: int, channel: str, payload: str) -> None:
        """Call one callback; keep an awaitable result alive as a task until it ends."""
        if self._closed:
            return
        try:
            result = callback(conn, pid, channel, payload)
        except Exception as exc:
            _report(channel, exc)
            return
        if not inspect.isawaitable(result):
            return
        if len(self._tasks) >= _MAX_PENDING_TASKS:
            self._drop(channel, result)
            return
        task = asyncio.get_running_loop().create_task(_finish(channel, result))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _drop(self, channel: str, awaitable: Awaitable[object]) -> None:
        """Discard a notification because too many async callbacks are pending; report once."""
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        if self._overflow_reported:
            return
        self._overflow_reported = True
        asyncio.get_running_loop().call_exception_handler(
            {
                "message": f"LISTEN callbacks are too slow: {_MAX_PENDING_TASKS} are pending, "
                f"notifications on channel {channel!r} are dropped until they catch up"
            }
        )

    def close(self) -> None:
        """Stop dispatching and cancel the async callbacks that are still pending."""
        self._closed = True
        for task in tuple(self._tasks):
            task.cancel()
        self._tasks.clear()


__all__ = ["Listeners", "quote_ident"]
