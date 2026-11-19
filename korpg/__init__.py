"""korpg: an async Postgres driver for Python with a Rust core that does no I/O."""

from __future__ import annotations

__all__ = ["Connection", "connect"]


class Connection:
    """A connection to a Postgres server."""


async def connect(dsn: str, /) -> Connection:
    """Open a connection to the Postgres server described by `dsn`.

    Not implemented yet: it always raises `NotImplementedError`.
    """
    raise NotImplementedError("not implemented yet")
