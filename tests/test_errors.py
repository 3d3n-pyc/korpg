"""PostgresError carries the server's schema, table, column and constraint names."""

from __future__ import annotations

import asyncio
import os

import pytest

import korpg
from korpg import PostgresError

DSN = os.environ.get("KORPG_TEST_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")

SETUP = (
    "CREATE TEMP TABLE e_parent (id int PRIMARY KEY)",
    "CREATE TEMP TABLE e_child (id int PRIMARY KEY, name text NOT NULL, parent int REFERENCES e_parent (id))",
    "INSERT INTO e_parent VALUES (1)",
    "INSERT INTO e_child VALUES (1, 'a', 1)",
)


def failure(sql: str) -> PostgresError:
    """Run `sql` after creating the temp tables and return the error it raises."""

    async def main() -> PostgresError:
        async with await korpg.connect(DSN or "") as conn:
            for stmt in SETUP:
                await conn.execute(stmt)
            try:
                await conn.execute(sql)
            except PostgresError as exc:
                return exc
        raise AssertionError("no error raised")

    return asyncio.run(main())


def test_unique_violation() -> None:
    """A duplicate key names its table and constraint."""
    e = failure("INSERT INTO e_child VALUES (1, 'b', 1)")
    assert e.constraint_name == "e_child_pkey"
    assert e.table_name == "e_child"
    assert e.detail is not None
    assert e.detail not in str(e)


def test_not_null_violation() -> None:
    """A NOT NULL violation names the column."""
    e = failure("INSERT INTO e_child VALUES (2, NULL, 1)")
    assert e.column_name == "name"
    assert e.table_name == "e_child"


def test_foreign_key_violation() -> None:
    """A foreign key violation names the constraint."""
    e = failure("INSERT INTO e_child VALUES (3, 'c', 99)")
    assert e.constraint_name == "e_child_parent_fkey"


def test_syntax_error_has_no_names() -> None:
    """An error without an object leaves every name as None."""
    e = failure("SELEC 1")
    names = (e.schema_name, e.table_name, e.column_name, e.constraint_name, e.data_type)
    assert names == (None,) * 5
