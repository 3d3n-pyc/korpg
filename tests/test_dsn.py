"""Tests for DSN parsing and error mapping."""

from __future__ import annotations

import pytest

from korpg._dsn import parse_dsn
from korpg._errors import PostgresError, UniqueViolation, error_from_fields


def test_defaults() -> None:
    p = parse_dsn("postgresql://bob@db")
    assert (p.host, p.port, p.user, p.database) == ("db", 5432, "bob", "bob")
    assert p.password is None and p.sslmode == "verify-full"


def test_postgres_scheme_and_decoding() -> None:
    p = parse_dsn("postgres://a%40b:p%2Fw%3A@h:6543/my%20db")
    assert (p.user, p.password, p.database, p.port) == ("a@b", "p/w:", "my db", 6543)


def test_ipv6() -> None:
    assert parse_dsn("postgresql://u@[::1]:5433/d").host == "::1"


def test_query_params() -> None:
    p = parse_dsn("postgresql://u@h/d?sslmode=require&sslrootcert=/ca.pem&connect_timeout=2.5")
    assert (p.sslmode, p.sslrootcert, p.connect_timeout) == ("require", "/ca.pem", 2.5)


def test_bad_sslmode() -> None:
    with pytest.raises(ValueError, match="sslmode"):
        parse_dsn("postgresql://u@h/d?sslmode=prefer")


def test_unknown_params_named() -> None:
    with pytest.raises(ValueError, match="foo, zed"):
        parse_dsn("postgresql://u@h/d?zed=1&foo=2")


def test_bad_scheme_and_timeout() -> None:
    with pytest.raises(ValueError):
        parse_dsn("mysql://u@h/d")
    with pytest.raises(ValueError):
        parse_dsn("postgresql://u@h/d?connect_timeout=abc")


def test_password_never_leaks() -> None:
    p = parse_dsn("postgresql://u:s3cret@h/d")
    assert "s3cret" not in repr(p)
    for bad in (
        "postgresql://u:s3cret@h/d?sslmode=x",
        "postgresql://u:s3cret@h/d?q=1",
        "postgresql://u:s3cret@h:abc/d",
        "mysql://u:s3cret@h/d",
        "postgresql://u:s3cret@h/d?connect_timeout=x",
    ):
        with pytest.raises(ValueError) as exc:
            parse_dsn(bad)
        assert "s3cret" not in str(exc.value)


def test_error_mapping() -> None:
    e = error_from_fields({"S": "ERROR", "V": "ERROR", "C": "42P01", "M": "no table", "D": "d", "H": "h"})
    assert type(e) is PostgresError
    assert (e.sqlstate, e.message, e.severity, e.detail, e.hint) == ("42P01", "no table", "ERROR", "d", "h")
    assert str(e) == "ERROR: no table (SQLSTATE 42P01)"


def test_unique_violation() -> None:
    e = error_from_fields({"S": "ERROR", "C": "23505", "M": "dup"})
    assert isinstance(e, UniqueViolation) and e.detail is None
