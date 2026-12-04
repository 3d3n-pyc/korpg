"""korpg: an async Postgres driver for Python with a Rust core that does no I/O.

Open a connection with `connect()`, then call `fetch`, `fetchrow` or `execute`.
"""

from __future__ import annotations

from ._connection import Connection, connect
from ._errors import (
    AuthenticationError,
    ConnectionClosedError,
    InterfaceError,
    KorpgError,
    PostgresError,
    ProtocolError,
    UniqueViolation,
)
from ._pool import Pool, create_pool
from ._transaction import Transaction

__all__ = [
    "AuthenticationError",
    "Connection",
    "ConnectionClosedError",
    "InterfaceError",
    "KorpgError",
    "PostgresError",
    "ProtocolError",
    "Pool",
    "Transaction",
    "UniqueViolation",
    "connect",
    "create_pool",
]
