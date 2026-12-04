"""A late CancelRequest must never hit the next query on the connection."""

from __future__ import annotations

import asyncio
import contextlib
import os
import random

import pytest

import korpg

DSN = os.environ.get("KORPG_TEST_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")


def test_cancel_near_completion_does_not_hit_next_query() -> None:
    """Cancel right as a query ends, then reuse the connection: no 57014."""

    async def main() -> int:
        conn = await korpg.connect(DSN or "")
        bad = 0
        for _ in range(40):
            task = asyncio.create_task(conn.fetch("SELECT pg_sleep(0.05)"))
            await asyncio.sleep(0.05 + random.uniform(-0.01, 0.01))
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            if conn.is_closed():
                conn = await korpg.connect(DSN or "")
                continue
            try:
                await conn.fetch("SELECT pg_sleep(0.02), 1")
            except korpg.PostgresError:
                bad += 1
        await conn.close()
        return bad

    assert asyncio.run(main()) == 0
