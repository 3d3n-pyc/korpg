"""Every Python block in docs/ runs against the test server, so the examples stay true.

A block that cannot run alone (it needs a certificate file or a host that does
not exist) has `<!-- docs-test: skip -->` on the line before it. A block that must end
with an error has `<!-- docs-test: raises InterfaceError -->` (or another korpg
error name) there.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import os
import re
import sys
import textwrap
import types
from pathlib import Path
from typing import Any

import pytest

import korpg

DSN = os.environ.get("KORPG_TEST_DSN")
pytestmark = pytest.mark.skipif(DSN is None, reason="KORPG_TEST_DSN is not set")

DOCS = Path(__file__).parent.parent / "docs"
BLOCK = re.compile(r"^( *)```python\n(.*?)^\1```", re.S | re.M)
SKIP = "<!-- docs-test: skip -->"
RAISES = re.compile(r"<!-- docs-test: raises (\w+) -->")
DOC_URL = re.compile(r"""(["'])postgres(?:ql)?://[^"']*\1""")
TABLES = "users, accounts, orders, events, hosts, people, numbers, scores"
FIXTURE = [
    "CREATE TABLE users (id serial PRIMARY KEY, name text NOT NULL, visits int NOT NULL DEFAULT 0)",
    "INSERT INTO users (name) VALUES ('Ada'), ('Bob'), ('Eve')",
    "CREATE TABLE accounts (id int PRIMARY KEY, balance int NOT NULL)",
    "INSERT INTO accounts VALUES (1, 100), (2, 100)",
    "CREATE TABLE orders (id serial PRIMARY KEY, user_id int NOT NULL REFERENCES users, status text, price numeric)",
    "CREATE TABLE events (payload jsonb)",
    "CREATE TABLE hosts (mac macaddr)",
]


def blocks() -> list[Any]:
    """One pytest param per ```python block: (page, code, mark)."""
    found = []
    for page in sorted(DOCS.glob("*.md")):
        text = page.read_text()
        for match in BLOCK.finditer(text):
            before = text[: match.start()].rstrip().rsplit("\n", 1)[-1].strip()
            line = text.count("\n", 0, match.start()) + 1
            code = textwrap.dedent(match.group(2))
            found.append(pytest.param(page.name, code, before, id=f"{page.name}:{line}"))
    return found


async def reset(conn: korpg.Connection, fixture: bool) -> None:
    """Drop the tables the docs use, then create the shared ones if asked."""
    await conn.execute(f"DROP TABLE IF EXISTS {TABLES} CASCADE")
    if fixture:
        for sql in FIXTURE:
            await conn.execute(sql)


def new_scope(**names: Any) -> dict[str, Any]:
    """A fresh module namespace for a block (dataclasses need a real module)."""
    module = types.ModuleType("docs_block")
    sys.modules["docs_block"] = module
    module.__dict__.update(names)
    return module.__dict__


def run_sync(code: str, scope: dict[str, Any]) -> None:
    """Run a block that starts its own event loop (`asyncio.run`)."""
    exec(compile(code, "<docs>", "exec"), scope)


async def run_async(code: str, scope: dict[str, Any]) -> None:
    """Run a block that uses top-level `await`, then its `main()` if it has one."""
    flags = ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    result = eval(compile(code, "<docs>", "exec", flags=flags), scope)  # noqa: S307
    if result is not None:
        await result
    main = scope.get("main")
    if inspect.iscoroutinefunction(main):
        await main()


@pytest.mark.parametrize(("page", "code", "mark"), blocks())
def test_block_runs(page: str, code: str, mark: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run one docs block against the test server, with its DSN swapped for ours."""
    if mark == SKIP:
        pytest.skip("marked docs-test: skip")
    dsn = DSN or ""
    monkeypatch.setenv("KORPG_DSN", dsn)
    code = DOC_URL.sub(repr(dsn), code)
    fixture = "CREATE TABLE" not in code

    async def go() -> None:
        async with await korpg.connect(dsn) as admin:
            await reset(admin, fixture)
            try:
                async with await korpg.connect(dsn) as conn:
                    scope = new_scope(
                        conn=conn,
                        dsn=dsn,
                        asyncio=asyncio,
                        korpg=korpg,
                        os=os,
                        UniqueViolation=korpg.UniqueViolation,
                    )
                    await run_async(code, scope)
            finally:
                await reset(admin, False)

    target = reset_around(dsn, fixture, code) if "asyncio.run(" in code else go()
    expected = RAISES.fullmatch(mark)
    if expected is None:
        asyncio.run(target)
    else:
        with pytest.raises(getattr(korpg, expected.group(1))):
            asyncio.run(target)


async def reset_around(dsn: str, fixture: bool, code: str) -> None:
    """Reset the tables, run a self-contained program in a thread, then clean up."""
    async with await korpg.connect(dsn) as admin:
        await reset(admin, fixture)
        try:
            await asyncio.to_thread(run_sync, code, new_scope())
        finally:
            await reset(admin, False)
