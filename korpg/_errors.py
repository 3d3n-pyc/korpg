"""Exceptions raised by korpg."""

from __future__ import annotations


class KorpgError(Exception):
    """Base class for every error korpg raises."""


class InterfaceError(KorpgError):
    """The driver was used incorrectly."""


class ProtocolError(KorpgError):
    """The server sent something that breaks the Postgres protocol."""


class AuthenticationError(KorpgError):
    """The server refused the login, or the login could not be completed."""


class ConnectionClosedError(KorpgError):
    """The connection is closed, so the operation cannot run."""


class PostgresError(KorpgError):
    """An error reported by the server, with its SQLSTATE code."""

    def __init__(
        self,
        sqlstate: str,
        message: str,
        severity: str = "ERROR",
        detail: str | None = None,
        hint: str | None = None,
        schema_name: str | None = None,
        table_name: str | None = None,
        column_name: str | None = None,
        constraint_name: str | None = None,
        data_type: str | None = None,
    ) -> None:
        """Store the fields of the server's error report."""
        super().__init__(message)
        self.sqlstate = sqlstate
        self.message = message
        self.severity = severity
        self.detail = detail
        self.hint = hint
        self.schema_name = schema_name
        self.table_name = table_name
        self.column_name = column_name
        self.constraint_name = constraint_name
        self.data_type = data_type

    def __str__(self) -> str:
        """Show the severity, the message and the SQLSTATE code."""
        return f"{self.severity}: {self.message} (SQLSTATE {self.sqlstate})"


class UniqueViolation(PostgresError):
    """A unique constraint was violated (SQLSTATE 23505)."""


_BY_SQLSTATE: dict[str, type[PostgresError]] = {"23505": UniqueViolation}


def error_from_fields(fields: dict[str, str]) -> PostgresError:
    """Build the right PostgresError from ErrorResponse field codes."""
    sqlstate = fields.get("C", "")
    cls = _BY_SQLSTATE.get(sqlstate, PostgresError)
    return cls(
        sqlstate,
        fields.get("M", ""),
        fields.get("V") or fields.get("S", "ERROR"),
        fields.get("D"),
        fields.get("H"),
        fields.get("s"),
        fields.get("t"),
        fields.get("c"),
        fields.get("n"),
        fields.get("d"),
    )
