"""Transactions and savepoints as an async context manager."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

from ._errors import InterfaceError, PostgresError

if TYPE_CHECKING:
    from ._connection import Connection

_ISOLATION = {
    "read_committed": "READ COMMITTED",
    "repeatable_read": "REPEATABLE READ",
    "serializable": "SERIALIZABLE",
}


class Transaction:
    """A transaction block; get one from `Connection.transaction()`.

    The outermost block runs `BEGIN` and ends with `COMMIT`. A block inside
    another one uses a savepoint. Leaving the block with an exception, even a
    cancellation, rolls back and lets the exception go on.
    """

    def __init__(self, conn: Connection, isolation: str | None, readonly: bool, deferrable: bool) -> None:
        """Check the options; use `Connection.transaction()` instead."""
        if isolation is not None and isolation not in _ISOLATION:
            raise ValueError(f"unknown isolation level {isolation!r}; use one of {sorted(_ISOLATION)}")
        self._conn = conn
        self._isolation = isolation
        self._readonly = readonly
        self._deferrable = deferrable
        self._savepoint: str | None = None

    def _begin_sql(self) -> str:
        """Build the `BEGIN` statement from the options."""
        parts = ["BEGIN"]
        if self._isolation is not None:
            parts.append("ISOLATION LEVEL " + _ISOLATION[self._isolation])
        if self._readonly:
            parts.append("READ ONLY")
        if self._deferrable:
            parts.append("DEFERRABLE")
        return " ".join(parts)

    async def __aenter__(self) -> Transaction:
        """Start the transaction, or a savepoint if one is already open."""
        conn = self._conn
        if conn.transaction_status == "idle":
            await conn.execute(self._begin_sql())
            return self
        if self._isolation is not None or self._readonly or self._deferrable:
            raise InterfaceError("options are only allowed on the outermost transaction")
        conn._savepoint_count += 1
        self._savepoint = f"korpg_sp_{conn._savepoint_count}"
        await conn.execute("SAVEPOINT " + self._savepoint)
        return self

    async def _rollback(self) -> None:
        """Undo the work of this block (and release the savepoint, if any)."""
        if self._savepoint is None:
            await self._conn.execute("ROLLBACK")
        else:
            await self._conn.execute("ROLLBACK TO SAVEPOINT " + self._savepoint)
            await self._conn.execute("RELEASE SAVEPOINT " + self._savepoint)

    async def _finish(self) -> None:
        """Leave the block without an exception: commit, or roll back and complain."""
        status = self._conn.transaction_status
        if status == "idle":
            raise InterfaceError("the transaction was ended inside the block")
        if status == "error":
            await self._rollback()
            raise InterfaceError("the transaction failed inside the block, so it was rolled back")
        if self._savepoint is None:
            await self._conn.execute("COMMIT")
        else:
            await self._release()

    async def _release(self) -> None:
        """Release the savepoint; if it is gone, the user ended the transaction by hand."""
        try:
            await self._conn.execute("RELEASE SAVEPOINT " + str(self._savepoint))
        except PostgresError as error:
            if error.sqlstate != "3B001":
                raise
            raise InterfaceError("the transaction was ended inside the block") from None

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Commit, or roll back if the block raised; never hides the exception."""
        if self._conn.is_closed():
            return
        if exc_type is None:
            await self._finish()
        elif self._conn.transaction_status != "idle":
            with contextlib.suppress(Exception):
                await self._rollback()


__all__ = ["Transaction"]
