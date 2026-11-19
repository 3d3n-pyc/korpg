"""Parsing of postgresql:// connection strings."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit

_SSLMODES = ("disable", "require", "verify-ca", "verify-full")
_KNOWN = {"sslmode", "sslrootcert", "connect_timeout"}


@dataclass(frozen=True)
class ConnectParams:
    """Everything needed to open a connection."""

    host: str
    port: int
    user: str
    password: str | None = field(repr=False)
    database: str
    sslmode: str
    sslrootcert: str | None
    connect_timeout: float | None


def _query(query: str) -> dict[str, str]:
    """Split the query string and reject unknown parameters."""
    params = parse_qs(query, keep_blank_values=True)
    unknown = sorted(set(params) - _KNOWN)
    if unknown:
        raise ValueError(f"unknown DSN parameters: {', '.join(unknown)}")
    return {k: v[-1] for k, v in params.items()}


def _sslmode(value: str) -> str:
    """Check that the sslmode is one korpg supports."""
    if value not in _SSLMODES:
        raise ValueError(f"invalid sslmode: {value!r}")
    return value


def _timeout(value: str | None) -> float | None:
    """Read connect_timeout as seconds."""
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        raise ValueError("connect_timeout must be a number of seconds") from None


def _decode(value: str | None) -> str | None:
    """Percent-decode a URL part, keeping None."""
    return None if value is None else unquote(value)


def parse_dsn(dsn: str) -> ConnectParams:
    """Parse a postgresql:// or postgres:// URL into ConnectParams."""
    url = urlsplit(dsn)
    if url.scheme not in ("postgresql", "postgres"):
        raise ValueError("DSN must start with postgresql:// or postgres://")
    query = _query(url.query)
    try:
        port = url.port or 5432
    except ValueError:
        raise ValueError("invalid port in DSN") from None
    user = _decode(url.username) or ""
    return ConnectParams(
        host=url.hostname or "localhost",
        port=port,
        user=user,
        password=_decode(url.password),
        database=unquote(url.path[1:]) or user,
        sslmode=_sslmode(query.get("sslmode", "verify-full")),
        sslrootcert=query.get("sslrootcert"),
        connect_timeout=_timeout(query.get("connect_timeout")),
    )
