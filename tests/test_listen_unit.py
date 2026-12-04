"""Unit tests for the LISTEN helpers in korpg._listen. They need no server."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from korpg._listen import Listeners, quote_ident


def test_quote_ident_wraps_plain_name() -> None:
    """A plain name is wrapped in double quotes."""
    assert quote_ident("jobs") == '"jobs"'


def test_quote_ident_doubles_quote_chars() -> None:
    """A double quote inside the name is doubled."""
    assert quote_ident('a"b') == '"a""b"'


def test_quote_ident_keeps_unicode() -> None:
    """Non-ASCII names are kept as they are."""
    assert quote_ident("café") == '"café"'


def test_quote_ident_accepts_63_bytes() -> None:
    """A name of exactly 63 bytes is allowed."""
    assert quote_ident("a" * 63) == '"' + "a" * 63 + '"'


def test_quote_ident_rejects_empty() -> None:
    """An empty name is rejected."""
    with pytest.raises(ValueError):
        quote_ident("")


def test_quote_ident_rejects_nul() -> None:
    """A NUL character is rejected."""
    with pytest.raises(ValueError):
        quote_ident("a\x00b")


def test_quote_ident_rejects_too_long() -> None:
    """A name of 64 bytes is rejected."""
    with pytest.raises(ValueError):
        quote_ident("a" * 64)


def test_quote_ident_counts_utf8_bytes() -> None:
    """Length is counted in UTF-8 bytes, so 22 two-byte characters are too long."""
    with pytest.raises(ValueError):
        quote_ident("é" * 32)


def test_add_reports_first_callback_only() -> None:
    """add() returns True only for the first callback of a channel."""
    listeners = Listeners()

    def first(conn: Any, pid: int, channel: str, payload: str) -> None:
        """Do nothing."""

    def second(conn: Any, pid: int, channel: str, payload: str) -> None:
        """Do nothing."""

    assert listeners.add("jobs", first) is True
    assert listeners.add("jobs", second) is False
    assert listeners.channels() == ["jobs"]


def test_remove_reports_when_channel_is_empty() -> None:
    """remove() returns True only when the channel has no callback left."""
    listeners = Listeners()

    def first(conn: Any, pid: int, channel: str, payload: str) -> None:
        """Do nothing."""

    def second(conn: Any, pid: int, channel: str, payload: str) -> None:
        """Do nothing."""

    listeners.add("jobs", first)
    listeners.add("jobs", second)
    assert listeners.remove("jobs", first) is False
    assert listeners.remove("jobs", second) is True
    assert not listeners
    assert listeners.channels() == []


def test_remove_unknown_is_quiet() -> None:
    """Removing an unknown channel or callback returns False and raises nothing."""
    listeners = Listeners()

    def cb(conn: Any, pid: int, channel: str, payload: str) -> None:
        """Do nothing."""

    assert listeners.remove("nope", cb) is False
    listeners.add("jobs", cb)
    assert listeners.remove("jobs", lambda c, p, ch, pl: None) is False
    assert bool(listeners) is True


def test_bool_is_false_when_empty() -> None:
    """An empty registry is falsy."""
    assert not Listeners()


def test_sync_and_async_callbacks_run_after_dispatch_returns() -> None:
    """Callbacks run on the loop after dispatch() returns, never inline."""

    async def main() -> list[str]:
        """Dispatch to a sync and an async callback and record the order."""
        calls: list[str] = []
        listeners = Listeners()

        def sync_cb(conn: Any, pid: int, channel: str, payload: str) -> None:
            """Record a sync call with its arguments."""
            calls.append(f"sync {conn} {pid} {channel} {payload}")

        async def async_cb(conn: Any, pid: int, channel: str, payload: str) -> None:
            """Record an async call with its arguments."""
            await asyncio.sleep(0)
            calls.append(f"async {conn} {pid} {channel} {payload}")

        listeners.add("jobs", sync_cb)
        listeners.add("jobs", async_cb)
        listeners.dispatch("C", 7, "jobs", "hi")
        calls.append("dispatch returned")
        await asyncio.sleep(0.01)
        return calls

    calls = asyncio.run(main())
    assert calls[0] == "dispatch returned"
    assert sorted(calls[1:]) == ["async C 7 jobs hi", "sync C 7 jobs hi"]


def test_dispatch_ignores_other_channels() -> None:
    """Only the callbacks of the notified channel run."""

    async def main() -> list[str]:
        """Dispatch to a channel with no listeners and check nothing ran."""
        calls: list[str] = []
        listeners = Listeners()
        listeners.add("jobs", lambda c, p, ch, pl: calls.append(ch))
        listeners.dispatch(None, 1, "other", "x")
        await asyncio.sleep(0.01)
        return calls

    assert asyncio.run(main()) == []


def test_raising_callback_goes_to_exception_handler() -> None:
    """A raising callback is reported to the loop's handler; the others still run."""

    async def main() -> tuple[list[str], list[dict[str, Any]]]:
        """Dispatch to a raising callback and a working one and collect both results."""
        calls: list[str] = []
        reports: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda loop_, ctx: reports.append(ctx))
        listeners = Listeners()

        def boom(conn: Any, pid: int, channel: str, payload: str) -> None:
            """Always fail."""
            raise RuntimeError("boom")

        def fine(conn: Any, pid: int, channel: str, payload: str) -> None:
            """Record that it ran."""
            calls.append(payload)

        listeners.add("jobs", boom)
        listeners.add("jobs", fine)
        listeners.dispatch(None, 1, "jobs", "ok")
        await asyncio.sleep(0.01)
        return calls, reports

    calls, reports = asyncio.run(main())
    assert calls == ["ok"]
    assert len(reports) == 1
    assert isinstance(reports[0]["exception"], RuntimeError)
    assert "jobs" in reports[0]["message"]


