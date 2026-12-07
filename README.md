<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/3d3n-pyc/korpg/main/docs/assets/banner-dark.svg">
  <img alt="korpg" src="https://raw.githubusercontent.com/3d3n-pyc/korpg/main/docs/assets/banner-light.svg" width="380">
</picture>

*An async Postgres driver for Python, with a Rust core.*

[![PyPI](https://img.shields.io/pypi/v/korpg.svg)](https://pypi.org/project/korpg/)
[![Python versions](https://img.shields.io/pypi/pyversions/korpg.svg)](https://pypi.org/project/korpg/)
[![CI](https://github.com/3d3n-pyc/korpg/actions/workflows/ci.yml/badge.svg)](https://github.com/3d3n-pyc/korpg/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/3d3n-pyc/korpg/blob/main/LICENSE)

<a href="https://www.cybedefend.com/badge"><img src="https://www.cybedefend.com/badge/ship.svg" alt="CybeDefend: SHIP" height="36"></a>

<p>
  <a href="#install">Install</a> ·
  <a href="#example">Example</a> ·
  <a href="#features">Features</a> ·
  <a href="#tests">Tests</a>
</p>

</div>

korpg's Rust core does no I/O.

**Status: alpha.** The API may still change in a minor release (0.x), with how to update in the CHANGELOG. korbase uses it as one of its two Postgres drivers.

Documentation: <https://3d3n-pyc.github.io/korpg/>

## Install

```sh
pip install korpg
```

## Example

```python
import asyncio

import korpg


async def main() -> None:
    async with await korpg.connect("postgresql://user:pw@localhost/db?sslmode=disable") as conn:
        rows = await conn.fetch("SELECT id, name FROM users WHERE id > $1", 1)
        tag = await conn.execute("UPDATE users SET name = $1 WHERE id = $2", "Ada", 1)
        print(rows, tag)


asyncio.run(main())
```

## Features

- TLS (`verify-full` by default) and trust, cleartext, MD5 and SCRAM-SHA-256 authentication.
- Prepared statements cached per connection, and cancellation that stops the query on the server.
- Many types decoded and encoded, arrays of any depth, rows as tuples, dataclasses or msgspec Structs.
- Transactions with savepoints, and a connection pool.
- `LISTEN`/`NOTIFY` and binary `COPY`: `copy_from_records`, `copy_to` for a table and `copy_query` for a query.
- Errors that carry the SQLSTATE and the server's details.

Connections, queries, types, errors and the rest are in the [documentation](https://3d3n-pyc.github.io/korpg/).

## Tests

Needs Docker and openssl. `tests/pg/start.sh` starts a throwaway Postgres 18.
The tests skip when `KORPG_TEST_DSN` is not set.

```sh
uv sync && uv run maturin develop --release
eval "$(bash tests/pg/start.sh)"   # sets KORPG_TEST_DSN and KORPG_TEST_CA
uv run pytest
```

The Python blocks in `docs/` run as tests (`tests/test_docs_snippets.py`).