def test_raising_async_callback_goes_to_exception_handler() -> None:
    """An async callback that raises is reported to the loop's handler."""

    async def main() -> list[dict[str, Any]]:
        """Dispatch to an async callback that raises and collect the report."""
        reports: list[dict[str, Any]] = []
        asyncio.get_running_loop().set_exception_handler(lambda loop_, ctx: reports.append(ctx))
        listeners = Listeners()

        async def boom(conn: Any, pid: int, channel: str, payload: str) -> None:
            """Always fail after a tick."""
            await asyncio.sleep(0)
            raise ValueError("late")

        listeners.add("jobs", boom)
        listeners.dispatch(None, 1, "jobs", "x")
        await asyncio.sleep(0.01)
        return reports

    reports = asyncio.run(main())
    assert len(reports) == 1
    assert isinstance(reports[0]["exception"], ValueError)


def test_slow_async_callbacks_are_bounded_and_reported_once() -> None:
    """A flood with a slow async callback keeps a bounded number of tasks."""
    import korpg._listen as listen

    async def main() -> None:
        loop = asyncio.get_running_loop()
        reports: list[dict[str, Any]] = []
        loop.set_exception_handler(lambda _loop, ctx: reports.append(ctx))

        async def slow(conn: Any, pid: int, channel: str, payload: str) -> None:
            await asyncio.sleep(30)

        listeners = Listeners()
        listeners.add("c", slow)
        for _ in range(listen._MAX_PENDING_TASKS + 500):
            listeners.dispatch(None, 1, "c", "x")
        await asyncio.sleep(0.05)
        assert len(listeners._tasks) == listen._MAX_PENDING_TASKS
        assert len(reports) == 1
        listeners.close()

    asyncio.run(main())


def test_close_cancels_pending_and_stops_dispatch() -> None:
    """close() cancels running callbacks and later notifications do nothing."""

    async def main() -> None:
        calls: list[str] = []

        async def slow(conn: Any, pid: int, channel: str, payload: str) -> None:
            calls.append(payload)
            await asyncio.sleep(30)

        listeners = Listeners()
        listeners.add("c", slow)
        listeners.dispatch(None, 1, "c", "a")
        await asyncio.sleep(0.01)
        tasks = tuple(listeners._tasks)
        listeners.close()
        await asyncio.sleep(0.01)
        assert all(t.cancelled() for t in tasks)
        listeners.dispatch(None, 1, "c", "b")
        await asyncio.sleep(0.01)
        assert calls == ["a"]
        assert not listeners._tasks

    asyncio.run(main())
